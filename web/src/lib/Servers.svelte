<script lang="ts">
  // Other Immich servers to search (Settings).
  import { onMount } from 'svelte';
  import { api } from './api';
  import { refreshStatus, toast } from './stores.svelte';

  type Check = { ok: boolean; message: string; photos: number; needs_confirm: boolean; at: string };
  type Server = {
    id: number; name: string; enabled: boolean; db_host: string; db_port: number; db_name: string; db_user: string;
    db_password_set: boolean; public_url: string; immich_url: string; api_key_set: boolean; media_path: string;
    model_confirmed: boolean; last_check: Check | null; pending: number;
  };
  type Form = Record<'name' | 'db_host' | 'db_port' | 'db_name' | 'db_user' | 'db_password' | 'public_url' | 'immich_url' | 'api_key' | 'media_path', string>;

  const EMPTY: Form = { name: '', db_host: '', db_port: '5432', db_name: 'immich', db_user: 'tag_suggester', db_password: '',
    public_url: '', immich_url: '', api_key: '', media_path: '' };

  let servers = $state<Server[]>([]);
  let mounts = $state<string[]>([]);
  let editing = $state<number | 'new' | null>(null);
  let form = $state<Form>({ ...EMPTY });
  let busy = $state(false);

  async function load() {
    const r = await api.get<{ servers: Server[]; mounts: string[] }>('/api/servers');
    servers = r.servers;
    mounts = r.mounts;
  }

  async function act(fn: () => Promise<unknown>, ok?: string) {
    busy = true;
    try {
      await fn();
      if (ok) toast(ok);
      await load();
      refreshStatus();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      busy = false;
    }
  }

  function edit(sv: Server | null) {
    editing = sv?.id ?? 'new';
    form = sv ? { name: sv.name, db_host: sv.db_host, db_port: String(sv.db_port), db_name: sv.db_name, db_user: sv.db_user,
      db_password: '', public_url: sv.public_url, immich_url: sv.immich_url, api_key: '', media_path: sv.media_path } : { ...EMPTY };
  }

  function save(e: Event) {
    e.preventDefault();
    const body: Record<string, unknown> = { ...form, db_port: Number(form.db_port) };
    // Left blank = keep the saved one.
    if (!form.db_password) delete body.db_password;
    if (!form.api_key) delete body.api_key;
    act(async () => {
      if (editing === 'new') await api.post('/api/servers', body);
      else await api.patch(`/api/servers/${editing}`, body);
      editing = null;
    }, 'Saved');
  }

  const patch = (sv: Server, body: Record<string, unknown>) => act(() => api.patch(`/api/servers/${sv.id}`, body));

  onMount(() => act(async () => {}));
</script>

