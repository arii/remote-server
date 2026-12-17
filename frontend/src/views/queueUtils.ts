import type { DispatchItem } from '../apiTypes';

// One repo group in the queue view: every item for the repo,
// queued first, then by issue number.
export interface DispatchRepoGroup {
  repo: string;
  items: DispatchItem[];
}

export function groupQueueByRepo(items: DispatchItem[]): DispatchRepoGroup[] {
  const byRepo = new Map<string, DispatchItem[]>();
  for (const item of items) {
    const list = byRepo.get(item.repo) ?? [];
    list.push(item);
    byRepo.set(item.repo, list);
  }
  const rank = (state: string): number => {
    if (state === 'queued') return 0;
    if (state === 'running') return 1;
    if (state === 'failed') return 2;
    return 3;
  };
  return [...byRepo.entries()]
    .map(([repo, group]) => ({
      repo,
      items: [...group].sort(
        (a, b) => rank(a.state) - rank(b.state) || a.issue - b.issue,
      ),
    }))
    .sort((a, b) => (a.repo < b.repo ? -1 : a.repo > b.repo ? 1 : 0));
}

// Auto-refresh while an item is still queued or running.
export function queueListActive(items: DispatchItem[]): boolean {
  return items.some((i) => i.state === 'queued' || i.state === 'running');
}

// The one count source for badge, header and drawer (#2044):
// active means waiting or in flight; total is the history size.
export function queueCounts(items: DispatchItem[]): { active: number; total: number } {
  return {
    active: items.filter((i) => i.state === 'queued' || i.state === 'running').length,
    total: items.length,
  };
}

// Short age for a queue row, e.g. "added 3d ago". Empty when the
// snapshot carries no usable timestamp.
function queueAge(addedAt: number | null | undefined, nowMs: number = Date.now()): string {
  if (!addedAt) return '';
  const days = Math.floor((nowMs - addedAt * 1000) / 86_400_000);
  if (days < 0) return '';
  if (days === 0) return 'added today';
  if (days === 1) return 'added 1d ago';
  return `added ${days}d ago`;
}

// Human state line for a queue row. Terminal rows surface the
// recorded detail; every row names its age when known.
export function queueRowMeta(item: DispatchItem): string {
  const age = queueAge(item.added_at);
  const suffix = age ? ` · ${age}` : '';
  if (item.state === 'retired') {
    // Frozen history: no cancel or retry exists, and the row says
    // so instead of implying controls are merely missing (#2044).
    return `retired · dispatch retired, no cancel or retry${suffix}`;
  }
  if (item.state === 'queued') return `queued${suffix}`;
  if (item.state === 'running') return `running${suffix}`;
  if (item.detail) return `${item.state} · ${item.detail}${suffix}`;
  return `${item.state}${suffix}`;
}
