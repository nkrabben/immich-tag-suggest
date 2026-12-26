<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { toast } from '$lib/stores.svelte';

  type T = { id: string; name: string; photo_count: number; options: { id: string; name: string }[] };
  type Setup = { tag_id: string | null; category_ids: string[]; multi_ids: string[]; group: boolean; untag: boolean; tags: T[] };

  let st = $state<Setup | null>(null);
  let err = $state('');
  let tagId = $state('');
  let cats = $state<string[]>([]);
  let multi = $state<string[]>([]); // categories that take several tags
  let group = $state(true);
  let untag = $state(true);
  let q = $state('');
  let busy = $state(false);
  let open = $state(false);
  let drop = $state<HTMLElement>();

  // The tag being sorted is never an option, so a parent with only that one drops out.
  const parents = $derived((st?.tags ?? [])
    .map((t) => ({ ...t, options: t.options.filter((o) => o.id !== tagId) }))
    .filter((t) => (t.options.length && t.id !== tagId) || cats.includes(t.id)));
  const shown = $derived(parents.filter((t) => t.name.toLowerCase().includes(q.trim().toLowerCase())));
  const changed = $derived(!!st && ((st.tag_id ?? '') !== tagId || st.category_ids.join() !== cats.join() || st.group !== group || st.untag !== untag
    || cats.some((c) => st?.multi_ids.includes(c) !== multi.includes(c))));

  function use(s: Setup) {
    st = s;
    tagId = s.tag_id ?? '';
    cats = [...s.category_ids];
    multi = [...s.multi_ids];
    group = s.group;
    untag = s.untag;
  }

  async function save() {
    busy = true;
    try {
      use(await api.put<Setup>('/api/sort/setup', { tag_id: tagId || null, category_ids: cats, multi_ids: multi.filter((c) => cats.includes(c)), group, untag }));
      toast('Saved');
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      busy = false;
    }
  }

  const name = (id: string) => st?.tags.find((t) => t.id === id)?.name ?? '';

  // Ticking adds to the end of the order; unticking takes it out.
  function toggle(id: string) {
    cats = cats.includes(id) ? cats.filter((c) => c !== id) : [...cats, id];
  }

  function move(i: number, d: number) {
    const c = [...cats];
    [c[i], c[i + d]] = [c[i + d], c[i]];
    cats = c;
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

<svelte:window onpointerdown={(e) => { if (open && !drop?.contains(e.target as Node)) open = false; }}
  onkeydown={(e) => { if (e.key === 'Escape') open = false; }} />

<section class="card" id="sorting">
  <h2>Sorting</h2>
  <p class="muted small">The <a href="/sort">Sort</a> page goes through every photo of yours with one tag, and asks for a tag from each category.</p>
  {#if err}<p class="err">{err}</p>{/if}
  {#if st}
    <label class="field">Sort photos tagged
      <select bind:value={tagId} disabled={busy}>
        <option value="">Choose a tag…</option>
        {#each st.tags.filter((t) => !cats.includes(t.id)) as t (t.id)}<option value={t.id}>{t.name} ({t.photo_count})</option>{/each}
      </select>
    </label>
    <label class="cat"><input type="checkbox" bind:checked={untag} disabled={busy} aria-label="Remove this tag once a photo is sorted" />
      <span>Remove this tag once a photo is sorted<br /><span class="muted small">Only after all its new tags are in Immich. Undo puts it back. Photos with its child tags are sorted too, but keep those.</span></span></label>

    <h3>Categories, in the order you're asked</h3>
    {#if cats.length}
      <ol class="order">
        {#each cats as c, i (c)}
          <li>
            <span class="num">{i + 1}</span><div class="grow"><span class="name">{name(c)}</span>
              <label class="several muted small"><input type="checkbox" bind:group={multi} value={c} disabled={busy} aria-label="Several tags for {name(c)}" />Several tags</label></div>
            <button class="mini" aria-label="Move {name(c)} up" disabled={busy || i === 0} onclick={() => move(i, -1)}>↑</button>
            <button class="mini" aria-label="Move {name(c)} down" disabled={busy || i === cats.length - 1} onclick={() => move(i, 1)}>↓</button>
            <button class="mini" aria-label="Remove {name(c)}" disabled={busy} onclick={() => toggle(c)}>×</button>
          </li>
        {/each}
      </ol>
    {/if}
    <div class="drop" bind:this={drop}>
      <button class="opener" type="button" aria-expanded={open} disabled={busy} onclick={() => (open = !open)}>
        <span>{cats.length ? 'Add or remove categories' : 'Choose categories'}</span><span aria-hidden="true">{open ? '▴' : '▾'}</span></button>
      {#if open}
        <div class="menu">
          {#if parents.length > 8}<input type="search" placeholder="Search…" aria-label="Search categories" bind:value={q} />{/if}
          <div class="list" role="group" aria-label="Categories">
            {#each shown as t (t.id)}
              <label class="cat">
                <input type="checkbox" checked={cats.includes(t.id)} disabled={busy} onchange={() => toggle(t.id)} aria-label={t.name} />
                <span>{t.name}<br /><span class="muted small">{preview(t) || 'No tags to choose from'}</span></span>
              </label>
            {:else}<p class="muted small">{q ? 'No match' : 'No parent tags in Immich yet'}</p>{/each}
          </div>
          <button class="done" type="button" onclick={() => (open = false)}>Done</button>
        </div>
      {/if}
    </div>
    <p class="muted small">With <strong>Several tags</strong> on, you can pick more than one tag in that category for a photo.</p>
    <p class="muted small">Each category offers only the tags directly under it. A tag that has tags of its own isn't offered; it's its own category in the list.</p>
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
  .order { list-style: none; margin: 0 0 .6rem; padding: 0; max-width: 28rem; }
  .order li { display: flex; align-items: center; gap: .3rem; min-height: 48px; border-bottom: 1px solid var(--border); }
  .num { width: 1.4rem; color: var(--muted); font-variant-numeric: tabular-nums; }
  .grow { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .name { display: block; padding-top: .3rem; }
  .several { display: inline-flex; align-items: center; gap: .5rem; min-height: 36px; padding-right: .5rem; }
  .several input { width: 18px; height: 18px; }
  .mini { min-width: 42px; min-height: 42px; padding: 0; }
  .drop { max-width: 28rem; }
  .opener { width: 100%; display: flex; justify-content: space-between; min-height: 44px; align-items: center; border-radius: 10px; }
  .menu { margin-top: 4px; padding: .5rem .8rem; background: var(--card);
    border: 1px solid var(--border); border-radius: 12px; box-shadow: 0 6px 24px #0004; }
  .menu input[type=search] { width: 100%; }
  .list { max-height: 45vh; overflow: auto; margin: .3rem 0; }
  .done { width: 100%; min-height: 44px; color: var(--primary); }
  .cat { display: flex; align-items: center; gap: .75rem; min-height: 48px; padding: .3rem 0; overflow-wrap: anywhere; }
  .cat input { width: 20px; height: 20px; flex: none; }
</style>
