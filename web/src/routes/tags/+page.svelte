<script lang="ts">
  import { onMount } from 'svelte';
  import { api, type Tag, type TreeTag } from '$lib/api';
  import { refreshStatus, toast } from '$lib/stores.svelte';
  import HowMatching from '$lib/HowMatching.svelte';

  let tree = $state<TreeTag[]>([]);
  let missing = $state<Tag[]>([]);
  let loaded = $state(false);
  let err = $state('');
  let q = $state('');
  let view = $state<'all' | 'tracked' | 'empty'>('all');
  let open = $state(new Set<string>());
  // Loaded after the tree: counting takes a moment on a big library.
  let cover = $state<{ total: number; covered: Record<string, number> } | null>(null);
  const pct = (id: string) => (cover?.total && cover.covered[id] !== undefined ? Math.floor((100 * cover.covered[id]) / cover.total) : null);

  type Row = TreeTag & { depth: number; kids: number };
  const tracked = $derived(tree.filter((t) => t.tracked));
  const empty = $derived(tree.filter((t) => t.unused));
  const emptyInside = (id: string) => empty.filter((t) => t.parent_id === id).length;
  const rows = $derived.by((): Row[] => {
    const kids: Record<string, TreeTag[]> = {};
    for (const t of tree) (kids[t.parent_id ?? ''] ??= []).push(t);
    const flat = (ts: TreeTag[]) => ts.map((t) => ({ ...t, short: t.name, depth: 0, kids: 0 }));
    const want = q.trim().toLowerCase();
    if (want) return flat((view === 'tracked' ? tracked : view === 'empty' ? empty : tree).filter((t) => t.name.toLowerCase().includes(want)));
    if (view !== 'all') return flat(view === 'tracked' ? tracked : empty);
    const out: Row[] = [];
    const add = (t: TreeTag, depth: number) => {
      out.push({ ...t, depth, kids: kids[t.id]?.length ?? 0 });
      if (open.has(t.id)) kids[t.id]?.forEach((k) => add(k, depth + 1));
    };
    kids['']?.forEach((t) => add(t, 0));
    return out;
  });

  async function load() {
    try {
      const [a, b] = await Promise.all([api.get<TreeTag[]>('/api/tags/tree'), api.get<Tag[]>('/api/tags')]);
      tree = a;
      missing = b.filter((t) => t.status === 'missing_in_immich');
      loaded = true;
      cover = await api.get<NonNullable<typeof cover>>('/api/coverage');
    } catch (e: any) {
      err = e.message;
    }
  }

  async function act(fn: () => Promise<unknown>, ok?: string) {
    try {
      await fn();
      if (ok) toast(ok);
      await load();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    }
  }

  function toggle(id: string) {
    const s = new Set(open);
    s.has(id) ? s.delete(id) : s.add(id);
    open = s;
  }

  onMount(load);
</script>

<div class="row head"><h1>Tags</h1><div class="spacer"></div><a href="/tags/copy">Copy tags between photos</a></div>
<div class="tools">
  <input type="search" placeholder="Search tags" aria-label="Search tags" bind:value={q} />
  <div class="seg" role="group" aria-label="Show">
    <button class={{ on: view === 'all' }} aria-pressed={view === 'all'} onclick={() => (view = 'all')}>All</button>
    <button class={{ on: view === 'tracked' }} aria-pressed={view === 'tracked'} onclick={() => (view = 'tracked')}>Tracked {tracked.length}</button>
    <button class={{ on: view === 'empty' }} aria-pressed={view === 'empty'} onclick={() => (view = 'empty')}>Empty {empty.length}</button>
  </div>
</div>

