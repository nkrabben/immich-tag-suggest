<script lang="ts">
  import { page } from '$app/state';
  import { api, fmtDuration, fmtTime, type Run } from '$lib/api';

  type Stat = { tracked_tag_id: number; name: string | null; method: string | null; positives: number; negatives: number;
    scored: number; suggested: number; threshold_used: number | null; cv_recall: number | null; duration_ms: number; full_pass: boolean; capped: boolean; error_text: string | null };
  let run = $state<(Run & { tag_names: string[] | null; tags: Stat[] }) | null>(null);
  let err = $state('');

  $effect(() => {
    api.get<Run & { tag_names: string[] | null; tags: Stat[] }>(`/api/runs/${page.params.id}`).then((r) => (run = r), (e) => (err = e.message));
  });
  const pct = (v: number | null) => (v == null ? '—' : `${Math.round(v * 100)}%`);
</script>

<p><a href="/runs">← Runs</a></p>
{#if err}<p class="muted">{err}</p>{/if}
{#if run}
  <h1>Run #{run.id} <span class="pill {run.status}">{run.status}</span></h1>
  <div class="card meta">
    <div><span class="muted">Started</span> {fmtTime(run.started_at)}</div>
    <div><span class="muted">Duration</span> {fmtDuration(run.duration_s)}</div>
    <div><span class="muted">Trigger</span> {run.trigger}{run.full ? ' (full)' : ''}</div>
    <div><span class="muted">Tags</span> {run.tag_names?.join(', ') ?? 'All enabled'}</div>
    <div><span class="muted">Scanned</span> {run.assets_scanned}</div>
    <div><span class="muted">Suggested</span> {run.suggestions_created}</div>
    <div><span class="muted">Immich</span> {run.immich_version ?? '—'} · CLIP {run.clip_dim ?? '?'}-d</div>
  </div>
  {#if run.error_text}<pre class="card error">{run.error_text}</pre>{/if}
  <h2>Per tag</h2>
  <div class="card">
    <table>
      <thead><tr><th>Tag</th><th>Method</th><th>Positives</th><th>Negatives</th><th>Scored</th><th>Suggested</th><th>Threshold</th><th>CV recall</th><th>Time</th></tr></thead>
      <tbody>
        {#each run.tags as t}
          <tr>
            <td>{t.name ?? `#${t.tracked_tag_id}`}{#if t.error_text}<div class="warn">{t.error_text}</div>{/if}</td>
            <td>{t.method === 'centroid' ? 'Average look' : t.method === 'logreg' ? 'Learned boundary' : '—'}</td><td>{t.positives}</td><td>{t.negatives}</td><td>{t.scored}{#if t.full_pass}<div class="muted">all photos</div>{/if}</td>
            <td>{t.suggested}{#if t.capped}<div class="muted">cap reached; rest next run</div>{/if}</td>
            <td>{t.threshold_used?.toFixed(3) ?? '—'}</td><td>{pct(t.cv_recall)}</td><td>{(t.duration_ms / 1000).toFixed(1)} s</td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{/if}

<style>
  .meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: .5rem 1rem; }
  .meta .muted { display: block; font-size: .8rem; }
  .error { color: var(--bad); white-space: pre-wrap; overflow: auto; font-size: .85rem; }
  .warn { color: var(--warn); font-size: .85rem; }
  .card:has(table) { overflow-x: auto; }
</style>
