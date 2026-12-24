<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { page } from '$app/state';
  import { goto } from '$app/navigation';
  import { api, ApiError, type Item, type Page, type Tag } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';

  const PAGE = 200;

  let tags = $state<Tag[]>([]);
  let tagId = $state<number | null>(null);
  let owner = $state('all');
  let items = $state<Item[]>([]);
  let next = $state<string | null>(null);
  let counts = $state({ pending: 0, accepted: 0, rejected: 0, expired: 0 });
  let owners = $state<Page['owners']>([]);
  let loading = $state(false);
  let loadErr = $state('');

  let selected = $state(new Set<number>());
  let anchor = $state<number | null>(null); // index for shift-click ranges
  let cursor = $state(0); // keyboard focus index
  let fast = $state(false);

  // Display prefs, remembered per browser.
  let showScore = $state(localStorage.getItem('review.score') !== '0');
  let showOwner = $state(localStorage.getItem('review.owner') !== '0');
  $effect(() => localStorage.setItem('review.score', showScore ? '1' : '0'));
  $effect(() => localStorage.setItem('review.owner', showOwner ? '1' : '0'));

  // Thumbnail aspect ratios, learned as images load (the API doesn't send sizes).
  let ratios = $state<Record<string, number>>({});

  // Mutations go through one queue so "undo" always matches the server's
  // last action even when the user is faster than the network.
  let queue: Promise<unknown> = Promise.resolve();
  let history: { removed: Item[]; decision: string; tag: number | null }[] = [];

  let gridEl = $state<HTMLElement>();
  let sentinel = $state<HTMLElement>();

  const reviewed = $derived(counts.accepted + counts.rejected);
  const total = $derived(counts.pending + counts.accepted + counts.rejected);
  const current = $derived(items[cursor]);
  const targets = $derived(selected.size ? items.filter((i) => selected.has(i.id)) : current ? [current] : []);
  const acceptLabel = $derived(
    targets.length && targets.every((t) => !t.writable) ? 'Match' : targets.some((t) => !t.writable) ? 'Accept / Match' : 'Accept'
  );

  async function loadTags() {
    tags = (await api.get<Tag[]>('/api/tags')).filter((t) => t.status === 'active');
    const want = Number(page.url.searchParams.get('tag'));
    tagId = tags.find((t) => t.id === want)?.id ?? tags.find((t) => t.pending)?.id ?? tags[0]?.id ?? null;
  }

  async function reset() {
    items = [];
    next = null;
    selected = new Set();
    anchor = null;
    cursor = 0;
    history = [];
    await loadMore(true);
  }

  async function loadMore(first = false) {
    if (tagId == null || loading || (!first && !next)) return;
    loading = true;
    loadErr = '';
    try {
      const q = new URLSearchParams({ owner, limit: String(PAGE) });
      if (!first && next) q.set('cursor', next);
      const p = await api.get<Page>(`/api/tags/${tagId}/suggestions?${q}`);
      const seen = new Set(items.map((i) => i.id));
      items.push(...p.items.filter((i) => !seen.has(i.id)));
      next = p.next;
      counts = p.counts;
      owners = p.owners;
    } catch (e: any) {
      loadErr = e.message;
    } finally {
      loading = false;
    }
  }

  function enqueue<T>(fn: () => Promise<T>): Promise<T> {
    const p = queue.then(fn, fn);
    queue = p.catch(() => {});
    return p;
  }

  // Pending counts shown outside this page's grid (tag picker, sidebar badge,
  // dashboard) change at once; refreshStatus() then brings the server's numbers.
  function bumpPending(tag: number | null, n: number) {
    const t = tags.find((x) => x.id === tag);
    if (t) t.pending = Math.max(0, t.pending + n);
    if (app.status) {
      app.status.pending_total = Math.max(0, app.status.pending_total + n);
      const st = app.status.tags.find((x) => x.id === tag);
      if (st) st.pending = Math.max(0, st.pending + n);
    }
  }

  function decide(decision: 'accept' | 'reject') {
    const ts = targets;
    if (!ts.length) return;
    const ids = new Set(ts.map((t) => t.id));
    // Optimistic: drop them from the grid now, put them back on failure.
    items = items.filter((i) => !ids.has(i.id));
    selected = new Set();
    cursor = Math.min(cursor, Math.max(0, items.length - 1));
    counts.pending -= ts.length;
    counts[decision === 'accept' ? 'accepted' : 'rejected'] += ts.length;
    const tag = tagId;
    bumpPending(tag, -ts.length);
    const entry = { removed: ts, decision, tag };
    history.push(entry);
    if (items.length < 40) loadMore();

    enqueue(() => api.post<any>('/api/suggestions/decide', { ids: [...ids], decision }))
      .then((r) => {
        if (r.failed?.length) toast(`${r.failed.length} Immich write(s) failed: ${r.failed[0].error}`, 'error');
        refreshStatus();
      })
      .catch((e: ApiError) => {
        restore(ts);
        counts.pending += ts.length;
        counts[decision === 'accept' ? 'accepted' : 'rejected'] -= ts.length;
        bumpPending(tag, ts.length);
        history = history.filter((h) => h !== entry);
        toast(`Couldn't save: ${e.message}`, 'error');
      });
  }

  function restore(back: Item[]) {
    const have = new Set(items.map((i) => i.id));
    items = [...items, ...back.filter((b) => !have.has(b.id))].sort((a, b) => b.score - a.score || a.id - b.id);
  }

  function undo() {
    const last = history.at(-1);
    enqueue(() => api.post<any>('/api/suggestions/undo'))
      .then(() => {
        if (last) {
          history.pop();
          restore(last.removed);
          counts.pending += last.removed.length;
          counts[last.decision === 'accept' ? 'accepted' : 'rejected'] -= last.removed.length;
          bumpPending(last.tag, last.removed.length);
          cursor = items.findIndex((i) => i.id === last.removed[0].id);
        } else {
          loadTags().then(reset); // undid something we can't see: reload counts too
        }
        toast('Undone');
        refreshStatus();
      })
      .catch((e: ApiError) => toast(e.status === 409 ? 'Nothing to undo (only the last action, within 30 s)' : e.message, 'error'));
  }

  function open(it: Item | undefined) {
    if (it?.immich_url) window.open(it.immich_url, '_blank', 'noopener');
  }

  function click(e: MouseEvent, i: number) {
    const id = items[i].id;
    const s = new Set(selected);
    if (e.shiftKey && anchor != null) {
      const [a, b] = anchor < i ? [anchor, i] : [i, anchor];
      for (let k = a; k <= b; k++) s.add(items[k].id);
    } else if (s.has(id)) {
      s.delete(id);
    } else {
      s.add(id);
    }
    anchor = i;
    cursor = i;
    selected = s;
  }

  function selectAll() {
    selected = new Set(items.map((i) => i.id));
  }

  // Up/down: nearest tile in the row above/below, by screen position.
  function vertical(dir: 1 | -1): number {
    const tiles = gridEl?.querySelectorAll<HTMLElement>('.tile');
    const cur = tiles?.[cursor];
    if (!tiles || !cur) return cursor;
    const r = cur.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    let best = cursor;
    let bestD = Infinity;
    tiles.forEach((t, k) => {
      const q = t.getBoundingClientRect();
      if (dir === 1 ? q.top <= r.top + 2 : q.top >= r.top - 2) return;
      const dy = Math.abs(q.top - r.top);
      const d = dy * 10 + Math.abs(q.left + q.width / 2 - cx);
      if (d < bestD) {
        bestD = d;
        best = k;
      }
    });
    return best;
  }

  async function move(to: number) {
    cursor = Math.max(0, Math.min(items.length - 1, to));
    if (cursor > items.length - 20) loadMore();
    await tick();
    gridEl?.querySelectorAll<HTMLElement>('.tile')[cursor]?.scrollIntoView({ block: 'nearest' });
  }

  function onKey(e: KeyboardEvent) {
    const t = e.target as HTMLElement;
    if (t.closest('input, select, textarea')) return;
    const mod = e.ctrlKey || e.metaKey;
    const k = e.key.toLowerCase();
    if (mod && k === 'z') { e.preventDefault(); undo(); return; }
    if (mod && k === 'a') { e.preventDefault(); selectAll(); return; }
    if (mod || e.altKey) return;
    switch (k) {
      case 'a': decide('accept'); break;
      case 'r': decide('reject'); break;
      case 'o': open(current); break;
      case 'f': fast = !fast; break;
      case 'escape': if (fast) fast = false; else selected = new Set(); break;
      case 'arrowright': move(cursor + 1); break;
      case 'arrowleft': move(cursor - 1); break;
      case 'arrowdown': if (!fast) move(vertical(1)); break;
      case 'arrowup': if (!fast) move(vertical(-1)); break;
      case ' ': {
        if (fast || !current) return;
        const s = new Set(selected);
        s.has(current.id) ? s.delete(current.id) : s.add(current.id);
        selected = s;
        break;
      }
      default: return;
    }
    e.preventDefault();
  }

  function pickTag(id: number) {
    tagId = id;
    goto(`/review?tag=${id}`, { replaceState: true, keepFocus: true, noScroll: true });
    reset();
  }

  onMount(() => {
    loadTags().then(reset);
  });

  // Infinite scroll.
  $effect(() => {
    if (!sentinel) return;
    const io = new IntersectionObserver((es) => es[0].isIntersecting && loadMore(), { rootMargin: '800px' });
    io.observe(sentinel);
    return () => io.disconnect();
  });
