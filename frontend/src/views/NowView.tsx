import { useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import Dialog from '../components/Dialog';
import TapToFire from '../components/TapToFire';
import { ALL_REPOS, isRollupRepo } from '../components/RepoPicker';
import { inRepoScope } from './historyUtils';
import type { RepoInfo } from '../reviewTypes';
import {
  apiUrl,
  createIssue,
  fetchInbox,
  fetchJobs,
  fetchSnoozed,
  fetchRepoLabels,
  postActionHref,
  snoozeAttention,
  startAuthedInterval,
  unsnoozeAttention,
  warmViewCaches,
} from '../apiClient';
import type { InboxFeed, NowIssue, NowPr, SnoozedRow, SystemHealthResponse } from '../apiClient';
import type { JobRecord } from '../apiTypes';
import type { AttentionItem } from '../attentionTypes';
import { deriveCardLabels } from '../attentionFilters';
import { loadInbox, loadInboxEmpty } from '../mocks/inbox';
import { ContainerPills, HostTelemetry, relativeStamp, StackHealth, TwTObservability } from './ObservabilitySection';
import DirtyReposStrip from './DirtyReposStrip';
import { repairIssueSeed } from './ReviewView';
import type { RepoAction, RepoActionResponse } from '../apiClient';
import { loadJobs, useMock } from './mockViews';

function isGetAction(item: AttentionItem): boolean {
  return item.action.method.toUpperCase() === 'GET';
}

async function firePostAction(item: AttentionItem): Promise<void> {
  // Central outbox: offline taps queue + throw visibly instead of
  // failing with no recourse (issue #404).
  await postActionHref(item.action.href, { intent: item.action.intent, confirmed: true });
}

// GET action navigation (issue #464): backend hrefs point at JSON
// endpoints whose payloads already have in-app surfaces. Navigate
// there instead of fetching-and-discarding. Unknown hrefs keep the
// fetch-summary fallback. Actions must never render as plain links:
// that navigates the SPA away to raw JSON.
export type AttentionNavTarget = 'jobs' | 'review' | 'history' | 'briefing' | 'chat';

export function resolveAttentionTarget(href: string): AttentionNavTarget | null {
  const path = href.split('?')[0].split('#')[0].replace(/^\/+/, '');
  if (path === 'api/jobs' || path.startsWith('api/jobs/')) return 'jobs';
  if (path === 'api/prs' || path.startsWith('api/prs/')) return 'review';
  if (path === 'api/workflow-health') return 'history';
  if (path === 'api/notifications/status') return 'briefing';
  if (path === 'api/agents/budget') return 'chat';
  return null;
}

export type AttentionNavTab = 'history' | 'briefing' | 'chat';

async function fireGetAction(item: AttentionItem): Promise<string> {
  const resp = await fetch(apiUrl(item.action.href), { method: 'GET' });
  if (!resp.ok) throw new Error(`Action failed: ${resp.status}`);
  let summary = '';
  try {
    const body: unknown = await resp.json();
    if (body && typeof body === 'object') {
      const o = body as Record<string, unknown>;
      const cand = o.message ?? o.detail ?? o.status ?? o.url;
      if (typeof cand === 'string' && cand) summary = cand;
    }
  } catch {
    summary = '';
  }
  return summary ? `${item.action.label}: ${summary}` : `${item.action.label}: done.`;
}

function formatStamp(epochSeconds: number): string {
  if (!epochSeconds) return 'unknown time';
  return new Date(epochSeconds * 1000).toLocaleString();
}

// Live queue cadence: re-fetch fast while items need the operator or
// repos are still being read, back off to a slow heartbeat when clear.
export function nowPollMs(itemCount: number, uncheckedCount = 0): number {
  return itemCount > 0 || uncheckedCount > 0 ? 15000 : 60000;
}

// Busy-guard feedback (issue #1010): a tap landing while a snooze is
// in flight must surface a notice — silently dropping it leaves the
// controls reading dead. Null when idle (no notice).
export const SNOOZE_BUSY_NOTICE =
  'A snooze is already in progress — try again in a moment.';

export function snoozeBusyNotice(snoozeBusy: string | null): string | null {
  return snoozeBusy === null ? null : SNOOZE_BUSY_NOTICE;
}

export function snoozePresetLabel(minutes: number): string {
  return minutes >= 60 ? `Snooze ${minutes / 60}h` : `Snooze ${minutes}m`;
}

export interface SnoozedEntry {
  until: number;
  title: string;
}

// Drop stubs that no longer apply: expired ones (the item resurfaces
// on its own) and stubs whose item is back in the list (server truth
// wins over optimism).
export function reconcileSnoozed(
  prev: Record<string, SnoozedEntry>,
  liveIds: string[],
  nowSec: number,
): Record<string, SnoozedEntry> {
  const next: Record<string, SnoozedEntry> = {};
  for (const [id, entry] of Object.entries(prev)) {
    if (entry.until > nowSec && !liveIds.includes(id)) next[id] = entry;
  }
  return next;
}

// Server rows hydrate stubs for ids this session never snoozed
// itself (issue #1030). Local optimism wins only when newer — an
// in-flight snooze racing the server write — otherwise the server
// is the truth.
export function mergeServerSnoozed(
  prev: Record<string, SnoozedEntry>,
  rows: SnoozedRow[],
  liveIds: string[],
  nowSec: number,
): Record<string, SnoozedEntry> {
  const next: Record<string, SnoozedEntry> = {};
  for (const row of rows) {
    if (row.until > nowSec && !liveIds.includes(row.id)) {
      next[row.id] = { until: row.until, title: row.title || row.id };
    }
  }
  for (const [id, entry] of Object.entries(prev)) {
    if (entry.until > nowSec && !liveIds.includes(id)) {
      const cur = next[id];
      if (!cur || entry.until > cur.until) next[id] = entry;
    }
  }
  return reconcileSnoozed(next, liveIds, nowSec);
}

// Snooze-aware partition (issue #1109.6): the feed carries snoozed
// items until the server drops them, so grouping the raw feed shows
// one workflow twice with different counts (snoozed ×N plus an
// active collapsed ×M). Active groups render from unsnoozed members
// only; snoozed members join the snoozed section — each workflow
// then has a single consistent count per section.
export function partitionAttention(
  items: AttentionItem[],
  snoozed: Record<string, unknown>,
): { active: AttentionItem[]; snoozed: AttentionItem[] } {
  const active: AttentionItem[] = [];
  const snoozedItems: AttentionItem[] = [];
  for (const item of items) {
    (snoozed[item.id] ? snoozedItems : active).push(item);
  }
  return { active, snoozed: snoozedItems };
}

// Stubs for snoozed ids missing from the live list (the undo row);
// present ids render their stub inline instead.
export function snoozedRows(
  snoozed: Record<string, SnoozedEntry>,
  liveIds: string[],
): Array<[string, SnoozedEntry]> {
  return Object.entries(snoozed).filter(([id]) => !liveIds.includes(id));
}

export function SnoozedStub({
  itemId,
  title,
  until,
  busy,
  onUnsnooze,
}: {
  itemId: string;
  title: string;
  until: number;
  busy: boolean;
  onUnsnooze: () => void;
}) {
  return (
    <li className="detail" data-testid={`now-snoozed-${itemId}`}>
      <span className="row-title">Snoozed: {title}</span>
      <p className="row-meta">Hidden until {formatStamp(until)}</p>
      <div className="actions">
        <button
          type="button"
          data-testid={`unsnooze-${itemId}`}
          disabled={busy}
          onClick={onUnsnooze}
        >
          {busy ? 'Unsnoozing…' : 'Unsnooze'}
        </button>
      </div>
    </li>
  );
}

// Live infra state (issue #931): the Containers section renders
// only when the stack is degraded — a healthy stack collapses
// into the header status pill, and the Status drawer is the
// inspecting path for host telemetry + per-container logs.
export function ContainersSection({
  health,
  onOpenStats,
  onFilterHistory,
}: {
  health: SystemHealthResponse | null;
  onOpenStats?: (service?: string) => void;
  onFilterHistory?: (service: string) => void;
}) {
  const allUp =
    health !== null &&
    health.containers.length > 0 &&
    health.containers.every(
      (c) =>
        (c.state ?? '').toLowerCase() === 'running' &&
        (c.health ?? '').toLowerCase() !== 'unhealthy',
    );
  if (!health || allUp) return null;
  return (
    <section data-testid="now-containers" aria-label="Containers">
      <h2>Containers</h2>
      <HostTelemetry health={health} />
      <ContainerPills
        containers={health.containers}
        error={health.containers_error}
        onOpenStats={onOpenStats}
        onFilterHistory={onFilterHistory}
      />
    </section>
  );
}

// Guided empty state (issue #809): what lands here plus the
// one-tap first action (opens the Jobs section to run a check).
export function NowEmptyState({ unchecked, onRunCheck }: { unchecked: number; onRunCheck: () => void }) {
  // Never "nothing" while a repo is missing.
  if (unchecked > 0) {
    return (
      <p data-testid="now-empty-partial">
        Nothing found in the repos checked so far. {unchecked} {unchecked === 1 ? 'is' : 'are'} missing.
      </p>
    );
  }
  return (
    <div data-testid="now-empty">
      <h3>Nothing queued right now</h3>
      <p className="row-meta">Failures, approvals and open pull requests will land here.</p>
      <div className="actions">
        <button type="button" data-testid="now-empty-jobs" onClick={onRunCheck}>
          Run a check
        </button>
      </div>
    </div>
  );
}

export function RepoTag({ repo }: { repo: string }) {
  return (
    <span className="repo-chip" data-testid={`now-repo-${repo}`}>
      {repo}
    </span>
  );
}

// Ask-agent seed (issue #723): always the row's own repo, never
// the view repo — a foreign row must still seed its own context.
export function askAgentSeed(item: AttentionItem): string {
  return `${item.title} (${item.repo}): ${item.detail}`;
}

// Retry pre-flight (issue #935): a skipped pull whose checkout is
// diverged or dirty fails again deterministically, so Retry pull
// must not sit in the primary slot for those rows. The block is
// read off the skip detail (the same text the operator sees) plus
// the checkout's dirty flag when known.
export type RetryBlock = 'diverged' | 'dirty';

export function retryBlock(item: AttentionItem): RetryBlock | null {
  if (item.kind !== 'skipped-webhook') return null;
  const detail = item.detail.toLowerCase();
  if (detail.includes('not ff-able') || detail.includes('diverg')) return 'diverged';
  if (detail.includes('dirty') || detail.includes('local changes')) return 'dirty';
  return null;
}

export function retryBlocked(
  item: AttentionItem,
  repoInfo?: RepoInfo | null,
): RetryBlock | null {
  const block = retryBlock(item);
  if (block) return block;
  if (item.kind === 'skipped-webhook' && repoInfo && repoInfo.clean === false) {
    return 'dirty';
  }
  return null;
}

function retryBlockWarning(block: RetryBlock): string {
  return block === 'diverged'
    ? 'Retry will fail until the local commits are rebased onto the remote default.'
    : 'Retry will fail until the local changes are stashed or committed.';
}

// Ask-agent modes (issue #935): the operator picks read-only
// diagnosis or an auto-fix in a worktree; both send the row seed
// with the mode as an explicit instruction prefix.
export type AskAgentMode = 'diagnose' | 'fix';

export function askAgentPrompt(item: AttentionItem, mode: AskAgentMode): string {
  const seed = askAgentSeed(item);
  return mode === 'diagnose'
    ? `Read-only diagnosis — do not modify any files. Inspect and explain: ${seed}`
    : `Auto-fix in a worktree — inspect, fix, and verify: ${seed}`;
}

function sevClass(severity: string): string {
  const s = severity.toLowerCase();
  if (s === 'crit' || s === 'critical') return 'sev sev-crit';
  if (s === 'warn' || s === 'warning') return 'sev sev-warn';
  return 'sev sev-info';
}

// The pill says the severity in a word. The internal kind
// ("failing-run") is not shown: the title already says what failed.
function sevLabel(severity: string): string {
  const s = severity.toLowerCase();
  if (s === 'crit' || s === 'critical') return 'critical';
  if (s === 'warn' || s === 'warning') return 'warning';
  return 'info';
}

export function ReportDialog({
  initialBody,
  availableLabels = [],
  onSubmit,
  onCancel,
  returnFocusTo,
}: {
  initialBody: string;
  availableLabels?: string[];
  onSubmit: (title: string, body: string, labels: string[]) => void;
  onCancel: () => void;
  returnFocusTo?: string;
}) {
  const [title, setTitle] = useState('');
  const [body, setBody] = useState(initialBody);
  const [labels, setLabels] = useState<string[]>([]);
  function toggleLabel(name: string) {
    setLabels((prev) => (prev.includes(name) ? prev.filter((l) => l !== name) : [...prev, name]));
  }
  // Inline (non-modal) dialog: labelled, Escape-dismissible, focus lands in
  // the title field on open. No focus trap: the page behind stays usable.
  // Escape, outside-tap, and focus return live in the shared Dialog
  // wrapper (issue #1128); the inner form keeps its submit only.
  return (
    <Dialog
      open
      onClose={onCancel}
      modal={false}
      label="Report a bug"
      testId="report-dialog"
      className="detail"
      returnFocusTo={returnFocusTo}
    >
    <form
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit(title.trim(), body, labels);
      }}
    >
      <div className="dialog-head">
        <p className="row-meta" role="heading" aria-level={2}>
          Report a bug
        </p>
        <button type="button" data-testid="report-close" aria-label="Close" onClick={onCancel}>
          ✕
        </button>
      </div>
      <label className="row-meta" htmlFor="report-title">
        Bug title (required){' '}
        <input
          id="report-title"
          data-testid="report-title"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          required
          aria-required="true"
          autoFocus
        />
      </label>
      <label className="row-meta" htmlFor="report-body">
        Details (optional){' '}
        <textarea
          id="report-body"
          data-testid="report-body"
          value={body}
          onChange={(e) => setBody(e.target.value)}
        />
      </label>
      {availableLabels.length > 0 && (
        <details data-testid="report-labels">
          <summary className="row-meta">
            Labels (optional){labels.length > 0 ? ` — ${labels.length} selected` : ''}
          </summary>
          <div className="chip-row">
            {availableLabels.map((name) => (
              <label key={name} className="label-chip">
                <input
                  type="checkbox"
                  data-testid={`report-label-${name}`}
                  checked={labels.includes(name)}
                  onChange={() => toggleLabel(name)}
                />{' '}
                {name}
              </label>
            ))}
          </div>
        </details>
      )}
      <div className="actions">
        <button type="submit" data-testid="report-submit" disabled={!title.trim()}>
          File bug
        </button>
        {!title.trim() && (
          <span className="row-meta" data-testid="report-submit-hint">
            Enter a title to enable File bug.
          </span>
        )}
        <button type="button" data-testid="report-cancel" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
    </Dialog>
  );
}

