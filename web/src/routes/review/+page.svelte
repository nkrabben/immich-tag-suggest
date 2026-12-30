<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { page } from '$app/state';
  import { goto } from '$app/navigation';
  import { api, ApiError, type Item, type Page, type Tag } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';
  import ReviewTabs from '$lib/ReviewTabs.svelte';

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
  let options = $state(false);
  let clearing = $state(false); // the Clear all panel
  let clearBusy = $state(false);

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

  // The last decision, offered for undo while the server still allows it (30 s).
  let snack = $state('');
  let snackTimer: ReturnType<typeof setTimeout>;
  function showSnack(text: string) {
    snack = text;
    clearTimeout(snackTimer);
    snackTimer = setTimeout(() => (snack = ''), 29000);
  }

  let gridEl = $state<HTMLElement>();
  let sentinel = $state<HTMLElement>();

  const reviewed = $derived(counts.accepted + counts.rejected);
  const total = $derived(counts.pending + counts.accepted + counts.rejected);
  const current = $derived(items[cursor]);
  const tag = $derived(tags.find((t) => t.id === tagId));
  const allPending = $derived(tags.reduce((n, t) => n + t.pending, 0));
  // In the large view a decision is about the photo on screen, never the grid selection behind it.
  const targets = $derived(!fast && selected.size ? items.filter((i) => selected.has(i.id)) : current ? [current] : []);
  const acceptLabel = $derived(
    targets.length && targets.every((t) => !t.writable) ? 'Match' : targets.some((t) => !t.writable) ? 'Accept / Match' : 'Accept'
  );

  async function loadTags() {
    tags = (await api.get<Tag[]>('/api/tags')).filter((t) => t.status === 'active');
    const want = tagId ?? Number(page.url.searchParams.get('tag')); // a reload stays on the same tag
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
    selected = new Set([...selected].filter((id) => !ids.has(id)));
    cursor = Math.min(cursor, Math.max(0, items.length - 1));
    counts.pending -= ts.length;
    counts[decision === 'accept' ? 'accepted' : 'rejected'] += ts.length;
    const tag = tagId;
    bumpPending(tag, -ts.length);
    const entry = { removed: ts, decision, tag };
    history.push(entry);
    if (items.length < 40) loadMore();
    const verb = decision === 'reject' ? 'Rejected' : ts.every((t) => !t.writable) ? 'Matched' : 'Accepted';
    showSnack(`${verb} ${ts.length} photo${ts.length === 1 ? '' : 's'}`);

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
        snack = '';
        toast(`Couldn't save: ${e.message}`, 'error');
      });
  }

  async function clear(tag_id: number | null) {
    clearBusy = true;
    try {
      const { cleared } = await enqueue(() => api.post<{ cleared: number }>('/api/suggestions/clear', { tag_id }));
      clearing = false;
      await loadTags();
      await reset();
      showSnack(`Cleared ${cleared.toLocaleString()} match${cleared === 1 ? '' : 'es'}`);
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      clearBusy = false;
    }
  }

  function restore(back: Item[]) {
    const have = new Set(items.map((i) => i.id));
    items = [...items, ...back.filter((b) => !have.has(b.id))].sort((a, b) => b.score - a.score || a.id - b.id);
  }

  function undo() {
    const last = history.at(-1);
    snack = '';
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

  function view(i: number) {
    cursor = i;
    fast = true;
  }

  // Large view: tap to zoom in on that spot, tap again to fit the screen.
  let zoom = $state<number | null>(null); // image width in px; null = fit
  let scroller = $state<HTMLElement>();
  $effect(() => {
    void current?.id;
    void fast;
    zoom = null;
  });

  async function toggleZoom(e: MouseEvent) {
    const im = (e.currentTarget as HTMLElement).querySelector('img');
    if (zoom != null || !im?.naturalWidth || !scroller) {
      zoom = null;
      return;
    }
    const box = im.getBoundingClientRect(); // letterboxed: the photo is centred inside it
    const k = Math.min(box.width / im.naturalWidth, box.height / im.naturalHeight);
    const [w, h] = [im.naturalWidth * k, im.naturalHeight * k];
    const at = (p: number) => Math.max(0, Math.min(1, p));
    // Keyboard activation has no position (0, 0): zoom to the middle.
    const fx = e.detail ? at((e.clientX - box.left - (box.width - w) / 2) / w) : 0.5;
    const fy = e.detail ? at((e.clientY - box.top - (box.height - h) / 2) / h) : 0.5;
    zoom = Math.max(im.naturalWidth, w * 2);
    await tick();
    scroller.scrollTo(fx * zoom - scroller.clientWidth / 2, fy * zoom * (h / w) - scroller.clientHeight / 2);
  }

  // Double taps are spotted here because phones don't fire dblclick reliably. The
  // second tap also undoes the first one's (de)selection, so viewing changes nothing.
  let lastTap = { id: 0, at: 0 };

  function click(e: MouseEvent, i: number) {
    const id = items[i].id;
    const double = !e.shiftKey && lastTap.id === id && e.timeStamp - lastTap.at < 400;
    lastTap = { id: double ? 0 : id, at: e.timeStamp };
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
    if (double) view(i);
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
  <ReviewTabs on="matches" />
</div>
<div class="tools">
  {#if tags.length}
    <select aria-label="Tag" value={tagId} onchange={(e) => pickTag(Number(e.currentTarget.value))}>
      {#each tags as t}<option value={t.id}>{t.name} ({t.pending})</option>{/each}
    </select>
  {/if}
  <button onclick={() => (fast = true)} disabled={!items.length} aria-label="Fast mode" title="One photo at a time (F)">Fast</button>
  <button aria-expanded={options} onclick={() => (options = !options)}>Options{owner !== 'all' ? ' •' : ''}</button>
  <button aria-expanded={clearing} onclick={() => (clearing = !clearing)} disabled={!allPending}>Clear all</button>
</div>
{#if clearing}
  <div class="card clear" role="group" aria-label="Clear all">
    <p>Empties the list without a yes or no, so nothing is learned from it and no tags change. The next runs only look at
      photos added since. To get matches from older photos again, start a full rescan under <a href="/runs">Runs</a>.</p>
    <div class="row">
      {#if tag?.pending}
        <button disabled={clearBusy} onclick={() => clear(tag.id)}>Clear {tag.pending.toLocaleString()} for {tag.name}</button>
      {/if}
      <button disabled={clearBusy} onclick={() => clear(null)}>Clear {allPending.toLocaleString()} for every tag</button>
      <button class="text" disabled={clearBusy} onclick={() => (clearing = false)}>Cancel</button>
    </div>
  </div>
{/if}
{#if options}
  <div class="card options">
    <label>Photos by
      <select aria-label="Owner" bind:value={owner} onchange={reset}>
        <option value="all">Everyone</option>
        <option value="mine">Me</option>
        {#each owners.filter((o) => !o.mine) as o}<option value={o.id}>{o.name}</option>{/each}
      </select>
    </label>
    <label><input type="checkbox" bind:checked={showScore} /> Show scores</label>
    <label><input type="checkbox" bind:checked={showOwner} /> Show whose photo it is</label>
  </div>
{/if}

{#if !tags.length && !loading}
  <div class="card empty">No tracked tags yet. <a href="/tags">Track a tag</a>, then <a href="/runs">start a run</a>.</div>
{:else}
  <p class="muted progress" data-testid="progress">{reviewed} of {total} reviewed</p>
  <p class="muted hint keys">
    Click to select, shift-click for a range, double-click to view large. <kbd>A</kbd> accept · <kbd>R</kbd> reject · <kbd>O</kbd> open in Immich ·
    <kbd>F</kbd> fast mode · arrows move · <kbd>Ctrl</kbd>+<kbd>Z</kbd> undo
  </p>
  <p class="muted hint touch">Tap photos to select them. Double-tap to view one large.</p>

  <div class="grid" bind:this={gridEl} data-testid="grid">
    {#each items as it, i (it.id)}
      <button
        class={["tile", { selected: selected.has(it.id), cursor: i === cursor }]}
        style="--r: {ratios[it.asset_id] ?? 1.33}"
        data-asset={it.asset_id}
        onclick={(e) => click(e, i)}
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
        {#if it.video}<span class="video-mark" role="img" aria-label="Video">▶</span>{/if}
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

{#snippet choice(accept: string)}
  <div class="choice">
    <button class="reject" onclick={() => decide('reject')}>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" /></svg> Reject <kbd>R</kbd>
    </button>
    <button class="accept" onclick={() => decide('accept')}>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l5 5L20 7" /></svg> {accept} <kbd>A</kbd>
    </button>
  </div>
{/snippet}

{#if !fast && selected.size}
  <div class="dock" role="toolbar" aria-label="Selected photos">
    <div class="dock-top">
      <strong>{selected.size} selected</strong>
      <div class="spacer"></div>
      <button class="text" onclick={selectAll} disabled={selected.size === items.length}>Select all</button>
      <button class="text" onclick={() => (selected = new Set())}>Clear</button>
    </div>
    {@render choice(acceptLabel)}
  </div>
{:else if !fast && snack}
  <div class="snack" role="status">
    <span>{snack}</span>
    <button class="text" onclick={undo}>Undo</button>
  </div>
{/if}

{#if fast && current}
  <div class="fast" role="dialog" aria-label="Fast review">
    <div class="fast-top row">
      <strong>{tags.find((t) => t.id === tagId)?.name}</strong>
      <span class="muted">{reviewed} of {total} reviewed · score {current.score.toFixed(3)}{current.video ? ' · video, preview image only' : ''}</span>
      {#if !current.writable}<span class="pill">Owned by {current.owner_name}</span>{/if}
      <div class="spacer"></div>
      {#if snack}<button onclick={undo} title={snack}>Undo</button>{/if}
      {#if current.immich_url}<button onclick={() => open(current)}>Open in Immich <kbd>O</kbd></button>{/if}
      <button onclick={() => (fast = false)}>Close <kbd>Esc</kbd></button>
    </div>
    <div class="stage">
      <div class={["scroller", { zoomed: zoom != null }]} bind:this={scroller}>
        <button class="zoom" aria-label={zoom == null ? 'Zoom in' : 'Fit to screen'} onclick={toggleZoom}>
          <img class="big" src="{current.thumb}?size=preview" alt="" style:width={zoom == null ? null : `${zoom}px`} />
        </button>
      </div>
      <button class="step prev" aria-label="Previous photo" disabled={cursor === 0} onclick={() => move(cursor - 1)}>‹</button>
      <button class="step next" aria-label="Next photo" disabled={cursor >= items.length - 1} onclick={() => move(cursor + 1)}>›</button>
    </div>
    {#each items.slice(cursor + 1, cursor + 4) as pre (pre.id)}
      <img hidden src="{pre.thumb}?size=preview" alt="" />
    {/each}
    {@render choice(current.writable ? 'Accept' : 'Match')}
  </div>
{/if}

<style>
  .top h1 { margin: 0; }
  .top { margin-bottom: .6rem; }
  .tools { display: flex; gap: .5rem; margin-bottom: .6rem; }
  .tools select { flex: 0 1 22rem; min-width: 0; }
  .tools button { flex: none; }
  .options { display: flex; flex-wrap: wrap; gap: .5rem 1.5rem; margin-bottom: .6rem; padding: .75rem 1rem; }
  .clear { margin-bottom: .6rem; padding: .75rem 1rem; }
  .clear p { margin: 0 0 .6rem; font-size: .9rem; }
  .options label { display: flex; align-items: center; gap: .5rem; min-height: 40px; }
  .progress { font-variant-numeric: tabular-nums; font-size: .85rem; margin: 0 0 .15rem; }
  .hint { font-size: .8rem; margin: 0 0 .5rem; display: flex; align-items: center; flex-wrap: wrap; gap: .25rem; }
  .hint.touch { display: none; }
  /* Selection dock: the two decisions get the room, everything else is a text link above them. */
  .dock, .snack {
    position: fixed; z-index: 15; bottom: calc(1rem + env(safe-area-inset-bottom)); left: calc(var(--sidebar) + 50% - var(--sidebar) / 2);
    transform: translateX(-50%); background: var(--card); border: 1px solid var(--border); box-shadow: 0 6px 24px #0005;
  }
  .dock { width: min(460px, calc(100vw - var(--sidebar) - 2rem)); border-radius: 18px; padding: .5rem .75rem .75rem; }
  .dock-top { display: flex; align-items: center; min-height: 2.5rem; }
  .snack { display: flex; align-items: center; gap: 1rem; border-radius: 12px; padding: .35rem .5rem .35rem 1rem; white-space: nowrap; }
  .text { border: none; background: none; color: var(--primary); padding: .5rem .6rem; font-weight: 500; }
  .choice { display: grid; grid-template-columns: 1fr 1fr; gap: .6rem; width: 100%; max-width: 460px; margin: 0 auto; }
  .choice button {
    display: flex; align-items: center; justify-content: center; gap: .5rem; min-height: 52px; border-radius: 14px;
    font-size: 1.05rem; font-weight: 600; touch-action: manipulation;
  }
  .choice svg { width: 22px; height: 22px; fill: none; stroke: currentColor; stroke-width: 2.5; stroke-linecap: round; stroke-linejoin: round; }
  .choice .accept { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .choice .reject { color: var(--bad); border-color: color-mix(in srgb, var(--bad) 45%, transparent); }
  .choice kbd { opacity: .7; font-weight: 400; }
  .empty { margin-top: 1rem; text-align: center; padding: 2rem; }
  .grid { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 4px; --h: 180px; }
  .grid::after { content: ''; flex-grow: 999999; } /* keep the last row from stretching */
  /* Width and growth are both proportional to the photo's shape, so every tile in a row
     ends up the same height with nothing cropped. --h is the minimum row height. */
  .tile {
    position: relative; flex: var(--r) 1 calc(var(--r) * var(--h)); min-width: 0; aspect-ratio: var(--r);
    border-radius: 6px; overflow: hidden; background: var(--panel);
    padding: 0; border: none; cursor: pointer; touch-action: manipulation;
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
    color: #eee; padding: 1rem 1rem calc(1rem + env(safe-area-inset-bottom));
  }
  .fast button { background: #222; color: #eee; border-color: #444; }
  .fast .choice .accept { background: #adcbfa; color: #0b1a3a; border-color: #adcbfa; }
  .fast .choice .reject { color: #f28b82; border-color: #f28b8280; }
  .fast .muted { color: #aaa; }
  .fast .pill { background: #333; color: #eee; }
  .stage { flex: 1; min-height: 0; position: relative; margin: .75rem 0; }
  .scroller { position: absolute; inset: 0; overflow: hidden; }
  .scroller.zoomed { overflow: auto; }
  .fast .zoom { display: block; width: 100%; height: 100%; padding: 0; border: none; border-radius: 0; background: none; cursor: zoom-in; }
  .fast .zoomed .zoom { width: max-content; height: max-content; min-width: 100%; min-height: 100%; cursor: zoom-out; }
  .big { width: 100%; height: 100%; object-fit: contain; display: block; }
  .zoomed .big { height: auto; max-width: none; margin: auto; }
  .fast .step {
    position: absolute; top: 50%; transform: translateY(-50%); width: 48px; height: 72px; padding: 0; border: none;
    border-radius: 12px; background: #0008; font-size: 2rem; line-height: 1;
  }
  .step.prev { left: 0; }
  .step.next { right: 0; }
  .step:disabled { visibility: hidden; }
  @media (max-width: 800px) {
    .grid { --h: 110px; }
    .dock { left: 0; right: 0; bottom: var(--tabs); transform: none; width: auto; border-radius: 18px 18px 0 0; border-width: 1px 0 0;
      padding-bottom: .75rem; }
    .snack { left: 50%; bottom: calc(var(--tabs) + .75rem); }
    .sentinel { padding-bottom: 8rem; } /* the dock never hides the last row */
  }
  @media (max-width: 800px) { .tools { flex-wrap: wrap; } .tools select { flex: 1 0 100%; } .hint.keys { display: none; } .hint.touch { display: flex; } }
  @media (hover: none) {
    kbd, .hint.keys { display: none; }
    .hint.touch { display: flex; }
  }
</style>
