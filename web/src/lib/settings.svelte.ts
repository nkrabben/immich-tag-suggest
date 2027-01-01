// Settings shared by the /settings/* pages.
import { api } from './api';
import { refreshStatus, toast } from './stores.svelte';

export type Settings = {
  schedule_cron: string; timezone: string | null; show_suggested_in_immich: boolean; auto_track_min_photos: number | null;
  dry_run: boolean; exclude_tags: { id: string; name: string }[]; skip_locked: boolean; backup_keep: number;
  env: { dry_run_forced: boolean; immich_url: string; immich_public_url: string; api_key_set: boolean };
};

export class SettingsForm {
  st = $state<Settings | null>(null);
  busy = $state(false);

  constructor(private loaded: (s: Settings) => unknown = () => {}) {}

  load = async () => {
    try {
      this.st = await api.get<Settings>('/api/settings');
      await this.loaded(this.st);
    } catch (e: any) {
      toast(e.message, 'error');
    }
  };

  save = async (body: Record<string, unknown>) => {
    this.busy = true;
    try {
      const r = await api.put<any>('/api/settings', body);
      if (r.applied) toast(`Applied ${r.applied.applied} change(s)${r.applied.failed ? `, ${r.applied.failed} failed` : ''}`);
      else if (r.discarded != null) toast(`Discarded ${r.discarded} queued change(s)`);
      else if (r.expired) toast(`Saved · ${r.expired} pending suggestion${r.expired === 1 ? '' : 's'} removed`);
      else toast('Saved');
    } catch (e: any) {
      toast(e.message, 'error');
    } finally {
      await this.load(); // on failure too: puts the controls back
      refreshStatus();
      this.busy = false;
    }
  };
}