</script>

<svelte:window onkeydown={onKey} />

<div class="top row">
  <h1>Review</h1>
  {#if tags.length}
    <select aria-label="Tag" value={tagId} onchange={(e) => pickTag(Number(e.currentTarget.value))}>
      {#each tags as t}<option value={t.id}>{t.name} ({t.pending})</option>{/each}
    </select>
    <select aria-label="Owner" bind:value={owner} onchange={reset}>
      <option value="all">All owners</option>
      <option value="mine">Mine</option>
      {#each owners.filter((o) => !o.mine) as o}<option value={o.id}>{o.name}</option>{/each}
    </select>
  {/if}
  <div class="spacer"></div>
  <span class="muted progress" data-testid="progress">{reviewed} of {total} reviewed</span>
  <label class="muted"><input type="checkbox" bind:checked={showScore} /> Scores</label>
  <label class="muted"><input type="checkbox" bind:checked={showOwner} /> Owners</label>
  <button onclick={() => (fast = true)} disabled={!items.length} title="One photo at a time (F)">Fast mode</button>
</div>

{#if !tags.length && !loading}
  <div class="card empty">No tracked tags yet. <a href="/tags">Track a tag</a>, then run a scan from the <a href="/">dashboard</a>.</div>
{:else}
  {#if selected.size}
  <div class="actions row">
    <strong>{selected.size} selected</strong>
    <button class="primary" onclick={() => decide('accept')}>{acceptLabel} <kbd>A</kbd></button>
    <button class="danger" onclick={() => decide('reject')}>Reject <kbd>R</kbd></button>
    <button onclick={selectAll}>Select all</button>
    <button onclick={() => (selected = new Set())}>Clear</button>
    <div class="spacer"></div>
    <button onclick={undo} title="Undo last action (Ctrl/Cmd+Z, 30 s)">Undo</button>
  </div>
  {:else}
  <p class="muted hint">
    Click to select, shift-click for a range. <kbd>A</kbd> accept · <kbd>R</kbd> reject · <kbd>O</kbd> open in Immich ·
    <kbd>F</kbd> fast mode · arrows move · <kbd>Ctrl</kbd>+<kbd>Z</kbd> undo
  </p>
  {/if}

  <div class="grid" bind:this={gridEl} data-testid="grid">
    {#each items as it, i (it.id)}
      <button
        class={["tile", { selected: selected.has(it.id), cursor: i === cursor }]}
        style="--r: {ratios[it.asset_id] ?? 1.33}"
        data-asset={it.asset_id}
        onclick={(e) => click(e, i)}
        ondblclick={() => { cursor = i; fast = true; }}
      >
        <img
          src={it.thumb}
          alt=""
          loading="lazy"
          onload={(e) => {
            const im = e.currentTarget as HTMLImageElement;
            if (im.naturalHeight) ratios[it.asset_id] = im.naturalWidth / im.naturalHeight;
          }}
        />
        {#if showScore}<span class="badge score">{it.score.toFixed(2)}</span>{/if}
        {#if showOwner && !it.writable}<span class="badge owner">Owned by {it.owner_name}</span>{/if}
        <span class="check" aria-hidden="true">✓</span>
      </button>
    {/each}
  </div>
  <div bind:this={sentinel} class="sentinel">
    {#if loading}<span class="muted">Loading…</span>
    {:else if loadErr}<span class="err">{loadErr}</span> <button onclick={() => loadMore()}>Retry</button>
    {:else if !items.length}<div class="card empty">Nothing pending for this tag. 🎉</div>{/if}
  </div>
{/if}

{#if fast && current}
  <div class="fast" role="dialog" aria-label="Fast review">
    <div class="fast-top row">
      <strong>{tags.find((t) => t.id === tagId)?.name}</strong>
      <span class="muted">{reviewed} of {total} reviewed · score {current.score.toFixed(3)}</span>
      {#if !current.writable}<span class="pill">Owned by {current.owner_name}</span>{/if}
      <div class="spacer"></div>
      <button onclick={() => (fast = false)}>Close <kbd>Esc</kbd></button>
    </div>
    <img class="big" src="{current.thumb}?size=preview" alt="" />
    {#each items.slice(cursor + 1, cursor + 4) as pre (pre.id)}
      <img hidden src="{pre.thumb}?size=preview" alt="" />
    {/each}
    <div class="fast-bottom row">
      <button onclick={() => move(cursor - 1)}>← Prev</button>
      <button class="primary" onclick={() => decide('accept')}>{current.writable ? 'Accept' : 'Match'} <kbd>A</kbd></button>
      <button class="danger" onclick={() => decide('reject')}>Reject <kbd>R</kbd></button>
      {#if current.immich_url}<button onclick={() => open(current)}>Open in Immich <kbd>O</kbd></button>{/if}
      <button onclick={undo}>Undo</button>
      <button onclick={() => move(cursor + 1)}>Next →</button>
    </div>
  </div>
{/if}

<style>
  .top h1 { margin: 0; }
  .top { margin-bottom: .75rem; }
  .progress { font-variant-numeric: tabular-nums; }
  .hint { font-size: .8rem; margin: 0 0 .5rem; min-height: 2.4rem; display: flex; align-items: center; flex-wrap: wrap; gap: .25rem; }
  .actions {
    position: sticky; top: 64px; z-index: 10; background: var(--primary-soft); border-radius: 999px;
    padding: .4rem .75rem; margin-bottom: .5rem; min-height: 2.4rem;
  }
  .empty { margin-top: 1rem; text-align: center; padding: 2rem; }
  .grid { display: flex; flex-wrap: wrap; gap: 4px; --h: 180px; }
  .grid::after { content: ''; flex-grow: 999999; } /* keep the last row from stretching */
  .tile {
    position: relative; height: var(--h); flex-grow: var(--r); width: calc(var(--r) * var(--h)); padding: 0; border: none; border-radius: 6px; overflow: hidden;
    background: var(--panel); cursor: pointer;
  }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .1s; }
  .tile.selected img { transform: scale(.88); border-radius: 8px; }
  .tile.selected { background: var(--primary-soft); }
  .tile.cursor { outline: 3px solid var(--primary); outline-offset: -3px; }
  .badge { position: absolute; font-size: .72rem; padding: .05rem .4rem; border-radius: 6px; background: #000a; color: #fff; }
  .score { right: 4px; bottom: 4px; font-variant-numeric: tabular-nums; }
  .owner { left: 4px; bottom: 4px; max-width: calc(100% - 50px); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .check {
    position: absolute; top: 6px; left: 6px; width: 22px; height: 22px; border-radius: 50%;
    background: #0006; color: transparent; border: 2px solid #fff; font-size: 13px; line-height: 18px; opacity: 0;
  }
  .tile:hover .check { opacity: 1; }
  .tile.selected .check { opacity: 1; background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .sentinel { min-height: 60px; display: flex; justify-content: center; align-items: center; gap: .5rem; }
  .err { color: var(--bad); }
  .fast {
    position: fixed; inset: 0; background: #000; z-index: 50; display: flex; flex-direction: column;
    color: #eee; padding: 1rem;
  }
  .fast button { background: #222; color: #eee; border-color: #444; }
  .fast button.primary { background: #adcbfa; color: #0b1a3a; }
  .fast button.danger { color: #f28b82; }
  .fast .muted { color: #aaa; }
  .fast .pill { background: #333; color: #eee; }
  .big { flex: 1; min-height: 0; object-fit: contain; width: 100%; margin: 1rem 0; }
  .fast-bottom { justify-content: center; }
  @media (max-width: 800px) {
    .grid { --h: 110px; }
    .hint kbd, .hint { font-size: .7rem; }
  }
</style>
