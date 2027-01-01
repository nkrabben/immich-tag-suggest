<script lang="ts">
  import { page } from '$app/state';
  import { api, fmtTime, type Tag, type TreeTag } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import HowMatching from '$lib/HowMatching.svelte';
  import Quality from '$lib/Quality.svelte';
  import MoveTag from '$lib/MoveTag.svelte';

  let tree = $state<TreeTag[] | null>(null);
  let err = $state('');
  const tag = $derived(tree?.find((t) => t.id === page.params.id));
  const t = $derived(tag?.tracked);
  const parent = $derived(tree?.find((x) => x.id === tag?.parent_id));
  const inside = $derived(tree?.filter((x) => x.parent_id === page.params.id) ?? []);
  type Cover = { total: number; missing: number; years: { year: string; total: number; missing: number }[] };
  let cover = $state<Cover | null>(null);
  // Something to choose from when sorting: a tag directly inside with no tags of its own.
  const canSort = $derived(inside.some((k) => !tree!.some((x) => x.parent_id === k.id)));
  $effect(() => {
    const id = page.params.id;
    cover = null;
    if (inside.length) api.get<Cover>(`/api/coverage/${id}`).then((c) => (cover = c), (e) => toast(e.message, 'error'));
  });
  const METHOD: Record<string, string> = { centroid: 'average look', logreg: 'learned boundary' };

  async function load() {
    try {
      tree = await api.get<TreeTag[]>('/api/tags/tree');
    } catch (e: any) {
      err = e.message;
    }
  }
  load();

  async function act(fn: () => Promise<unknown>, ok?: string) {
    try {
      await fn();
      if (ok) toast(ok);
    } catch (e: any) {
      toast(e.message, 'error');
    }
    await load();
    refreshStatus();
  }

  const patch = (t: Tag, body: Partial<Tag>) => act(() => api.patch(`/api/tags/${t.id}`, body));
  const run = (t: Tag, full: boolean) =>
    act(() => api.post('/api/runs', { full, tag_ids: [t.id] }), `${full ? 'Full rescan' : 'Run'} started for ${t.name}`);

  // Scores of the two strategies aren't comparable (similarity vs. confidence),
  // so a threshold set by hand for one is meaningless for the other.
  function setMethod(t: Tag, method: string) {
    if (t.threshold == null) return patch(t, { method });
    return act(() => api.patch(`/api/tags/${t.id}`, { method, threshold: null }), 'Threshold set back to auto: the two strategies score differently');
  }
</script>

