<script lang="ts">
  import '../app.css';
  import { page } from '$app/state';
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { app, refreshStatus, toasts } from '$lib/stores.svelte';

  let { children } = $props();

  type Session = { mode: string; authenticated: boolean };
  let session = $state<Session | null>(null);
  let password = $state('');
  let loginError = $state('');
  let code = $state('');

  const nav = [
    { href: '/', label: 'Home', icon: 'M3 13h8V3H3zm0 8h8v-6H3zm10 0h8V11h-8zm0-18v6h8V3z' },
    { href: '/sort', label: 'Sort', icon: 'M3 5h2v2H3zm4 0h14v2H7zM3 11h2v2H3zm4 0h14v2H7zM3 17h2v2H3zm4 0h14v2H7z' },
    { href: '/review', label: 'Review', icon: 'M4 4h7v7H4zm9 0h7v7h-7zM4 13h7v7H4zm9 0h7v7h-7z' },
    { href: '/tags', label: 'Tags', icon: 'M21.4 11.6l-9-9A2 2 0 0011 2H4a2 2 0 00-2 2v7c0 .6.2 1.1.6 1.4l9 9a2 2 0 002.8 0l7-7a2 2 0 000-2.8zM6.5 8A1.5 1.5 0 118 6.5 1.5 1.5 0 016.5 8z' }
  ];

  async function loadSession() {
    session = await api.get<Session>('/api/session');
    if (session.authenticated) refreshStatus();
  }

  async function login(e: Event) {
    e.preventDefault();
    loginError = '';
    try {
      await api.post('/api/login', { password });
      password = '';
      await loadSession();
    } catch (err: any) {
      loginError = err.message;
    }
  }

  async function setup(e: Event) {
    e.preventDefault();
    loginError = '';
    try {
      await api.post('/api/setup', { code, password });
      code = password = '';
      await loadSession();
    } catch (err: any) {
      loginError = err.message;
    }
  }

  const gear = 'M19.4 13a7.5 7.5 0 000-2l2.1-1.6-2-3.5-2.5 1a7.3 7.3 0 00-1.7-1L15 3h-4l-.4 2.9a7.3 7.3 0 00-1.7 1l-2.5-1-2 3.5L6.6 11a7.5 7.5 0 000 2l-2.1 1.6 2 3.5 2.5-1c.5.4 1.1.7 1.7 1L11 21h4l.4-2.9c.6-.3 1.2-.6 1.7-1l2.5 1 2-3.5zM13 15.5a3.5 3.5 0 110-7 3.5 3.5 0 010 7z';
  // Dry run has its own marker in the header, on every page.
  const banners = $derived(app.status?.banners.filter((b) => b.id !== 'dry_run') ?? []);

  onMount(() => {
    loadSession();
    const onUnauth = () => loadSession();
    window.addEventListener('tagger:unauthorized', onUnauth);
    const t = setInterval(() => session?.authenticated && refreshStatus(), 15000);
    return () => {
      window.removeEventListener('tagger:unauthorized', onUnauth);
      clearInterval(t);
    };
  });

  const active = (href: string) => (href === '/' ? page.url.pathname === '/' : page.url.pathname.startsWith(href));
</script>