export function ActionControl({
  item,
  onDone,
  onError,
  onSection,
  onTab,
}: {
  item: AttentionItem;
  onDone: (title: string) => void;
  onError: (message: string) => void;
  onSection: (section: 'review' | 'jobs') => void;
  onTab: (tab: AttentionNavTab) => void;
}) {
  // Items without an action (e.g. informational crit items like the
  // skills-verification notice) render no button — never a POST to "".
  if (!item.action.label || !item.action.href) return null;
  async function handlePost() {
    try {
      await firePostAction(item);
      onDone(item.title);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    }
  }
  async function handleGet() {
    const target = resolveAttentionTarget(item.action.href);
    if (target === 'jobs') {
      onSection('jobs');
      return;
    }
    if (target === 'review') {
      onSection('review');
      return;
    }
    if (target !== null) {
      onTab(target);
      return;
    }
    try {
      onDone(await fireGetAction(item));
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    }
  }
  if (isGetAction(item)) {
    return (
      <button type="button" className="btn-primary" onClick={() => void handleGet()}>
        {item.action.label}
      </button>
    );
  }
  if (item.action.destructive) {
    return (
      <TapToFire
        label={item.action.label}
        confirm="This cannot be undone."
        testid={`now-action-${item.id}`}
        onFire={() => void handlePost()}
      />
    );
  }
  return (
    <button type="button" className="btn-primary" onClick={() => void handlePost()}>
      {item.action.label}
    </button>
  );
}

