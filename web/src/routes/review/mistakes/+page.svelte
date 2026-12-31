<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import Photo from '$lib/Photo.svelte';
  import ReviewTabs from '$lib/ReviewTabs.svelte';

  type Option = { id: string; name: string };
  type Category = { id: string; name: string; options: Option[] };
  type Found = { asset_id: string; thumb: string; immich_url: string; tag_id: string; top: string[] };
  type Item = Found & { category: Category };

  let items = $state<Item[]>([]); // the first one is on screen
  let left = $state(0);
  let checked = $state(0);
  let cats = $state<Option[] | null>(null);
  let err = $state('');
  let saving = $state(false);
  let remove = $state(false);
  let add = $state<string[]>([]);
  let extra = $state<string[]>([]); // chosen from the full list, shown next to the best guesses
  let last = $state<{ action: number; item: Item } | null>(null);
  let undoTimer: ReturnType<typeof setTimeout>;
  let gone = false;

  const cur = $derived(items[0]);
  const busy = $derived(!cats || checked < cats.length);
  const name = (it: Item, id: string) => it.category.options.find((o) => o.id === id)?.name ?? '';
  const others = $derived(cur ? cur.category.options.filter((o) => o.id !== cur.tag_id && !cur.top.includes(o.id) && !extra.includes(o.id)) : []);

  // Says what the button will do.
  const outcome = $derived.by(() => {
    if (!cur) return '';
    const now = name(cur, cur.tag_id);
    const added = add.map((t) => name(cur, t)).join(', ');
    if (remove) return added ? `Change ${now} to ${added}` : `Remove ${now}`;
    return added ? `Keep ${now}, add ${added}` : `Keep ${now}`;
  });

  // Nothing is chosen in advance.
  $effect(() => {
    void cur;
    remove = false;
    add = [];
    extra = [];
  });

  function toggle(t: string) {
    add = add.includes(t) ? add.filter((x) => x !== t) : [...add, t];
  }

  function pickOther(e: Event & { currentTarget: HTMLSelectElement }) {
    const t = e.currentTarget.value;
    e.currentTarget.value = '';
    if (!t) return;
    extra = [...extra, t];
    add = [...add, t];
  }

  async function load() {
    items = [];
    left = checked = 0;
    cats = null;
    err = '';
    try {
      cats = await api.get<Option[]>('/api/mistakes/categories');
      // One at a time: the first results show while the rest are being checked.
      for (const c of cats) {
        const r = await api.get<{ category: Category; total: number; items: Found[] }>(`/api/mistakes?category=${c.id}`);
        if (gone) return;
        items.push(...r.items.map((i) => ({ ...i, category: r.category })));
        left += r.total;
        checked++;
      }
      refreshStatus();
    } catch (e: any) {
      err = e.message;
    }
  }

  async function settle() {
    if (!cur || saving) return;
    saving = true;
    const item = cur;
    try {
      const r = await api.post<any>('/api/mistakes/settle', { category: item.category.id, asset_id: item.asset_id, tag_id: item.tag_id, remove, add });
      if (r.error) toast(`Not everything was changed. Immich said: ${r.error}`, 'error');
      items = items.filter((i) => i !== item);
      left--;
      last = { action: r.action_id, item };
      clearTimeout(undoTimer);
      undoTimer = setTimeout(() => (last = null), 29000); // the server allows 30 s
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  function skip() {
    if (saving) return;
    items = items.slice(1);
    left--;
  }

  async function undo() {
    if (!last || saving) return;
    const l = last;
    last = null;
    saving = true;
    try {
      await api.post('/api/sort/undo', { action_id: l.action });
      items = [l.item, ...items];
      left++;
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      saving = false;
    }
  }

  onMount(() => {
    load();
    return () => (gone = true);
  });
</script>

<div class="row top">
  <h1>Review</h1>
  <ReviewTabs on="mistakes" />
  <div class="spacer"></div>
  {#if last}<button onclick={undo} disabled={saving}>Undo</button>{/if}
</div>
<p class="muted small status" data-testid="found">
  {left} to check{#if busy && !err} · looking{cats ? ` (${checked} of ${cats.length} categories)` : ''}…{/if}
</p>

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={load}>Retry</button></div>
{:else if cur}
  <div class="checker">
    <div class="photo"><Photo thumb={cur.thumb} /></div>
    <div>
      <p class="say">Tagged <strong>{name(cur, cur.tag_id)}</strong> in {cur.category.name},<br />but looks more like <strong>{name(cur, cur.top[0])}</strong>.</p>
      <h2>Remove</h2>
      <div class="chips">
        <button class={['chip', 'off', { on: remove }]} aria-pressed={remove} aria-label="Remove {name(cur, cur.tag_id)}" disabled={saving}
          onclick={() => (remove = !remove)}>{remove ? '✕ ' : ''}{name(cur, cur.tag_id)}</button>
      </div>
      <h2>Add</h2>
      <div class="chips">
        {#each [...cur.top, ...extra] as t (t)}
          <button class={['chip', { on: add.includes(t) }]} aria-pressed={add.includes(t)} aria-label="Add {name(cur, t)}" disabled={saving}
            onclick={() => toggle(t)}>{add.includes(t) ? '✓ ' : ''}{name(cur, t)}</button>
        {/each}
        {#if others.length}
          <select aria-label="Add another tag" value="" disabled={saving} onchange={pickOther}>
            <option value="">Another…</option>
            {#each others as o (o.id)}<option value={o.id}>{o.name}</option>{/each}
          </select>
        {/if}
      </div>
      <p><a class="muted small" href={cur.immich_url} target="_blank" rel="noopener">Open in Immich</a></p>
    </div>
  </div>
  <div class="bar">
    <button onclick={skip} disabled={saving} title="Not sure. It's asked again next time.">Skip</button>
    <button class="primary" onclick={settle} disabled={saving} title={remove ? '' : `${name(cur, cur.tag_id)} is right. Won't be asked again.`}>{outcome}</button>
  </div>
  {#each items.slice(1, 3) as p (p.asset_id + p.tag_id)}<img hidden src="{p.thumb}?size=preview" alt="" />{/each}
{:else if busy}
  <p class="muted empty">Comparing each photo with the others in its category…</p>
{:else}
  <div class="card empty">
    {#if cats?.length}<p>{left > 0 ? `${left} more to check.` : 'No tags look wrong.'}</p><button onclick={load}>Check again</button>
    {:else}<p>Nothing to compare yet. This needs a category with two or more tags that have at least 3 photos each.</p>{/if}
  </div>
{/if}

<style>
  .top { margin-bottom: .4rem; }
  .top h1 { margin: 0; }
  .status { margin: 0 0 .5rem; }
  .empty { text-align: center; padding: 2rem; }
  .checker { display: grid; grid-template-columns: minmax(0, 3fr) minmax(280px, 2fr); gap: 1.25rem; padding-bottom: 5rem; }
  .photo { height: calc(100vh - 16rem); min-height: 240px; }
  .say { font-size: 1.1rem; line-height: 1.5; margin: 0; }
  h2 { font-size: 1rem; margin: 1rem 0 .4rem; }
  .chips { display: flex; flex-wrap: wrap; gap: .4rem; }
  .chip { min-height: 42px; padding: .35rem 1rem; touch-action: manipulation; overflow-wrap: anywhere; }
  .chip.on { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); font-weight: 600; }
  .chip.off.on { background: var(--bad); border-color: var(--bad); color: var(--card); text-decoration: line-through; }
  .bar {
    position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 3fr; gap: .6rem;
    padding: .75rem 1rem; background: var(--card); border-top: 1px solid var(--border);
  }
  .bar button { min-height: 52px; border-radius: 14px; padding: .3rem .6rem; font-weight: 600; line-height: 1.2; overflow-wrap: anywhere; }
  @media (max-width: 800px) {
    .checker { grid-template-columns: minmax(0, 1fr); gap: .75rem; }
    .photo { height: 38vh; min-height: 180px; }
    .bar { left: 0; bottom: var(--tabs); }
  }
</style>
