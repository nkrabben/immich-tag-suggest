<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime, type Tag } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';

  type Disc = { immich_tag_id: string; name: string; photo_count: number; first_seen_at: string };
  type ImmichTag = { immich_tag_id: string; name: string; photo_count: number; tracked: boolean };

  let tags = $state<Tag[]>([]);
  let discovered = $state<Disc[]>([]);
  let ignored = $state<Disc[]>([]);
  let showIgnored = $state(false);
  let q = $state('');
  let found = $state<ImmichTag[]>([]);
  let searching = $state(false);

  const active = $derived(tags.filter((t) => t.status === 'active'));
  const missing = $derived(tags.filter((t) => t.status === 'missing_in_immich'));

  async function load() {
    [tags, discovered, ignored] = await Promise.all([
      api.get<Tag[]>('/api/tags'),
      api.get<Disc[]>('/api/discovered-tags'),
      api.get<Disc[]>('/api/discovered-tags?status=ignored')
    ]);
  }

  async function act(fn: () => Promise<unknown>, ok?: string) {
    try {
      await fn();
      if (ok) toast(ok);
      await load();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    }
  }

  const patch = (t: Tag, body: Partial<Tag>) => act(() => api.patch(`/api/tags/${t.id}`, body));

  let timer: ReturnType<typeof setTimeout>;
  function search() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      searching = true;
      try {
        found = await api.get<ImmichTag[]>(`/api/immich-tags?q=${encodeURIComponent(q)}`);
      } catch (e: any) {
        toast(e.message, 'error');
      } finally {
        searching = false;
      }
    }, 250);
  }

  onMount(load);
</script>

<h1>Tags</h1>

