<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import Connection from '$lib/Connection.svelte';
  import Servers from '$lib/Servers.svelte';
  import Sorting from '$lib/Sorting.svelte';

  type Settings = { schedule_cron: string; timezone: string | null; show_suggested_in_immich: boolean; auto_track_min_photos: number | null;
    dry_run: boolean; exclude_tags: { id: string; name: string }[]; env: { dry_run_forced: boolean; immich_url: string; immich_public_url: string; api_key_set: boolean } };
  type PW = { id: number; kind: string; tag_name: string | null; immich_tag_id: string; asset_id: string; created_at: string };
  type Preview = { valid: boolean; error: string | null; description: string | null; next: string[] };

  let st = $state<Settings | null>(null);
  let queue = $state<{ total: number; items: PW[] }>({ total: 0, items: [] });
  let cron = $state('');
  let preview = $state<Preview | null>(null);
  let autoOn = $state(false);
  let autoN = $state(20);
  const zones = Intl.supportedValuesOf?.('timeZone') ?? [];
  let askQueue = $state(false); // Apply/Discard prompt when turning dry run off
  let busy = $state(false);
  // Exclude-tag picker
  let exQ = $state('');
  let exFound = $state<{ immich_tag_id: string; name: string; photo_count: number }[]>([]);
  let exTimer: ReturnType<typeof setTimeout>;

  async function load() {
    [st, queue] = await Promise.all([api.get<Settings>('/api/settings'), api.get<typeof queue>('/api/pending-writes')]);
    cron = st.schedule_cron;
    autoOn = st.auto_track_min_photos != null;
    autoN = st.auto_track_min_photos ?? 20;
    loadPreview();
  }

  let timer: ReturnType<typeof setTimeout>;
  function loadPreview() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      preview = await api.get<Preview>(`/api/settings/cron-preview?expr=${encodeURIComponent(cron)}`);
    }, 200);
  }

  async function save(body: Record<string, unknown>, ok = 'Saved') {
    busy = true;
    try {
      const r = await api.put<any>('/api/settings', body);
      if (r.applied) toast(`Applied ${r.applied.applied} change(s)${r.applied.failed ? `, ${r.applied.failed} failed` : ''}`);
      else if (r.discarded != null) toast(`Discarded ${r.discarded} queued change(s)`);
      else if (r.expired) toast(`Saved · ${r.expired} pending suggestion${r.expired === 1 ? '' : 's'} removed`);
      else toast(ok);
      await load();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
      await load();
    } finally {
      busy = false;
    }
  }

  function exSearch() {
    clearTimeout(exTimer);
    exTimer = setTimeout(async () => {
      try {
        exFound = exQ.trim() ? await api.get<typeof exFound>(`/api/immich-tags?q=${encodeURIComponent(exQ.trim())}`) : [];
      } catch (e: any) {
        toast(e.message, 'error');
      }
    }, 200);
  }

  function setExcluded(ids: string[]) {
    exQ = '';
    exFound = [];
    save({ exclude_tag_ids: ids });
  }

  function setDryRun(on: boolean) {
    if (!on && queue.total) askQueue = true;
    else save({ dry_run: on });
  }

  onMount(load);
</script>

