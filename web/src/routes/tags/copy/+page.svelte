<script lang="ts">
  // Copy one photo's tags to others. Every photo shows its tags; picked ones show what would change.
  import { onMount } from 'svelte';
  import { replaceState } from '$app/navigation';
  import { page } from '$app/state';
  import { api } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import PhotoGrid from '$lib/PhotoGrid.svelte';

  // single: the category, where Sorting allows one tag per photo.
  type T = { id: string; name: string; copyable: boolean; single: string | null };
  type Listing = { videos: string[]; tags: T[]; photos: [string, string, number[]][] };
  type Plan = { add: number[]; drop: number[]; kept: number[] };
  const MAX = 200; // the server's limit for one go

  let tags = $state.raw<T[]>([]);
  let videos = $state.raw(new Set<string>());
  let photos = $state.raw<[string, string][]>([]); // [asset id, day], newest first
  let on = $state.raw(new Map<string, number[]>()); // photo -> its tags, as positions in the list
  let source = $state<string | null>(null);
  let off = $state(new Set<number>()); // the source's tags left out
  let replace = $state(false);
  // Ids in the address, so a reload or a link from a tag's page keeps them.
  let filter = $state(page.url.searchParams.get('tag') ?? ''); // '' all, 'none' untagged, else a tag's id
  let without = $state(page.url.searchParams.get('without') ?? ''); // '' or a tag's id
  let selected = $state.raw(new Set<string>());
  let loading = $state(true);
  let saving = $state(false);
  let err = $state('');
  let last = $state.raw<{ action: number; before: Map<string, number[]>; picked: Set<string>; source: string | null } | null>(null);
  // Near-identical shots tagged differently, as a second way in.
  let view = $state<'all' | 'similar'>(page.url.searchParams.get('view') === 'similar' ? 'similar' : 'all');
  let alike = $state.raw<string[][] | null>(null); // null = still looking
  let total = $state(0);
  let simErr = $state('');
  let asked = 0; // only the newest answer counts
  let large = $state<string | null>(null);
  let undoTimer: ReturnType<typeof setTimeout>;

  const has = (id: string) => on.get(id) ?? [];
  const days = $derived(new Map(photos));
  const leaf = (i: number) => tags[i].name.split('/').at(-1)!;
  const parentOf = (i: number) => tags[i].name.split('/').slice(0, -1).join('/');
  const list = (is: number[]) => is.map(leaf).join(', ');
  const bare = (id: string) => !has(id).some((i) => tags[i].copyable);

  // A tag stands for those inside it as well.
  const family = (id: string) => {
    const name = tags.find((t) => t.id === id)?.name;
    return new Set(tags.flatMap((t, i) => (name && (t.name === name || t.name.startsWith(name + '/')) ? [i] : [])));
  };
  const wanted = $derived(family(filter));
  const unwanted = $derived(family(without));

  const visible = $derived(photos.filter(([id]) => {
    if (filter === 'none' ? !bare(id) : filter && !has(id).some((i) => wanted.has(i))) return false;
    return !without || !has(id).some((i) => unwanted.has(i));
  }));
  const offered = $derived(source ? has(source).filter((i) => tags[i].copyable) : []);
  const chosen = $derived(offered.filter((i) => !off.has(i)));
  const groups = $derived.by(() => {
    const out: Record<string, number[]> = {};
    for (const i of offered) (out[parentOf(i)] ??= []).push(i);
    return Object.entries(out);
  });

  // The same rules as the server's (copying.py).
  function planFor(id: string): Plan {
    const p: Plan = { add: [], drop: [], kept: [] };
    const mine = has(id);
    const blocked = new Set<string>();
    for (const cat of new Set(chosen.map((i) => tags[i].single))) {
      const others = cat ? mine.filter((i) => tags[i].single === cat && !chosen.includes(i)) : [];
      if (!others.length) continue;
      if (replace) p.drop.push(...others);
      else {
        blocked.add(cat!);
        if (chosen.some((i) => tags[i].single === cat && !mine.includes(i))) p.kept.push(...others);
      }
    }
    p.add = chosen.filter((i) => !mine.includes(i) && !blocked.has(tags[i].single ?? ''));
    return p;
  }
  const picked = $derived(photos.map((p) => p[0]).filter((id) => selected.has(id)));
  const plans = $derived(new Map(source ? picked.map((id) => [id, planFor(id)]) : []));
  const changing = $derived([...plans].filter(([, p]) => p.add.length || p.drop.length).map(([id]) => id));
  const keeping = $derived([...plans.values()].filter((p) => p.kept.length).length);

  const copyable = (id: string) => has(id).filter((i) => tags[i].copyable);
  const differ = (g: string[]) => new Set(g.map((id) => copyable(id).join())).size > 1;
  const unlike = $derived((alike ?? []).filter((g) => g.every((id) => on.has(id)) && differ(g)));
  const remaining = $derived(total - ((alike?.length ?? 0) - unlike.length));
  const shared = (g: string[]) => copyable(g[0]).filter((i) => g.every((id) => has(id).includes(i)));

  async function findSimilar() {
    const n = ++asked;
    simErr = '';
    try {
      const d = await api.get<{ total: number; groups: string[][] }>('/api/copy/similar');
      if (n !== asked) return;
      alike = d.groups;
      total = d.total;
      refreshStatus();
    } catch (e: any) {
      if (n === asked) simErr = e.message;
    }
  }

  function setView(v: 'all' | 'similar') {
    if (v === view || saving) return;
    view = v;
    source = null;
    selected = new Set();
    const u = new URL(page.url);
    v === 'similar' ? u.searchParams.set('view', v) : u.searchParams.delete('view');
    replaceState(u, {});
    if (v === 'similar') findSimilar();
  }

  function copyWithin(g: string[], id: string) {
    pickSource(id);
    if (source === id) selected = new Set(g.filter((x) => x !== id));
  }

  function stop() {
    source = null;
    selected = new Set();
  }

  function toggleShot(id: string) {
    const s = new Set(selected);
    s.has(id) ? s.delete(id) : s.add(id);
    selected = s;
  }

  function undoable(l: NonNullable<typeof last>) {
    last = l;
    clearTimeout(undoTimer);
    undoTimer = setTimeout(() => (last = null), 29000); // the server allows 30 s
  }

  async function fine(g: string[]) {
    if (saving) return;
    saving = true;
    try {
      const r = await api.post<any>('/api/copy/similar/ok', { asset_ids: g });
      undoable({ action: r.action_id, before: new Map(), picked: new Set(), source: null });
      if (source && g.includes(source)) stop();
      alike = (alike ?? []).filter((x) => x !== g);
      total -= 1;
      findSimilar();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  async function load() {
    loading = true;
    err = '';
    try {
      const d = await api.get<Listing>('/api/copy');
      tags = d.tags;
      videos = new Set(d.videos);
      photos = d.photos.map((p) => [p[0], p[1]]);
      on = new Map(d.photos.map((p) => [p[0], p[2]]));
      if (source && !on.has(source)) source = null;
      // Tags in an old link may be gone.
      if (filter && filter !== 'none' && !tags.some((t) => t.id === filter)) filter = '';
      if (without && !tags.some((t) => t.id === without)) without = '';
      selected = new Set([...selected].filter((id) => on.has(id)));
    } catch (e: any) {
      err = e.message;
    } finally {
      loading = false;
    }
  }

  function pickSource(id: string) {
    if (bare(id)) { toast('That photo has no tags to copy', 'error'); return; }
    source = id;
    off = new Set();
    const s = new Set(selected);
    s.delete(id);
    selected = s;
  }

  function toggle(i: number) {
    const s = new Set(off);
    s.has(i) ? s.delete(i) : s.add(i);
    off = s;
  }

  // Photos out of view don't stay picked: nothing is changed that you can't see.
  function setFilter(f: string, not: string) {
    filter = f;
    without = not;
    const u = new URL(page.url);
    f ? u.searchParams.set('tag', f) : u.searchParams.delete('tag');
    not ? u.searchParams.set('without', not) : u.searchParams.delete('without');
    replaceState(u, {});
    const seen = new Set(visible.map((p) => p[0]));
    selected = new Set([...selected].filter((id) => seen.has(id)));
  }

  async function copy() {
    if (saving || !changing.length) return;
    saving = true;
    const ids = changing;
    try {
      const remove = Object.fromEntries(ids.filter((id) => plans.get(id)!.drop.length).map((id) => [id, plans.get(id)!.drop.map((i) => tags[i].id)]));
      const r = await api.post<any>('/api/copy', { asset_ids: ids, tag_ids: chosen.map((i) => tags[i].id), remove });
      const at = new Map(tags.map((t, i) => [t.id, i]));
      undoable({ action: r.action_id, before: new Map(ids.map((id) => [id, has(id)])), picked: selected, source });
      const now = new Map(on);
      for (const [id, ts] of Object.entries<string[]>(r.tags)) now.set(id, ts.map((t) => at.get(t)).filter((i) => i !== undefined).sort((a, b) => a - b));
      on = now;
      selected = new Set(r.failed.map((f: any) => f.asset_id)); // what Immich refused stays picked
      if (r.failed.length) toast(`Immich refused ${r.failed.length} photo${r.failed.length === 1 ? '' : 's'}: ${r.failed[0].error}`, 'error');
      else toast(`Tags copied to ${r.changed} photo${r.changed === 1 ? '' : 's'}`);
      if (view === 'similar') {
        if (!r.failed.length) source = null;
        findSimilar();
      }
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  async function undo() {
    if (!last || saving) return;
    const l = last;
    last = null;
    saving = true;
    try {
      await api.post('/api/sort/undo', { action_id: l.action });
      on = new Map([...on, ...l.before]);
      if (l.source) {
        source = l.source;
        selected = l.picked;
      }
      if (view === 'similar') findSimilar();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  onMount(() => { load(); if (view === 'similar') findSimilar(); });
</script>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') large = null; }} />

{#snippet caption(id: string)}
  {const p = $derived(plans.get(id))}
  {#if id === source}<strong class="info">Copying from this</strong>
  {:else if p}
    {#if p.add.length}<span class="add">+ {list(p.add)}</span>{/if}
    {#if p.drop.length}<span class="drop">− {list(p.drop)}</span>{/if}
    {#if p.kept.length}<span class="kept">keeps {list(p.kept)}</span>{/if}
    {#if !p.add.length && !p.drop.length && !p.kept.length}<span class="muted">{chosen.length ? 'has them all' : 'nothing to copy'}</span>{/if}
  {:else if has(id).length}
    <span class={['names', { muted: bare(id) }]}><span>{list(has(id).slice(0, 2))}</span>{#if has(id).length > 2}<b>+{has(id).length - 2}</b>{/if}</span>
  {:else}<span class="kept">No tags</span>{/if}
{/snippet}

{#snippet details(id: string)}
  {#each has(id) as i (i)}<span class="full">{tags[i].name}</span>{:else}No tags{/each}
{/snippet}

<div class="row top">
  <h1>Copy tags</h1>
  <div class="spacer"></div>
  {#if last}<button onclick={undo} disabled={saving}>Undo</button>{/if}
  <a class="muted" href="/tags">Back to tags</a>
</div>

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={load}>Retry</button></div>
{:else if loading}
  <p class="muted empty">Looking at your photos…</p>
{:else}
  <div class="seg view" role="group" aria-label="View">
    <button class={{ on: view === 'all' }} aria-pressed={view === 'all'} onclick={() => setView('all')}>All photos</button>
    <button class={{ on: view === 'similar' }} aria-pressed={view === 'similar'} onclick={() => setView('similar')}>Similar shots{alike ? ` ${remaining}` : ''}</button>
  </div>
  {#if view === 'all' || source}<div class="from" role="region" aria-label="Copy from">
    {#if source}
      <img src="/api/thumb/{source}" alt="Copying from this one" />
      <div class="what">
        <div class="groups">
          {#each groups as [parent, is] (parent)}
            <div class="group">
              {#if parent}<span class="muted small">{parent}</span>{/if}
              {#each is as i (i)}<button class={['chip', { on: !off.has(i) }]} aria-pressed={!off.has(i)} onclick={() => toggle(i)}>{leaf(i)}</button>{/each}
            </div>
          {/each}
        </div>
        <div class="row">
          {#if chosen.some((i) => tags[i].single)}
            <label class="small"><input type="checkbox" bind:checked={replace} /> Replace tags in one-tag categories</label>
          {/if}
          <div class="spacer"></div>
          {#if view === 'all'}<button class="text" onclick={() => (source = null)}>Change photo</button>{/if}
        </div>
      </div>
    {:else}<strong>Tap the photo to copy tags from.</strong>{/if}
  </div>{/if}
  {#if view === 'similar'}
    {#if simErr}<div class="card empty"><p class="err">{simErr}</p><button onclick={findSimilar}>Retry</button></div>
    {:else if !alike}<p class="muted empty">Comparing your photos…</p>
    {:else}
      {#if unlike.length}<p class="muted small">Near-identical photos whose tags differ. Tap a photo to see it large.</p>{/if}
      {#each unlike as g (g[0])}
        {const both = $derived(shared(g))}
        {const active = $derived(!!source && g.includes(source))}
        <section class="card pair" aria-label="Similar shots">
          <p class="small muted">{new Date(`${days.get(g[0])}T12:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })}{both.length ? ` · All have ${list(both)}` : ''}</p>
          <div class="shots">
            {#each g as id (id)}
              <div class="shot" data-shot={id}>
                <button class={['look', { from: id === source }]} aria-label="View large" onclick={() => (large = id)}><img src="/api/thumb/{id}" alt="" loading="lazy" /></button>
                <div class="tags">
                  {#if active}{@render caption(id)}
                  {:else}
                    {#each copyable(id).filter((i) => !both.includes(i)) as i (i)}<span class="extra">{leaf(i)}</span>{:else}<span class="muted">{both.length ? 'nothing more' : 'No tags'}</span>{/each}
                  {/if}
                </div>
                {#if active && id !== source}
                  <button aria-pressed={selected.has(id)} class={['pick', { on: selected.has(id) }]} onclick={() => toggleShot(id)}>{selected.has(id) ? '✓ Copy to this' : 'Copy to this'}</button>
                {:else if !active && copyable(id).length}
                  <button class="pick" onclick={() => copyWithin(g, id)}>Copy from this</button>
                {/if}
              </div>
            {/each}
          </div>
          <div class="row">
            {#if active}<button class="text" onclick={stop}>Cancel</button>{/if}
            <div class="spacer"></div>
            <button class="text" disabled={saving} onclick={() => fine(g)}>Fine as they are</button>
          </div>
        </section>
      {:else}<div class="card empty"><p>No similar shots with different tags{remaining > 0 ? ' in this batch' : ''}.</p></div>{/each}
      {#if remaining > unlike.length}<p class="muted small">{remaining - unlike.length} more come up as you go through these.</p>{/if}
      <div class="end"></div>
    {/if}
  {:else}
  <div class="row filter">
    <select aria-label="Show photos" value={filter} onchange={(e) => setFilter(e.currentTarget.value, without)}>
      <option value="">All photos</option>
      <option value="none">Untagged</option>
      {#each tags as t (t.id)}<option value={t.id}>{t.name}</option>{/each}
    </select>
    <select aria-label="Without tag" value={without} onchange={(e) => setFilter(filter, e.currentTarget.value)}>
      <option value="">Without…</option>
      {#each tags as t (t.id)}<option value={t.id}>without {t.name}</option>{/each}
    </select>
    <span class="muted small">{visible.length.toLocaleString()} photo{visible.length === 1 ? '' : 's'}{source ? '. Tap the ones to copy to, or a day.' : ''}</span>
  </div>
  {#if visible.length}
    {#key `${filter} ${without}`}<PhotoGrid photos={visible} {videos} bind:selected {caption} {details} onpick={source ? null : pickSource} fixed={source} />{/key}
  {:else}<div class="card empty"><p>No photos here.</p></div>{/if}
  {/if}
{/if}

{#if large}
  <button class="large" aria-label="Close full screen" onclick={() => (large = null)}>
    <img src="/api/thumb/{large}?size=preview" alt="" /><span>{@render details(large)}</span>
  </button>
{/if}

{#if source && selected.size}
  <div class="bar">
    <button onclick={() => (selected = new Set())} disabled={saving}>Clear</button>
    <button class="primary" disabled={saving || !changing.length || changing.length > MAX} onclick={copy}>
      {#if changing.length > MAX}{changing.length} picked: up to {MAX} at a time
      {:else if !changing.length}Nothing to copy
      {:else}Copy to {changing.length} photo{changing.length === 1 ? '' : 's'}{/if}
      {#if keeping}<span class="note">{keeping} keep{keeping === 1 ? 's' : ''} a different tag</span>{/if}
    </button>
  </div>
{/if}

<style>
  .view { margin-bottom: .75rem; }
  .pair { margin: .75rem 0; }
  .pair p { margin: 0 0 .5rem; }
  .shots { display: flex; gap: .6rem; overflow-x: auto; }
  .shot { flex: none; width: min(44%, 240px); display: flex; flex-direction: column; }
  .look { padding: 0; border: 3px solid transparent; border-radius: 8px; background: var(--panel); overflow: hidden; cursor: zoom-in; }
  .look.from { border-color: var(--primary); }
  .look img { display: block; width: 100%; height: 170px; object-fit: contain; }
  .tags { flex: 1; padding: .35rem 0; font-size: .85rem; }
  .extra { display: inline-block; margin: 0 .25rem .25rem 0; padding: .1rem .55rem; border-radius: 999px; background: var(--primary-soft); color: var(--primary); font-weight: 600; overflow-wrap: anywhere; }
  .pick { min-height: 42px; }
  .pick.on { color: var(--primary); border-color: var(--primary); font-weight: 600; }
  .end { height: 6rem; }
  .large { position: fixed; inset: 0; z-index: 50; display: flex; flex-direction: column; background: #000; color: #fff; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
  .large img { width: 100%; flex: 1; min-height: 0; object-fit: contain; }
  .large > span { padding: .8rem 1rem calc(.8rem + env(safe-area-inset-bottom)); text-align: left; }
  .top { margin-bottom: .75rem; }
  .top h1 { margin: 0; }
  .empty { text-align: center; padding: 2rem; }
  .err { color: var(--bad); }
  .small { font-size: .85rem; }
  .from { position: sticky; top: 64px; z-index: 10; display: flex; gap: .75rem; align-items: flex-start; margin-bottom: .75rem; padding: .7rem;
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; }
  .from img { flex: none; width: 84px; max-height: 110px; object-fit: contain; border-radius: 8px; }
  .what { flex: 1; min-width: 0; }
  .groups { max-height: 24vh; overflow-y: auto; }
  .group { display: flex; flex-wrap: wrap; align-items: center; gap: .35rem; margin-bottom: .4rem; }
  .chip { min-height: 38px; padding: .25rem .8rem; border-radius: 999px; overflow-wrap: anywhere; touch-action: manipulation; }
  .chip.on { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); font-weight: 600; }
  .text { border: none; background: none; color: var(--primary); padding: .35rem 0; }
  .filter select { flex: 1 1 140px; max-width: 260px; min-width: 0; min-height: 44px; }
  .names { display: flex; gap: .25rem; }
  .names > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .add, .drop, .kept { display: block; overflow-wrap: anywhere; }
  .add { color: var(--ok); font-weight: 600; }
  .drop { color: var(--bad); font-weight: 600; }
  .kept { color: var(--warn); }
  .info { color: var(--primary); }
  .full { display: block; padding: .1rem 0; }
  .bar { position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 2fr; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border); }
  .bar button { min-height: 52px; border-radius: 14px; font-size: 1.05rem; font-weight: 600; }
  .note { display: block; font-size: .75rem; font-weight: 400; }
  @media (max-width: 800px) {
    .from { top: 56px; }
    .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; }
  }
</style>