<a class="back" href={parent ? `/tags/${parent.id}` : '/tags'}>‹ {parent?.name ?? 'Tags'}</a>
{#if err}<p class="err">{err}</p>
{:else if tree && !tag}<p class="muted">This tag no longer exists in Immich.</p>
{:else if tag}
  <h1>{tag.short}</h1>
  <p class="muted sub">{tag.photo_count.toLocaleString()} photo{tag.photo_count === 1 ? '' : 's'}
    {#if tag.photo_count || inside.length}· <a href="/tags/copy?tag={tag.id}">See them, or those without another tag</a>{/if}
    · <a href="/history?tag={tag.id}">Changes</a></p>

  {#if inside.length}
    <section>
      <h2>Photos without a {tag.short} tag</h2>
      {#if !cover}<p class="muted">Counting…</p>
      {:else if !cover.missing}<p class="muted">None. Every photo has one, or is marked None.</p>
      {:else}
        <div class="card links" data-testid="gaps">
          <svelte:element this={canSort ? 'a' : 'div'} href={canSort ? `/sort?category=${tag.id}` : undefined}><span>All years<br /><span class="muted small">{Math.floor((100 * (cover.total - cover.missing)) / cover.total)}% done</span></span><b>{cover.missing.toLocaleString()}</b></svelte:element>
          {#each cover.years.filter((y) => y.missing) as y (y.year)}
            <svelte:element this={canSort ? 'a' : 'div'} href={canSort ? `/sort?category=${tag.id}&year=${y.year}` : undefined}><span>{y.year}<br /><span class="muted small">of {y.total.toLocaleString()} photos</span></span><b>{y.missing.toLocaleString()}</b></svelte:element>
          {/each}
        </div>
        <p class="muted small">{canSort ? 'Tap a year to sort those photos.' : 'To sort them, open one of the tags inside.'}
          Any tag inside {tag.name} counts, at any depth, and so does None.</p>
      {/if}
    </section>
  {/if}
  {#if inside.length}
    <details class="card">
      <summary>{inside.length} tag{inside.length === 1 ? '' : 's'} inside</summary>
      {#each inside as k (k.id)}<a class="inside" href="/tags/{k.id}">{k.short} <span class="muted small">{k.photo_count.toLocaleString()}</span></a>{/each}
    </details>
  {/if}

  <section class="card">
    <h2>Find more photos</h2>
    {#if !t}
      <p class="muted">Track this tag to look for other photos that belong to it. You review every suggestion.
        {#if tag.photo_count < 3}It needs at least 3 photos to learn from.{/if}</p>
      <div class="row">
        <button class="primary" onclick={() => act(() => api.post('/api/tags', { immich_tag_id: tag.id }), `Tracking ${tag.name}`)}>Track</button>
        {#if tag.discovered === 'new'}
          <button onclick={() => act(() => api.post(`/api/discovered-tags/${tag.id}/ignore`))}>Never track automatically</button>
        {:else if tag.discovered === 'ignored'}<span class="muted small">Won't be tracked automatically</span>{/if}
      </div>
    {:else}
      <div class="row">
        {#if t.pending}<a href="/review?tag={t.id}"><button class="primary">Review {t.pending}</button></a>{/if}
        <button disabled={!t.enabled} title="Score photos this tag hasn't seen" onclick={() => run(t, false)}>Run</button>
        <button disabled={!t.enabled} title="Score every photo again" onclick={() => run(t, true)}>Full rescan</button>
      </div>
      {#if t.last_run?.error_text}<p class="warn">{t.last_run.error_text}</p>{/if}
      <div class="controls">
        <label><span>Enabled</span><input type="checkbox" checked={t.enabled} onchange={(e) => patch(t, { enabled: e.currentTarget.checked })} /></label>
        <label><span>Nightly<br /><span class="muted small">Include in scheduled runs</span></span>
          <input type="checkbox" aria-label="Nightly" checked={t.scheduled} onchange={(e) => patch(t, { scheduled: e.currentTarget.checked })} /></label>
        <label><span>Learn from child tags too</span>
          <input type="checkbox" checked={t.include_descendants} onchange={(e) => patch(t, { include_descendants: e.currentTarget.checked })} /></label>
        <label><span>Method</span>
          <select value={t.method} onchange={(e) => setMethod(t, e.currentTarget.value)}>
            <option value="auto">Auto</option><option value="centroid">Average look</option><option value="logreg">Learned boundary</option>
          </select>
        </label>
        <label><span>Automatic threshold
            {#if t.threshold == null && t.last_run?.threshold_used != null}<span class="muted num">{t.last_run.threshold_used.toFixed(3)}</span>{/if}</span>
          <input type="checkbox" checked={t.threshold == null}
            onchange={(e) => patch(t, { threshold: e.currentTarget.checked ? null : (t.last_run?.threshold_used ?? 0.5) })} /></label>
        {#if t.threshold != null}
          <label><span>Threshold <span class="num">{t.threshold.toFixed(3)}</span></span>
            <input type="range" min="0" max="1" step="0.005" value={t.threshold} onchange={(e) => patch(t, { threshold: Number(e.currentTarget.value) })} /></label>
        {/if}
        <label><span>Most suggestions per run</span>
          <input type="number" min="1" max="5000" value={t.max_suggestions_per_run}
            onchange={(e) => patch(t, { max_suggestions_per_run: Number(e.currentTarget.value) })} /></label>
      </div>
      <dl>
        <dt>Examples</dt><dd>{t.positive_count} positive · {t.negative_count} rejected</dd>
        <dt>Accept rate</dt><dd>{t.accept_rate == null ? '—' : `${Math.round(t.accept_rate * 100)}%`}</dd>
        <dt>Last trained</dt><dd>{fmtTime(t.last_trained_at)}</dd>
        <dt>Would find</dt><dd>{t.last_run?.cv_recall == null ? '—' : `${Math.round(t.last_run.cv_recall * 100)}% of photos already tagged`}
          {#if t.last_run?.method}<span class="muted">({METHOD[t.last_run.method] ?? t.last_run.method})</span>{/if}</dd>
      </dl>
      {#key `${t.id} ${t.method} ${t.threshold}`}<Quality tag={t} use={(threshold) => patch(t, { threshold })} />{/key}
      <div class="row">
        <a href="/api/tags/{t.id}/matches.csv" download>Export matches (CSV)</a>
        <div class="spacer"></div>
        <button class="danger" onclick={() => confirm(`Stop tracking ${t.name}? Decisions are kept.`) && act(() => api.del(`/api/tags/${t.id}`))}>Stop tracking</button>
      </div>
    {/if}
  </section>
  {#key tag.id}<MoveTag {tag} tags={tree!} reload={load} />{/key}
  {#if t}<HowMatching />{/if}
{:else}<p class="muted">Loading…</p>{/if}

<style>
  h1 { margin: 0; overflow-wrap: anywhere; }
  .sub { margin: .2rem 0 1rem; }
  section { margin-bottom: 1rem; max-width: 48rem; }
  h2 { margin-top: 0; }
  details { margin-bottom: 1rem; max-width: 48rem; }
  summary { cursor: pointer; font-weight: 500; }
  .inside { display: block; padding: .6rem 0; text-decoration: none; }
  .controls { margin: .75rem 0; }
  .controls label { display: flex; justify-content: space-between; align-items: center; gap: 1rem; min-height: 48px; border-bottom: 1px solid var(--border); }
  .controls input[type=checkbox] { width: 20px; height: 20px; flex: none; }
  .controls input[type=number] { width: 6rem; }
  .num { font-variant-numeric: tabular-nums; }
  dl { display: grid; grid-template-columns: auto 1fr; gap: .2rem .8rem; font-size: .9rem; }
  dt { color: var(--muted); }
  dd { margin: 0; }
  .warn { color: var(--warn); font-size: .9rem; }
</style>
