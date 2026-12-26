<script lang="ts">
  // Every photo still to sort, by day; pick any to tag together.
  import { onMount } from 'svelte';
  import { api } from '$lib/api';

  type All = { configured: boolean; tag: string; total: number; left: number; still_tagged: number; photos: [string, string][] };
  let { query, busy, onload, ontag }: {
    query: string; busy: boolean; onload: (a: All) => void; ontag: (ids: string[]) => void;
  } = $props();

  const MAX = 200; // the server's limit for one go
  const STEP = 300; // tiles added at a time, so thousands of photos stay quick

  let photos = $state.raw<[string, string][]>([]); // [asset id, day], newest first
  let shown = $state(STEP);
  let selected = $state.raw(new Set<string>());
  let anchor = -1; // last photo tapped, for shift-click
  let ratios = $state<Record<string, number>>({});
  let large = $state<string | null>(null);
  let loading = $state(true);
  let err = $state('');
  let sentinel = $state<HTMLElement>();

  const days = $derived.by(() => {
    const out: { day: string; ids: string[]; start: number }[] = [];
    photos.slice(0, shown).forEach(([id, day], i) => {
      if (out.at(-1)?.day !== day) out.push({ day, ids: [], start: i });
      out.at(-1)!.ids.push(id);
    });
    return out;
  });

  export async function reload() {
    err = '';
    try {
      const a = await api.get<All>(`/api/sort/all?${query}`);
      photos = a.photos ?? [];
      const live = new Set(photos.map((p) => p[0]));
      selected = new Set([...selected].filter((id) => live.has(id)));
      onload(a);
    } catch (e: any) {
      err = e.message;
    } finally {
      loading = false;
    }
  }

  /** These are sorted now. */
  export function remove(ids: string[]) {
    const gone = new Set(ids);
    photos = photos.filter((p) => !gone.has(p[0]));
    selected = new Set([...selected].filter((id) => !gone.has(id)));
    anchor = -1;
  }

  function tap(e: MouseEvent, i: number) {
    const s = new Set(selected);
    const id = photos[i][0];
    if (e.shiftKey && anchor >= 0) {
      for (let j = Math.min(anchor, i); j <= Math.max(anchor, i); j++) s.add(photos[j][0]);
    } else if (!s.delete(id)) s.add(id);
    anchor = i;
    selected = s;
  }

  // All of a day's photos, those not on the page yet included.
  function toggleDay(day: string) {
    const ids = photos.filter((p) => p[1] === day).map((p) => p[0]);
    const s = new Set(selected);
    const all = ids.every((id) => s.has(id));
    for (const id of ids) all ? s.delete(id) : s.add(id);
    selected = s;
  }

  const label = (day: string) =>
    new Date(`${day}T12:00`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });

  onMount(() => { reload(); });
  $effect(() => {
    if (!sentinel) return;
    const o = new IntersectionObserver((es) => { if (es[0].isIntersecting) shown += STEP; }, { rootMargin: '800px' });
    o.observe(sentinel);
    return () => o.disconnect();
  });
</script>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') large ? (large = null) : (selected = new Set()); }} />

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={reload}>Retry</button></div>
{:else if loading}
  <p class="muted empty">Looking at your photos…</p>
{:else if !photos.length}
  <div class="card empty"><p>Nothing left to sort here.</p></div>
{:else}
  <p class="muted small">Tap photos to pick them, or a day to pick all of it. Double-tap to view one large.</p>
  {#each days as d (d.day)}
    {const all = $derived(photos.filter((p) => p[1] === d.day).every((p) => selected.has(p[0])))}
    <button class={['day', { on: all }]} aria-pressed={all} onclick={() => toggleDay(d.day)}><span class="check" aria-hidden="true">✓</span>{label(d.day)}</button>
    <div class="grid">
      {#each d.ids as id, i (id)}
        <button class={['tile', { selected: selected.has(id) }]} style="--r: {ratios[id] ?? 1.33}" data-asset={id}
          aria-pressed={selected.has(id)} aria-label="Photo {d.start + i + 1}" onclick={(e) => tap(e, d.start + i)} ondblclick={() => (large = id)}>
          <img src="/api/thumb/{id}" alt="" loading="lazy" onload={(e) => {
            const im = e.currentTarget as HTMLImageElement;
            if (im.naturalHeight) ratios[id] = im.naturalWidth / im.naturalHeight;
          }} />
          <span class="check" aria-hidden="true">✓</span>
        </button>
      {/each}
    </div>
  {/each}
  {#if shown < photos.length}{#key shown}<div bind:this={sentinel} class="muted empty">Loading…</div>{/key}{/if}
  <div class="end"></div>
{/if}

{#if selected.size}
  <div class="bar">
    <button onclick={() => (selected = new Set())} disabled={busy}>Clear</button>
    <button class="primary" disabled={busy || selected.size > MAX} onclick={() => ontag(photos.map((p) => p[0]).filter((id) => selected.has(id)))}>
      {selected.size > MAX ? `${selected.size} picked: up to ${MAX} at a time` : busy ? 'Looking…' : `Tag ${selected.size} photo${selected.size === 1 ? '' : 's'}`}
    </button>
  </div>
{/if}
{#if large}
  <button class="large" aria-label="Close full screen" onclick={() => (large = null)}><img src="/api/thumb/{large}?size=preview" alt="" /></button>
{/if}

<style>
  .empty { text-align: center; padding: 2rem; }
  .err { color: var(--bad); }
  .small { font-size: .85rem; margin: 0; }
  .day { display: inline-flex; align-items: center; gap: .5rem; min-height: 44px; margin-top: .5rem; padding: 0 .6rem 0 0; border: none; background: none; font-weight: 600; touch-action: manipulation; }
  .day .check { position: static; opacity: 1; border-color: var(--muted); background: none; }
  .day.on .check { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  /* As in Review: rows of equal height, nothing cropped. */
  .grid { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 4px; --h: 180px; }
  .grid::after { content: ''; flex-grow: 999999; }
  .tile { position: relative; flex: var(--r) 1 calc(var(--r) * var(--h)); min-width: 0; aspect-ratio: var(--r); border-radius: 6px; overflow: hidden;
    background: var(--panel); padding: 0; border: none; cursor: pointer; touch-action: manipulation; }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .1s; }
  .tile.selected { background: var(--primary-soft); }
  .tile.selected img { transform: scale(.88); border-radius: 8px; }
  .check { position: absolute; top: 6px; left: 6px; width: 22px; height: 22px; border-radius: 50%; background: #0006; color: transparent;
    border: 2px solid #fff; font-size: 13px; line-height: 18px; text-align: center; opacity: 0; }
  .tile:hover .check { opacity: 1; }
  .tile.selected .check { opacity: 1; background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .end { height: 6rem; } /* the bar never hides the last row */
  .bar { position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 2fr; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border); }
  .bar button { min-height: 52px; border-radius: 14px; font-size: 1.05rem; font-weight: 600; }
  .large { position: fixed; inset: 0; z-index: 50; background: #000; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
  .large img { width: 100%; height: 100%; object-fit: contain; display: block; }
  @media (max-width: 800px) {
    .grid { --h: 110px; }
    .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; }
  }
</style>