<section class="card" id="servers">
  <h2>Other Immich servers</h2>
  <p class="muted small">Also search photos on other Immich servers for matches to your tags. They are only read: you can match or
    reject their photos in Review, but nothing is written there. Each server must use the same CLIP model as your main one;
    this is checked before every run.</p>

  {#each servers as sv (sv.id)}
    <div class="server">
      <div class="row">
        <strong>{sv.name}</strong>
        <span class="muted small">{sv.db_host}{sv.pending ? ` · ${sv.pending} pending` : ''}</span>
        <div class="spacer"></div>
        <label class="row"><input type="checkbox" checked={sv.enabled} disabled={busy}
          onchange={(e) => patch(sv, { enabled: e.currentTarget.checked })} /> Search</label>
      </div>
      {#if !sv.enabled}
        <p class="muted small">Not searched. Its pending suggestions come back if you turn it on again and run.</p>
      {:else if sv.last_check}
        <p class={['small', sv.last_check.ok ? 'ok' : 'bad']}>{sv.last_check.ok ? '✓' : '✕'} {sv.last_check.message}
          {#if sv.last_check.ok}{sv.last_check.photos.toLocaleString()} photos.{/if}</p>
        {#if sv.last_check.needs_confirm}
          <p class="small">Compare Administration → Settings → Machine Learning → Smart Search on both servers.
            <button disabled={busy} onclick={() => patch(sv, { model_confirmed: true })}>It's the same model</button></p>
        {/if}
        {#if !sv.media_path && !(sv.immich_url && sv.api_key_set)}
          <p class="small warn">No thumbnails: its photos will show as blank tiles. Edit the server to add an API key or a mounted thumbs folder.</p>
        {/if}
      {/if}
      {#if editing !== sv.id}
        <div class="row">
          <button disabled={busy} onclick={() => edit(sv)}>Edit</button>
          <button disabled={busy || !sv.enabled} onclick={() => act(() => api.post(`/api/servers/${sv.id}/test`))}>Test</button>
          <button class="danger" disabled={busy} onclick={() => confirm(`Remove ${sv.name}? Its pending suggestions are removed. Nothing changes on that server.`)
            && act(() => api.del(`/api/servers/${sv.id}`), 'Removed')}>Remove</button>
        </div>
      {:else}{@render editor(sv)}{/if}
    </div>
  {/each}

  {#if editing === 'new'}{@render editor(null)}
  {:else}<button disabled={busy} onclick={() => edit(null)}>Add server</button>{/if}
  {#if busy}<span class="muted">Working…</span>{/if}
</section>

{#snippet editor(sv: Server | null)}
  <form onsubmit={save}>
    <label class="field"><span>Name</span><input type="text" bind:value={form.name} required maxlength="60" placeholder="Cabin" /></label>
    <h3>Database (read-only role)</h3>
    <label class="field"><span>Host</span><input type="text" bind:value={form.db_host} required autocapitalize="none" spellcheck="false" /></label>
    <label class="field"><span>Port</span><input type="number" min="1" max="65535" bind:value={() => form.db_port, (v) => (form.db_port = String(v ?? ''))} required /></label>
    <label class="field"><span>Database</span><input type="text" bind:value={form.db_name} required autocapitalize="none" spellcheck="false" /></label>
    <label class="field"><span>User</span><input type="text" bind:value={form.db_user} required autocapitalize="none" spellcheck="false" /></label>
    <label class="field"><span>Password</span><input type="password" bind:value={form.db_password} autocomplete="new-password"
      placeholder={sv?.db_password_set ? 'Saved. Type to replace' : ''} /></label>
    <h3>Thumbnails and links (optional)</h3>
    <label class="field"><span>Thumbs folder mounted here</span>
      <select bind:value={form.media_path}>
        <option value="">None, use the API</option>
        {#if form.media_path && !mounts.includes(form.media_path)}<option>{form.media_path}</option>{/if}
        {#each mounts as m}<option>{m}</option>{/each}
      </select></label>
    <label class="field"><span>Immich address (from this container)</span><input type="url" bind:value={form.immich_url} placeholder="http://10.0.0.5:2283" /></label>
    <label class="field"><span>API key</span><input type="password" bind:value={form.api_key} autocomplete="new-password"
      placeholder={sv?.api_key_set ? 'Saved. Type to replace' : 'Shows thumbnails that key’s user can see'} /></label>
    <label class="field"><span>Address you open in a browser</span><input type="url" bind:value={form.public_url} placeholder="For “Open in Immich” links" /></label>
    <div class="row">
      <button class="primary" type="submit" disabled={busy}>Save and test</button>
      <button type="button" disabled={busy} onclick={() => (editing = null)}>Cancel</button>
    </div>
  </form>
{/snippet}

<style>
  section { margin-bottom: 1rem; }
  h2 { margin-top: 0; }
  h3 { font-size: .95rem; margin: 1rem 0 .4rem; }
  .small { font-size: .85rem; }
  .server { border-top: 1px solid var(--border); padding: .75rem 0; }
  .server p { margin: .4rem 0; }
  .ok { color: var(--ok); }
  .bad { color: var(--bad); }
  .warn { color: var(--warn); }
  .field { display: grid; grid-template-columns: 15rem minmax(0, 24rem); align-items: center; gap: .25rem .75rem; margin: .4rem 0; }
  @media (max-width: 800px) { .field { grid-template-columns: minmax(0, 1fr); margin: .7rem 0; } }
</style>
