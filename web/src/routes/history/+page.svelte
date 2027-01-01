<script lang="ts">
  // Everything done to tags, newest first, and taking an action back after the 30 s of undo.
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api, fmtTime, type TreeTag } from '$lib/api';
  import { app, refreshStatus, toast } from '$lib/stores.svelte';
  import Large from '$lib/Large.svelte';

  type Change = { add: boolean; tag_id: string; tag: string | null; photos: number; failed: number; waiting: number; error: string | null };
  type Entry = { id: number; at: string; action: string; undone: boolean; can_revert: boolean; undoes: number | null;
    moved: [string, string] | null; tags: string[]; changes: Change[]; photos: number; assets: string[] };
  const WHAT: Record<string, string> = {
    accept: 'Accepted suggestions', reject: 'Rejected suggestions', clear: 'Cleared suggestions', sort: 'Sorted', untag: 'Took the sorting tag off',
    change: 'Corrected a tag', keep: 'Confirmed a tag', copy: 'Copied tags', similar: 'Said similar shots may differ', restore: 'Put lost tags back',
    move: 'Moved or renamed a tag', undo: 'Undid', revert: 'Took back'
  };

  let items = $state.raw<Entry[]>([]);
  let next = $state<number | null>(null);
  let tags = $state.raw<TreeTag[]>([]);
  let loading = $state(true);
  let err = $state('');
  let busy = $state(0); // the action being taken back
  let asking = $state(0); // the action to confirm
  let large = $state<string | null>(null);

  const tag = $derived(page.url.searchParams.get('tag') ?? '');
  const asset = $derived(page.url.searchParams.get('photo') ?? '');
  const photos = (n: number) => `${n.toLocaleString()} photo${n === 1 ? '' : 's'}`;

  let asked = 0; // only the latest answer counts
  async function load(more = false) {
    const mine = ++asked;
    loading = true;
    err = '';
    try {
      const q = new URLSearchParams();
      if (tag) q.set('tag', tag);
      if (asset) q.set('asset', asset);
      if (more && next) q.set('before', String(next));
      const r = await api.get<{ items: Entry[]; next: number | null }>(`/api/history?${q}`);
      if (mine !== asked) return;
      items = more ? [...items, ...r.items] : r.items;
      next = r.next;
    } catch (e: any) {
      if (mine === asked) err = e.message;
    } finally {
      if (mine === asked) loading = false;
    }
  }
  $effect(() => { void tag; void asset; load(); });
  api.get<TreeTag[]>('/api/tags/tree').then((t) => (tags = t), () => {}); // without Immich there is just no list to choose from

  function filter(key: 'tag' | 'photo', value: string) {
    const u = new URL(page.url);
    value ? u.searchParams.set(key, value) : u.searchParams.delete(key);
    goto(u, { keepFocus: true, noScroll: true });
  }

  // A photo's id, or a link copied from Immich.
  function findPhoto(e: Event & { currentTarget: HTMLInputElement }) {
    const text = e.currentTarget.value.trim();
    const id = text.match(/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}/gi)?.at(-1);
    if (text && !id) toast('Paste the link of a photo in Immich, or its id', 'error');
    else filter('photo', id?.toLowerCase() ?? '');
  }

  async function revert(a: Entry) {
    busy = a.id;
    asking = 0;
    try {
      const r = await api.post<{ undone: number; writes_reverted: number; left: number; failed: number; error: string | null }>(`/api/history/${a.id}/revert`);
      const left = r.left ? ` ${r.left} tag change${r.left === 1 ? ' was' : 's were'} left as they are: changed again since, or gone.` : '';
      if (r.failed) toast(`Immich refused ${r.failed}: ${r.error}`, 'error');
      else toast(`Taken back.${left}`);
    } catch (e: any) {
      toast(e.message, 'error');
    }
    await load();
    refreshStatus();
    busy = 0;
  }
</script>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') large = null; }} />

