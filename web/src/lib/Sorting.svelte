<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { toast } from '$lib/stores.svelte';

  type T = { id: string; name: string; photo_count: number; options: { id: string; name: string }[] };
  type Setup = { tag_id: string | null; category_ids: string[]; group: boolean; tags: T[] };

  let st = $state<Setup | null>(null);
  let err = $state('');
  let tagId = $state('');
  let cats = $state<string[]>([]);
  let group = $state(true);
  let q = $state('');
  let busy = $state(false);

  // The tag being sorted is never an option, so a parent with only that one drops out.
  const parents = $derived((st?.tags ?? [])
    .map((t) => ({ ...t, options: t.options.filter((o) => o.id !== tagId) }))
    .filter((t) => (t.options.length && t.id !== tagId) || cats.includes(t.id)));
  const shown = $derived(parents.filter((t) => t.name.toLowerCase().includes(q.trim().toLowerCase())));
  const changed = $derived(!!st && ((st.tag_id ?? '') !== tagId || st.category_ids.join() !== cats.join() || st.group !== group));

  function use(s: Setup) {
    st = s;
    tagId = s.tag_id ?? '';
    cats = [...s.category_ids];
    group = s.group;
  }

  async function save() {
    busy = true;
    try {
      use(await api.put<Setup>('/api/sort/setup', { tag_id: tagId || null, category_ids: cats, group }));
      toast('Saved');
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      busy = false;
    }
  }

  // Kept in list order, which is the order Sort asks in.
  function toggle(id: string) {
    const on = new Set(cats);
    on.has(id) ? on.delete(id) : on.add(id);
    cats = (st?.tags ?? []).filter((t) => on.has(t.id)).map((t) => t.id);
  }

  function preview(t: T): string {
    const n = t.options.length;
    return t.options.slice(0, 4).map((o) => o.name).join(', ') + (n > 4 ? ` +${n - 4}` : '');
  }

  onMount(async () => {
    try {
      use(await api.get<Setup>('/api/sort/setup'));
    } catch (e: any) {
      err = e.message;
    }
  });
</script>

<section class="card" id="sorting">
  <h2>Sorting</h2>
  <p class="muted small">The <a href="/sort">Sort</a> page goes through every photo of yours with one tag, and asks for one tag from each category.</p>
  {#if err}<p class="err">{err}</p>{/if}
  {#if st}
    <label class="field">Sort photos tagged
      <select bind:value={tagId} disabled={busy}>
        <option value="">Choose a tag…</option>
        {#each st.tags.filter((t) => !cats.includes(t.id)) as t (t.id)}<option value={t.id}>{t.name} ({t.photo_count})</option>{/each}
      </select>
    </label>
    <p class="muted small">Its child tags count too. This tag is never removed from a photo; the app remembers which are done.</p>

    <h3 id="cats-label">Categories {#if cats.length}<span class="muted small">{cats.length} selected</span>{/if}</h3>
    {#if parents.length > 8}<input type="search" placeholder="Search…" aria-label="Search categories" bind:value={q} />{/if}
    <div class="list" role="group" aria-labelledby="cats-label">
      {#each shown as t (t.id)}
        <label class="cat">
          <input type="checkbox" checked={cats.includes(t.id)} disabled={busy} onchange={() => toggle(t.id)} aria-label={t.name} />
          <span>{t.name}<br /><span class="muted small">{preview(t) || 'No tags to choose from'}</span></span>
        </label>
      {:else}<p class="muted small">{q ? 'No match' : 'No parent tags in Immich yet'}</p>{/each}
    </div>
    <p class="muted small">Each category offers only the tags directly under it. A tag that has tags of its own isn't offered; it's listed here as its own category.</p>
    <label class="cat"><input type="checkbox" bind:checked={group} disabled={busy} aria-label="Sort similar shots together" />
      <span>Sort similar shots together<br /><span class="muted small">Near-identical photos taken within 10 minutes of each other. You can leave any out.</span></span></label>
    <div class="row"><button class="primary" disabled={busy || !changed} onclick={save}>Save</button></div>
  {/if}
</section>

<style>
  section { margin-bottom: 1rem; }
  h2 { margin-top: 0; }
  h3 { font-size: 1rem; margin: 1rem 0 .4rem; }
  .small { font-size: .85rem; }
  .err { color: var(--bad); }
  .field { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
  select { max-width: 100%; }
  .list { max-height: 50vh; overflow: auto; margin: .4rem 0; }
  .cat { display: flex; align-items: center; gap: .75rem; min-height: 48px; padding: .3rem 0; overflow-wrap: anywhere; }
  .cat input { width: 20px; height: 20px; flex: none; }
</style>
