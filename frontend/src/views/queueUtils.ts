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

// Human state line for a queue row. Terminal rows surface the
// recorded detail; live rows stay terse.
export function queueRowMeta(item: DispatchItem): string {
  if (item.state === 'queued') return 'queued';
  if (item.state === 'running') return 'running';
  if (item.detail) return `${item.state} · ${item.detail}`;
  return item.state;
}

// Normalize a numeric issue reference for the Jobs view.
export function parseIssueNumber(raw: string): string | null {
  const n = raw.trim().replace(/^#+/, '');
  return /^\d+$/.test(n) ? n : null;
}
