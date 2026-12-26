<script lang="ts">
  // The one list of tags whose photos the whole app leaves alone.
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { SettingsForm } from '$lib/settings.svelte';
  import { toast } from '$lib/stores.svelte';

  const f = new SettingsForm();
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

{#if f.st}
  <section class="card" id="skip">
    <h2>Skip photos with these tags</h2>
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
    <p class="muted small">Skipped photos are never suggested or sorted, and don't count in coverage, gaps or Mistakes. Child tags
      count too (skipping <em>Private</em> also skips <em>Private/Kids</em>). Pending suggestions for these photos are removed when
      you add a tag; taking one off this list re-checks older photos on the next run.</p>
  </section>
{/if}

<style>
  section { margin: 1rem 0; }
  h2 { margin-top: 0; }
  .small { font-size: .85rem; }
  .chips { flex-wrap: wrap; gap: .4rem; margin-bottom: .5rem; }
  .chip { display: inline-flex; align-items: center; gap: .25rem; background: var(--primary-soft); color: var(--primary);
    border-radius: 999px; padding: .15rem .3rem .15rem .7rem; font-size: .9rem; }
  .chip .x { border: none; background: none; color: inherit; padding: 0 .3rem; font-size: 1rem; line-height: 1; cursor: pointer; }
  .found { list-style: none; padding: 0; margin: .4rem 0; max-height: 14rem; overflow: auto; }
  .found li { display: flex; align-items: center; gap: .5rem; padding: .15rem 0; }
</style>
