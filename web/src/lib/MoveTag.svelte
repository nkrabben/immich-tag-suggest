<script module lang="ts">
  type Status = { state: 'idle' | 'running' | 'done' | 'failed'; tag?: string; to?: string; done?: number; total?: number; error?: string;
    new_id?: string; moved?: number; photos?: number; failed?: number; deleted?: number; delete_error?: string | null; kept?: string[] };
  let carried: Status | null = null; // a result to show on the new tag's page: the old one's may be gone
</script>

<script lang="ts">
  // Rename a tag, put it under another parent, or combine it with one already there.
  import { onDestroy, onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { api, type TreeTag } from '$lib/api';
  import { refreshStatus } from '$lib/stores.svelte';

  type Plan = { to: string; kind: 'rename' | 'move' | 'combine'; tags: { from: string; to: string; combine: boolean }[];
    photos: number; locked: number; notes: string[]; dry_run: boolean };
  let { tag, tags, reload }: { tag: TreeTag; tags: TreeTag[]; reload: () => Promise<void> } = $props();

  // The page makes a new one of these for each tag.
  // svelte-ignore state_referenced_locally
  let parent = $state(tag.parent_id ?? '');
  // svelte-ignore state_referenced_locally
  let name = $state(tag.short);
  let open = $state(false);
  let removeOld = $state(false);
  let plan = $state<Plan | null>(null);
  let err = $state('');
  let status = $state<Status | null>(null);
  let sent = 0; // only the newest preview counts
  let typing: ReturnType<typeof setTimeout>;
  let poll: ReturnType<typeof setTimeout>;
  let gone = false;

  const parents = $derived(tags.filter((t) => t.id !== tag.id && !t.name.startsWith(tag.name + '/')));
  const changed = $derived(parent !== (tag.parent_id ?? '') || name.trim() !== tag.short);
  const running = $derived(status?.state === 'running');
  const where = () => ({ tag_id: tag.id, parent_id: parent || null, name });
  const n = (k: number, word: string) => `${k.toLocaleString()} ${word}${k === 1 ? '' : 's'}`;

  function preview() {
    clearTimeout(typing);
    const mine = ++sent;
    plan = null;
    err = '';
    if (!changed || !name.trim()) return;
    typing = setTimeout(async () => {
      try {
        const p = await api.post<Plan>('/api/tag-move/plan', where());
        if (mine === sent) plan = p;
      } catch (e: any) {
        if (mine === sent) err = e.message;
      }
    }, 300);
  }

  async function follow() {
    try {
      const s = await api.get<Status>('/api/tag-move');
      if (gone) return;
      if (s.state === 'running') {
        status = s;
        poll = setTimeout(follow, 700);
      } else if (status?.state === 'running') await finish(s);
    } catch (e: any) {
      if (!gone) poll = setTimeout(follow, 3000); // the move goes on without us
    }
  }

  async function finish(s: Status) {
    status = s;
    plan = null;
    refreshStatus();
    const away = s.state === 'done' && s.new_id !== tag.id;
    if (away) carried = s;
    await reload();
    if (away) { goto(`/tags/${s.new_id}`, { replaceState: true }); return; }
    if (s.state === 'done' && s.tag === tag?.id && s.new_id === tag.id) {
      parent = tag.parent_id ?? '';
      name = tag.short;
    }
  }

  async function go() {
    if (!plan) return;
    err = '';
    try {
      status = await api.post<Status>('/api/tag-move', { ...where(), delete_old: removeOld, combine: plan.tags.filter((t) => t.combine).map((t) => t.to) });
      follow();
    } catch (e: any) {
      err = e.message;
    }
  }

  onMount(async () => {
    if (carried?.new_id === tag.id) {
      status = carried;
      open = true;
    }
    carried = null;
    const s = await api.get<Status>('/api/tag-move').catch(() => null);
    if (s?.state === 'running' && !gone) { status = s; open = true; follow(); }
  });
  onDestroy(() => { gone = true; clearTimeout(poll); clearTimeout(typing); });
</script>

<details class="card" bind:open>
  <summary>Rename or move</summary>
  {#if running}
    <p role="status">Working on {status!.to}…
      {#if status!.total}{status!.done!.toLocaleString()} of {status!.total.toLocaleString()}{/if}</p>
    {#if status!.total}<progress max={status!.total} value={status!.done}></progress>{/if}
    <p class="muted small">You can leave this page; it carries on.</p>
  {:else}
    {#if status?.state === 'failed'}<p class="err" role="alert">{status.error}</p>
    {:else if status?.state === 'done'}
      <div class="done" role="status">
        <strong>Now called {status.to}</strong>
        {#if status.photos}<p>{n(status.photos, 'photo')} moved over.</p>{/if}
        {#if status.kept?.length}<p>Still on locked photos, or ones Immich refused: {status.kept.join(', ')}. Those tags stay.</p>{/if}
        {#if status.deleted}<p>{n(status.deleted, 'old tag')} deleted.</p>{/if}
        {#if status.delete_error}<p class="err">The empty old tags couldn't be deleted. The API key may lack tag.delete. ({status.delete_error})</p>{/if}
      </div>
    {/if}
    <label><span>Inside</span>
      <select bind:value={parent} onchange={preview}>
        <option value="">Nothing (top level)</option>
        {#each parents as p (p.id)}<option value={p.id}>{p.name}</option>{/each}
      </select></label>
    <label><span>Name</span><input type="text" maxlength="100" bind:value={name} oninput={preview} /></label>
    {#if err}<p class="err" role="alert">{err}</p>{/if}
    {#if plan}
      <div class="plan" data-testid="plan">
        {#if plan.kind === 'combine'}<p><strong>{plan.to} already exists.</strong> The two become one, which can't be taken apart again.</p>{/if}
        <ul>
          {#each plan.tags.slice(0, 8) as t (t.from)}<li>{t.from} → <b>{t.to}</b>{t.combine ? ' (combined)' : ''}</li>{/each}
          {#if plan.tags.length > 8}<li class="muted">and {plan.tags.length - 8} more inside</li>{/if}
        </ul>
        {#if plan.kind === 'rename'}<p class="muted small">Immich renames it in place. Its {n(plan.photos, 'photo')} and all settings stay as they are.</p>
        {:else}
          <p class="muted small">{n(plan.photos, 'photo')} get the new tag, then lose the old one. Sorting and tracking follow along.</p>
          {#if plan.locked}<p class="warn small">{n(plan.locked, 'locked photo')} can't be changed by this app and keep{plan.locked === 1 ? 's' : ''} the old tag.</p>{/if}
          {#each plan.notes as x}<p class="warn small">{x}</p>{/each}
          <label class="tick"><input type="checkbox" bind:checked={removeOld} /> <span>Delete the old tag{plan.tags.length > 1 ? 's' : ''} from Immich once empty<br />
            <span class="muted small">Otherwise listed under Tags → Empty. The API key needs tag.delete.</span></span></label>
        {/if}
        {#if plan.dry_run}<p class="warn small">Dry run is on, so this is only a preview. <a href="/settings/safety">Turn it off</a> to go ahead.</p>{/if}
        <button class="primary" disabled={plan.dry_run} onclick={go}>{plan.kind === 'rename' ? 'Rename' : plan.kind === 'move' ? 'Move' : 'Combine'}</button>
      </div>
    {/if}
  {/if}
</details>

<style>
  details { margin-bottom: 1rem; max-width: 48rem; }
  summary { cursor: pointer; font-weight: 500; }
  label { display: flex; align-items: center; gap: .75rem; margin-top: .75rem; }
  label > span:first-child { flex: 0 0 3.5rem; }
  select, input[type=text] { flex: 1; min-width: 0; min-height: 44px; }
  .tick { align-items: flex-start; }
  .tick input { width: 20px; height: 20px; flex: none; }
  .plan { margin-top: .9rem; }
  .plan ul { margin: .4rem 0; padding-left: 1.1rem; overflow-wrap: anywhere; }
  .plan p { margin: .4rem 0; }
  .plan button { min-height: 48px; margin-top: .75rem; }
  .done { margin-top: .75rem; padding: .7rem .9rem; border-radius: 12px; background: var(--primary-soft); overflow-wrap: anywhere; }
  .done p { margin: .3rem 0; }
  .err { color: var(--bad); overflow-wrap: anywhere; }
  .warn { color: var(--warn); }
  .small { font-size: .85rem; }
  progress { width: 100%; }
</style>