<section class="card">
  <div class="row">
    <strong>Add tag</strong>
    <input type="search" placeholder="Search your Immich tags" bind:value={q} oninput={search} onfocus={search} />
    {#if searching}<span class="muted">…</span>{/if}
  </div>
  {#if found.length}
    <ul class="found">
      {#each found as f}
        <li class="row">
          <span>{f.name}</span><span class="muted">{f.photo_count} photos</span>
          <div class="spacer"></div>
          {#if f.tracked}<span class="muted">Tracked</span>
          {:else}<button onclick={() => act(() => api.post('/api/tags', { immich_tag_id: f.immich_tag_id }), `Tracking ${f.name}`).then(search)}>Track</button>{/if}
        </li>
      {/each}
    </ul>
  {/if}
</section>

{#if discovered.length}
  <h2>New tags found in Immich</h2>
  <div class="card">
    <table>
      <tbody>
        {#each discovered as d}
          <tr>
            <td>{d.name}</td><td class="muted">{d.photo_count} photos</td>
            <td class="right">
              <button class="primary" onclick={() => act(() => api.post(`/api/discovered-tags/${d.immich_tag_id}/track`), `Tracking ${d.name}`)}>Track</button>
              <button onclick={() => act(() => api.post(`/api/discovered-tags/${d.immich_tag_id}/ignore`))}>Ignore</button>
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{/if}

<h2>Tracked</h2>
{#if !active.length}<p class="muted">No tracked tags yet. Add one above.</p>{/if}
<div class="tags">
  {#each active as t (t.id)}
    <article class={["card", "tag", { disabled: !t.enabled }]}>
      <div class="row">
        <h3>{t.name}</h3>
        <div class="spacer"></div>
        <label class="row"><input type="checkbox" checked={t.enabled} onchange={(e) => patch(t, { enabled: e.currentTarget.checked })} /> Enabled</label>
      </div>
      <dl>
        <dt>Examples</dt><dd>{t.positive_count} positive · {t.negative_count} rejected</dd>
        <dt>Pending</dt><dd>{t.pending} {#if t.pending}<a href="/review?tag={t.id}">Review</a>{/if}</dd>
        <dt>Accept rate</dt><dd>{t.accept_rate == null ? '—' : `${Math.round(t.accept_rate * 100)}%`}</dd>
        <dt>Last trained</dt><dd>{fmtTime(t.last_trained_at)}</dd>
        <dt>CV recall</dt><dd>{t.last_run?.cv_recall == null ? '—' : `${Math.round(t.last_run.cv_recall * 100)}%`}
          {#if t.last_run?.method}<span class="muted">({t.last_run.method})</span>{/if}</dd>
      </dl>
      {#if t.last_run?.error_text}<p class="warn">{t.last_run.error_text}</p>{/if}
      <div class="controls">
        <label>Method
          <select value={t.method} onchange={(e) => patch(t, { method: e.currentTarget.value })}>
            <option value="auto">Auto</option><option value="centroid">Centroid</option><option value="logreg">Logistic regression</option>
          </select>
        </label>
        <label>Threshold
          <span class="row">
            <input type="checkbox" checked={t.threshold == null} title="Auto threshold"
              onchange={(e) => patch(t, { threshold: e.currentTarget.checked ? null : (t.last_run?.threshold_used ?? 0.5) })} /> Auto
            {#if t.threshold != null}
              <input type="range" min="0" max="1" step="0.01" value={t.threshold}
                onchange={(e) => patch(t, { threshold: Number(e.currentTarget.value) })} />
              <span class="num">{t.threshold.toFixed(2)}</span>
            {:else if t.last_run?.threshold_used != null}
              <span class="muted num">{t.last_run.threshold_used.toFixed(2)}</span>
            {/if}
          </span>
        </label>
        <label>Max per run
          <input type="number" min="1" max="5000" value={t.max_suggestions_per_run}
            onchange={(e) => patch(t, { max_suggestions_per_run: Number(e.currentTarget.value) })} />
        </label>
        <label class="row"><input type="checkbox" checked={t.include_descendants}
          onchange={(e) => patch(t, { include_descendants: e.currentTarget.checked })} /> Include child tags</label>
        <label class="row"><input type="checkbox" checked={t.scheduled}
          onchange={(e) => patch(t, { scheduled: e.currentTarget.checked })} /> Nightly (include in scheduled runs)</label>
      </div>
      <div class="row">
        <a href="/api/tags/{t.id}/matches.csv" download>Export matches (CSV)</a>
        <div class="spacer"></div>
        <button disabled={!t.enabled} title="Score new photos for this tag only"
          onclick={() => act(() => api.post('/api/runs', { tag_ids: [t.id] }), `Run started for ${t.name}`)}>Run</button>
        <button class="danger" onclick={() => confirm(`Stop tracking ${t.name}? Decisions are kept.`) && act(() => api.del(`/api/tags/${t.id}`))}>Stop tracking</button>
      </div>
    </article>
  {/each}
</div>

{#if missing.length}
  <h2>Missing in Immich</h2>
  <div class="card">
    <p class="muted">These tags were deleted in Immich. Their decisions are kept.</p>
    {#each missing as t}
      <div class="row"><span>{t.name}</span><div class="spacer"></div>
        <a href="/api/tags/{t.id}/matches.csv" download>Export matches</a>
        <button onclick={() => act(() => api.del(`/api/tags/${t.id}`))}>Remove</button></div>
    {/each}
  </div>
{/if}

{#if ignored.length}
  <h2><button class="link" onclick={() => (showIgnored = !showIgnored)}>{showIgnored ? '▾' : '▸'} Ignored ({ignored.length})</button></h2>
  {#if showIgnored}
    <div class="card">
      {#each ignored as d}
        <div class="row"><span>{d.name}</span><div class="spacer"></div>
          <button onclick={() => act(() => api.post(`/api/discovered-tags/${d.immich_tag_id}/track`), `Tracking ${d.name}`)}>Track</button></div>
      {/each}
    </div>
  {/if}
{/if}

<style>
  input[type=search] { flex: 1; min-width: 200px; }
  .found { list-style: none; padding: 0; margin: .75rem 0 0; max-height: 300px; overflow: auto; }
  .found li { padding: .35rem 0; border-bottom: 1px solid var(--border); }
  .right { text-align: right; }
  .tags { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 1rem; }
  .tag h3 { margin: 0; font-size: 1.05rem; }
  .tag.disabled { opacity: .65; }
  dl { display: grid; grid-template-columns: auto 1fr; gap: .2rem .8rem; font-size: .9rem; margin: .75rem 0; }
  dt { color: var(--muted); }
  dd { margin: 0; }
  .controls { display: grid; gap: .6rem; margin-bottom: .75rem; font-size: .9rem; }
  .controls label { display: flex; justify-content: space-between; align-items: center; gap: .5rem; }
  .controls input[type=number] { width: 6rem; }
  .num { font-variant-numeric: tabular-nums; min-width: 2.5rem; }
  .warn { color: var(--warn); font-size: .9rem; }
  .link { border: none; background: none; padding: 0; font-weight: 600; }
</style>
