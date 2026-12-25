<script lang="ts">
  // Main Immich server and login password (Settings).
  import { onMount } from 'svelte';
  import { api, ApiError } from './api';
  import { refreshStatus, toast } from './stores.svelte';

  type Field = { value: string | number | null; set: boolean; env: string; source: 'app' | 'env' | 'default' };
  type Conn = { fields: Record<string, Field>; thumbs_mounted: boolean; password: 'proxy' | 'env' | 'app' | 'none' };
  type Check = Record<'immich' | 'db', { ok: boolean; message: string }>;

  const GROUPS: { title: string; fields: [string, string, string?][] }[] = [
    { title: 'Immich', fields: [
      ['immich_url', 'Address (from this container)'],
      ['immich_public_url', 'Address you open in a browser', 'Same as above if empty'],
      ['immich_api_key', 'API key'],
    ] },
    { title: 'Immich database (read-only role)', fields: [
      ['db_host', 'Host'], ['db_port', 'Port'], ['db_name', 'Database'], ['db_user', 'User'], ['db_password', 'Password'],
    ] },
    { title: 'Thumbnails', fields: [['media_prefix', 'Media path prefix', 'Found automatically if empty']] },
  ];
  const SECRET = new Set(['immich_api_key', 'db_password']);

  let conn = $state<Conn | null>(null);
  let form = $state<Record<string, string>>({});
  let check = $state<Check | null>(null);
  let busy = $state(false);
  let askOwner = $state<Record<string, unknown> | null>(null);
  let current = $state('');
  let fresh = $state('');

  function show(c: Conn) {
    conn = c;
    form = Object.fromEntries(Object.entries(c.fields).map(([k, f]) => [k, SECRET.has(k) ? '' : String(f.value ?? '')]));
  }

  // Only what was edited; an untouched secret field stays as saved.
  const changes = $derived.by(() => {
    const out: Record<string, unknown> = {};
    if (!conn) return out;
    for (const [k, f] of Object.entries(conn.fields)) {
      const v = (form[k] ?? '').trim();
      if (SECRET.has(k) ? v !== '' : v !== String(f.value ?? '')) out[k] = k === 'db_port' ? Number(v) : v;
    }
    return out;
  });
  const dirty = $derived(Object.keys(changes).length > 0);

  async function run(fn: () => Promise<void>) {
    busy = true;
    try {
      await fn();
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      busy = false;
    }
  }

  const test = () => run(async () => { check = await api.post<Check>('/api/connection/test', changes); });

  const save = (body: Record<string, unknown>) => run(async () => {
    try {
      const r = await api.put<Conn & { check: Check }>('/api/connection', body);
      show(r);
      check = r.check;
      askOwner = null;
      toast(r.check.immich.ok && r.check.db.ok ? 'Saved' : 'Saved, but the connection has a problem');
      refreshStatus();
    } catch (e: any) {
      if (e instanceof ApiError && e.message === 'owner_change') askOwner = body;
      else throw e;
    }
  });

  const setPassword = () => run(async () => {
    await api.put('/api/password', { current, new: fresh });
    current = fresh = '';
    toast('Password changed. Other browsers are logged out.');
    show(await api.get<Conn>('/api/connection'));
  });

  onMount(() => run(async () => show(await api.get<Conn>('/api/connection'))));
</script>

