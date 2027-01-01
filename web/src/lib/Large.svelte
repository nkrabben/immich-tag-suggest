<script lang="ts">
  // One photo over the whole screen; a tap closes it.
  import type { Snippet } from 'svelte';

  let { asset, onclose, children }: { asset: string; onclose: () => void; children?: Snippet } = $props();
</script>

<button class="large" aria-label="Close full screen" onclick={onclose}>
  <img src="/api/thumb/{asset}?size=preview" alt="" />
  {#if children}<span class="details">{@render children()}</span>{/if}
</button>

<style>
  .large { position: fixed; inset: 0; z-index: 50; display: flex; flex-direction: column; background: #000; color: #fff; border: none; border-radius: 0; padding: 0; cursor: zoom-out; }
  img { width: 100%; flex: 1; min-height: 0; object-fit: contain; display: block; }
  .details { flex: none; max-height: 40vh; overflow-y: auto; width: 100%; padding: .8rem 1rem calc(.8rem + env(safe-area-inset-bottom)); text-align: left; }
</style>
