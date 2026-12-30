<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtDuration, fmtTime } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';

  type Sort = { configured: boolean; tag?: string | null; left?: number; problem?: string | null };
  const s = $derived(app.status);
  let sort = $state<Sort | null>(null);
  let sortErr = $state('');
  let starting = $state(false);
  const busy = $derived(starting || !!s?.running_run_id);
  const runnable = $derived(s?.tags.some((t) => t.enabled && t.status === 'active'));
  const jobs = $derived((sort?.left ?? 0) + (s?.pending_total ?? 0) + (s?.mistakes ?? 0) + (s?.similar ?? 0) + (s?.dry_run.queued ?? 0));

  async function run() {
    starting = true;
    try {
      await api.post('/api/runs', { full: false, tag_ids: null });
      toast('Looking for matches');
    } catch (e: any) {
      toast(e.status === 409 && e.message.includes('progress') ? 'A run is already in progress' : e.message, 'error');
    } finally {
      starting = false;
      refreshStatus();
    }
  }

  // Poll faster while a run is going so the page updates when it ends.
  onMount(() => {
    refreshStatus();
    api.get<Sort>('/api/sort/left').then((r) => (sort = r), (e) => (sortErr = e.message));
    const t = setInterval(() => app.status?.running_run_id && refreshStatus(), 2000);
    return () => clearInterval(t);
  });
</script>

<h1>{s && sort && !jobs ? 'All caught up' : 'To do'}</h1>
{#if s}
  <div class="card links" data-testid="jobs">
    {#if sortErr || sort?.problem}
      <a href="/settings/sorting"><span>Sort<br /><span class="err small">{sortErr || sort?.problem}</span></span></a>
    {:else if sort && !sort.configured}
      <a href="/settings/sorting"><span>Set up sorting<br /><span class="muted small">Give every new photo one tag per category</span></span></a>
    {:else}
      <a href="/sort"><span>Sort {sort?.tag ?? 'photos'}<br /><span class="muted small">Photos missing a tag in a category</span></span><b>{sort?.left?.toLocaleString() ?? '…'}</b></a>
    {/if}
    <a href="/review"><span>Review matches<br /><span class="muted small">{s.tags.length ? 'Photos that may belong to your tracked tags' : 'Track a tag first, on the Tags page'}</span></span><b>{s.pending_total.toLocaleString()}</b></a>
    <a href="/review/mistakes"><span>Check for mistakes<br /><span class="muted small">Photos whose tag looks wrong</span></span>{#if s.mistakes !== null}<b>{s.mistakes.toLocaleString()}</b>{/if}</a>
    <a href="/tags/copy?view=similar"><span>Compare similar shots<br /><span class="muted small">Near-identical photos with different tags</span></span>{#if s.similar !== null}<b>{s.similar.toLocaleString()}</b>{/if}</a>
    {#if s.dry_run.queued}
      <a href="/settings/safety"><span>Apply queued changes<br /><span class="muted small">Held back by dry run</span></span><b>{s.dry_run.queued.toLocaleString()}</b></a>
    {/if}
  </div>

  <h2>Runs</h2>
  <div class="card">
    <div class="row">
      <span>
        {#if s.running_run_id}<span class="pill running">running</span> <a href="/runs/{s.running_run_id}">Run #{s.running_run_id}</a>
        {:else if s.last_run}Last: <a href="/runs/{s.last_run.id}"><span class="pill {s.last_run.status}">{s.last_run.status}</span></a>
          <span class="muted">{fmtTime(s.last_run.started_at)} · {fmtDuration(s.last_run.duration_s)}</span>
        {:else}No runs yet{/if}
      </span>
      <div class="spacer"></div>
      <button disabled={busy || !runnable} onclick={run} title="Look for new matches for every tracked tag">Run now</button>
    </div>
    <p class="muted small">
      {#if s.next_run}Next: {fmtTime(s.next_run)}, for {s.nightly_tags} nightly tag{s.nightly_tags === 1 ? '' : 's'}.
      {:else}Runs only when you start one. Turn on Nightly for a tag, on the <a href="/tags">Tags</a> page, to schedule it.{/if}
      <a href="/runs">All runs</a>
    </p>
  </div>
{:else}
  <p class="muted">Loading…</p>
{/if}

<style>
  p { margin: .75rem 0 0; }
</style>