const SEV_RANK: Record<string, number> = {
  crit: 0,
  critical: 0,
  warn: 1,
  warning: 1,
  info: 2,
};

// Repeating-failure grouping (issue #839): one accordion row per
// kind + title instead of one card per repeat. Members keep feed
// order; the group severity is the worst member rank.
export interface AttentionGroup {
  key: string;
  kind: string;
  title: string;
  severity: string;
  items: AttentionItem[];
  firstSeen: number;
  lastSeen: number;
}

export function attentionGroupKey(item: AttentionItem): string {
  return `${item.kind}‖${item.title}`;
}

function groupWorstSeverity(items: AttentionItem[]): string {
  let worst = items[0].severity;
  let worstRank = SEV_RANK[worst.toLowerCase()] ?? 2;
  for (const item of items) {
    const rank = SEV_RANK[item.severity.toLowerCase()] ?? 2;
    if (rank < worstRank) {
      worst = item.severity;
      worstRank = rank;
    }
  }
  return worst;
}

// Card display title (issue #1109.8): the backend title stands, but a
// blank (or bare "Attention") title reads back one bracket tag from
// the body — "[CI] 2 failing: build…" titles as "CI" — instead of a
// blank or generic chip.
export function cardDisplayTitle(item: AttentionItem): string {
  return deriveCardLabels(item.title, (item.detail || '').split('\n'));
}

export function groupAttentionItems(items: AttentionItem[]): AttentionGroup[] {
  const groups = new Map<string, AttentionItem[]>();
  for (const item of items) {
    const key = attentionGroupKey(item);
    const list = groups.get(key);
    if (list) list.push(item);
    else groups.set(key, [item]);
  }
  return [...groups.entries()].map(([key, members]) => {
    const stamps = members.map((m) => m.created_at).filter((t) => t > 0);
    return {
      key,
      kind: members[0].kind,
      title: members[0].title,
      severity: groupWorstSeverity(members),
      items: members,
      firstSeen: stamps.length > 0 ? Math.min(...stamps) : 0,
      lastSeen: stamps.length > 0 ? Math.max(...stamps) : 0,
    };
  });
}

export function groupSeenText(group: AttentionGroup): string {
  if (!group.firstSeen) return 'unknown time';
  if (group.items.length < 2 || group.firstSeen === group.lastSeen) {
    return relativeStamp(group.firstSeen);
  }
  return `first ${relativeStamp(group.firstSeen)} · last ${relativeStamp(group.lastSeen)}`;
}

// Console self-deploy action (engine allowlist): the last deploy
// age is the newest deploy-buttons run's start.
export const DEPLOY_ACTION = 'deploy-buttons';

export function lastDeployAt(jobs: JobRecord[]): number | null {
  let best: number | null = null;
  for (const job of jobs) {
    if ((job.kind ?? job.name ?? '') !== DEPLOY_ACTION) continue;
    const at = job.at ?? job.created_at ?? null;
    if (typeof at !== 'number' || !at) continue;
    if (best === null || at > best) best = at;
  }
  return best;
}

