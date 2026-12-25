<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';

  type Option = { id: string; name: string; photo_count: number };
  type Category = { id: string; name: string; options: Option[] };
  type Answer = { tagged: string[]; none: boolean; pick: string | null; top: string[] };
  type Photo = { asset_id: string; thumb: string; immich_url: string; analysed: boolean; answers: Record<string, Answer> };
  type Batch = { configured: boolean; tag: string; total: number; left: number; categories: Category[]; items: Photo[]; next: string | null };

  let info = $state<Batch | null>(null);
  let items = $state<Photo[]>([]); // the first one is on screen
  let next = $state<string | null>(null);
  let left = $state(0);
  let skipped = $state(0);
  let loading = $state(true);
  let err = $state('');
  let saving = $state(false);
  // category -> tag id, or null for "None"; missing = not answered yet
  let choice = $state<Record<string, string | null>>({});
  let more = $state<string | null>(null); // category whose full list is open
  let q = $state('');
  let large = $state(false);
  let last = $state<{ action: number; photo: Photo; choice: Record<string, string | null> } | null>(null);
  let undoTimer: ReturnType<typeof setTimeout>;

  const cur = $derived(items[0]);
  const done = (a: Answer) => a.tagged.length > 0 || a.none;
  const todo = $derived(cur && info ? info.categories.filter((c) => !done(cur.answers[c.id])) : []);
  const missing = $derived(todo.filter((c) => choice[c.id] === undefined));

  function show(kept?: Record<string, string | null>) {
    more = null;
    q = '';
    large = false;
    choice = kept ?? Object.fromEntries(Object.entries(items[0]?.answers ?? {}).filter(([, a]) => a.pick && !done(a)).map(([c, a]) => [c, a.pick]));
  }

  async function load(cursor: string | null) {
    loading = true;
    err = '';
    try {
      const b = await api.get<Batch>(`/api/sort${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);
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

  function advance() {
    items = items.slice(1);
    // Each batch is scored afresh, so it has learned from the photos just sorted.
    if (!items.length && next) load(next);
    else show();
  }

  async function save() {
    if (!cur || saving || missing.length) return;
    saving = true;
    const photo = cur;
    const kept = { ...choice };
    try {
      const r = await api.post<any>('/api/sort/save', { asset_id: photo.asset_id, choices: kept });
      if (r.failed.length) toast(`Immich didn't take ${r.failed.length} tag(s): ${r.failed[0].error}`, 'error');
      else left--;
      last = { action: r.action_id, photo, choice: kept };
      clearTimeout(undoTimer);
      undoTimer = setTimeout(() => (last = null), 29000); // the server allows 30 s
      advance();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  function skip() {
    if (!cur || saving) return;
    skipped++;
    advance();
  }

  async function undo() {
    if (!last || saving) return;
    const l = last;
    last = null;
    saving = true;
    try {
      await api.post('/api/sort/undo', { action_id: l.action });
      items = [l.photo, ...items.filter((i) => i.asset_id !== l.photo.asset_id)];
      left++;
      show(l.choice);
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  function pick(c: string, t: string | null) {
    choice[c] = t;
    more = null;
    q = '';
  }

  // The likeliest tags, plus one picked from the full list.
  function chips(c: Category, a: Answer): Option[] {
    const ids = [...a.top];
    if (!ids.length) ids.push(...[...c.options].sort((x, y) => y.photo_count - x.photo_count).slice(0, 4).map((o) => o.id));
    const ch = choice[c.id];
    if (ch && !ids.includes(ch)) ids.push(ch);
    return ids.map((i) => c.options.find((o) => o.id === i)).filter((o) => !!o);
  }

  function onKey(e: KeyboardEvent) {
    if ((e.target as HTMLElement).closest('input, select, textarea')) return;
    const k = e.key.toLowerCase();
    if ((e.ctrlKey || e.metaKey) && k === 'z') { e.preventDefault(); undo(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (k === 'enter' && !(e.target as HTMLElement).closest('button, a')) save();
    else if (k === 's') skip();
    else if (k === 'escape') { large = false; more = null; }
  }

  onMount(() => load(null));
</script>

<svelte:window onkeydown={onKey} />

<div class="top row">
  <h1>Sort</h1>
  {#if info?.configured}<span class="muted" data-testid="left">{info.tag} · {left} of {info.total} left</span>{/if}
  <div class="spacer"></div>
  {#if last}<button onclick={undo} disabled={saving}>Undo</button>{/if}
  <a class="muted" href="/settings/sorting">Set up</a>
</div>

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={restart}>Retry</button></div>
{:else if loading}
  <p class="muted empty">Looking at your photos…</p>
{:else if info && !info.configured}
  <div class="card empty">
    <p>Choose which photos to sort, and the categories to sort them into.</p>
    <a href="/settings/sorting">Set up sorting</a>
  </div>
{:else if !cur}
  <div class="card empty">
    {#if skipped}<p>That's the end. You skipped {skipped}.</p><button onclick={restart}>Go through what's left</button>
    {:else if left > 0}<p>{left} still to sort.</p><button onclick={restart}>Go through what's left</button>
    {:else}<p>Every photo tagged {info?.tag} is sorted.</p>{/if}
  </div>
{:else if info}
  <div class="sorter">
    <button class="photo" aria-label="View full screen" onclick={() => (large = true)}>
      {#key cur.asset_id}<img src="{cur.thumb}?size=preview" alt="" />{/key}
    </button>
    <div class="cats">
      {#if !cur.analysed}
        <p class="muted small">No recommendations: either Immich's smart search hasn't processed this photo yet, or no tag in these categories has 3 photos.</p>
      {/if}
      {#each info.categories as c (c.id)}
        {const a = $derived(cur.answers[c.id])}
        <section aria-label={c.name}>
          <h2>{c.name}
            {#if done(a)}<span class="muted note">already set</span>
            {:else if choice[c.id] === undefined}<span class="note ask">pick one</span>
            {:else if a.pick && choice[c.id] === a.pick}<span class="muted note">recommended</span>{/if}
          </h2>
          {#if done(a)}
            <div class="chips">
              {#each a.tagged as t}<span class="chip fixed">{c.options.find((o) => o.id === t)?.name}</span>{:else}<span class="chip fixed">None</span>{/each}
            </div>
          {:else}
            <div class="chips">
              {#each chips(c, a) as o (o.id)}
                <button class={['chip', { on: choice[c.id] === o.id }]} aria-pressed={choice[c.id] === o.id} onclick={() => pick(c.id, o.id)}>{o.name}</button>
              {/each}
              <button class={['chip', { on: choice[c.id] === null }]} aria-pressed={choice[c.id] === null} onclick={() => pick(c.id, null)}>None</button>
              <button class="chip text" aria-expanded={more === c.id} onclick={() => { more = more === c.id ? null : c.id; q = ''; }}>{more === c.id ? 'Close' : `All ${c.options.length}…`}</button>
            </div>
            {#if more === c.id}
              <div class="all">
                {#if c.options.length > 8}<input type="search" placeholder="Search {c.name}…" aria-label="Search {c.name}" bind:value={q} />{/if}
                <div class="chips">
                  {#each c.options.filter((o) => o.name.toLowerCase().includes(q.trim().toLowerCase())) as o (o.id)}
                    <button class={['chip', { on: choice[c.id] === o.id }]} onclick={() => pick(c.id, o.id)}>{o.name}</button>
                  {:else}<span class="muted small">No tag matches</span>{/each}
                </div>
              </div>
            {/if}
          {/if}
        </section>
      {/each}
      <a class="muted small" href={cur.immich_url} target="_blank" rel="noopener">Open in Immich</a>
    </div>
  </div>
  <div class="bar">
    <button onclick={skip} disabled={saving}>Skip</button>
    <button class="primary" onclick={save} disabled={saving || missing.length > 0}>
      {missing.length ? `Pick ${missing.map((c) => c.name).join(', ')}` : 'Save & next'}
    </button>
  </div>
  {#each items.slice(1, 3) as p (p.asset_id)}<img hidden src="{p.thumb}?size=preview" alt="" />{/each}
  {#if large}
    <button class="large" aria-label="Close full screen" onclick={() => (large = false)}><img src="{cur.thumb}?size=preview" alt="" /></button>
  {/if}
{/if}

<style>
  .top { margin-bottom: .75rem; }
  .top h1 { margin: 0; }
  .empty { text-align: center; padding: 2rem; }
  .err { color: var(--bad); }
  .small { font-size: .85rem; }
  .sorter { display: grid; grid-template-columns: minmax(0, 3fr) minmax(280px, 2fr); gap: 1.25rem; padding-bottom: 5rem; }
  .photo { padding: 0; border: none; border-radius: var(--radius); background: var(--panel); height: calc(100vh - 14rem); min-height: 240px; cursor: zoom-in; position: sticky; top: 76px; }
  .photo img, .large img { width: 100%; height: 100%; object-fit: contain; display: block; }
  section { margin-bottom: 1rem; }
  h2 { margin: 0 0 .4rem; font-size: 1rem; }
  .note { font-weight: 400; font-size: .8rem; margin-left: .35rem; }
  .ask { color: var(--warn); }
  .chips { display: flex; flex-wrap: wrap; gap: .4rem; }
  .chip { min-height: 42px; padding: .35rem 1rem; border-radius: 999px; touch-action: manipulation; overflow-wrap: anywhere; }
  .chip.on { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); font-weight: 600; }
  .chip.fixed { background: var(--primary-soft); color: var(--primary); display: inline-flex; align-items: center; }
  .chip.text { border: none; background: none; color: var(--primary); padding: .35rem .6rem; }
  .all { margin-top: .5rem; padding: .6rem; background: var(--panel); border-radius: 12px; max-height: 40vh; overflow: auto; }
  .all input { width: 100%; margin-bottom: .5rem; }
  .bar {
    position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 2fr; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border);
  }
  .bar button { min-height: 52px; border-radius: 14px; font-size: 1.05rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .large { position: fixed; inset: 0; z-index: 50; background: #000; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
  @media (max-width: 800px) {
    .sorter { grid-template-columns: minmax(0, 1fr); gap: .75rem; }
    .photo { height: 38vh; min-height: 180px; position: static; }
    .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; }
  }
</style>
