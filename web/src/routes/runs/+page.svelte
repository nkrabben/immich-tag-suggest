<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtDuration, fmtTime, type Run } from '$lib/api';

  let runs = $state<(Run & { tag_names: string[] | null })[]>([]);
  let next = $state<number | null>(null);

  async function load(before?: number) {
    const r = await api.get<{ items: (Run & { tag_names: string[] | null })[]; next: number | null }>(`/api/runs${before ? `?before=${before}` : ''}`);
    runs = before ? [...runs, ...r.items] : r.items;
    next = r.next;
  }
  onMount(() => load());
</script>

<h1>Runs</h1>
<div class="card">
  {#if !runs.length}<p class="muted">No runs yet.</p>{:else}
    <table>
      <thead><tr><th>Started</th><th>Trigger</th><th>Tags</th><th>Status</th><th>Scanned</th><th>Suggested</th><th>Duration</th></tr></thead>
      <tbody>
        {#each runs as r}
          <tr>
            <td><a href="/runs/{r.id}">{fmtTime(r.started_at)}</a></td>
            <td>{r.trigger}{r.full ? ' (full)' : ''}</td>
            <td>{r.tag_names?.join(', ') ?? 'All'}</td>
            <td><span class="pill {r.status}">{r.status}</span></td>
            <td>{r.assets_scanned}</td><td>{r.suggestions_created}</td><td>{fmtDuration(r.duration_s)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}
  {#if next}<button onclick={() => load(next!)}>Older runs</button>{/if}
</div>