{#if session === null}
  <div class="center muted">Loading…</div>
{:else if session.mode === 'unconfigured'}
  <form class="center card narrow" onsubmit={setup}>
    <h1>Choose a password</h1>
    <p class="muted">The setup code is in the container's log:<br /><code>docker compose logs | grep "setup code"</code></p>
    <input type="text" placeholder="Setup code" aria-label="Setup code" bind:value={code} autocomplete="off" autocapitalize="none" spellcheck="false" />
    <input type="password" placeholder="New password (8 or more characters)" aria-label="New password" minlength="8"
      bind:value={password} autocomplete="new-password" />
    <button class="primary" type="submit" disabled={!code || password.length < 8}>Set password</button>
    {#if loginError}<p class="err">{loginError}</p>{/if}
  </form>
{:else if !session.authenticated}
  <form class="center card narrow" onsubmit={login}>
    <h1>Tag Suggester</h1>
    {#if session.mode === 'password'}
      <input type="password" placeholder="Password" bind:value={password} autocomplete="current-password" />
      <button class="primary" type="submit">Log in</button>
      {#if loginError}<p class="err">{loginError}</p>{/if}
    {:else}
      <p>Log in through your reverse proxy.</p>
    {/if}
  </form>
{:else}
  <div class="shell">
    <header>
      <a class="brand" href="/">
        <img src="/favicon.svg" alt="" width="24" height="24" /> Tag Suggester
      </a>
      <div class="spacer"></div>
      {#if app.status?.dry_run.on}
        <a class="pill dry" href="/settings/safety" title="Nothing is written to Immich while dry run is on">Dry run{app.status.dry_run.queued ? ` · ${app.status.dry_run.queued} queued` : ''}</a>
      {/if}
      <a class={['gear', { active: active('/settings') || active('/runs') }]} href="/settings" aria-label="Settings" title="Settings">
        <svg viewBox="0 0 24 24" width="24" height="24"><path fill="currentColor" d={gear} /></svg>
      </a>
    </header>
    <nav aria-label="Main">
      {#each nav as n}
        <a href={n.href} class={{ active: active(n.href) }} aria-current={active(n.href) ? 'page' : undefined}>
          <svg viewBox="0 0 24 24" width="22" height="22"><path fill="currentColor" d={n.icon} /></svg>
          <span>{n.label}</span>
          {#if n.href === '/review' && app.status?.pending_total}
            <span class="count">{app.status.pending_total}</span>
          {/if}
        </a>
      {/each}
    </nav>
    <main>
      {#each banners as b (b.id)}
        <div class="banner {b.kind}" data-banner={b.id}>{b.message}</div>
      {/each}
      {@render children()}
    </main>
  </div>
{/if}

<div class="toasts" aria-live="polite">
  {#each toasts as t (t.id)}
    <div class="toast {t.kind}">{t.text}</div>
  {/each}
</div>

<style>
  .center { margin: 15vh auto; text-align: center; }
  .narrow { max-width: 420px; display: flex; flex-direction: column; gap: .75rem; padding: 2rem; }
  .err { color: var(--bad); margin: 0; }
  .shell {
    display: grid; grid-template-columns: var(--sidebar) 1fr; grid-template-rows: 64px 1fr;
    min-height: 100vh;
  }
  header {
    grid-column: 1 / -1; display: flex; align-items: center; gap: .75rem; padding: 0 1rem;
    border-bottom: 1px solid var(--border); position: sticky; top: 0; background: var(--bg); z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: .5rem; font-weight: 600; font-size: 1.1rem; color: var(--text); text-decoration: none; }
  .pill.dry { background: var(--primary-soft); color: var(--primary); text-decoration: none; padding: .3rem .7rem; }
  .gear { display: grid; place-items: center; width: 44px; height: 44px; border-radius: 50%; color: var(--muted); }
  .gear.active { color: var(--primary); background: var(--primary-soft); }
  nav { padding: .75rem .5rem; display: flex; flex-direction: column; gap: 2px; position: sticky; top: 64px; align-self: start; }
  nav a {
    display: flex; align-items: center; gap: .9rem; padding: .7rem 1rem; border-radius: 0 999px 999px 0;
    color: var(--text); text-decoration: none; font-size: .95rem;
  }
  nav a:hover { background: var(--panel); }
  nav a.active { background: var(--primary-soft); color: var(--primary); font-weight: 500; }
  .count { margin-left: auto; font-size: .75rem; background: var(--primary); color: var(--primary-fg); border-radius: 999px; padding: 0 .5rem; }
  main { padding: 1.25rem 1.5rem 4rem; min-width: 0; }
  .banner { border-radius: 10px; padding: .6rem 1rem; margin-bottom: .75rem; display: flex; gap: 1rem; align-items: center; }
  .banner.error { background: color-mix(in srgb, var(--bad) 15%, transparent); color: var(--bad); }
  .banner.warning { background: color-mix(in srgb, var(--warn) 15%, transparent); }
  .banner.info { background: var(--primary-soft); }
  .toasts { position: fixed; top: 4.5rem; right: 1rem; display: flex; flex-direction: column; gap: .5rem; z-index: 100; }
  .toast { background: var(--text); color: var(--bg); padding: .6rem 1rem; border-radius: 10px; box-shadow: 0 4px 14px #0004; }
  .toast.error { background: var(--bad); color: #fff; }
  @media (max-width: 800px) {
    .shell { grid-template-columns: minmax(0, 1fr); grid-template-rows: 56px 1fr; }
    /* The four jobs sit under the thumb. --tabs (app.css) is this bar's height. */
    nav {
      position: fixed; top: auto; left: 0; right: 0; bottom: 0; z-index: 20; height: var(--tabs); padding: 0 0 env(safe-area-inset-bottom);
      display: grid; grid-template-columns: repeat(4, 1fr); gap: 0; background: var(--bg); border-top: 1px solid var(--border);
    }
    nav a { flex-direction: column; justify-content: center; gap: .1rem; padding: 0; border-radius: 0; font-size: .75rem; position: relative; color: var(--muted); }
    nav a.active { background: none; }
    .count { position: absolute; top: 3px; left: calc(50% + 6px); margin: 0; font-size: .68rem; padding: 0 .35rem; }
    main { padding: 1rem 1rem calc(var(--tabs) + 1.5rem); }
  }
</style>