<a class="back" href="/settings">‹ Settings</a>
<h1>Change history</h1>
<div class="row filters">
  <select aria-label="Tag" value={tag} onchange={(e) => filter('tag', e.currentTarget.value)}>
    <option value="">Every tag</option>
    {#if tag && !tags.some((t) => t.id === tag)}<option value={tag}>A tag that is gone</option>{/if}
    {#each tags as t (t.id)}<option value={t.id}>{t.name}</option>{/each}
  </select>
  <input type="search" aria-label="Photo" placeholder="Link of a photo in Immich" value={asset} onchange={findPhoto} />
</div>

{#if err}<div class="card"><p class="err">{err}</p><button onclick={() => load()}>Retry</button></div>{/if}
{#each items as a (a.id)}
  <article class={['card', { undone: a.undone }]} data-action={a.id}>
    <div class="row">
      <strong>{WHAT[a.action] ?? a.action}</strong>
      {#if a.undone}<span class="pill">Taken back</span>{/if}
      <div class="spacer"></div>
      <span class="muted small">{fmtTime(a.at)}</span>
    </div>
    {#if a.moved}<p>{a.moved[0]} → {a.moved[1]}</p>{/if}
    {#if a.undoes}<p class="muted small">{WHAT[items.find((x) => x.id === a.undoes)?.action ?? ''] ?? 'An earlier action'}{items.some((x) => x.id === a.undoes) ? `, ${fmtTime(items.find((x) => x.id === a.undoes)!.at)}` : ''}</p>{/if}
    {#if !a.changes.length && a.photos}<p>{a.tags.length ? `${a.tags.join(', ')} · ` : ''}{photos(a.photos)}</p>{/if}
    {#each a.changes as c (`${c.add} ${c.tag_id}`)}
      <p><span class={c.add ? 'add' : 'drop'}>{c.add ? '+' : '−'} {c.tag ?? 'a tag that is gone'}</span> <span class="muted">{photos(c.photos)}</span>
        {#if c.waiting}<span class="pill">{c.waiting} not sent yet</span>{/if}
        {#if c.failed}<span class="err small">{c.failed} failed: {c.error}</span>{/if}</p>
    {/each}
    {#if a.assets.length}
      <div class="thumbs">
        {#each a.assets as id, i (id)}<button aria-label="Photo {i + 1}" onclick={() => (large = id)}><img src="/api/thumb/{id}" alt="" loading="lazy" /></button>{/each}
        {#if a.photos > a.assets.length}<span class="muted small">and {(a.photos - a.assets.length).toLocaleString()} more</span>{/if}
      </div>
    {/if}
    {#if asking === a.id}
      <p class="small">Puts tags, suggestions and answers back as they were before this. What has changed again since is left alone.
        {#if app.status?.dry_run.on}Dry run is on, so the tag changes are queued.{/if}</p>
      <div class="row"><button class="primary" onclick={() => revert(a)}>Take back</button><button onclick={() => (asking = 0)}>Cancel</button></div>
    {:else if a.can_revert}
      <button disabled={!!busy} onclick={() => (asking = a.id)}>{busy === a.id ? 'Taking back…' : 'Take back…'}</button>
    {/if}
  </article>
{/each}
{#if loading}<p class="muted">Loading…</p>
{:else if !items.length && !err}<p class="card">{tag || asset ? 'Nothing was done here with this app.' : 'Nothing done yet.'}</p>
{:else if next}<button onclick={() => load(true)}>Show older</button>{/if}

{#if large}
  {const id = $derived(large)}
  <Large asset={id} onclose={() => (large = null)} />
  {#if id !== asset}<button class="only" onclick={() => { filter('photo', id); large = null; }}>Everything done to this photo</button>{/if}
{/if}

<style>
  .filters { margin-bottom: .75rem; }
  .filters > * { flex: 1 1 220px; min-width: 0; min-height: 44px; }
  article { margin-bottom: .6rem; max-width: 48rem; }
  article p { margin: .35rem 0; overflow-wrap: anywhere; }
  article > button, article .row > button { min-height: 40px; }
  .undone .add, .undone .drop { text-decoration: line-through; }
  .add { color: var(--ok); font-weight: 600; }
  .drop { color: var(--bad); font-weight: 600; }
  .thumbs { display: flex; align-items: center; gap: 4px; overflow-x: auto; margin: .5rem 0; }
  .thumbs button { flex: none; padding: 0; border: none; border-radius: 6px; overflow: hidden; background: var(--panel); min-width: 48px; height: 64px; }
  .thumbs img { display: block; height: 64px; }
  .thumbs span { white-space: nowrap; }
  .only { position: fixed; z-index: 51; left: 50%; bottom: calc(1rem + env(safe-area-inset-bottom)); transform: translateX(-50%); min-height: 44px; white-space: nowrap; }
</style>
