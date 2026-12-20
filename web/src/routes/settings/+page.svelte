<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';

  type Settings = { schedule_cron: string; show_suggested_in_immich: boolean; auto_track_min_photos: number | null;
    dry_run: boolean; env: { dry_run_forced: boolean; immich_url: string; immich_public_url: string; api_key_set: boolean } };
  type PW = { id: number; kind: string; tag_name: string | null; immich_tag_id: string; asset_id: string; created_at: string };
  type Preview = { valid: boolean; error: string | null; description: string | null; next: string[] };

  let st = $state<Settings | null>(null);
  let queue = $state<{ total: number; items: PW[] }>({ total: 0, items: [] });
  let cron = $state('');
  let preview = $state<Preview | null>(null);
  let autoOn = $state(false);
  let autoN = $state(20);
  let askQueue = $state(false); // Apply/Discard prompt when turning dry run off
  let busy = $state(false);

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
  </section>

  <section class="card">
    <h2>Dry run</h2>
    <label class="row">
      <input type="checkbox" checked={st.dry_run} disabled={busy || st.env.dry_run_forced}
        onchange={(e) => setDryRun(e.currentTarget.checked)} />
      Dry run: record decisions, but don't change anything in Immich
    </label>
    {#if st.env.dry_run_forced}
      <p class="muted small">Forced on by the <code>DRY_RUN</code> environment variable. Set <code>DRY_RUN=false</code> and restart to allow turning it off.</p>
    {/if}
    <p class="muted small">Immich: {st.env.immich_url} · API key {st.env.api_key_set ? 'set' : 'missing'}</p>
  </section>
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
  .modal { position: fixed; inset: 0; background: #0008; display: grid; place-items: center; z-index: 60; padding: 1rem; }
  .modal .card { max-width: 480px; }
</style>
