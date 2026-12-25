<script lang="ts">
  let { on }: { on: 'matches' | 'mistakes' } = $props();
</script>

<div class="seg">
  <a href="/review" class={{ on: on === 'matches' }} aria-current={on === 'matches' ? 'page' : undefined}>Matches</a>
  <a href="/review/mistakes" class={{ on: on === 'mistakes' }} aria-current={on === 'mistakes' ? 'page' : undefined}>Mistakes</a>
</div>
