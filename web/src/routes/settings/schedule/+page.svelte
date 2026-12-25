<script lang="ts">
  import { onMount } from 'svelte';
  import { api, fmtTime } from '$lib/api';
  import { SettingsForm } from '$lib/settings.svelte';

  type Preview = { valid: boolean; error: string | null; description: string | null; next: string[] };
  let cron = $state('');
  let preview = $state<Preview | null>(null);
  const zones = Intl.supportedValuesOf?.('timeZone') ?? [];
  const f = new SettingsForm((s) => {
    cron = s.schedule_cron;
    loadPreview();
  });

  let timer: ReturnType<typeof setTimeout>;
  function loadPreview() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      preview = await api.get<Preview>(`/api/settings/cron-preview?expr=${encodeURIComponent(cron)}`);
    }, 200);
  }

  onMount(f.load);
</script>

<a class="back" href="/settings">‹ Settings</a>
{#if f.st}
  <section class="card">
    <h2>Schedule</h2>
    <p class="muted small">Scheduled runs only cover tags with <strong>Nightly</strong> turned on (on the <a href="/tags">Tags</a> page).
      With none, nothing runs on its own.</p>
    <div class="row">
      <input type="text" class="cron" bind:value={cron} oninput={loadPreview} aria-label="Cron expression" spellcheck="false" />
      <button class="primary" disabled={f.busy || !preview?.valid || cron === f.st.schedule_cron} onclick={() => f.save({ schedule_cron: cron })}>Save</button>
    </div>
    {#if preview}
      {#if preview.valid}
        <p><strong>{preview.description}</strong>
          <span class="muted">· next: {preview.next.map((t) => fmtTime(t)).join(', ')}</span></p>
      {:else}<p class="err">{preview.error}</p>{/if}
    {/if}
    <label class="row">Timezone
      <select value={f.st.timezone ?? ''} disabled={f.busy} onchange={(e) => f.save({ timezone: e.currentTarget.value || null })}>
        <option value="">Server default (TZ)</option>
        {#if f.st.timezone && !zones.includes(f.st.timezone)}<option>{f.st.timezone}</option>{/if}
        {#each zones as z}<option>{z}</option>{/each}
      </select>
    </label>
    <p class="muted small">Cron format: minute hour day-of-month month day-of-week. Example: <code>0 3 * * *</code> runs every day at 3 AM.</p>
  </section>
{/if}

<style>
  h2 { margin-top: 0; }
  .cron { font-family: ui-monospace, monospace; width: 14rem; }
</style>
