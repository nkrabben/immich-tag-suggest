<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime } from '$lib/api';

  type Settings = { schedule_cron: string; show_suggested_in_immich: boolean; auto_track_min_photos: number | null;
    dry_run: boolean; env: { dry_run_forced: boolean; immich_url: string; immich_public_url: string; api_key_set: boolean } };
  type PW = { id: number; kind: string; tag_name: string | null; immich_tag_id: string; asset_id: string; created_at: string };

  let st = $state<Settings | null>(null);
  let queue = $state<{ total: number; items: PW[] }>({ total: 0, items: [] });

  onMount(async () => {
    [st, queue] = await Promise.all([api.get<Settings>('/api/settings'), api.get<typeof queue>('/api/pending-writes')]);
  });
</script>

<h1>Settings</h1>
<p class="muted">Editing settings arrives with the scheduler (Phase 3). Current values:</p>
{#if st}
  <div class="card">
    <dl>
      <dt>Schedule</dt><dd><code>{st.schedule_cron}</code></dd>
      <dt>Show suggestions in Immich as <em>Tag/suggested</em></dt><dd>{st.show_suggested_in_immich ? 'On' : 'Off'}
        <span class="muted">(off by default: Immich writes tags to XMP sidecars, so the mirror would leak into them)</span></dd>
      <dt>Auto-track new tags</dt><dd>{st.auto_track_min_photos ? `with ≥ ${st.auto_track_min_photos} photos` : 'Off'}</dd>
      <dt>Dry run</dt><dd>{st.dry_run ? 'On' : 'Off'} {#if st.env.dry_run_forced}<span class="muted">(forced by the DRY_RUN environment variable)</span>{/if}</dd>
      <dt>Immich</dt><dd>{st.env.immich_url} · API key {st.env.api_key_set ? 'set' : 'missing'}</dd>
    </dl>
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
  dl { display: grid; grid-template-columns: minmax(180px, auto) 1fr; gap: .6rem 1rem; margin: 0; }
  dt { color: var(--muted); }
  dd { margin: 0; }
</style>
