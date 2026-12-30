<script lang="ts">
  // Copy one photo's tags to others. Every photo shows its tags; picked ones show what would change.
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import PhotoGrid from '$lib/PhotoGrid.svelte';

  // single: the category, where Sorting allows one tag per photo.
  type T = { id: string; name: string; copyable: boolean; single: string | null };
  type Listing = { tags: T[]; photos: [string, string, number[]][] };
  type Plan = { add: number[]; drop: number[]; kept: number[] };
  const MAX = 200; // the server's limit for one go

  let tags = $state.raw<T[]>([]);
  let photos = $state.raw<[string, string][]>([]); // [asset id, day], newest first
  let on = $state.raw(new Map<string, number[]>()); // photo -> its tags, as positions in the list
  let source = $state<string | null>(null);
  let off = $state(new Set<number>()); // the source's tags left out
  let replace = $state(false);
  let filter = $state(''); // '' all, 'none' untagged, else a tag's name
  let selected = $state.raw(new Set<string>());
  let loading = $state(true);
  let saving = $state(false);
  let err = $state('');
  let last = $state.raw<{ action: number; before: Map<string, number[]>; picked: Set<string> } | null>(null);
  let undoTimer: ReturnType<typeof setTimeout>;

  const has = (id: string) => on.get(id) ?? [];
  const leaf = (i: number) => tags[i].name.split('/').at(-1)!;
  const parentOf = (i: number) => tags[i].name.split('/').slice(0, -1).join('/');
  const list = (is: number[]) => is.map(leaf).join(', ');
  const bare = (id: string) => !has(id).some((i) => tags[i].copyable);

  const visible = $derived(photos.filter(([id]) => {
    if (!filter) return true;
    if (filter === 'none') return bare(id);
    return has(id).some((i) => tags[i].name === filter || tags[i].name.startsWith(filter + '/'));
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

  async function load() {
    loading = true;
    err = '';
    try {
      const d = await api.get<Listing>('/api/copy');
      tags = d.tags;
      photos = d.photos.map((p) => [p[0], p[1]]);
      on = new Map(d.photos.map((p) => [p[0], p[2]]));
      if (source && !on.has(source)) source = null;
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
  function setFilter(f: string) {
    filter = f;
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
      last = { action: r.action_id, before: new Map(ids.map((id) => [id, has(id)])), picked: selected };
      const now = new Map(on);
      for (const [id, ts] of Object.entries<string[]>(r.tags)) now.set(id, ts.map((t) => at.get(t)).filter((i) => i !== undefined).sort((a, b) => a - b));
      on = now;
      clearTimeout(undoTimer);
      undoTimer = setTimeout(() => (last = null), 29000); // the server allows 30 s
      selected = new Set(r.failed.map((f: any) => f.asset_id)); // what Immich refused stays picked
      if (r.failed.length) toast(`Immich refused ${r.failed.length} photo${r.failed.length === 1 ? '' : 's'}: ${r.failed[0].error}`, 'error');
      else toast(`Tags copied to ${r.changed} photo${r.changed === 1 ? '' : 's'}`);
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
      selected = l.picked;
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  onMount(() => { load(); });
</script>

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
  <div class="from" role="region" aria-label="Copy from">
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
          <button class="text" onclick={() => (source = null)}>Change photo</button>
        </div>
      </div>
    {:else}<strong>Tap the photo to copy tags from.</strong>{/if}
  </div>
  <div class="row filter">
    <select aria-label="Show photos" value={filter} onchange={(e) => setFilter(e.currentTarget.value)}>
      <option value="">All photos</option>
      <option value="none">Untagged</option>
      {#each tags as t (t.id)}<option value={t.name}>{t.name}</option>{/each}
    </select>
    <span class="muted small">{visible.length.toLocaleString()} photo{visible.length === 1 ? '' : 's'}{source ? '. Tap the ones to copy to, or a day.' : ''}</span>
  </div>
  {#if visible.length}
    {#key filter}<PhotoGrid photos={visible} bind:selected {caption} {details} onpick={source ? null : pickSource} fixed={source} />{/key}
  {:else}<div class="card empty"><p>No photos here.</p></div>{/if}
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
  .filter select { flex: 0 1 220px; min-width: 0; min-height: 44px; }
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