// Do next puts failures first, oldest first within a severity.
export function sortAttentionGroups(groups: AttentionGroup[]): AttentionGroup[] {
  const rank = (g: AttentionGroup) => SEV_RANK[g.severity.toLowerCase()] ?? 2;
  return [...groups].sort((a, b) => rank(a) - rank(b) || a.firstSeen - b.firstSeen);
}

const DO_NEXT_SHOWN = 3;

// An alert with no new failure in two weeks is old news. It folds below
// the pull requests so it cannot push today's work off the screen.
const STALE_ALERT_DAYS = 14;

export function isStaleGroup(group: AttentionGroup, nowSeconds = Date.now() / 1000): boolean {
  return group.lastSeen > 0 && nowSeconds - group.lastSeen > STALE_ALERT_DAYS * 86400;
}

// Right after a restart most repos can be unread for a moment. All their
// names would push the work off a phone screen.
export function nameSome(names: string[], shown = 4): string {
  if (names.length <= shown + 1) return names.join(', ');
  return `${names.slice(0, shown).join(', ')} and ${names.length - shown} more`;
}

// A list that keeps its first rows open and folds the rest, so one
// noisy source cannot push the next section off a phone screen.
function FoldedList({
  rows,
  shown,
  noun,
  testId,
  suffix = '',
}: {
  rows: ReactNode[];
  shown: number;
  noun: string;
  testId: string;
  suffix?: string;
}) {
  const rest = rows.length - shown;
  return (
    <>
      {shown > 0 && rows.length > 0 && (
        <ul className="session-list" data-testid={testId}>{rows.slice(0, shown)}</ul>
      )}
      {rest > 0 && (
        <details data-testid={`${testId}-more`}>
          <summary>
            {rest} {shown > 0 ? 'more ' : ''}{noun}{rest === 1 ? '' : 's'}{suffix}
          </summary>
          <ul className="session-list">{rows.slice(shown)}</ul>
        </details>
      )}
    </>
  );
}

export function NowPrRow({ pr, onReview }: { pr: NowPr; onReview: (repo: string) => void }) {
  const ready = pr.blocked === null;
  return (
    <li className="detail" data-testid={`now-pr-${pr.repo}-${pr.number}`}>
      <h3 className="row-title">
        <RepoTag repo={pr.repo} />{' '}
        <a href={pr.url} target="_blank" rel="noreferrer">#{pr.number} {pr.title}</a>
      </h3>
      <p className="row-meta">
        {ready ? (pr.release ? 'Release, ready: merging it publishes a new version' : 'Ready to merge') : pr.isDraft ? 'Draft' : `Blocked: ${pr.blocked}`}
      </p>
      <div className="actions">
        <button
          type="button"
          className={ready ? 'btn-primary' : 'btn-secondary'}
          onClick={() => onReview(pr.repo)}
        >
          Open in Review
        </button>
      </div>
    </li>
  );
}

// Open issues by repo, most first. Issues labeled hold are only
// counted, and ready ones have their own list above.
export function issuesByRepo(issues: NowIssue[]): Array<[string, NowIssue[]]> {
  const byRepo = new Map<string, NowIssue[]>();
  for (const issue of issues) {
    if (issue.hold || issue.ready) continue;
    byRepo.set(issue.repo, [...(byRepo.get(issue.repo) ?? []), issue]);
  }
  return [...byRepo.entries()].sort((a, b) => b[1].length - a[1].length);
}

function NowIssueRow({
  issue,
  tagRepo,
  onFix,
}: {
  issue: NowIssue;
  tagRepo: boolean;
  onFix: (issue: NowIssue) => void;
}) {
  return (
    <li className={tagRepo ? 'detail' : 'now-issue'} data-testid={`now-issue-${issue.repo}-${issue.number}`}>
      <h3 className="row-title">
        {tagRepo && <><RepoTag repo={issue.repo} />{' '}</>}
        <a href={issue.url} target="_blank" rel="noreferrer">#{issue.number} {issue.title}</a>
      </h3>
      <div className="actions">
        <button
          type="button"
          className={issue.ready ? 'btn-primary' : 'btn-secondary'}
          onClick={() => onFix(issue)}
        >
          Fix with agent
        </button>
      </div>
    </li>
  );
}

export function ToFixSection({ issues, onFix }: { issues: NowIssue[]; onFix: (issue: NowIssue) => void }) {
  const held = issues.filter((i) => i.hold).length;
  const open = issues.length - held;
  const ready = issues.filter((i) => i.ready && !i.hold);
  return (
    <section aria-label="To fix" data-testid="now-to-fix">
      <h2>
        To fix: {open} issue{open === 1 ? '' : 's'}{held > 0 ? `, ${held} on hold` : ''}
      </h2>
      {open > 0 && (
        <p className="row-meta">
          {ready.length > 0
            ? `${ready.length} ready for a coding agent:`
            : 'None has the “ready” label yet. Label an issue “ready” on GitHub to list it here, or open a repo below and start one with “Fix with agent”.'}
        </p>
      )}
      <FoldedList
        testId="now-ready-issues"
        shown={DO_NEXT_SHOWN}
        noun="ready issue"
        rows={ready.map((i) => (
          <NowIssueRow key={`${i.repo}-${i.number}`} issue={i} tagRepo onFix={onFix} />
        ))}
      />
      {ready.length > 0 && ready.length < open && <p className="row-meta">The rest, by repo:</p>}
      <FoldedList
        testId="now-issue-repos"
        shown={5}
        noun="repo"
        rows={issuesByRepo(issues).map(([repo, rows]) => (
          <li key={repo} className="detail">
            <details>
              <summary>{repo} ({rows.length})</summary>
              <ul className="session-list">
                {rows.map((i) => (
                  <NowIssueRow key={i.number} issue={i} tagRepo={false} onFix={onFix} />
                ))}
              </ul>
            </details>
          </li>
        ))}
      />
    </section>
  );
}

export function attentionTargetName(href: string): string {
  const target = resolveAttentionTarget(href);
  if (!target) return 'action';
  return target.charAt(0).toUpperCase() + target.slice(1);
}

export interface AttentionRowCallbacks {
  onDone: (title: string) => void;
  onError: (message: string) => void;
  onSection: (section: 'review' | 'jobs') => void;
  onTab: (tab: AttentionNavTab) => void;
  onAskAgent: (seed: string) => void;
  onSnooze: (item: AttentionItem, minutes: number) => void;
}

