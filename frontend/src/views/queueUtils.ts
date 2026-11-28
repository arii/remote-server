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

// Auto-refresh gate, mirroring jobsListActive: the queue refetches
// on an interval only while an item is still queued or running, so
// an idle Queue view makes no traffic.
export function queueListActive(items: DispatchItem[]): boolean {
  return items.some((i) => i.state === 'queued' || i.state === 'running');
}

// A row the gates check marked not-ready must not be offered for
// dispatch anywhere in the console: the row tap, the per-repo tap
// and Dispatch-all all skip it. Unknown (never checked) rows stay
// eligible; the server still re-checks live on every start.
export function gateBlocked(ready: boolean | null | undefined): boolean {
  return ready === false;
}

// Next dispatchable item in a group: the first queued, unblocked row.
// null when the group has nothing to dispatch (per-repo taps disable).
export function nextDispatchable(
  group: DispatchRepoGroup,
  readyByKey: Record<string, boolean> = {},
): DispatchItem | null {
  return (
    group.items.find(
      (i) => i.state === 'queued' && !gateBlocked(readyByKey[queueItemKey(i.repo, i.issue)]),
    ) ?? null
  );
}

// Cross-group sweep for Dispatch-all: every queued, unblocked row
// across every group, in group/item order. Gates stay server-side
// (each start re-checks live; 409s report per item), so the sweep
// needs no gate snapshot to be correct.
export function allQueuedAcrossGroups(
  groups: DispatchRepoGroup[],
  readyByKey: Record<string, boolean> = {},
): DispatchItem[] {
  return groups.flatMap((g) =>
    g.items.filter(
      (i) => i.state === 'queued' && !gateBlocked(readyByKey[queueItemKey(i.repo, i.issue)]),
    ),
  );
}

// Stable key for one queue row, shared by gates/ready state.
export function queueItemKey(repo: string, issue: number): string {
  return `${repo}#${issue}`;
}

// Human state line for a queue row. Terminal rows surface the
// recorded detail; live rows stay terse.
export function queueRowMeta(item: DispatchItem): string {
  if (item.state === 'queued') return 'queued';
  if (item.state === 'running') return 'running';
  if (item.detail) return `${item.state} · ${item.detail}`;
  return item.state;
}

// Dispatch tap enablement per row: queued rows dispatch, running
// rows wait (can cancel with confirm), failed rows offer Retry
// (fresh vs resume), other terminal rows re-dispatch or clear.
export function queueRowActions(state: string): { dispatch: boolean; cancel: boolean; retry: boolean } {
  if (state === 'queued') return { dispatch: true, cancel: true, retry: false };
  if (state === 'running') return { dispatch: false, cancel: true, retry: false };
  if (state === 'failed') return { dispatch: false, cancel: true, retry: true };
  return { dispatch: true, cancel: true, retry: false };
}

// Blocked-dispatch notice from a 409 reason: the server joins gate
// reasons with '; ', so split them back into lines.
export function splitBlockReasons(detail: string): string[] {
  return detail
    .split(';')
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

// Issue number from the Queue box: "#12", "12" and " 12 " all give
// "12"; anything else is null so the Queue button can stay disabled.
export function parseIssueNumber(raw: string): string | null {
  const n = raw.trim().replace(/^#+/, '');
  return /^\d+$/.test(n) ? n : null;
}
