<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { replaceState } from '$app/navigation';
  import { page } from '$app/state';
  import { api } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import Photo from '$lib/Photo.svelte';
  import SortGrid from '$lib/SortGrid.svelte';

  type Option = { id: string; name: string; photo_count: number };
  type Category = { id: string; name: string; multi: boolean; options: Option[] };
  type Answer = { tagged: string[]; none: boolean; pick: string | null; top: string[] };
  type Answers = Record<string, Answer>;
  type Shot = { asset_id: string; thumb: string; immich_url: string; video: boolean; answers: Answers };
  // One photo, or a group of near-identical shots that share one set of answers.
  type Unit = { photos: Shot[]; answers: Answers; analysed: boolean };
  // Tags, or tags to create; null for "None". More than one only where the category allows it.
  type Pick = string | { create: string };
  type Choice = Pick[] | null;
  type Batch = { configured: boolean; tag: string; total: number; left: number; still_tagged: number; categories: Category[]; items: Unit[]; next: string | null };

  // From a tag's coverage: go through that category's gaps instead of the setup's tag.
  const gap = page.url.searchParams.get('category');
  const year = page.url.searchParams.get('year');

  const query = new URLSearchParams({ ...(gap && { category: gap }), ...(gap && year && { year }) }).toString();

  // The grid stays in place behind the photos picked from it, so its selection and scroll position survive.
  let grid = $state(page.url.searchParams.get('view') === 'grid');
  let gridEl = $state<SortGrid>();
  let scrolled = 0;

  let info = $state<Batch | null>(null);
  let items = $state<Unit[]>([]); // the first one is on screen
  let next = $state<string | null>(null);
  let left = $state(0);
  let skipped = $state(0);
  let loading = $state(true);
  let err = $state('');
  let saving = $state(false);
  let refused = $state(''); // why Immich didn't take the tags of the photo on screen
  let choice = $state<Record<string, Choice>>({}); // by category; missing = not picked, saved as None
  let editing = $state<string[]>([]); // categories already set that are being changed; there, not picked = kept
  let out = $state(new Set<string>()); // shots taken out of the group
  let shown = $state(0); // which shot of the group is on screen
  let more = $state<string | null>(null); // category whose full list is open
  let pinned = $state<string[]>([]); // its tags picked when it opened: listed first, so nothing moves while picking
  let q = $state('');
  let before: Record<string, Record<string, Choice>> = {}; // by parent: the choices its "None" replaced
  let last = $state<{ action: number; unit: Unit | null; choice: Record<string, Choice>; editing: string[]; out: Set<string>; rest: number } | null>(null);
  let undoTimer: ReturnType<typeof setTimeout>;

  const cur = $derived(items[0]);
  const done = (a: Answer) => a.tagged.length > 0 || a.none;
  const todo = $derived(cur && info ? info.categories.filter((c) => !done(cur.answers[c.id])) : []);
  const missing = $derived(todo.filter((c) => choice[c.id] === undefined));

  // Tags that hold two or more of the categories still to answer, each listed
  // at its first category: one tap answers None for all of them.
  const parents = $derived.by(() => {
    const m = new Map<string, Category[]>();
    for (const c of todo) {
      const parts = c.name.split('/');
      for (let i = 1; i <= parts.length; i++) {
        const p = parts.slice(0, i).join('/');
        m.set(p, [...(m.get(p) ?? []), c]);
      }
    }
    const all = [...m].filter(([, cs]) => cs.length > 1);
    // Of nested tags holding the same categories, only the innermost says anything.
    return all.filter(([p, cs]) => !all.some(([o, os]) => o.startsWith(p + '/') && os.length === cs.length))
      .map(([name, cats]) => ({ name, cats, first: cats[0].id }));
  });

  const within = $derived(cur ? cur.photos.filter((p) => !out.has(p.asset_id)) : []);
  const ids = (c: string) => (choice[c] ?? []).filter((p) => typeof p === 'string');
  const creates = (c: string) => (choice[c] ?? []).filter((p) => typeof p === 'object').map((p) => p.create);
  const same = (p: Pick, t: Pick) => typeof p === 'object' && typeof t === 'object' ? p.create === t.create : p === t;
  const isOn = (c: string, t: Pick) => (choice[c] ?? []).some((p) => same(p, t));

  function show(kept?: Record<string, Choice>, keptEditing?: string[], keptOut?: Set<string>) {
    more = null;
    q = '';
    refused = '';
    before = {};
    editing = keptEditing ?? [];
    out = keptOut ?? new Set();
    shown = 0;
    choice = kept ?? Object.fromEntries(Object.entries(items[0]?.answers ?? {}).filter(([, a]) => a.pick && !done(a)).map(([c, a]) => [c, [a.pick!]]));
  }

  async function load(cursor: string | null) {
    loading = true;
    err = '';
    try {
      const p = new URLSearchParams(query);
      if (cursor) p.set('cursor', cursor);
      const b = await api.get<Batch>(`/api/sort?${p}`);
      info = b;
      if (b.configured) {
        items = b.items;
        next = b.next;
        left = b.left;
        show();
      }
    } catch (e: any) {
      err = e.message;
    } finally {
      loading = false;
    }
  }

  function restart() {
    skipped = 0;
    load(null);
  }

  function setView(g: boolean) {
    if (g === grid || saving) return;
    grid = g;
    items = [];
    err = '';
    const u = new URL(page.url);
    g ? u.searchParams.set('view', 'grid') : u.searchParams.delete('view');
    replaceState(u, {});
    if (!g) restart(); // the grid loads itself
  }

  async function tagPicked(asset_ids: string[]) {
    saving = true;
    try {
      const b = await api.post<Batch>('/api/sort/picked', { asset_ids, category: gap });
      scrolled = window.scrollY;
      info = b;
      items = b.items;
      show();
      window.scrollTo(0, 0);
    } catch (e: any) {
      toast(e.message, 'error');
      gridEl?.reload();
    } finally {
      saving = false;
    }
  }

  async function backToGrid() {
    items = [];
    await tick();
    window.scrollTo(0, scrolled);
  }

  function advance() {
    if (grid) { backToGrid(); return; }
    items = items.slice(1);
    // Each batch is scored afresh, so it has learned from the photos just sorted.
    if (!items.length && next) load(next);
    else show();
  }

  async function save() {
    if (!cur || saving || !within.length) return;
    saving = true;
    const unit = cur;
    const keptOut = out;
    const saved = within;
    const kept = { ...choice };
    const keptEditing = editing;
    try {
      const [choices, new_tags, edit]: Record<string, string[]>[] = [{}, {}, {}];
      const changed = info!.categories.filter((c) => editing.includes(c.id) && choice[c.id] !== undefined);
      for (const c of changed) edit[c.id] = unit.answers[c.id].tagged;
      for (const c of [...todo, ...changed]) {
        choices[c.id] = ids(c.id); // nothing picked = None
        if (creates(c.id).length) new_tags[c.id] = creates(c.id);
      }
      const r = await api.post<any>('/api/sort/save', { asset_ids: saved.map((p) => p.asset_id), choices, new_tags, edit, category: gap });
      for (const n of r.created) {
        info?.categories.find((c) => c.id === n.category_id)?.options.push({ id: n.id, name: n.name, photo_count: 0 });
        kept[n.category_id] = (kept[n.category_id] ?? []).map((p) => (same(p, { create: n.name }) ? n.id : p));
      }
      const failed = new Set(r.failed.map((x: any) => x.asset_id));
      left -= saved.length - failed.size;
      // Shots taken out of the group come up next, one by one.
      const rest = unit.photos.filter((p) => keptOut.has(p.asset_id)).map((p) => ({ photos: [p], answers: p.answers, analysed: unit.analysed }));
      if (!grid) items.splice(1, 0, ...rest); // in the grid they just stay there
      gridEl?.remove(saved.map((p) => p.asset_id).filter((id) => !failed.has(id)));
      last = { action: r.action_id, unit, choice: kept, editing: keptEditing, out: keptOut, rest: saved.length - failed.size };
      clearTimeout(undoTimer);
      undoTimer = setTimeout(() => (last = null), 29000); // the server allows 30 s
      if (r.untag_error) toast(`Saved, but Immich kept ${info?.tag} on it: ${r.untag_error}`, 'error');
      if (failed.size) {
        // Stay on what wasn't saved: moving on would look like it worked.
        items = [{ ...unit, photos: unit.photos.filter((p) => failed.has(p.asset_id)) }, ...items.slice(1)];
        show(kept, keptEditing);
        refused = r.failed[0].error;
      } else advance();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  function skip() {
    if (!cur || saving) return;
    if (!grid) skipped += cur.photos.length;
    advance();
  }

  async function undo() {
    if (!last || saving) return;
    const l = last;
    last = null;
    saving = true;
    try {
      await api.post('/api/sort/undo', { action_id: l.action });
      if (!l.unit) { // the tag taken off photos sorted earlier
        grid ? gridEl?.reload() : restart();
        return;
      }
      const ids = new Set(l.unit.photos.map((p) => p.asset_id));
      items = [l.unit, ...(grid ? [] : items.filter((i) => !i.photos.some((p) => ids.has(p.asset_id))))];
      gridEl?.reload();
      left += l.rest;
      show(l.choice, l.editing, l.out);
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  // Photos that were done before the app removed the tag.
  async function untagSorted() {
    if (saving || !info) return;
    saving = true;
    try {
      const r = await api.post<any>('/api/sort/untag');
      if (r.error) toast(`Immich kept it on ${r.failed} photo(s): ${r.error}`, 'error');
      info.still_tagged = r.failed;
      last = { action: r.action_id, unit: null, choice: {}, editing: [], out: new Set(), rest: 0 };
      clearTimeout(undoTimer);
      undoTimer = setTimeout(() => (last = null), 29000);
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  // Taps on the strip show a shot and take it out, or put it back.
  function toggleShot(i: number) {
    const id = cur.photos[i].asset_id;
    const s = new Set(out);
    s.has(id) ? s.delete(id) : s.add(id);
    out = s;
    shown = i;
  }

  // Offer to create what was typed, unless a tag has exactly that name.
  function creatable(c: Category): string {
    const n = q.trim().replace(/\s+/g, ' ');
    return n && !n.includes('/') && ![...c.options.map((o) => o.name), ...creates(c.id)].some((o) => o.toLowerCase() === n.toLowerCase()) ? n : '';
  }

  function pick(c: Category, t: Pick | null) {
    q = '';
    if (t && c.multi) {
      // The list stays open for the next one; a second tap takes a tag back.
      const had = choice[c.id] ?? [];
      const now = isOn(c.id, t) ? had.filter((p) => !same(p, t)) : [...had, t];
      if (now.length) choice[c.id] = now;
      else if (editing.includes(c.id)) choice[c.id] = null; // taking the last one off means None, not "keep"
      else delete choice[c.id];
      return;
    }
    choice[c.id] = t ? [t] : null;
    more = null;
  }

  // Start from what is set, unless that can't be one choice: photos that differ,
  // or several tags where only one may be picked.
  function change(c: Category) {
    const tagged = cur.answers[c.id].tagged;
    const alike = cur.photos.every((p) => p.answers[c.id].tagged.join() === tagged.join()); // both sorted
    if (alike && (c.multi || tagged.length < 2)) choice[c.id] = tagged.length ? [...tagged] : null;
    editing = [...editing, c.id];
  }

  function keep(c: string) {
    editing = editing.filter((x) => x !== c);
    delete choice[c];
    if (more === c) more = null;
  }

  const nameOf = (c: Category, t: string) => c.options.find((o) => o.id === t)?.name;
  // Tags already set that saving will take off.
  const going = (c: Category, a: Answer) =>
    choice[c.id] === undefined ? [] : a.tagged.filter((t) => !isOn(c.id, t)).map((t) => nameOf(c, t));

  function toggleList(c: string) {
    more = more === c ? null : c;
    pinned = ids(c);
    q = '';
  }

  const allNone = (cats: Category[]) => cats.every((c) => choice[c.id] === null);

  // None for every category under a parent; a second tap puts the choices back.
  function noneFor(parent: string, cats: Category[]) {
    const under = cats.map((c) => c.id);
    const others = Object.entries(choice).filter(([c]) => !under.includes(c));
    let mine: [string, Choice][];
    if (allNone(cats)) {
      const recommended = under.flatMap((c): [string, Choice][] => (cur.answers[c].pick ? [[c, [cur.answers[c].pick!]]] : []));
      mine = before[parent] ? Object.entries(before[parent]) : recommended;
      delete before[parent];
    } else {
      before[parent] = Object.fromEntries(Object.entries(choice).filter(([c]) => under.includes(c)));
      mine = under.map((c) => [c, null]);
    }
    choice = Object.fromEntries([...others, ...mine]);
    more = null;
    q = '';
  }

  const matches = (o: Option) => o.name.toLowerCase().includes(q.trim().toLowerCase());

  // The likeliest tags, plus any picked from the full list.
  function chips(c: Category, a: Answer): Option[] {
    const first = [...a.top];
    if (!first.length) first.push(...[...c.options].sort((x, y) => y.photo_count - x.photo_count).slice(0, 4).map((o) => o.id));
    first.push(...a.tagged.filter((i) => !first.includes(i))); // when changing it, what is set stays in view
    first.push(...(more === c.id ? pinned : ids(c.id)).filter((i) => !first.includes(i)));
    return first.map((i) => c.options.find((o) => o.id === i)).filter((o) => !!o);
  }

  function onKey(e: KeyboardEvent) {
    if ((e.target as HTMLElement).closest('input, select, textarea')) return;
    const k = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && k === 'z') { e.preventDefault(); undo(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (k === 'enter' && !(e.target as HTMLElement).closest('button, a')) save();
    else if (k === 's') skip();
    else if (k === 'escape') more = null;
  }

  onMount(() => { if (!grid) load(null); });
</script>

<svelte:window onkeydown={onKey} />

{#snippet tag(c: Category, o: Option)}
  <button class={['chip', { on: isOn(c.id, o.id) }]} aria-pressed={isOn(c.id, o.id)} onclick={() => pick(c, o.id)}>{o.name}</button>
{/snippet}

<div class="top row">
  <h1>Sort</h1>
  {#if info?.configured}<span class="muted" data-testid="left">{info.tag} · {left} of {info.total} left</span>{/if}
  <div class="spacer"></div>
  {#if last}<button onclick={undo} disabled={saving}>Undo</button>{/if}
  {#if gap}<a class="muted" href="/tags/{gap}">Back to tag</a>{:else}<a class="muted" href="/settings/sorting">Set up</a>{/if}
</div>

{#if info?.configured && info.still_tagged && !(grid && cur)}
  <div class="row still">
    <span>{info.still_tagged} sorted photo{info.still_tagged === 1 ? ' still has' : 's still have'} the tag {info.tag}.</span>
    <button onclick={untagSorted} disabled={saving}>Remove it</button>
  </div>
{/if}
{#if grid || info?.configured}
  <div class="seg view" role="group" aria-label="View">
    <button class={{ on: !grid }} aria-pressed={!grid} onclick={() => setView(false)}>One by one</button>
    <button class={{ on: grid }} aria-pressed={grid} onclick={() => setView(true)}>All photos</button>
  </div>
{/if}
{#if grid}
  <div hidden={!!cur || info?.configured === false}>
    <SortGrid bind:this={gridEl} {query} busy={saving} ontag={tagPicked}
      onload={(a) => { left = a.left; if (!cur) info = { ...a, categories: [], items: [], next: null }; }} />
  </div>
{/if}

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={restart}>Retry</button></div>
{:else if loading && !grid}
  <p class="muted empty">Looking at your photos…</p>
{:else if info && !info.configured}
  <div class="card empty">
    <p>Choose which photos to sort, and the categories to sort them into.</p>
    <a href="/settings/sorting">Set up sorting</a>
  </div>
{:else if !cur && grid}
  <!-- the grid itself -->
{:else if !cur}
  <div class="card empty">
    {#if skipped}<p>That's the end. You skipped {skipped}.</p><button onclick={restart}>Go through what's left</button>
    {:else if left > 0}<p>{left} still to sort.</p><button onclick={restart}>Go through what's left</button>
    {:else}<p>{gap ? 'Nothing left here.' : `Every photo tagged ${info?.tag} is sorted.`}</p>{/if}
  </div>
{:else if info}
  <div class="sorter">
    <div class="stage">
      <div class="photo"><Photo thumb={cur.photos[shown].thumb} dim={out.has(cur.photos[shown].asset_id)} video={cur.photos[shown].video} /></div>
      {#if cur.photos.length > 1}
        <div class="strip" role="group" aria-label={grid ? 'Picked photos' : 'Similar shots'}>
          {#each cur.photos as p, i (p.asset_id)}
            <button class={['shot', { out: out.has(p.asset_id), shown: i === shown }]} aria-pressed={!out.has(p.asset_id)}
              aria-label="Shot {i + 1}" onclick={() => toggleShot(i)}><img src={p.thumb} alt="" /><span aria-hidden="true">✓</span></button>
          {/each}
        </div>
        <p class="muted small">{within.length} of {cur.photos.length} {grid ? 'photos' : 'similar shots'}. Tap one to leave it out{grid ? '' : '; it comes up next'}.</p>
      {/if}
    </div>
    <div class="cats">
      {#if refused}
        <div class="refused" role="alert"><strong>Not saved in Immich</strong><br />{refused}<br />
          <span class="small">Save tries again, {grid ? 'Back' : 'Skip'} leaves it for later. <a href="/settings/safety#failed">All failed changes</a></span></div>
      {/if}
      {#if cur.photos.some((p) => p.video)}
        <p class="muted small">{cur.photos.length > 1 ? 'Some of these are videos' : 'This is a video'}. The app only sees the preview image, so nothing is picked for you.</p>
      {/if}
      {#if !cur.analysed}
        <p class="muted small">No recommendations: either Immich's smart search hasn't processed this photo yet, or no tag in these categories has 3 photos.</p>
      {/if}
      {#each info.categories as c (c.id)}
        {const a = $derived(cur.answers[c.id])}
        {const edit = $derived(editing.includes(c.id))}
        {#each parents.filter((p) => p.first === c.id) as p (p.name)}
          <div class="parent">
            <span>{p.name} <span class="muted note">{p.cats.length} categories</span></span>
            <button class={['chip', { on: allNone(p.cats) }]} aria-pressed={allNone(p.cats)} aria-label="None for all of {p.name}"
              onclick={() => noneFor(p.name, p.cats)}>None for all</button>
          </div>
        {/each}
        <section aria-label={c.name}>
          <h2>{c.name}
            {#if edit}<span class="note ask">changing</span>
            {:else if done(a)}<span class="muted note">already set</span>
            {:else if choice[c.id] === undefined}<span class="note ask">None unless you pick</span>
            {:else if a.pick && choice[c.id]?.length === 1 && isOn(c.id, a.pick)}<span class="muted note">recommended</span>{/if}
            {#if c.multi && (edit || !done(a))}<span class="muted note">pick any number</span>{/if}
          </h2>
          {#if !done(a) && within.some((p) => done(p.answers[c.id]))}
            <p class="muted small keep">{within.filter((p) => done(p.answers[c.id])).length} of these already have an answer here, and keep it.</p>
          {/if}
          {#if done(a) && !edit}
            <div class="chips">
              {#each a.tagged as t}<span class="chip fixed">{nameOf(c, t)}</span>{:else}<span class="chip fixed">None</span>{/each}
              <button class="chip text" aria-label="Change {c.name}" onclick={() => change(c)}>Change</button>
            </div>
          {:else}
            {const first = $derived(chips(c, a))}
            {const rest = $derived(c.options.filter((o) => !first.includes(o)))}
            {const open = $derived(more === c.id)}
            {#if open}<input class="find" type="search" placeholder="Search, or type a new tag" aria-label="Search {c.name}" bind:value={q} />{/if}
            <!-- Opening adds the other tags after the first ones, which stay where they are. -->
            <div class="chips">
              {#each open ? first.filter(matches) : first as o (o.id)}{@render tag(c, o)}{/each}
              {#if !open || !q.trim()}
                {#each creates(c.id) as n (n)}<button class="chip on" aria-pressed="true" onclick={() => pick(c, { create: n })}>{n} <span class="new">new</span></button>{/each}
                <button class={['chip', { on: choice[c.id] === null }]} aria-pressed={choice[c.id] === null} onclick={() => pick(c, null)}>None</button>
              {/if}
              {#if open}
                {#each rest.filter(matches) as o (o.id)}{@render tag(c, o)}{/each}
                {#if creatable(c)}
                  <button class="chip create" onclick={() => pick(c, { create: creatable(c) })}>+ Create “{creatable(c)}” in {c.name}</button>
                {/if}
              {/if}
              <button class="chip text" aria-expanded={open} onclick={() => toggleList(c.id)}>{open ? 'Show fewer' : rest.length ? `${rest.length} more…` : 'New tag…'}</button>
              {#if edit}<button class="chip text" aria-label="Keep {c.name} as it was" onclick={() => keep(c.id)}>Cancel</button>{/if}
            </div>
            {#if edit && choice[c.id] === undefined}
              <p class="muted small going">Set now: {a.tagged.map((t) => nameOf(c, t)).join(', ')}. Your pick replaces {a.tagged.length > 1 ? 'them' : 'it'}; without one, nothing changes.</p>
            {:else if edit && going(c, a).length}
              <p class="small going ask">Save removes {going(c, a).join(', ')}.</p>
            {/if}
          {/if}
        </section>
      {/each}
      <a class="muted small" href={cur.photos[shown].immich_url} target="_blank" rel="noopener">Open in Immich</a>
    </div>
  </div>
  <div class="bar">
    <button onclick={skip} disabled={saving}>{grid ? 'Back' : 'Skip'}</button>
    <button class="primary" onclick={save} disabled={saving || !within.length}>
      {cur.photos.length > 1 ? `Save ${within.length} photo${within.length === 1 ? '' : 's'}` : 'Save & next'}{#if missing.length}<span class="as-none">{missing.length} as None</span>{/if}
    </button>
  </div>
  {#each items.slice(1, 3) as u (u.photos[0].asset_id)}<img hidden src="{u.photos[0].thumb}?size=preview" alt="" />{/each}
{/if}

<style>
  .top { margin-bottom: .75rem; }
  .top h1 { margin: 0; }
  .still { justify-content: space-between; margin-bottom: .75rem; padding: .4rem .4rem .4rem .8rem; background: var(--panel); border-radius: 12px; }
  .view { margin-bottom: .75rem; }
  .going { margin: .4rem 0 0; }
  .keep { margin: 0 0 .4rem; }
  .empty { text-align: center; padding: 2rem; }
  .err { color: var(--bad); }
  .small { font-size: .85rem; }
  .refused { margin-bottom: 1rem; padding: .6rem .8rem; border: 1px solid var(--bad); border-radius: 12px; overflow-wrap: anywhere; }
  .refused strong { color: var(--bad); }
  .sorter { display: grid; grid-template-columns: minmax(0, 3fr) minmax(280px, 2fr); gap: 1.25rem; padding-bottom: 5rem; }
  .stage { align-self: start; position: sticky; top: 76px; min-width: 0; }
  .photo { height: calc(100vh - 17rem); min-height: 240px; }
  .stage p { margin: .3rem 0 0; }
  .strip { display: flex; gap: 6px; overflow-x: auto; padding: .5rem 0 .2rem; }
  .shot { position: relative; flex: none; height: 60px; min-width: 44px; padding: 0; border-radius: 8px; overflow: hidden; border: 2px solid transparent; touch-action: manipulation; }
  .shot img { height: 100%; width: auto; display: block; }
  .shot.shown { border-color: var(--primary); }
  .shot span { position: absolute; right: 3px; bottom: 3px; width: 18px; height: 18px; border-radius: 50%; background: var(--primary); color: var(--primary-fg); font-size: 11px; line-height: 18px; }
  .shot.out img { opacity: .3; }
  .shot.out span { display: none; }
  .new { font-size: .75rem; font-weight: 400; opacity: .8; }
  .create { border-style: dashed; border-color: var(--primary); color: var(--primary); }
  section { margin-bottom: 1rem; }
  h2 { margin: 0 0 .4rem; font-size: 1rem; }
  .note { font-weight: 400; font-size: .8rem; margin-left: .35rem; }
  .ask { color: var(--warn); }
  .chips { display: flex; flex-wrap: wrap; gap: .4rem; }
  .chip { min-height: 42px; padding: .35rem 1rem; border-radius: 999px; touch-action: manipulation; overflow-wrap: anywhere; }
  .chip.on { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); font-weight: 600; }
  .chip.fixed { background: var(--primary-soft); color: var(--primary); display: inline-flex; align-items: center; }
  .chip.text { border: none; background: none; color: var(--primary); padding: .35rem .6rem; }
  .find { width: 100%; margin-bottom: .5rem; }
  .parent { display: flex; align-items: center; justify-content: space-between; gap: .6rem; margin-bottom: .75rem; padding: .4rem .4rem .4rem .8rem; background: var(--panel); border-radius: 12px; font-weight: 600; }
  .parent > span { min-width: 0; overflow-wrap: anywhere; }
  .parent .chip { flex: none; }
  .bar {
    position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 2fr; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border);
  }
  .bar button { min-height: 52px; border-radius: 14px; font-size: 1.05rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .as-none { display: block; font-size: .75rem; font-weight: 400; }
  @media (max-width: 800px) {
    .sorter { grid-template-columns: minmax(0, 1fr); gap: .75rem; }
    .stage { position: static; }
    .photo { height: 36vh; min-height: 180px; }
    .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; }
  }
</style>
