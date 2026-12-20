<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtDuration, fmtTime } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';

  const s = $derived(app.status);
  let starting = $state(false);

  async function run(full: boolean, tag?: { id: number; name: string }) {
    starting = true;
    try {
      await api.post('/api/runs', { full, tag_id: tag?.id ?? null });
      toast(tag ? `Run started for ${tag.name}` : full ? 'Full rescan started' : 'Run started for all tags');
    } catch (e: any) {
      toast(e.status === 409 ? 'A run is already in progress' : e.message, 'error');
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
  <div class="spacer"></div>
  <button class="primary" disabled={starting || !!s?.running_run_id} onclick={() => run(false)} title="Score new photos for every enabled tag">Run now</button>
  <button disabled={starting || !!s?.running_run_id} onclick={() => run(true)}>Full rescan</button>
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
      <span class="muted">Next run</span>
      <strong>{s.next_run ? fmtTime(s.next_run) : 'Not scheduled'}</strong>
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
      <table>
        <thead><tr><th>Tag</th><th>Pending</th><th>Accept rate</th><th></th></tr></thead>
        <tbody>
          {#each s.tags as t}
            <tr class={{ dim: !t.enabled || t.status !== 'active' }}>
              <td>{t.name} {#if t.status === 'missing_in_immich'}<span class="pill failed">missing</span>{/if}</td>
              <td>{t.pending}</td>
              <td>{t.accept_rate == null ? '—' : `${Math.round(t.accept_rate * 100)}%`}</td>
              <td class="right">
                {#if t.enabled && t.status === 'active'}
                  <button disabled={starting || !!s.running_run_id} onclick={() => run(false, t)} title="Run this tag only">Run</button>
                {/if}
                {#if t.pending}<a href="/review?tag={t.id}"><button>Review</button></a>{/if}
              </td>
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
</style>