{#if err}<p class="err">{err}</p>
{:else if !loaded}<p class="muted">Loading…</p>
{:else}
  {#if view === 'empty' && empty.length}
    <p class="muted small">Not on any photo, not even in the trash, and neither is any tag inside them. This app doesn't delete tags:
      open one in Immich to delete it there.</p>
  {/if}
  <ul class="card tree">
    {#each rows as t (t.id)}
      <li style="--d: {t.depth}">
        {#if t.kids}
          <button class="fold" aria-expanded={open.has(t.id)} aria-label="{open.has(t.id) ? 'Hide' : 'Show'} tags in {t.name}" onclick={() => toggle(t.id)}>{open.has(t.id) ? '▾' : '▸'}</button>
        {:else}<span class="fold"></span>{/if}
        <a href="/tags/{t.id}">
          <span class="name">{t.short}</span>
          <span class="muted small">
            {#if view === 'empty'}{[emptyInside(t.id) ? `${emptyInside(t.id)} empty inside, deleted with it` : '', t.in_sorting ? 'used in Sorting' : '',
              t.tracked ? 'tracked' : ''].filter(Boolean).join(' · ')}{:else}{t.photo_count.toLocaleString()} photo{t.photo_count === 1 ? '' : 's'}{/if}{t.kids ? ` · ${t.kids} tag${t.kids === 1 ? '' : 's'} inside` : ''}
          </span>
          {#if view !== 'empty' && pct(t.id) !== null}
            <span class="cover" title="Photos with a tag anywhere in {t.name}, or marked None"><span class="bar"><span style="width: {pct(t.id)}%"></span></span> {pct(t.id)}% of photos</span>
          {/if}
        </a>
        {#if view === 'empty'}<a class="pill" href={t.immich_url} target="_blank" rel="noopener" aria-label="Open {t.name} in Immich">Immich ↗</a>
        {:else if t.tracked}
          {#if t.tracked.pending}<a class="pill todo" href="/review?tag={t.tracked.id}">{t.tracked.pending} to review</a>
          {:else}<span class="pill">{t.tracked.enabled ? 'tracked' : 'off'}</span>{/if}
        {:else if t.photo_count}
          <button class="track" aria-label="Track {t.name}" title="Look for more photos that belong to {t.name}"
            onclick={() => act(() => api.post('/api/tags', { immich_tag_id: t.id }), `Tracking ${t.name}`)}>Track</button>
        {/if}
      </li>
    {:else}<li class="muted none">{q ? 'No tag matches' : view === 'empty' ? 'No empty tags' : view === 'tracked' ? 'No tracked tags yet. Tap Track next to a tag to look for more photos like it.' : 'No tags in Immich yet'}</li>{/each}
  </ul>
{/if}

{#if missing.length}
  <h2>Missing in Immich</h2>
  <div class="card">
    <p class="muted">These tags were deleted in Immich. Their decisions are kept.</p>
    {#each missing as t}
      <div class="row"><span>{t.name}</span><div class="spacer"></div>
        <a href="/api/tags/{t.id}/matches.csv" download>Export matches</a>
        <button onclick={() => act(() => api.del(`/api/tags/${t.id}`))}>Remove</button></div>
    {/each}
  </div>
{/if}

<HowMatching />

<style>
  .head { margin-bottom: .75rem; }
  .head h1 { margin: 0; }
  .head a { padding: .6rem 0; }
  .tools { display: flex; flex-wrap: wrap; gap: .6rem; margin-bottom: .75rem; }
  .tools input { flex: 1 1 180px; min-height: 44px; }
  .tree { list-style: none; margin: 0; padding: 0; overflow: hidden; }
  li { display: flex; align-items: center; gap: .5rem; min-height: 56px; padding: .25rem .9rem .25rem calc(.25rem + var(--d, 0) * 1.25rem); }
  li + li { border-top: 1px solid var(--border); }
  li > a:not(.pill) { flex: 1; min-width: 0; color: var(--text); text-decoration: none; padding: .35rem 0; }
  .name { display: block; overflow-wrap: anywhere; }
  .cover { display: flex; align-items: center; gap: .5rem; font-size: .8rem; color: var(--muted); margin-top: .2rem; white-space: nowrap; }
  .bar { flex: 0 1 140px; height: 6px; border-radius: 3px; background: var(--border); overflow: hidden; }
  .bar span { display: block; height: 100%; background: var(--primary); }
  .fold { width: 36px; height: 44px; flex: none; padding: 0; border: none; background: none; color: var(--muted); }
  .track { color: var(--primary); border: none; background: none; padding: .5rem; }
  .seg > button { padding: .4rem .8rem; }
  li > a.pill { padding: .35rem .7rem; text-decoration: none; }
  .todo { background: var(--primary); color: var(--primary-fg); text-decoration: none; padding: .3rem .7rem; }
  .none { padding: 1.5rem; }
</style>
