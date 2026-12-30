<script lang="ts">
  // Photos by day, any number selectable; a double tap shows one large.
  import type { Snippet } from 'svelte';

  let { photos, selected = $bindable(), caption, details, onpick, fixed = null, videos }: {
    photos: [string, string][]; // [asset id, day], newest first
    selected: Set<string>;
    caption?: Snippet<[string]>; // under each photo; tapping it shows the photo large
    details?: Snippet<[string]>; // under the large photo
    onpick?: ((id: string) => void) | null; // set: a tap hands over that one photo instead of selecting
    fixed?: string | null; // marked, and can't be selected
    videos?: Set<string>;
  } = $props();

  const STEP = 300; // tiles added at a time, so thousands of photos stay quick

  let shown = $state(STEP);
  let anchor = ''; // last photo tapped, for shift-click
  let ratios = $state<Record<string, number>>({});
  let large = $state<string | null>(null);
  let sentinel = $state<HTMLElement>();

  const days = $derived.by(() => {
    const out: { day: string; ids: string[]; start: number }[] = [];
    photos.slice(0, shown).forEach(([id, day], i) => {
      if (out.at(-1)?.day !== day) out.push({ day, ids: [], start: i });
      out.at(-1)!.ids.push(id);
    });
    return out;
  });

  function tap(e: MouseEvent, i: number) {
    const id = photos[i][0];
    if (onpick) { onpick(id); return; }
    if (id === fixed) return;
    const s = new Set(selected);
    const from = photos.findIndex((p) => p[0] === anchor);
    if (e.shiftKey && from >= 0) {
      for (let j = Math.min(from, i); j <= Math.max(from, i); j++) if (photos[j][0] !== fixed) s.add(photos[j][0]);
    } else if (!s.delete(id)) s.add(id);
    anchor = id;
    selected = s;
  }

  // All of a day's photos, those not on the page yet included.
  const byDay = $derived.by(() => {
    const out: Record<string, string[]> = {};
    for (const [id, day] of photos) if (id !== fixed) (out[day] ??= []).push(id);
    return out;
  });
  const ofDay = (day: string) => byDay[day] ?? [];
  const allOn = (day: string) => { const ids = ofDay(day); return ids.length > 0 && ids.every((id) => selected.has(id)); };
  function toggleDay(day: string) {
    const s = new Set(selected);
    const all = allOn(day);
    for (const id of ofDay(day)) all ? s.delete(id) : s.add(id);
    selected = s;
  }

  const label = (day: string) =>
    new Date(`${day}T12:00`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });

  $effect(() => {
    if (!sentinel) return;
    const o = new IntersectionObserver((es) => { if (es[0].isIntersecting) shown += STEP; }, { rootMargin: '800px' });
    o.observe(sentinel);
    return () => o.disconnect();
  });
</script>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') large ? (large = null) : (selected = new Set()); }} />

{#each days as d (d.day)}
  {const all = $derived(allOn(d.day))}
  {#if onpick}<p class="day plain">{label(d.day)}</p>
  {:else}<button class={['day', { on: all }]} aria-pressed={all} onclick={() => toggleDay(d.day)}><span class="check" aria-hidden="true">✓</span>{label(d.day)}</button>{/if}
  <div class="grid">
    {#each d.ids as id, i (id)}
      <div class="cell" style="--r: {ratios[id] ?? 1.33}">
        <button class={['tile', { selected: selected.has(id), fixed: id === fixed }]} data-asset={id}
          aria-pressed={onpick ? undefined : selected.has(id)} aria-label="Photo {d.start + i + 1}" onclick={(e) => tap(e, d.start + i)} ondblclick={() => (large = id)}>
          <img src="/api/thumb/{id}" alt="" loading="lazy" onload={(e) => {
            const im = e.currentTarget as HTMLImageElement;
            if (im.naturalHeight) ratios[id] = im.naturalWidth / im.naturalHeight;
          }} />
          {#if videos?.has(id)}<span class="video-mark" role="img" aria-label="Video">▶</span>{/if}
          {#if !onpick}<span class="check" aria-hidden="true">✓</span>{/if}
        </button>
        {#if caption}<button class="caption" aria-label="Tags of photo {d.start + i + 1}" onclick={() => (large = id)}>{@render caption(id)}</button>{/if}
      </div>
    {/each}
  </div>
{/each}
{#if shown < photos.length}{#key shown}<div bind:this={sentinel} class="muted loading">Loading…</div>{/key}{/if}
<div class="end"></div>

{#if large}
  <button class="large" aria-label="Close full screen" onclick={() => (large = null)}>
    <img src="/api/thumb/{large}?size=preview" alt="" />
    {#if details}<span class="details">{@render details(large)}</span>{/if}
  </button>
{/if}

<style>
  .loading { text-align: center; padding: 2rem; }
  .day { display: inline-flex; align-items: center; gap: .5rem; min-height: 44px; margin: .5rem 0 0; padding: 0 .6rem 0 0; border: none; background: none; font-weight: 600; touch-action: manipulation; }
  .plain { display: flex; }
  .day .check { position: static; opacity: 1; border-color: var(--muted); background: none; }
  .day.on .check { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  /* As in Review: rows of equal height, nothing cropped. */
  .grid { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 4px; --h: 180px; }
  .grid::after { content: ''; flex-grow: 999999; }
  .cell { flex: var(--r) 1 calc(var(--r) * var(--h)); min-width: 0; }
  .tile { display: block; position: relative; width: 100%; aspect-ratio: var(--r); border-radius: 6px; overflow: hidden;
    background: var(--panel); padding: 0; border: none; cursor: pointer; touch-action: manipulation; }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .1s; }
  .tile.selected { background: var(--primary-soft); }
  .tile.selected img { transform: scale(.88); border-radius: 8px; }
  .tile.fixed { outline: 3px solid var(--primary); outline-offset: -3px; }
  .tile.fixed img { opacity: .6; }
  .check { position: absolute; top: 6px; left: 6px; width: 22px; height: 22px; border-radius: 50%; background: #0006; color: transparent;
    border: 2px solid #fff; font-size: 13px; line-height: 18px; text-align: center; opacity: 0; }
  .tile:hover:not(.fixed) .check { opacity: 1; }
  .tile.selected .check { opacity: 1; background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .caption { display: block; width: 100%; min-height: 40px; padding: .15rem .1rem .5rem; border: none; background: none; border-radius: 0; text-align: left; font-size: .75rem; line-height: 1.25; }
  .end { height: 6rem; } /* the bar never hides the last row */
  .large { position: fixed; inset: 0; z-index: 50; display: flex; flex-direction: column; background: #000; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
  .large img { width: 100%; flex: 1; min-height: 0; object-fit: contain; display: block; }
  .details { flex: none; max-height: 40vh; overflow-y: auto; width: 100%; padding: .8rem 1rem calc(.8rem + env(safe-area-inset-bottom)); color: #fff; text-align: left; }
  @media (max-width: 800px) { .grid { --h: 110px; } }
</style>
