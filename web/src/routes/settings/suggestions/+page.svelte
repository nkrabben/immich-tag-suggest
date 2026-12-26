<script lang="ts">
  import { onMount } from 'svelte';
  import { SettingsForm } from '$lib/settings.svelte';
  import SkipTags from '$lib/SkipTags.svelte';

  let autoOn = $state(false);
  let autoN = $state(20);
  const f = new SettingsForm((s) => {
    autoOn = s.auto_track_min_photos != null;
    autoN = s.auto_track_min_photos ?? 20;
  });
  onMount(f.load);
</script>

<a class="back" href="/settings">‹ Settings</a>
{#if f.st}
  <section class="card">
    <h2>Suggestions</h2>
    <label class="row">
      <input type="checkbox" checked={f.st.show_suggested_in_immich} disabled={f.busy}
        onchange={(e) => f.save({ show_suggested_in_immich: e.currentTarget.checked })} />
      <span>Show pending suggestions in Immich as <em>Tag/suggested</em></span>
    </label>
    <p class="muted small">Off by default: Immich writes tags into XMP sidecar files, so these tags would also end up in
      sidecars and exports. Turning this on only affects suggestions made from then on.</p>
    <label class="row">
      <input type="checkbox" bind:checked={autoOn} disabled={f.busy}
        onchange={() => f.save({ auto_track_min_photos: autoOn ? autoN : null })} />
      <span>Automatically track new Immich tags with at least
      <input type="number" min="1" bind:value={autoN} disabled={!autoOn || f.busy}
        onchange={() => f.save({ auto_track_min_photos: autoN })} /> photos</span>
    </label>

  </section>
{/if}
<SkipTags />

<style>
  section h2 { margin-top: 0; }
  label.row { margin: .4rem 0; flex-wrap: nowrap; }
  input[type=checkbox] { flex: none; }
  input[type=number] { width: 5rem; }
</style>
