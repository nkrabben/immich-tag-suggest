// Thin fetch wrapper. Errors carry the server's `detail` message.

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const r = await fetch(path, {
    method,
    headers: body === undefined ? {} : { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: 'same-origin'
  });
  if (r.status === 204) return undefined as T;
  const text = await r.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!r.ok) {
    const msg = typeof data?.detail === 'string' ? data.detail : `HTTP ${r.status}`;
    if (r.status === 401) window.dispatchEvent(new CustomEvent('tagger:unauthorized'));
    throw new ApiError(r.status, msg);
  }
  return data as T;
}

export const api = {
  get: <T>(p: string) => req<T>('GET', p),
  post: <T>(p: string, b: unknown = {}) => req<T>('POST', p, b),
  patch: <T>(p: string, b: unknown) => req<T>('PATCH', p, b),
  put: <T>(p: string, b: unknown) => req<T>('PUT', p, b),
  del: <T>(p: string) => req<T>('DELETE', p)
};

/** Photos changed in one go, at most (PICK_MAX in categories.py). */
export const PICK_MAX = 200;

// ---- types (mirror src/tagger/api/*.py) ------------------------------------------

export interface Banner { kind: 'error' | 'warning' | 'info'; id: string; message: string }
export interface Run {
  id: number; trigger: string; full: boolean; status: string; started_at: string; finished_at: string | null;
  duration_s: number | null; assets_scanned: number; suggestions_created: number; error_text: string | null;
  clip_dim: number | null; immich_version: string | null;
}
export interface TagCounts { pending: number; accepted: number; rejected: number; accept_rate: number | null }
export interface Status {
  last_run: Run | null; running_run_id: number | null; next_run: string | null; nightly_tags: number; pending_total: number;
  new_tags: number; mistakes: number | null; similar: number | null; tags: ({ id: number; name: string; enabled: boolean; status: string; scheduled: boolean } & TagCounts)[];
  dry_run: { on: boolean; forced: boolean; queued: number }; banners: Banner[];
}
export interface Tag extends TagCounts {
  id: number; immich_tag_id: string; name: string; enabled: boolean; status: string; method: string;
  threshold: number | null; max_suggestions_per_run: number; include_descendants: boolean; scheduled: boolean;
  positive_count: number; negative_count: number; last_trained_at: string | null;
  last_run: { method: string | null; threshold_used: number | null; cv_recall: number | null; error_text: string | null } | null;
}
/** Any Immich tag of the owner's (GET /api/tags/tree). */
export interface TreeTag {
  id: string; name: string; short: string; parent_id: string | null; photo_count: number;
  tracked: Tag | null; discovered: 'new' | 'tracked' | 'ignored' | null;
  unused: boolean; // on no photo at all, and nor is any tag inside it
  in_sorting: boolean; immich_url: string;
}
export interface Item {
  id: number; asset_id: string; owner_id: string; owner_name: string; writable: boolean; score: number;
  server: string | null; // null = the main Immich server
  status: string; thumb: string; immich_url: string | null; video: boolean;
}
export interface Page {
  tag: { id: number; name: string }; items: Item[]; next: string | null;
  counts: Record<'pending' | 'accepted' | 'rejected' | 'expired', number>;
  owners: { id: string; name: string; mine: boolean }[];
}

export function fmtTime(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : '—';
}

export function fmtDuration(s: number | null): string {
  if (s == null) return '—';
  if (s < 60) return `${s.toFixed(1)} s`;
  return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
}
