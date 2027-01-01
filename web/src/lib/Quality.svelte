<script lang="ts">
  // How many of a tag's suggestions were accepted, month by month, and what that says about the threshold.
  import { api, type Tag } from '$lib/api';

  type Month = { month: string; accepted: number; rejected: number };
  type Advice = { kind: 'few' | 'fine' | 'raise' | 'lower'; decided: number; needed: number; now?: number;
    threshold?: number; spared?: number; rejected?: number; missed?: number; accepted?: number };
  let { tag, use }: { tag: Tag; use: (threshold: number) => void } = $props();

  let q = $state.raw<{ months: Month[]; advice: Advice } | null>(null);
  let err = $state('');
  let shown = $state<number | null>(null); // the month pointed at

  $effect(() => {
    api.get<NonNullable<typeof q>>(`/api/tags/${tag.id}/quality`).then((r) => (q = r), (e) => (err = e.message));
  });

  const n = (m: Month) => m.accepted + m.rejected;
  const rate = (m: Month) => Math.round((100 * m.accepted) / n(m));
  const name = (m: Month, long = false) =>
    new Date(`${m.month}-15T12:00`).toLocaleDateString(undefined, long ? { month: 'long', year: 'numeric' } : { month: 'short' });
  const say = (m: Month) => (n(m) ? `${rate(m)}% accepted: ${m.accepted} of ${n(m)}` : 'Nothing reviewed');
</script>

{#if err}<p class="err small">{err}</p>{/if}
{#if q?.months.length}
  {const point = $derived(shown == null ? null : q.months[shown])}
  <div class="quality" data-testid="quality">
    <h3>Suggestions accepted per month</h3>
    <p class="read" aria-live="polite">{#if point}<b>{name(point, true)}</b> · {say(point)}{:else}<span class="muted">Tap a month for its numbers.</span>{/if}</p>
    <div class="plot">
      <div class="scale" aria-hidden="true"><span>100%</span><span>50%</span><span>0%</span></div>
      <div class="bars" role="group" aria-label="Share of suggestions accepted, per month" onpointerleave={() => (shown = null)}>
        {#each q.months as m, i (m.month)}
          <button class={['col', { on: shown === i }]} aria-label="{name(m, true)}: {say(m)}"
            onpointerenter={() => (shown = i)} onfocus={() => (shown = i)} onclick={() => (shown = i)} onblur={() => (shown = null)}>
            {#if n(m)}<span class="mark" style:height="max(2px, {rate(m)}%)"></span>{/if}
          </button>
        {/each}
      </div>
      <div class="months" aria-hidden="true">{#each q.months as m (m.month)}<span>{name(m)}</span>{/each}</div>
    </div>
    <details>
      <summary class="small">As a table</summary>
      <table>
        <thead><tr><th>Month</th><th>Accepted</th><th>Rejected</th><th>Rate</th></tr></thead>
        <tbody>{#each q.months as m (m.month)}<tr><td>{name(m, true)}</td><td>{m.accepted}</td><td>{m.rejected}</td><td>{n(m) ? `${rate(m)}%` : '—'}</td></tr>{/each}</tbody>
      </table>
    </details>
  </div>
{/if}
{#if q}
  {const a = $derived(q.advice)}
  <p class="small" data-testid="advice">
    {#if a.kind === 'raise'}
      A threshold of <b>{a.threshold}</b> (now {a.now?.toFixed(3)}) would have left out {a.spared} of the last {a.rejected} photos you rejected,
      and {a.missed} of the {a.accepted} you accepted.
      <button onclick={() => use(a.threshold!)}>Use {a.threshold}</button>
    {:else if a.kind === 'lower'}
      You accept nearly everything, also the least certain ones. A threshold below {a.now?.toFixed(3)} would probably find more.
      After changing it, a full rescan looks at the older photos again.
    {:else if a.kind === 'fine'}<span class="muted">Your last {a.decided} decisions give no reason to change the threshold.</span>
    {:else}<span class="muted">Advice on the threshold needs {a.needed} reviewed suggestions; so far {a.decided} count.</span>{/if}
  </p>
{/if}

<style>
  .quality { margin: 1rem 0 .5rem; max-width: 36rem; }
  h3 { margin: 0; font-size: .95rem; font-weight: 600; }
  .read { margin: .2rem 0 .5rem; min-height: 1.4em; font-size: .85rem; }
  .plot { display: grid; grid-template-columns: auto 1fr; column-gap: .5rem; }
  .scale { display: flex; flex-direction: column; justify-content: space-between; height: calc(120px + .72rem); margin: -.36rem 0; font-size: .72rem; line-height: 1; color: var(--muted); text-align: right; }
  .bars { display: flex; height: 120px; border-bottom: 1px solid var(--border);
    background: linear-gradient(var(--border), var(--border)) 0 0 / 100% 1px no-repeat, linear-gradient(var(--border), var(--border)) 0 50% / 100% 1px no-repeat; }
  /* The whole column can be pointed at, not only its bar. */
  .col { flex: 1; max-width: 60px; min-width: 0; height: 100%; display: flex; align-items: flex-end; justify-content: center; padding: 0 1px; border: none; border-radius: 0; background: none; }
  .col.on { background: color-mix(in srgb, var(--muted) 14%, transparent); }
  .mark { width: 100%; max-width: 24px; background: #257de0; border-radius: 4px 4px 0 0; }
  @media (prefers-color-scheme: dark) { .mark { background: #338ced; } }
  .months { grid-column: 2; display: flex; font-size: .72rem; color: var(--muted); }
  .months span { flex: 1; max-width: 60px; min-width: 0; text-align: center; padding-top: .25rem; overflow: hidden; }
  details { margin: .5rem 0; }
  summary { cursor: pointer; color: var(--muted); }
  td { font-variant-numeric: tabular-nums; }
</style>
