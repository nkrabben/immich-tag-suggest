<script lang="ts">
  // The one or two things to do next, fixed to the bottom (above the phone's tabs).
  import type { Snippet } from 'svelte';

  let { children, columns = '1fr 2fr' }: { children: Snippet; columns?: string } = $props();
</script>

<div class="bar" style:grid-template-columns={columns}>{@render children()}</div>

<style>
  .bar { position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border); }
  .bar :global(button) { min-height: 52px; padding: .3rem .6rem; border-radius: 14px; font-size: 1.05rem; font-weight: 600; line-height: 1.2; overflow-wrap: anywhere; }
  @media (max-width: 800px) { .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; } }
</style>
