<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { SettingsForm } from '$lib/settings.svelte';
  import { refreshStatus, toast } from '$lib/stores.svelte';

  type Backups = { folder: string; keep: number; error: string | null; items: { name: string; bytes: number }[] };
  let b = $state.raw<Backups | null>(null);
  let busy = $state(false);
  const f = new SettingsForm(async () => { b = await api.get<Backups>('/api/backups'); });

  const size = (n: number) => (n < 1e6 ? `${Math.ceil(n / 1e3)} kB` : `${(n / 1e6).toFixed(1)} MB`);

  async function now() {
    busy = true;
    try {
      b = await api.post<Backups>('/api/backups');
      toast('Snapshot written');
    } catch (e: any) {
      toast(e.message, 'error');
      await f.load();
    } finally {
      busy = false;
      refreshStatus();
    }
  }

  onMount(f.load);
</script>

<a class="back" href="/settings">‹ Settings</a>
<h1>Snapshots and export</h1>
{#if b}
  <section class="card">
    <h2>Daily snapshots</h2>
    <p class="muted small">Copies of this app's own database: your decisions, settings and change history. Not your photos, and not Immich.
      They are in <code>{b.folder}</code>, on the same disk, so include that folder in your own backup.
      They hold the Immich API key and database passwords, so they can't be downloaded here.</p>
    {#if b.error}<p class="err">Today's snapshot failed: {b.error}</p>{/if}
    <label class="row"><span>Keep</span>
      <input type="number" min="0" max="365" value={b.keep} disabled={f.busy} onchange={(e) => f.save({ backup_keep: Number(e.currentTarget.value) })} />
      <span>days{b.keep ? '' : ' (off)'}</span></label>
    {#if b.items.length}
      <ul>{#each b.items as i (i.name)}<li><code>{i.name}</code> <span class="muted">{size(i.bytes)}</span></li>{/each}</ul>
    {:else}<p>None yet.</p>{/if}
    <button disabled={busy} onclick={now}>{busy ? 'Writing…' : 'Write one now'}</button>
  </section>
{/if}
<section class="card">
  <h2>Export</h2>
  <p class="muted small">For your records: no passwords or keys in these. Times are in UTC.</p>
  <p><a href="/api/export/changes.csv" download>Tag changes (CSV)</a><br /><span class="muted small">Every tag put on or taken off a photo by this app, when, by which action, and whether Immich did it</span></p>
  <p><a href="/api/export/decisions.csv" download>Decisions (CSV)</a><br /><span class="muted small">What Immich doesn't know: suggestions you accepted or rejected, “None” answers, tags you confirmed</span></p>
  <p><a href="/api/export/all.json" download>Both (JSON)</a></p>
</section>

<style>
  section { margin-bottom: 1rem; max-width: 48rem; }
  h2 { margin-top: 0; }
  input { width: 5rem; }
  ul { list-style: none; margin: .75rem 0; padding: 0; max-height: 40vh; overflow-y: auto; }
  li { padding: .3rem 0; }
  code { overflow-wrap: anywhere; }
</style>
