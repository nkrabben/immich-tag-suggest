<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import PhotoGrid from '$lib/PhotoGrid.svelte';
  import { toast } from '$lib/stores.svelte';

  type Lost = { id: string; name: string; photos: [string, string][]; videos: string[] };
  let tags = $state.raw<Lost[] | null>(null);
  let open = $state<string | null>(null);
  let selected = $state(new Set<string>());
  let busy = $state(false);
  let refused = $state('');

  const cur = $derived(tags?.find((t) => t.id === open) ?? null);
  // Nothing selected = all of them.
  const ids = $derived(cur ? (selected.size ? cur.photos.map((p) => p[0]).filter((a) => selected.has(a)) : cur.photos.map((p) => p[0])) : []);
  const photos = (n: number) => `${n} photo${n === 1 ? '' : 's'}`;

  async function load() {
    tags = (await api.get<{ tags: Lost[] }>('/api/lost')).tags;
    if (!tags.some((t) => t.id === open)) open = null;
    selected = new Set();
  }

  function show(id: string | null) { open = id; selected = new Set(); refused = ''; }

  async function send(what: 'restore' | 'dismiss') {
    const [tag, all] = [cur!, ids];
    busy = true;
    refused = '';
    try {
      let done = 0, queued = 0;
      for (let i = 0; i < all.length; i += 200) {
        const r = await api.post<any>(`/api/lost/${what}`, { tag_id: tag.id, asset_ids: all.slice(i, i + 200) });
        done += r.restored ?? r.dismissed;
        queued += r.queued ?? 0;
        if (r.failed?.length) refused = r.failed[0].error;
      }
      toast(what === 'dismiss' ? `${photos(done)} won't be listed again`
        : queued ? `${tag.name} queued for ${photos(done)} (dry run)` : `${tag.name} put back on ${photos(done)}`);
    } catch (e) {
      refused = (e as Error).message;
    }
    await load().catch((e) => (refused = (e as Error).message));
    busy = false;
  }

  onMount(() => { load().catch((e) => (refused = (e as Error).message)); });
</script>

{#if cur}
  <button class="back link" onclick={() => show(null)}>‹ Lost tags</button>
  <h1>{cur.name}</h1>
  <p class="muted">This app added the tag to these photos, and it isn't on them now. If you took it off yourself, choose “Meant to be gone”.</p>
{:else}
  <a class="back" href="/settings">‹ Settings</a>
  <h1>Lost tags</h1>
  <p class="muted">Tags this app added that are no longer on the photo. Immich sometimes loses a change made while it is still writing the one before to the photo's file. Tags you took off in Immich are listed too, as the app can't tell the difference.</p>
{/if}
{#if refused}<p class="card refused" role="alert">{refused}</p>{/if}

{#if cur}
  <PhotoGrid photos={cur.photos} videos={new Set(cur.videos)} bind:selected />
  <div class="bar">
    <button disabled={busy} onclick={() => send('dismiss')}>Meant to be gone</button>
    <button class="primary" disabled={busy} onclick={() => send('restore')}>Put back on {selected.size ? '' : cur.photos.length === 1 ? '' : 'all '}{ids.length}</button>
  </div>
{:else if tags}
  {#if tags.length}
    <div class="card links">
      {#each tags as t (t.id)}
        <a href="#{t.id}" onclick={(e) => { e.preventDefault(); show(t.id); }}><span>{t.name}</span><b>{t.photos.length}</b></a>
      {/each}
    </div>
  {:else}<p class="card">Nothing is missing.</p>{/if}
{:else if !refused}<p class="muted">Looking…</p>{/if}

<style>
  .link { background: none; border: none; padding: 0; min-height: 44px; color: var(--primary); }
  .refused { border-color: var(--bad); overflow-wrap: anywhere; }
  .bar { position: sticky; bottom: calc(4.5rem + env(safe-area-inset-bottom)); display: flex; gap: .5rem; padding: .6rem; background: var(--card); border: 1px solid var(--border); border-radius: 12px; }
  .bar button { flex: 1; min-height: 48px; }
</style>