// Source-line destination (#896): when the action resolves to an
// in-app target, the "opens X" run navigates there (same dispatch
// as ActionControl). Fetch-only actions render nothing (issue
// #930): the old "opens action" read as routing debug text, and
// the action button below the line already says what it does.
export function SourceDestination({
  item,
  onSection,
  onTab,
}: {
  item: AttentionItem;
  onSection: (section: 'review' | 'jobs') => void;
  onTab: (tab: AttentionNavTab) => void;
}) {
  const target = resolveAttentionTarget(item.action.href);
  const name = attentionTargetName(item.action.href);
  if (target === null) return null;
  return (
    <button
      type="button"
      className="btn-link"
      data-testid={`now-source-open-${item.id}`}
      onClick={() => {
        if (target === 'jobs' || target === 'review') onSection(target);
        else onTab(target);
      }}
    >
      {name}
    </button>
  );
}

// Concrete repo context for the source line (issue #930, #1461):
// If the attention item itself specifies a branch (e.g. failing-run on CI,
// or a PR pending approval), attribute the item to that branch.
// For remote CI runs or PRs without a known branch, do not attribute them
// to the local checkout branch.
// For local checkout items (e.g. webhooks pulling into the checkout,
// local skill verification) or callers omitting item, show checkout branch
// and dirty flag when known.
export function repoContextText(
  repo: string,
  info: RepoInfo | null | undefined,
  item?: Pick<AttentionItem, 'kind' | 'branch'> | null,
): string {
  if (item?.branch) {
    return `repo: ${repo} (${item.branch})`;
  }
  if (item && (item.kind === 'failing-run' || item.kind === 'pending-approval')) {
    return `repo: ${repo}`;
  }
  const branch = info?.branch ? ` (${info.branch})` : '';
  const dirty = info && !info.clean ? ' · dirty worktree' : '';
  return `repo: ${repo}${branch}${dirty}`;
}

// Ask-agent disclosure (issue #935): the summary never sends
// blind — expanding shows the exact prompt and context payload,
// then the operator picks Read-Only Diagnosis or Auto-Fix in
// Worktree. In the primary slot (blocked-retry cards) the summary
// carries the promoted CTA label and primary styling.
export function AskAgentControl({
  item,
  primary = false,
  label,
  onAskAgent,
}: {
  item: AttentionItem;
  primary?: boolean;
  label?: string;
  onAskAgent: (seed: string) => void;
}) {
  return (
    <details className="row-overflow ask-agent" data-testid={`ask-agent-box-${item.id}`}>
      <summary
        data-testid={`ask-agent-${item.id}`}
        className={primary ? 'btn-primary' : 'btn-secondary'}
        title="Preview the exact prompt and context before sending"
      >
        {label ?? 'Ask agent'}
      </summary>
      <div className="ask-preview" data-testid={`ask-agent-preview-${item.id}`}>
        <p className="row-meta">Context</p>
        <pre data-testid={`ask-agent-context-${item.id}`}>{askAgentSeed(item)}</pre>
        <p className="row-meta">Read-Only Diagnosis sends</p>
        <pre data-testid={`ask-agent-prompt-diagnose-${item.id}`}>
          {askAgentPrompt(item, 'diagnose')}
        </pre>
        <p className="row-meta">Auto-Fix in Worktree sends</p>
        <pre data-testid={`ask-agent-prompt-fix-${item.id}`}>{askAgentPrompt(item, 'fix')}</pre>
        <div className="actions">
          <button
            type="button"
            data-testid={`ask-agent-diagnose-${item.id}`}
            onClick={() => onAskAgent(askAgentPrompt(item, 'diagnose'))}
          >
            Read-Only Diagnosis
          </button>
          <button
            type="button"
            className="btn-primary"
            data-testid={`ask-agent-fix-${item.id}`}
            onClick={() => onAskAgent(askAgentPrompt(item, 'fix'))}
          >
            Auto-Fix in Worktree
          </button>
        </div>
      </div>
    </details>
  );
}


// One attention row (issue #839, #935): the primary action, Ask
// agent, Snooze 1h, and Dismiss stay inline; only the 8h snooze
// sits in the More overflow, which never carries Review/Jobs nav
// links. A blocked Retry pull (diverged/dirty checkout) demotes
// to a disabled secondary while Ask agent takes the primary slot.
// The source line names the row's repo and destination.

// Long diagnostics fold (issue #1245): details past the fold
// threshold render in a disclosure with a Copy button instead
// of stretching the card full-width.
const DETAIL_FOLD_AT = 300;

function AttentionDetail({ detail, itemId }: { detail: string; itemId: string }) {
  const [copied, setCopied] = useState(false);
  if (detail.length <= DETAIL_FOLD_AT) return <p>{detail}</p>;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(detail);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };
  return (
    <details data-testid={`now-detail-${itemId}`}>
      <summary>Show full detail ({detail.length} chars)</summary>
      <pre>{detail}</pre>
      <button type="button" onClick={() => void copy()}>
        {copied ? 'Copied' : 'Copy'}
      </button>
    </details>
  );
}
export function AttentionRow({
  item,
  repoInfo,
  busy,
  onDone,
  onError,
  onSection,
  onTab,
  onAskAgent,
  onSnooze,
}: AttentionRowCallbacks & {
  item: AttentionItem;
  repoInfo?: RepoInfo | null;
  busy: boolean;
}) {
  const block = retryBlocked(item, repoInfo);
  const [blockNudge, setBlockNudge] = useState(false);
  return (
    <li className="detail" data-testid={`now-item-${item.id}`}>
      <div className="attention-head">
        <h3 className="row-title">
          <RepoTag repo={item.repo} /> {item.title}
        </h3>
      </div>
      <p className="row-meta">
        <span className={sevClass(item.severity)}>{sevLabel(item.severity)}</span>
        {' · '}
        <span title={formatStamp(item.created_at)}>
          {relativeStamp(item.created_at)}
        </span>
      </p>
      <p className="row-meta" data-testid={`now-source-${item.id}`}>
        {repoContextText(item.repo, repoInfo, item)}
        {resolveAttentionTarget(item.action.href) !== null && (
          <>
            {' · opens '}
            <SourceDestination item={item} onSection={onSection} onTab={onTab} />
          </>
        )}
      </p>
      <AttentionDetail detail={item.detail} itemId={item.id} />
      <div className="actions">
        {block ? (
          <>
            <AskAgentControl
              item={item}
              primary
              label="Ask agent to inspect & rebase"
              onAskAgent={onAskAgent}
            />
            <button
              type="button"
              className="btn-secondary"
              data-testid={`now-retry-${item.id}`}
              aria-disabled="true"
              title={retryBlockWarning(block)}
              onClick={() => setBlockNudge(true)}
            >
              {item.action.label}
            </button>
            {/* Active feedback (issue #1250): a tap re-announces the
                exact blocker instead of dying silently. */}
            <p
              className="row-meta"
              data-testid={`now-retry-why-${item.id}`}
              role={blockNudge ? 'alert' : undefined}
            >
              {blockNudge ? `Still blocked — ${retryBlockWarning(block)}` : retryBlockWarning(block)}
            </p>
          </>
        ) : (
          <>
            <ActionControl
              item={item}
              onDone={onDone}
              onError={onError}
              onSection={onSection}
              onTab={onTab}
            />
            <AskAgentControl item={item} onAskAgent={onAskAgent} />
          </>
        )}
        <button
          type="button"
          className="btn-secondary"
          data-testid={`snooze-${item.id}-60`}
          disabled={busy}
          onClick={() => onSnooze(item, 60)}
        >
          {snoozePresetLabel(60)}
        </button>
        <button
          type="button"
          className="btn-link"
          data-testid={`dismiss-${item.id}`}
          disabled={busy}
          title="Dismiss for 8 hours"
          onClick={() => onSnooze(item, 480)}
        >
          Dismiss
        </button>
        {busy && <span className="row-meta">Updating attention…</span>}
        <details className="row-overflow" data-testid={`now-more-${item.id}`}>
          <summary>More</summary>
          <div className="actions">
            <button
              type="button"
              data-testid={`snooze-${item.id}-480`}
              disabled={busy}
              onClick={() => onSnooze(item, 480)}
            >
              {snoozePresetLabel(480)}
            </button>
          </div>
        </details>
      </div>
    </li>
  );
}

