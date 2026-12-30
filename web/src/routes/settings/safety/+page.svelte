<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime } from '$lib/api';
  import { SettingsForm } from '$lib/settings.svelte';

  type PW = { id: number; kind: string; tag_name: string | null; immich_tag_id: string; asset_id: string; created_at: string; error_text: string | null };
  let queue = $state<{ total: number; items: PW[] }>({ total: 0, items: [] });
  let failed = $state<typeof queue>({ total: 0, items: [] });
  let askQueue = $state(false); // Apply/Discard prompt when turning dry run off
  const f = new SettingsForm(async () => {
    [queue, failed] = await Promise.all([api.get<typeof queue>('/api/pending-writes'), api.get<typeof queue>('/api/pending-writes?status=failed&limit=20')]);
  });

  function setDryRun(on: boolean) {
    if (!on && queue.total) askQueue = true;
    else f.save({ dry_run: on });
  }

  onMount(f.load);
</script>

<a class="back" href="/settings">‹ Settings</a>
{#if f.st}
  <section class="card">
    <h2>Dry run</h2>
    <label class="row">
      <input type="checkbox" checked={f.st.dry_run} disabled={f.busy || f.st.env.dry_run_forced}
        onchange={(e) => setDryRun(e.currentTarget.checked)} />
      <span>Dry run: record decisions, but don't change anything in Immich</span>
    </label>
    {#if f.st.env.dry_run_forced}
      <p class="muted small">Locked on by <code>DRY_RUN=true</code> in <code>.env</code>. Remove that line and run <code>docker compose up -d</code> to unlock this switch.</p>
    {/if}
  </section>
{/if}

{#if askQueue}
  <div class="modal" role="dialog" aria-label="Queued changes">
    <div class="card">
      <h2>Apply {queue.total} queued change{queue.total === 1 ? '' : 's'} to Immich?</h2>
      <p>These were recorded while dry run was on. Discarding keeps your decisions for training, but nothing is written to Immich.</p>
      <div class="row">
        <button class="primary" disabled={f.busy} onclick={() => { askQueue = false; f.save({ dry_run: false, queued_writes: 'apply' }); }}>Apply {queue.total}</button>
        <button disabled={f.busy} onclick={() => { askQueue = false; f.save({ dry_run: false, queued_writes: 'discard' }); }}>Discard them</button>
        <div class="spacer"></div>
        <button onclick={() => { askQueue = false; f.load(); }}>Cancel</button>
      </div>
    </div>
  </div>
{/if}

<h2 id="queue">Queued changes ({queue.total})</h2>
<div class="card scroll-x">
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

{#if failed.total}
  <h2 id="failed">Failed changes ({failed.total})</h2>
  <div class="card">
    <p class="muted">Immich refused these, so the photos weren't changed. They aren't retried by themselves; Sort asks about its photos again. A tag that was added and then disappeared is under <a href="/settings/lost">Lost tags</a>.</p>
    <ul class="fails">
      {#each failed.items as w}
        <li>{w.kind === 'tag_add' ? 'Add' : 'Remove'} <strong>{w.tag_name ?? w.immich_tag_id}</strong> <span class="muted">· {fmtTime(w.created_at)}</span><br />{w.error_text}</li>
      {/each}
    </ul>
    {#if failed.total > failed.items.length}<p class="muted">Showing the latest {failed.items.length}.</p>{/if}
  </div>
{/if}

<style>
  .fails { list-style: none; margin: 0; padding: 0; overflow-wrap: anywhere; }
  .fails li { padding: .5rem 0; border-top: 1px solid var(--border); }
  section h2 { margin-top: 0; }
  label.row { margin: .4rem 0; flex-wrap: nowrap; }
  input[type=checkbox] { flex: none; }
  .modal { position: fixed; inset: 0; background: #0008; display: grid; place-items: center; z-index: 60; padding: 1rem; }
  .modal .card { max-width: 480px; }
</style>
