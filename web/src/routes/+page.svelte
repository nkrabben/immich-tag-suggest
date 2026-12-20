<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtDuration, fmtTime } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';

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
    }
  }

  // Poll faster while a run is going so the card updates when it ends.
  onMount(() => {
    refreshStatus();
    const t = setInterval(() => app.status?.running_run_id && refreshStatus(), 2000);
    return () => clearInterval(t);
  });
</script>

<div class="row head">
  <h1>Dashboard</h1>
</div>

{#if s}
  <div class="cards">
    <div class="card stat">
      <span class="muted">Last run</span>
      {#if s.running_run_id}
        <strong><span class="pill running">running</span></strong>
        <a href="/runs/{s.running_run_id}">Run #{s.running_run_id}</a>
      {:else if s.last_run}
        <strong><span class="pill {s.last_run.status}">{s.last_run.status}</span></strong>
        <span class="muted">{fmtTime(s.last_run.started_at)} · {fmtDuration(s.last_run.duration_s)}</span>
      {:else}<strong>Never</strong>{/if}
    </div>
    <div class="card stat">
      <span class="muted">Next scheduled run</span>
      {#if s.next_run}
        <strong>{fmtTime(s.next_run)}</strong>
        <span class="muted">{s.nightly_tags} tag{s.nightly_tags === 1 ? '' : 's'} set to nightly</span>
      {:else}
        <strong>None</strong>
        <span class="muted">Runs only when you start one. Turn on <a href="/tags">Nightly</a> for a tag to schedule it.</span>
      {/if}
    </div>
    <div class="card stat">
      <span class="muted">Pending suggestions</span>
      <strong class="big">{s.pending_total}</strong>
    </div>
    <div class="card stat">
      <span class="muted">New tags found</span>
      <strong class="big">{s.new_tags}</strong>
      {#if s.new_tags}<a href="/tags">Review tags</a>{/if}
    </div>
  </div>

  <h2>Tags</h2>
  <div class="card">
    {#if !s.tags.length}
      <p class="muted">No tracked tags. <a href="/tags">Track a tag</a> to get suggestions.</p>
    {:else}
      <div class="row runbar">
        <button class="primary" disabled={busy || !chosen.length} onclick={() => run(false, chosen.map((t) => t.id))}
          title="Score new photos for the ticked tags">Run selected{chosen.length ? ` (${chosen.length})` : ''}</button>
        <button disabled={busy || !chosen.length} onclick={() => run(true, chosen.map((t) => t.id))}
          title="Score all photos again for the ticked tags">Full rescan selected</button>
        <div class="spacer"></div>
        <button disabled={busy || !runnable.length} onclick={() => run(false, null)}
          title="Score new photos for every enabled tag">Run all</button>
      </div>
      <table>
        <thead><tr>
          <th class="chk"><input type="checkbox" aria-label="Select all tags" checked={allPicked} disabled={!runnable.length}
            onchange={(e) => (picked = new Set(e.currentTarget.checked ? runnable.map((t) => t.id) : []))} /></th>
          <th>Tag</th><th>Pending</th><th>Accept rate</th><th>Nightly</th><th></th>
        </tr></thead>
        <tbody>
          {#each s.tags as t}
            <tr class={{ dim: !isOk(t) }}>
              <td class="chk"><input type="checkbox" aria-label="Select {t.name}" disabled={!isOk(t)}
                checked={picked.has(t.id)} onchange={() => toggle(t.id)} /></td>
              <td>{t.name} {#if t.status === 'missing_in_immich'}<span class="pill failed">missing</span>{:else if !t.enabled}<span class="pill">disabled</span>{/if}</td>
              <td>{t.pending}</td>
              <td>{t.accept_rate == null ? '—' : `${Math.round(t.accept_rate * 100)}%`}</td>
              <td>{t.scheduled && isOk(t) ? 'Yes' : '—'}</td>
              <td class="right">{#if t.pending}<a href="/review?tag={t.id}"><button>Review</button></a>{/if}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
  </div>
{:else}
  <p class="muted">Loading…</p>
{/if}

<style>
  .head h1 { margin: 0; }
  .head { margin-bottom: 1rem; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 1rem; }
  .stat { display: flex; flex-direction: column; gap: .35rem; }
  .big { font-size: 1.8rem; font-weight: 600; }
  .right { text-align: right; }
  .dim { opacity: .6; }
  .chk { width: 2rem; }
  .runbar { margin-bottom: .5rem; }
</style>