// One accordion row for a repeating failure: count, worst
// severity, and first/last seen in the summary; members expand
// below with their own actions.
export function AttentionGroupRow({
  group,
  index,
  children,
}: {
  group: AttentionGroup;
  index: number;
  children: React.ReactNode;
}) {
  return (
    <li className="detail attention-group" data-testid={`now-group-${index}`}>
      <details>
        <summary>
          <h3 className="row-title">
            {group.title} ×{group.items.length}
          </h3>
          <span className="row-meta">
            <span className={sevClass(group.severity)}>{sevLabel(group.severity)}</span>
            {' · '}
            {groupSeenText(group)}
          </span>
        </summary>
        <ul className="session-list">{children}</ul>
      </details>
    </li>
  );
}


// The feed narrowed to one repo. An alert with no repo is about the
// host, so it stays.
export function scopeFeed(feed: InboxFeed | null, repo: string): InboxFeed | null {
  if (!feed || !repo) return feed;
  return {
    ...feed,
    attention: feed.attention.filter((i) => inRepoScope(i.repo, repo)),
    prs: feed.prs.filter((p) => inRepoScope(p.repo, repo)),
    issues: feed.issues.filter((i) => inRepoScope(i.repo, repo)),
  };
}

export default function NowView({
  repo,
  repos = [],
  health,
  reportContext,
  onAskAgent,
  onOpenTab,
  onOpenHistoryQuery,
  reportRequest = 0,
  onReportHandled,
  onOpenSection,
  onOpenStats,
  onViewDiff,
  onRepoAction,
  onOpenChat,
  onFilterHistory,
  composer,
}: {
  // The picked repo: bug reports and the composer use it. The page
  // itself always covers every repo.
  repo: string;
  // Known checkouts, backing the attention rows' repo context
  // (issue #930). Rows look up their own repo by name.
  repos?: RepoInfo[];
  health: SystemHealthResponse | null;
  reportContext: string;
  // A row names its own repo, so its action never lands on the
  // picked one.
  // send: the row's Ask agent buttons follow a preview of the exact
  // prompt, so they go straight to Chat.
  onAskAgent: (seed: string, repo?: string, send?: boolean) => void;
  // forRepo: the alert's own repo, so the tab opens on that repo
  // and not on whichever repo the picker happens to show.
  onOpenTab: (tab: AttentionNavTab, forRepo?: string) => void;
  // History deep link (issue #930): opens History with its search
  // seeded.
  onOpenHistoryQuery: (query: string) => void;
  reportRequest?: number;
  onReportHandled?: () => void;
  // Triage destinations (D5): Review/Jobs live in the App's triage
  // drawer, so rows open the drawer instead of mounting sections here.
  onOpenSection?: (section: 'review' | 'jobs', repo?: string) => void;
  // Opens the container stats drawer (#896): Containers pills navigate.
  onOpenStats?: (service?: string) => void;
  onViewDiff: (repo: string) => void;
  onRepoAction: (repo: string, action: RepoAction) => Promise<RepoActionResponse>;
  onOpenChat: (repo: string) => void;
  // Filters the History feed to one container (#931): the pill's
  // History action navigates to the feed, pre-filtered.
  onFilterHistory?: (service: string) => void;
  composer?: ReactNode;
}) {
  const [feed, setData] = useState<InboxFeed | null>(null);
  // Now covers every repo whichever one is picked (#2079). The other
  // views follow the picker, so the page says so and offers the
  // picked repo alone.
  const [onlyPicked, setOnlyPicked] = useState(false);
  useEffect(() => setOnlyPicked(false), [repo]);
  const scope = !isRollupRepo(repo) && onlyPicked ? repo : '';
  const data = useMemo(() => scopeFeed(feed, scope), [feed, scope]);
  const [deployAt, setDeployAt] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [fired, setFired] = useState<string | null>(null);
  const [reported, setReported] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  // Repo labels for the report dialog checkboxes (issue #436):
  // fetched once when the dialog first opens, like ReviewView's
  // typeahead suggestions; null until loaded.
  const [reportLabels, setReportLabels] = useState<string[] | null>(null);
  // Optimistic snooze stubs by item id. A stub collapses its card
  // instantly; refresh() reconciles against the server list.
  const [snoozed, setSnoozed] = useState<Record<string, SnoozedEntry>>({});
  const [snoozeBusy, setSnoozeBusy] = useState<string | null>(null);
  const rollup = isRollupRepo(repo);

  const handledReportNonce = useRef(0);
  useEffect(() => {
    if (reportRequest !== handledReportNonce.current) {
      handledReportNonce.current = reportRequest;
      if (reportRequest > 0) {
        setDialogOpen(true);
        void ensureReportLabels();
        // Used up. Left standing, the request reopened the dialog
        // every time Now was shown again after another view.
        onReportHandled?.();
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reportRequest]);

  // Best effort: a failed read keeps the last deploy age.
  async function refreshDeployAge() {
    try {
      setDeployAt(lastDeployAt((await fetchJobs()).jobs));
    } catch {
      // Keeps the last deploy age.
    }
  }

  // Merge server snoozed rows into stub state (issue #1030): a
  // fresh session renders Undo stubs for ids it never snoozed
  // itself. Local optimism wins only when newer (in-flight snooze
  // racing the server write); otherwise the server is the truth.
  async function hydrateSnoozed(liveIds: string[]) {
    try {
      const s = await fetchSnoozed();
      const nowSec = Date.now() / 1000;
      setSnoozed((prev) => mergeServerSnoozed(prev, s.snoozed, liveIds, nowSec));
    } catch {
      // Stubs stay local-only; the queue itself still renders.
    }
  }

  async function refresh() {
    try {
      const live = await fetchInbox(ALL_REPOS);
      setData(live);
      await hydrateSnoozed(live.attention.map((i) => i.id));
      await refreshDeployAge();
      setSnoozed((prev) =>
        reconcileSnoozed(
          prev,
          live.attention.map((i) => i.id),
          Date.now() / 1000,
        ),
      );
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  function dropStub(id: string) {
    setSnoozed((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }

  async function onSnooze(item: AttentionItem, minutes: number) {
    const busyNotice = snoozeBusyNotice(snoozeBusy);
    if (busyNotice) {
      setError(busyNotice);
      return;
    }
    const optimisticUntil = Date.now() / 1000 + minutes * 60;
    setSnoozed((prev) => ({ ...prev, [item.id]: { until: optimisticUntil, title: item.title } }));
    setSnoozeBusy(item.id);
    try {
      // Snooze against the row's own repo.
      const res = await snoozeAttention(item.id, minutes, item.repo);
      // Re-assert with the server timestamp: a poll refresh may have
      // dropped the optimistic stub mid-flight.
      setSnoozed((prev) => ({ ...prev, [item.id]: { until: res.snoozed_until, title: item.title } }));
      setFired(`Snoozed: ${item.title} until ${formatStamp(res.snoozed_until)}`);
      await refresh();
    } catch (err) {
      dropStub(item.id);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSnoozeBusy(null);
    }
  }

  async function onUnsnooze(id: string) {
    const busyNotice = snoozeBusyNotice(snoozeBusy);
    if (busyNotice) {
      setError(busyNotice);
      return;
    }
    setSnoozeBusy(id);
    try {
      await unsnoozeAttention(id);
      dropStub(id);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSnoozeBusy(null);
    }
  }


  // Snoozed members leave the actionable list at render time
  // (issue #1109.6): groups see active items
  // only, so counts reconcile instead of double-showing.
  const { active: activeAttention, snoozed: snoozedLive } = data
    ? partitionAttention(data.attention, snoozed)
    : { active: [], snoozed: [] };
  // Missing card titles (issue #1109.8) read back a bracket tag from
  // the body — "[CI] 2 failing: build…" titles as "CI" — instead of
  // a blank or generic chip.
  const visibleAttention = activeAttention.map((item) => ({ ...item, title: cardDisplayTitle(item) }));


  useEffect(() => {
    let cancelled = false;
    if (useMock()) {
      const params = new URLSearchParams(window.location.search);
      const empty = params.get('empty') === '1';
      setData(empty ? loadInboxEmpty() : loadInbox());
      setDeployAt(lastDeployAt(loadJobs().jobs));
      return;
    }
    // First fetch runs parallel (#897): independent reads.
    (async () => {
      const [inboxResult, jobsResult] = await Promise.allSettled([
        fetchInbox(ALL_REPOS),
        fetchJobs(),
      ]);
      if (cancelled) return;
      if (inboxResult.status === 'fulfilled') {
        setData(inboxResult.value);
        // First paint hydrates server snoozes too (issue #1030).
        void hydrateSnoozed(inboxResult.value.attention.map((i) => i.id));
      } else {
        const err = inboxResult.reason;
        setError(err instanceof Error ? err.message : String(err));
      }
      if (jobsResult.status === 'fulfilled') {
        setDeployAt(lastDeployAt(jobsResult.value.jobs));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Warm slow view reads on mount (#897, was idle): first
  // Briefing/Jobs visits land instantly instead of generating on
  // click. Fires alongside the mount fetch; cache dedup is shared,
  // so the extra call costs nothing on revisit.
  useEffect(() => {
    if (useMock() || rollup) return;
    void warmViewCaches(repo);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo]);

  // Live queue: re-fetch on the adaptive cadence so new items land
  // without a reload. Paused in a hidden tab and while reporting.
  useEffect(() => {
    if (useMock() || !data || dialogOpen) return;
    const stopPoll = startAuthedInterval(
      () => {
        if (!document.hidden) void refresh();
      },
      nowPollMs(data.attention.length, data.unchecked.length),
    );
    return stopPoll;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, dialogOpen]);

  async function ensureReportLabels() {
    if (reportLabels !== null || useMock()) return;
    try {
      const r = await fetchRepoLabels(rollup ? 'remote-server' : repo);
      setReportLabels(r.labels);
    } catch {
      setReportLabels([]);
    }
  }

  async function onSubmitReport(title: string, body: string, labels: string[]) {
    setError(null);
    try {
      // Console bugs file against the console's own repo; the
      // rollup pseudo-repo is not a real checkout.
      const result = await createIssue(rollup ? 'remote-server' : repo, title, body, labels);
      setReported(result.url || 'created');
      setDialogOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  // Oriented loading skeleton (#897): same testid + role as the
  // old bare loader, but the first paint already reads as Now
  // (title + what is loading) instead of a naked ellipsis.
  if (!data && !error)
    return (
      <section data-testid="now-loading" role="status">
        <p className="row-title">Now</p>
        <p className="row-meta">Loading failures, pull requests and issues…</p>
      </section>
    );

  async function onRetry() {
    setError(null);
    await refresh();
  }

  const stubRows = data ? snoozedRows(snoozed, data.attention.map((i) => i.id)) : [];

  // Group members are active-only by construction (see the
  // partition above): the snoozed branch is gone, so a repeat can
  // no longer show a stub inline and a stub below for one item.
  function renderMember(item: AttentionItem) {
    return (
      <AttentionRow
        key={item.id}
        item={item}
        repoInfo={repos.find((r) => r.name === item.repo) ?? null}
        busy={snoozeBusy !== null}
        onDone={(title) => {
          setFired(title);
          void refresh();
        }}
        onError={setError}
        onSection={(s) => onOpenSection?.(s, item.repo)}
        onTab={(t) => onOpenTab(t, item.repo)}
        onAskAgent={(seed) => onAskAgent(seed, item.repo, true)}
        onSnooze={(target, m) => void onSnooze(target, m)}
      />
    );
  }

  const allGroups = sortAttentionGroups(groupAttentionItems(visibleAttention));
  const groups = allGroups.filter((g) => !isStaleGroup(g));
  const staleGroups = allGroups.filter((g) => isStaleGroup(g));
  const failures = groups.filter((g) => g.severity.toLowerCase() !== 'info').length;
  const renderGroup = (group: AttentionGroup, gi: number) =>
    group.items.length === 1 ? (
      renderMember(group.items[0])
    ) : (
      <AttentionGroupRow key={group.key} group={group} index={gi}>
        {group.items.map((item) => renderMember(item))}
      </AttentionGroupRow>
    );
  const prs = data?.prs ?? [];

  return (
    <section data-testid="now-view">
      {error && (
        <div data-testid="now-error" role="alert">
          Couldn&apos;t load what needs you: {error}{' '}
          <button type="button" data-testid="now-retry" onClick={() => void onRetry()}>
            Retry
          </button>
        </div>
      )}
      {dialogOpen && (
        <ReportDialog
          initialBody={reportContext}
          availableLabels={reportLabels ?? []}
          onSubmit={(t, b, l) => void onSubmitReport(t, b, l)}
          onCancel={() => setDialogOpen(false)}
          returnFocusTo='[data-testid="report-bug-header"]'
        />
      )}
      {reported && (
        <p className="row-meta" data-testid="report-done" role="status">
          Thanks — filed{reported !== 'created' ? `: ${reported}` : '.'}
        </p>
      )}
      {fired && (
        <p className="row-meta" data-testid="now-fired" role="status">
          Done: {fired}
        </p>
      )}
      {!isRollupRepo(repo) && (
        <p className="row-meta now-scope" data-testid="now-scope">
          {onlyPicked ? `Only ${repo} shown.` : 'Every repo shown.'}{' '}
          <button
            type="button"
            className="repo-chip link-chip"
            data-testid="now-scope-toggle"
            onClick={() => setOnlyPicked((v) => !v)}
          >
            {onlyPicked ? 'Show every repo' : `Show only ${repo}`}
          </button>
        </p>
      )}
      {data && data.unchecked.length > 0 && (
        <p role="alert" data-testid="now-unchecked" title={data.unchecked.join(', ')}>
          Couldn&apos;t check {nameSome(data.unchecked)}, so some failures, pull requests or issues may be missing.
          This page keeps trying.
        </p>
      )}
      {data && data.older.length > 0 && (
        <p className="row-meta" data-testid="now-older">
          Older results: {data.older.map((o) => `${o.repo} (${relativeStamp(o.read_at)})`).join(', ')}
        </p>
      )}
      {data && (
        <div className="now-columns">
          <section aria-label="Do next" data-testid="now-attention">
            <h2>
              Do next{' '}
              <span className="head-stamp" title={formatStamp(data.updated_at)}>
                Updated {relativeStamp(data.updated_at)}
              </span>
            </h2>
            {allGroups.length === 0 && prs.length === 0 && (
              <NowEmptyState
                unchecked={data.unchecked.length}
                onRunCheck={() => onOpenSection?.('jobs')}
              />
            )}
            <FoldedList
              testId="now-list"
              shown={Math.min(failures, DO_NEXT_SHOWN)}
              noun="alert"
              rows={groups.map(renderGroup)}
            />
            <FoldedList
              testId="now-prs"
              shown={DO_NEXT_SHOWN}
              noun="pull request"
              rows={prs.map((pr) => (
                <NowPrRow
                  key={`${pr.repo}-${pr.number}`}
                  pr={pr}
                  onReview={(name) => onOpenSection?.('review', name)}
                />
              ))}
            />
            <FoldedList
              testId="now-stale"
              shown={0}
              noun="alert"
              suffix={` with no new failure in ${STALE_ALERT_DAYS} days`}
              rows={staleGroups.map((group, gi) => renderGroup(group, groups.length + gi))}
            />
            {(stubRows.length > 0 || snoozedLive.length > 0) && (
              <ul className="session-list" data-testid="now-snoozed">
                {stubRows.map(([id, entry]) => (
                  <SnoozedStub
                    key={id}
                    itemId={id}
                    title={entry.title}
                    until={entry.until}
                    busy={snoozeBusy === id}
                    onUnsnooze={() => void onUnsnooze(id)}
                  />
                ))}
                {snoozedLive.map((item) => (
                  <SnoozedStub
                    key={item.id}
                    itemId={item.id}
                    title={item.title}
                    until={snoozed[item.id].until}
                    busy={snoozeBusy === item.id}
                    onUnsnooze={() => void onUnsnooze(item.id)}
                  />
                ))}
              </ul>
            )}
          </section>
          <div>
            <ToFixSection
              issues={data.issues}
              onFix={(i) => onAskAgent(repairIssueSeed(i.repo, i), i.repo)}
            />
            <section aria-label="Running" data-testid="now-running">
              <h2>Running: {data.runs.active ? data.runs.active.action : 'nothing'}</h2>
              <div className="actions">
                <button type="button" onClick={() => onOpenSection?.('jobs')}>
                  Open Jobs
                </button>
                <button type="button" onClick={() => onOpenHistoryQuery('deploy')}>
                  {deployAt ? `Last deploy ${relativeStamp(deployAt)}` : 'No recent deploys'}
                </button>
              </div>
            </section>
          </div>
        </div>
      )}
      {composer}
      <details data-testid="now-system">
        <summary>
          Server and spending ({repos.length} repos, {health ? health.containers.length : '…'} containers)
        </summary>
        <StackHealth />
        <TwTObservability />
        <DirtyReposStrip
          repos={repos}
          onViewDiff={onViewDiff}
          onAction={onRepoAction}
          onAskAgent={onAskAgent}
          onOpenChat={onOpenChat}
        />
        <ContainersSection health={health} onOpenStats={onOpenStats} onFilterHistory={onFilterHistory} />
      </details>
    </section>
  );
}