<section class="card" id="connection">
  <h2>Connection</h2>
  <p class="muted small">Your main Immich server: the one with your tags, and the only one ever written to. Values from
    <code>.env</code> are used until you change them here.</p>
  {#if conn}
    <form onsubmit={(e) => { e.preventDefault(); save(changes); }}>
      {#each GROUPS as g}
        <fieldset>
          <legend>{g.title}</legend>
          {#each g.fields as [k, label, hint]}
            <label class="field">
              <span>{label}
                {#if conn.fields[k].source === 'env'}<span class="muted small">from .env</span>{/if}</span>
              <input type={SECRET.has(k) ? 'password' : k.endsWith('_url') ? 'url' : k === 'db_port' ? 'number' : 'text'} bind:value={
                () => form[k] ?? '', (v) => (form[k] = String(v ?? ''))}
                placeholder={SECRET.has(k) ? (conn.fields[k].set ? 'Saved. Type to replace' : 'Not set') : (hint ?? '')}
                autocomplete={SECRET.has(k) ? 'new-password' : 'off'} autocapitalize="none" spellcheck="false" />
            </label>
            {#if conn.fields[k].source === 'app'}
              <button type="button" class="reset small" disabled={busy} onclick={() => save({ [k]: null })}>Reset {label.toLowerCase()} to default</button>
            {/if}
          {/each}
          {#if g.title === 'Thumbnails' && !conn.thumbs_mounted}
            <p class="muted small">Immich's thumbs folder isn't mounted, so only your own photos have thumbnails (through the API).
              Mounting it is a Docker setting: <code>IMMICH_THUMB_LOCATION</code> in <code>.env</code>.</p>
          {/if}
        </fieldset>
      {/each}
      {#if check}
        {#each [['Immich', check.immich], ['Database', check.db]] as const as [name, r]}
          <p class={['result', r.ok ? 'ok' : 'bad']}><strong>{r.ok ? '✓' : '✕'} {name}</strong> {r.message}</p>
        {/each}
      {/if}
      <div class="row">
        <button class="primary" type="submit" disabled={busy || !dirty}>Save</button>
        <button type="button" disabled={busy} onclick={test}>Test connection</button>
        {#if busy}<span class="muted">Working…</span>{/if}
      </div>
    </form>
  {/if}
</section>

<section class="card">
  <h2>Login</h2>
  {#if conn?.password === 'proxy'}
    <p class="muted">Handled by your reverse proxy (<code>AUTH_PROXY_HEADER</code>).</p>
  {:else if conn?.password === 'env'}
    <p class="muted">The password is set by <code>APP_PASSWORD</code> in <code>.env</code>. To manage it here, remove that line,
      restart, and choose a password with the setup code from the log.</p>
  {:else if conn}
    {#if conn.password === 'none'}<p class="muted">There's no login (<code>AUTH_DISABLED</code>). Setting a password turns it on.</p>{/if}
    <form onsubmit={(e) => { e.preventDefault(); setPassword(); }}>
      {#if conn.password === 'app'}
        <label class="field"><span>Current password</span><input type="password" bind:value={current} autocomplete="current-password" /></label>
      {/if}
      <label class="field"><span>New password</span><input type="password" bind:value={fresh} minlength="8" autocomplete="new-password"
        placeholder="8 or more characters" /></label>
      <button type="submit" disabled={busy || fresh.length < 8}>{conn.password === 'app' ? 'Change password' : 'Set password'}</button>
    </form>
  {/if}
</section>

{#if askOwner}
  <div class="modal" role="dialog" aria-label="Different Immich user">
    <div class="card">
      <h2>Switch to a different Immich user?</h2>
      <p>This API key belongs to someone other than the current tag owner. Their tags are different, so your tracked tags
        will be disabled, pending suggestions removed and queued changes discarded. Past decisions are kept.</p>
      <div class="row">
        <button class="danger" disabled={busy} onclick={() => save({ ...askOwner, confirm_owner_change: true })}>Switch</button>
        <button onclick={() => (askOwner = null)}>Cancel</button>
      </div>
    </div>
  </div>
{/if}

<style>
  section { margin-bottom: 1rem; }
  h2 { margin-top: 0; }
  .small { font-size: .85rem; }
  fieldset { border: none; padding: 0; margin: 0 0 1rem; }
  legend { font-weight: 600; padding: 0; margin-bottom: .4rem; }
  .field { display: grid; grid-template-columns: 15rem minmax(0, 24rem); align-items: center; gap: .25rem .75rem; margin: .4rem 0; }
  .reset { border: none; background: none; color: var(--primary); padding: 0 0 .3rem; }
  .result { margin: .4rem 0; }
  .result.ok strong { color: var(--ok); }
  .result.bad strong { color: var(--bad); }
  .modal { position: fixed; inset: 0; background: #0008; display: grid; place-items: center; z-index: 60; padding: 1rem; }
  .modal .card { max-width: 480px; }
  @media (max-width: 800px) { .field { grid-template-columns: minmax(0, 1fr); margin: .7rem 0; } }
</style>
