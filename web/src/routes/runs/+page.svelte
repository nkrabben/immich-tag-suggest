<script lang="ts">
  import { onMount } from 'svelte';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';
  import { api, fmtDuration, fmtTime, type Run } from '$lib/api';

  let runs = $state<(Run & { tag_names: string[] | null })[]>([]);
  let next = $state<number | null>(null);

  const s = $derived(app.status);
  const isOk = (t: { enabled: boolean; status: string }) => t.enabled && t.status === 'active';
  const runnable = $derived(s?.tags.filter(isOk) ?? []);
  let picked = $state(new Set<number>());
  let starting = $state(false);
  const busy = $derived(starting || !!s?.running_run_id);
  const chosen = $derived(runnable.filter((t) => picked.has(t.id)));
  const allPicked = $derived(runnable.length > 0 && chosen.length === runnable.length);

  function toggle(id: number) {
    const p = new Set(picked);
    p.has(id) ? p.delete(id) : p.add(id);
    picked = p;
  }

  // tagIds null = every enabled tag.
  async function run(full: boolean, tagIds: number[] | null) {
    starting = true;
    try {
      await api.post('/api/runs', { full, tag_ids: tagIds });
      const what = tagIds ? `${tagIds.length} tag${tagIds.length === 1 ? '' : 's'}` : 'all tags';
      toast(`${full ? 'Full rescan' : 'Run'} started for ${what}`);
    } catch (e: any) {
      toast(e.status === 409 && e.message.includes('progress') ? 'A run is already in progress' : e.message, 'error');
    } finally {
      starting = false;
      refreshStatus();
      load();
    }
  }

  async function load(before?: number) {
    const r = await api.get<{ items: (Run & { tag_names: string[] | null })[]; next: number | null }>(`/api/runs${before ? `?before=${before}` : ''}`);
    runs = before ? [...runs, ...r.items] : r.items;
    next = r.next;
  }
  onMount(() => {
    refreshStatus();
    load();
    // Refresh while a run is going, and once more when it ends.
    let was = false;
    const t = setInterval(async () => {
      const going = !!app.status?.running_run_id;
      if (going) await refreshStatus();
      if (going || was) load();
      was = going;
    }, 2000);
    return () => clearInterval(t);
  });
</script>

<a class="back" href="/settings">‹ Settings</a>
<h1>Runs</h1>
<div class="card start">
  {#if !runnable.length}
    <p class="muted">A run looks for photos that match your tracked tags. <a href="/tags">Track a tag</a> first.</p>
  {:else}
    <details>
      <summary>Look for matches for {chosen.length && !allPicked ? `${chosen.length} of ${runnable.length} tags` : `all ${runnable.length} tag${runnable.length === 1 ? '' : 's'}`}</summary>
      <div class="pick">
        {#each runnable as t (t.id)}
          <label><input type="checkbox" checked={picked.has(t.id)} onchange={() => toggle(t.id)} /> {t.name}</label>
        {/each}
      </div>
    </details>
    <div class="row">
      <button class="primary" disabled={busy} onclick={() => run(false, chosen.length ? chosen.map((t) => t.id) : null)}
        title="Score only photos these tags haven't seen">New photos</button>
      <button disabled={busy} onclick={() => run(true, chosen.length ? chosen.map((t) => t.id) : null)}
        title="Score every photo again">Full rescan</button>
    </div>
  {/if}
</div>

<h2>History</h2>
<div class="card scroll-x">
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

<style>
  summary { cursor: pointer; font-weight: 500; min-height: 40px; display: list-item; align-content: center; }
  .pick { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); max-height: 40vh; overflow: auto; margin: .4rem 0 .8rem; }
  .pick label { display: flex; align-items: center; gap: .6rem; min-height: 40px; overflow-wrap: anywhere; }
</style>
