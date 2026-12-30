<script lang="ts">
  // Every photo still to sort, by day; pick any to tag together.
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import PhotoGrid from '$lib/PhotoGrid.svelte';

  type All = { configured: boolean; tag: string; total: number; left: number; still_tagged: number; photos: [string, string][]; videos: string[] };
  let { query, busy, onload, ontag }: {
    query: string; busy: boolean; onload: (a: All) => void; ontag: (ids: string[]) => void;
  } = $props();

  const MAX = 200; // the server's limit for one go

  let photos = $state.raw<[string, string][]>([]); // [asset id, day], newest first
  let selected = $state.raw(new Set<string>());
  let videos = $state.raw(new Set<string>());
  let loading = $state(true);
  let err = $state('');

  export async function reload() {
    err = '';
    try {
      const a = await api.get<All>(`/api/sort/all?${query}`);
      photos = a.photos ?? [];
      videos = new Set(a.videos);
      const live = new Set(photos.map((p) => p[0]));
      selected = new Set([...selected].filter((id) => live.has(id)));
      onload(a);
    } catch (e: any) {
      err = e.message;
    } finally {
      loading = false;
    }
  }

  /** These are sorted now. */
  export function remove(ids: string[]) {
    const gone = new Set(ids);
    photos = photos.filter((p) => !gone.has(p[0]));
    selected = new Set([...selected].filter((id) => !gone.has(id)));
  }

  onMount(() => { reload(); });
</script>

{#if err}
  <div class="card empty"><p class="err">{err}</p><button onclick={reload}>Retry</button></div>
{:else if loading}
  <p class="muted empty">Looking at your photos…</p>
{:else if !photos.length}
  <div class="card empty"><p>Nothing left to sort here.</p></div>
{:else}
  <p class="muted small">Tap photos to pick them, or a day to pick all of it. Double-tap to view one large.</p>
  <PhotoGrid {photos} {videos} bind:selected />
{/if}

{#if selected.size}
  <div class="bar">
    <button onclick={() => (selected = new Set())} disabled={busy}>Clear</button>
    <button class="primary" disabled={busy || selected.size > MAX} onclick={() => ontag(photos.map((p) => p[0]).filter((id) => selected.has(id)))}>
      {selected.size > MAX ? `${selected.size} picked: up to ${MAX} at a time` : busy ? 'Looking…' : `Tag ${selected.size} photo${selected.size === 1 ? '' : 's'}`}
    </button>
  </div>
{/if}

<style>
  .empty { text-align: center; padding: 2rem; }
  .err { color: var(--bad); }
  .small { font-size: .85rem; margin: 0; }
  .bar { position: fixed; z-index: 15; left: var(--sidebar); right: 0; bottom: 0; display: grid; grid-template-columns: 1fr 2fr; gap: .6rem;
    padding: .75rem 1rem calc(.75rem + env(safe-area-inset-bottom)); background: var(--card); border-top: 1px solid var(--border); }
  .bar button { min-height: 52px; border-radius: 14px; font-size: 1.05rem; font-weight: 600; }
  @media (max-width: 800px) {
    .bar { left: 0; bottom: var(--tabs); padding-bottom: .75rem; }
  }
</style>
