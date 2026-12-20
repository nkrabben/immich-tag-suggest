// App-wide reactive state (Svelte 5 runes in a module).
import { api, type Status } from './api';

export const toasts = $state<{ id: number; kind: 'error' | 'info'; text: string }[]>([]);
let nextToast = 1;

export function toast(text: string, kind: 'error' | 'info' = 'info') {
  const id = nextToast++;
  toasts.push({ id, kind, text });
  setTimeout(() => {
    const i = toasts.findIndex((t) => t.id === id);
    if (i >= 0) toasts.splice(i, 1);
  }, kind === 'error' ? 8000 : 3000);
}

// Status is shared by the banners, the sidebar badge and the dashboard.
export const app = $state<{ status: Status | null }>({ status: null });

export async function refreshStatus() {
  try {
    app.status = await api.get<Status>('/api/status');
  } catch {
    /* banners just stay stale; pages show their own errors */
  }
}
