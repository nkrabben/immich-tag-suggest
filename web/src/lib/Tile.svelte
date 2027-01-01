<script lang="ts" module>
  // Aspect ratios, learned as images load (the API doesn't send sizes). Kept, so nothing jumps the next time.
  const known: Record<string, number> = {};
</script>

<script lang="ts">
  // One photo in a grid that can be picked. Goes inside an element with class "photo-rows".
  import type { Snippet } from 'svelte';
  import type { HTMLButtonAttributes } from 'svelte/elements';

  let { asset, thumb = `/api/thumb/${asset}`, selected = false, cursor = false, fixed = false, pickable = true, video = false, children, below, ...rest }: {
    asset: string; thumb?: string; selected?: boolean;
    cursor?: boolean; // keyboard focus
    fixed?: boolean; // marked, and can't be picked
    pickable?: boolean; video?: boolean;
    children?: Snippet; // badges on the photo
    below?: Snippet;
  } & HTMLButtonAttributes = $props();

  let learned = $state<number>();
  const ratio = $derived(learned ?? known[asset] ?? 1.33);
</script>

<div class="cell" style="--r: {ratio}">
  <button {...rest} class={['tile', { selected, cursor, fixed }]} data-asset={asset} aria-pressed={pickable ? selected : undefined}>
    <img src={thumb} alt="" loading="lazy" onload={(e) => {
      const im = e.currentTarget as HTMLImageElement;
      if (im.naturalHeight) learned = known[asset] = im.naturalWidth / im.naturalHeight;
    }} />
    {#if video}<span class="video-mark" role="img" aria-label="Video">▶</span>{/if}
    {@render children?.()}
    {#if pickable}<span class="check" aria-hidden="true">✓</span>{/if}
  </button>
  {@render below?.()}
</div>

<style>
  /* Width and growth are both proportional to the photo's shape, so every tile in a row
     ends up the same height with nothing cropped. --h is the minimum row height. */
  .cell { flex: var(--r) 1 calc(var(--r) * var(--h)); min-width: 0; }
  .tile { display: block; position: relative; width: 100%; aspect-ratio: var(--r); border-radius: 6px; overflow: hidden;
    background: var(--panel); padding: 0; border: none; cursor: pointer; touch-action: manipulation; }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .1s; }
  .tile.selected { background: var(--primary-soft); }
  .tile.selected img { transform: scale(.88); border-radius: 8px; }
  .tile.cursor, .tile.fixed { outline: 3px solid var(--primary); outline-offset: -3px; }
  .tile.fixed img { opacity: .6; }
  .check { position: absolute; top: 6px; left: 6px; opacity: 0; }
  .tile:hover:not(.fixed) .check { opacity: 1; }
  .tile.selected .check { opacity: 1; background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
</style>