<h1>Settings</h1>
{#if st}
  <section class="card">
    <h2>Schedule</h2>
    <p class="muted small">Scheduled runs only cover tags with <strong>Nightly</strong> turned on (on the <a href="/tags">Tags</a> page).
      With none, nothing runs on its own.</p>
    <div class="row">
      <input type="text" class="cron" bind:value={cron} oninput={loadPreview} aria-label="Cron expression" spellcheck="false" />
      <button class="primary" disabled={busy || !preview?.valid || cron === st.schedule_cron} onclick={() => save({ schedule_cron: cron })}>Save</button>
    </div>
    {#if preview}
      {#if preview.valid}
        <p><strong>{preview.description}</strong>
          <span class="muted">· next: {preview.next.map((t) => fmtTime(t)).join(', ')}</span></p>
      {:else}<p class="err">{preview.error}</p>{/if}
    {/if}
    <label class="row">Timezone
      <select value={st.timezone ?? ''} disabled={busy} onchange={(e) => save({ timezone: e.currentTarget.value || null })}>
        <option value="">Server default (TZ)</option>
        {#if st.timezone && !zones.includes(st.timezone)}<option>{st.timezone}</option>{/if}
        {#each zones as z}<option>{z}</option>{/each}
      </select>
    </label>
    <p class="muted small">Cron format: minute hour day-of-month month day-of-week. Example: <code>0 3 * * *</code> runs every day at 3 AM.</p>
  </section>

  <section class="card">
    <h2>Suggestions</h2>
    <label class="row">
      <input type="checkbox" checked={st.show_suggested_in_immich} disabled={busy}
        onchange={(e) => save({ show_suggested_in_immich: e.currentTarget.checked })} />
      Show pending suggestions in Immich as <em>Tag/suggested</em>
    </label>
    <p class="muted small">Off by default: Immich writes tags into XMP sidecar files, so these tags would also end up in
      sidecars and exports. Turning this on only affects suggestions made from then on.</p>
    <label class="row">
      <input type="checkbox" bind:checked={autoOn} disabled={busy}
        onchange={() => save({ auto_track_min_photos: autoOn ? autoN : null })} />
      Automatically track new Immich tags with at least
      <input type="number" min="1" bind:value={autoN} disabled={!autoOn || busy}
        onchange={() => save({ auto_track_min_photos: autoN })} /> photos
    </label>

    <h3>Never suggest photos with these tags</h3>
    <div class="row chips">
      {#each st.exclude_tags as t (t.id)}
        <span class="chip">{t.name}
          <button class="x" aria-label="Remove {t.name}" disabled={busy}
            onclick={() => setExcluded(st!.exclude_tags.filter((x) => x.id !== t.id).map((x) => x.id))}>×</button>
        </span>
      {:else}<span class="muted small">None</span>{/each}
    </div>
    <input type="search" placeholder="Add a tag…" bind:value={exQ} oninput={exSearch} disabled={busy} aria-label="Add excluded tag" />
    {#if exFound.length}
      <ul class="found">
        {#each exFound.filter((f) => !st!.exclude_tags.some((x) => x.id === f.immich_tag_id)) as f (f.immich_tag_id)}
          <li><button onclick={() => setExcluded([...st!.exclude_tags.map((x) => x.id), f.immich_tag_id])}>{f.name}</button>
            <span class="muted small">{f.photo_count} photos</span></li>
        {/each}
      </ul>
    {/if}
    <p class="muted small">Applies to every tracked tag, and child tags count too (excluding <em>Private</em> also
      excludes <em>Private/Kids</em>). Pending suggestions for these photos are removed when you save. Removing a tag
      from this list re-checks older photos on the next run.</p>
  </section>

  <section class="card">
    <h2>Dry run</h2>
    <label class="row">
      <input type="checkbox" checked={st.dry_run} disabled={busy || st.env.dry_run_forced}
        onchange={(e) => setDryRun(e.currentTarget.checked)} />
      Dry run: record decisions, but don't change anything in Immich
    </label>
    {#if st.env.dry_run_forced}
      <p class="muted small">Locked on by <code>DRY_RUN=true</code> in <code>.env</code>. Remove that line and run <code>docker compose up -d</code> to unlock this switch.</p>
    {/if}
  </section>

  <Sorting />
  <Connection />
  <Servers />
{/if}

{#if askQueue}
  <div class="modal" role="dialog" aria-label="Queued changes">
    <div class="card">
      <h2>Apply {queue.total} queued change{queue.total === 1 ? '' : 's'} to Immich?</h2>
      <p>These were recorded while dry run was on. Discarding keeps your decisions for training, but nothing is written to Immich.</p>
      <div class="row">
        <button class="primary" disabled={busy} onclick={() => { askQueue = false; save({ dry_run: false, queued_writes: 'apply' }); }}>Apply {queue.total}</button>
        <button disabled={busy} onclick={() => { askQueue = false; save({ dry_run: false, queued_writes: 'discard' }); }}>Discard them</button>
        <div class="spacer"></div>
        <button onclick={() => { askQueue = false; load(); }}>Cancel</button>
      </div>
    </div>
  </div>
{/if}

<h2 id="queue">Queued changes ({queue.total})</h2>
<div class="card">
  {#if !queue.total}<p class="muted">Nothing queued.</p>{:else}
    <p class="muted">These would be sent to Immich when dry run is turned off. Nothing has been written.</p>
    <table>
      <thead><tr><th>When</th><th>Change</th><th>Tag</th><th>Asset</th></tr></thead>
      <tbody>
        {#each queue.items as w}
          <tr><td>{fmtTime(w.created_at)}</td><td>{w.kind === 'tag_add' ? 'Add tag' : 'Remove tag'}</td>
            <td>{w.tag_name ?? w.immich_tag_id}</td><td><code>{w.asset_id.slice(0, 8)}…</code></td></tr>
        {/each}
      </tbody>
    </table>
    {#if queue.total > queue.items.length}<p class="muted">Showing the latest {queue.items.length}.</p>{/if}
  {/if}
</div>

<style>
  section { margin-bottom: 1rem; }
  section h2 { margin-top: 0; }
  .cron { font-family: ui-monospace, monospace; width: 14rem; }
  .small { font-size: .85rem; }
  .err { color: var(--bad); }
  label.row { margin: .4rem 0; }
  input[type=number] { width: 5rem; }
  h3 { font-size: 1rem; margin: 1rem 0 .4rem; }
  .chips { flex-wrap: wrap; gap: .4rem; margin-bottom: .5rem; }
  .chip { display: inline-flex; align-items: center; gap: .25rem; background: var(--primary-soft); color: var(--primary);
    border-radius: 999px; padding: .15rem .3rem .15rem .7rem; font-size: .9rem; }
  .chip .x { border: none; background: none; color: inherit; padding: 0 .3rem; font-size: 1rem; line-height: 1; cursor: pointer; }
  .found { list-style: none; padding: 0; margin: .4rem 0; max-height: 14rem; overflow: auto; }
  .found li { display: flex; align-items: center; gap: .5rem; padding: .15rem 0; }
  .modal { position: fixed; inset: 0; background: #0008; display: grid; place-items: center; z-index: 60; padding: 1rem; }
  .modal .card { max-width: 480px; }
</style>
