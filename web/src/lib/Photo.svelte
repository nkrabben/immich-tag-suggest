<script lang="ts">
  // One uncropped photo; a tap shows it full screen.
  let { thumb, dim = false, video = false }: { thumb: string; dim?: boolean; video?: boolean } = $props();
  let large = $state(false);
  $effect(() => {
    void thumb;
    large = false;
  });
</script>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') large = false; }} />

<button class={['photo', { dim }]} aria-label="View full screen" onclick={() => (large = true)}>
  {#key thumb}<img src="{thumb}?size=preview" alt="" />{/key}
  {#if video}<span class="video-mark" role="img" aria-label="Video">▶</span>{/if}
</button>
{#if large}
  <button class="large" aria-label="Close full screen" onclick={() => (large = false)}><img src="{thumb}?size=preview" alt="" /></button>
{/if}

<style>
  .photo { position: relative; display: block; width: 100%; height: 100%; padding: 0; border: none; border-radius: var(--radius); background: var(--panel); cursor: zoom-in; overflow: hidden; }
  img { width: 100%; height: 100%; object-fit: contain; display: block; }
  .dim img { opacity: .35; }
  .large { position: fixed; inset: 0; z-index: 50; background: #000; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
</style>
