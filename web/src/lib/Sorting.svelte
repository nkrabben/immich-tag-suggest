<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { api } from '$lib/api';
  import { toast } from '$lib/stores.svelte';

  type T = { id: string; name: string; photo_count: number; parent: boolean };
  type Setup = { tag_id: string | null; category_ids: string[]; tags: T[] };

  let st = $state<Setup | null>(null);
  let err = $state('');
  let tagId = $state('');
  let cats = $state<string[]>([]);
  let busy = $state(false);
  let el = $state<HTMLElement>();

  const name = (id: string) => st?.tags.find((t) => t.id === id)?.name ?? '';
  const parents = $derived(st?.tags.filter((t) => t.parent && t.id !== tagId && !cats.includes(t.id)) ?? []);
  const changed = $derived(!!st && ((st.tag_id ?? '') !== tagId || st.category_ids.join() !== cats.join()));

  function use(s: Setup) {
    st = s;
    tagId = s.tag_id ?? '';
    cats = [...s.category_ids];
  }

  async function save() {
    busy = true;
    try {
      use(await api.put<Setup>('/api/sort/setup', { tag_id: tagId || null, category_ids: cats }));
      toast('Saved');
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      busy = false;
    }
  }

  function move(i: number, d: number) {
    const c = [...cats];
    [c[i], c[i + d]] = [c[i + d], c[i]];
    cats = c;
  }

  onMount(async () => {
    try {
      use(await api.get<Setup>('/api/sort/setup'));
    } catch (e: any) {
      err = e.message;
    }
    // This card loads after the page, too late for the browser's own jump to #sorting.
    await tick();
    if (location.hash === '#sorting') el?.scrollIntoView();
  });
</script>

<section class="card" id="sorting" bind:this={el}>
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

    <h3>Categories</h3>
    {#each cats as c, i (c)}
      <div class="cat">
        <span>{name(c)}</span>
        <div class="spacer"></div>
        <button class="mini" aria-label="Move {name(c)} up" disabled={busy || i === 0} onclick={() => move(i, -1)}>↑</button>
        <button class="mini" aria-label="Move {name(c)} down" disabled={busy || i === cats.length - 1} onclick={() => move(i, 1)}>↓</button>
        <button class="mini" aria-label="Remove {name(c)}" disabled={busy} onclick={() => (cats = cats.filter((x) => x !== c))}>×</button>
      </div>
    {:else}<p class="muted small">None yet</p>{/each}
    <select aria-label="Add a category" value="" disabled={busy || !parents.length}
      onchange={(e) => { if (e.currentTarget.value) cats = [...cats, e.currentTarget.value]; e.currentTarget.value = ''; }}>
      <option value="">{parents.length ? 'Add a category…' : 'No more parent tags'}</option>
      {#each parents as t (t.id)}<option value={t.id}>{t.name}</option>{/each}
    </select>
    <p class="muted small">Any tag with tags under it can be a category. With <em>Place/Beach</em> and <em>Place/Home</em>, <em>Place</em> is the category.</p>
    <div class="row"><button class="primary" disabled={busy || !changed} onclick={save}>Save</button></div>
  {/if}
</section>

<style>
  section { margin-bottom: 1rem; scroll-margin-top: 5rem; }
  h2 { margin-top: 0; }
  h3 { font-size: 1rem; margin: 1rem 0 .4rem; }
  .small { font-size: .85rem; }
  .err { color: var(--bad); }
  .field { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
  select { max-width: 100%; }
  .cat { display: flex; align-items: center; gap: .25rem; max-width: 420px; padding: .15rem 0; }
  .mini { min-width: 40px; min-height: 40px; padding: 0; }
</style>
