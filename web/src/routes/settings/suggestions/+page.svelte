<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { SettingsForm } from '$lib/settings.svelte';
  import { toast } from '$lib/stores.svelte';

  let autoOn = $state(false);
  let autoN = $state(20);
  const f = new SettingsForm((s) => {
    autoOn = s.auto_track_min_photos != null;
    autoN = s.auto_track_min_photos ?? 20;
  });
  // Exclude-tag picker
  let exQ = $state('');
  let exFound = $state<{ immich_tag_id: string; name: string; photo_count: number }[]>([]);
  let exTimer: ReturnType<typeof setTimeout>;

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
    f.save({ exclude_tag_ids: ids });
  }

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

    <h3>Never suggest photos with these tags</h3>
    <div class="row chips">
      {#each f.st.exclude_tags as t (t.id)}
        <span class="chip">{t.name}
          <button class="x" aria-label="Remove {t.name}" disabled={f.busy}
            onclick={() => setExcluded(f.st!.exclude_tags.filter((x) => x.id !== t.id).map((x) => x.id))}>×</button>
        </span>
      {:else}<span class="muted small">None</span>{/each}
    </div>
    <input type="search" placeholder="Add a tag…" bind:value={exQ} oninput={exSearch} disabled={f.busy} aria-label="Add excluded tag" />
    {#if exFound.length}
      <ul class="found">
        {#each exFound.filter((x) => !f.st!.exclude_tags.some((e) => e.id === x.immich_tag_id)) as t (t.immich_tag_id)}
          <li><button onclick={() => setExcluded([...f.st!.exclude_tags.map((x) => x.id), t.immich_tag_id])}>{t.name}</button>
            <span class="muted small">{t.photo_count} photos</span></li>
        {/each}
      </ul>
    {/if}
    <p class="muted small">Applies to every tracked tag, and child tags count too (excluding <em>Private</em> also
      excludes <em>Private/Kids</em>). Pending suggestions for these photos are removed when you save. Removing a tag
      from this list re-checks older photos on the next run.</p>
  </section>
{/if}

<style>
  section h2 { margin-top: 0; }
  label.row { margin: .4rem 0; flex-wrap: nowrap; }
  input[type=checkbox] { flex: none; }
  input[type=number] { width: 5rem; }
  h3 { font-size: 1rem; margin: 1rem 0 .4rem; }
  .chips { flex-wrap: wrap; gap: .4rem; margin-bottom: .5rem; }
  .chip { display: inline-flex; align-items: center; gap: .25rem; background: var(--primary-soft); color: var(--primary);
    border-radius: 999px; padding: .15rem .3rem .15rem .7rem; font-size: .9rem; }
  .chip .x { border: none; background: none; color: inherit; padding: 0 .3rem; font-size: 1rem; line-height: 1; cursor: pointer; }
  .found { list-style: none; padding: 0; margin: .4rem 0; max-height: 14rem; overflow: auto; }
  .found li { display: flex; align-items: center; gap: .5rem; padding: .15rem 0; }
</style>
