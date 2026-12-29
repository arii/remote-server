import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import BranchField, { useBranchField } from '../components/BranchField';
import CopyButton from '../components/CopyButton';
import Dialog from '../components/Dialog';
import RetryableError from '../components/RetryableError';
import TapToFire from '../components/TapToFire';
import TriageHint from '../components/TriageHint';
import {
  cancelJobRun,
  clearJobs,
  fetchJobRun,
  fetchJobs,
  fetchPlan,
  fetchRunCompare,
  fetchUxAuditGroups,
  requestTakeover,
  rerunJob,
  startAuthedInterval,
  startJobRun,
  startTdRun,
  startUxAuditRun,
} from '../apiClient';
import type { RunCompareResult, UxAuditGroup } from '../apiClient';
import type { JobRecord } from '../apiTypes';
import { useTriageKeys } from '../triageKeys';
import { loadJobs, useMock } from './mockViews';
import {
  UX_AUDIT_SITES,
  attachIdFromConflict,
  conflictBlockReason,
  defaultComparePair,
  diffLineTone,
  filterOutputLines,
  isConflictError,
  isNotFoundError,
  isTabVisible,
  jobsListActive,
  onTabVisible,
  parseUnifiedDiffRows,
  planExecuteSeed,
  prFieldSeed,
  resultLine,
  shouldResetPaneOnClear,
  tdCommandLabel,
  uxAuditPagesFromInput,
} from './jobsUtils';
import { inRepoScope, rowTime } from './historyUtils';
import { isRollupRepo } from '../components/RepoPicker';
import { isRoutinePassingJob } from './timelineUtils';
import type { DiffLineTone } from './jobsUtils';
import DangerZone, { dangerEntryFor } from './DangerZone';
import JobSchedulesSection from './JobSchedulesSection';
import type { ScheduleDraft } from './JobSchedulesSection';
import TdCommands from './TdCommands';
import type { TdCommand } from './TdCommands';
import { usePrRefState } from './useJobsData';
import { useJobsPush } from './useJobsPush';
import { useRunSubscription } from './useRunSubscription';

function labelOf(j: JobRecord): string {
  return j.title || j.name || j.kind || j.id;
}

// Row note excerpt (#1013): error/detail text renders capped with
// the full text on hover — wide rows no longer grow to dialogue
// scale. Pure helper so the truncation boundary is unit-tested.
const JOB_ROW_NOTE_CHARS = 160;

// Re-entry guard (issues #1070, #1090): drops overlapping invocations
// of the SAME action while one is in flight (repair/triage/danger
// double-taps, overlapping poll ticks). Keyed per action so a slow
// background poll can never starve a user-initiated launch — the
// palette run silently never dispatched in CI because a poll load
// held the single global flag. Pure factory so the contract is
// unit-tested.
export function createReentryGuard(): (fn: () => Promise<void>, key?: string) => Promise<void> {
  const inflight = new Set<string>();
  return async (fn: () => Promise<void>, key = 'default') => {
    if (inflight.has(key)) return;
    inflight.add(key);
    try {
      await fn();
    } finally {
      inflight.delete(key);
    }
  };
}

export function excerptJobNote(text: string): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (clean.length <= JOB_ROW_NOTE_CHARS) return clean;
  return `${clean.slice(0, JOB_ROW_NOTE_CHARS - 1).trimEnd()}…`;
}

function jobTimestamp(job: JobRecord): string {
  const t = rowTime(job.created_at ?? job.at);
  return t ? `started ${t}` : 'start time unknown';
}
function jobStatusBucket(job: JobRecord): string {
  if (!job.done) return 'running';
  return job.exit_code === 0 ? 'succeeded' : 'failed';
}
function groupIdenticalJobs(list: JobRecord[]): JobRecord[][] {
  const groups: JobRecord[][] = [];
  const byKey = new Map<string, JobRecord[]>();
  for (const job of list) {
    const key = [labelOf(job), jobStatusBucket(job) + ':' + String(job.exit_code ?? ''), job.repo || ''].join('|');
    const g = byKey.get(key);
    if (g) g.push(job); else { const n=[job]; byKey.set(key,n); groups.push(n); }
  }
  return groups;
}
export function JobListItem({
  job,
  repo,
  kbdFocus,
  onSelect,
  onRerun,
  onCancel,
  onSchedule,
}: {
  job: JobRecord;
  repo: string;
  kbdFocus?: boolean;
  onSelect: (id: string) => void;
  onRerun: (job: JobRecord, confirmed: boolean) => void;
  onCancel: (job: JobRecord) => void;
  onSchedule?: (job: JobRecord) => void;
}) {
  const danger = dangerEntryFor(job.kind || job.name || '');
  return (
    <li
      key={job.id}
      className={`detail${kbdFocus ? ' kbd-focus' : ''}`}
      data-testid={`job-${job.id}`}
    >
      <span className="row-title">{labelOf(job)}</span>
      <p className="row-meta">
        {jobTimestamp(job)} · {job.id} · {job.repo || repo} ·{' '}
        {!job.done
          ? 'active'
          : typeof job.exit_code === 'number' && job.exit_code !== 0
            ? `failed (exit ${job.exit_code})`
            : 'done'}
        {typeof job.exit_code === 'number' && (!job.done || job.exit_code === 0)
          ? ` · exit ${job.exit_code}`
          : ''}
      </p>
      {(job.error || job.detail) && (
        <p className="row-meta job-row-note" title={job.error || job.detail || ''}>
          {excerptJobNote(job.error || job.detail || '')}
        </p>
      )}
      <div className="actions">
        <button
          type="button"
          aria-label={`View output of ${labelOf(job)} ${job.id}`}
          onClick={() => onSelect(job.id)}
        >
          Output
        </button>{' '}
        {job.done &&
          (danger ? (
            <TapToFire
              label="Re-run"
              confirm={danger.confirm}
              testid="job-rerun"
              onFire={() => onRerun(job, true)}
            />
          ) : (
            <button type="button" data-testid="job-rerun" onClick={() => onRerun(job, false)}>
              Re-run
            </button>
          ))}
        {job.done && !danger && onSchedule && (
          <button type="button" data-testid="job-schedule" onClick={() => onSchedule(job)}>
            Schedule…
          </button>
        )}
        {!job.done && (
          <button type="button" data-testid="job-cancel" onClick={() => onCancel(job)}>
            Cancel
          </button>
        )}
      </div>
    </li>
  );
}

function JobsHeader({
  list,
  repo,
  running,
  historyErrors,
  onRefresh,
}: {
  list: JobRecord[];
  repo: string;
  running: string | null;
  historyErrors: number | null;
  onRefresh: () => void;
}) {
  // Same scope as the list below: the header said "104 runs" over a
  // list of four.
  const mine = isRollupRepo(repo) ? list : list.filter((j) => inRepoScope(j.repo, repo));
  return (
    <header className="page-head">
      <div>
        <h3>Jobs</h3>
        <p className="row-meta">
          {mine.length} run{mine.length === 1 ? '' : 's'}
          {isRollupRepo(repo) ? '' : ` for ${repo}`}
          {historyErrors !== null ? ` · ${historyErrors} recent errors` : ''}
          {jobsListActive(list) || running ? ' · Live' : ''}
        </p>
      </div>
      <button type="button" data-testid="jobs-refresh" onClick={onRefresh}>
        Refresh
      </button>
    </header>
  );
}

// One output line with <mark> around case-insensitive query
// matches (#657). Empty query renders the line as-is.
export function HighlightedLine({ line, query }: { line: string; query: string }) {
  const q = query.trim();
  if (!q) return <>{line}</>;
  const lower = line.toLowerCase();
  const needle = q.toLowerCase();
  const parts: React.ReactNode[] = [];
  let i = 0;
  let k = 0;
  for (;;) {
    const at = lower.indexOf(needle, i);
    if (at < 0) break;
    if (at > i) parts.push(<Fragment key={k++}>{line.slice(i, at)}</Fragment>);
    parts.push(<mark key={k++}>{line.slice(at, at + needle.length)}</mark>);
    i = at + needle.length;
  }
  parts.push(<Fragment key={k}>{line.slice(i)}</Fragment>);
  return <>{parts}</>;
}

export function RunOutputDrawer({
  open,
  onClose,
  tail,
  runId,
  running,
  panelRef,
}: {
  open: boolean;
  onClose: () => void;
  tail: string;
  runId: string | null;
  running: string | null;
  panelRef: React.RefObject<HTMLDivElement | null>;
}) {
  // Side drawer for run output (#1013): fixed to the viewport edge
  // so opening output never shifts the list underneath. Escape,
  // outside-tap, and focus return live in the shared Dialog
  // wrapper (issue #1128); focus still lands on Close here.
  const closeRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    if (!open) return;
    closeRef.current?.focus();
  }, [open ]);
  return (
    <Dialog
      open={open}
      onClose={onClose}
      modal={false}
      label="Job output"
      testId="jobs-output-drawer"
      className="jobs-drawer"
    >
      <div className="jobs-drawer-head">
        <span className="row-title">Job output</span>
        <button
          type="button"
          ref={closeRef}
          data-testid="jobs-output-close"
          onClick={onClose}
        >
          Close
        </button>
      </div>
      <div className="jobs-drawer-body">
        <RunProgressPanel
          tail={tail}
          runId={runId}
          running={running}
          panelRef={panelRef}
        />
      </div>
    </Dialog>
  );
}

export function RunProgressPanel({
  tail,
  runId,
  running,
  panelRef,
}: {
  tail: string;
  runId: string | null;
  running: string | null;
  panelRef: React.RefObject<HTMLDivElement | null>;
}) {
  // Client-only filter over the already-fetched tail (#657). The
  // parent keys this panel by run id, so the query resets per run.
  const [query, setQuery] = useState('');
  if (!tail && !runId && !running) return null;
  const { visible, matched, total } = filterOutputLines(tail, query);
  // The result line is shown above as jobs-result; drop its duplicate
  // from the output tail so e.g. "browser task done" appears once (#2050).
  const result = resultLine(tail);
  const resultIdx = result ? visible.map((l) => l.trim()).lastIndexOf(result) : -1;
  const shownLines = resultIdx >= 0 && !running && runId
    ? visible.filter((_, i) => i !== resultIdx) : visible;
  const filtering = query.trim() !== '';
  return (
    <div
      className="detail jobs-live"
      data-testid="jobs-progress"
      data-live={running ? 'true' : undefined}
      role="status"
      aria-live="polite"
      aria-label={running ? `Live output: running ${running}` : 'Job output'}
      ref={panelRef}
    >
      <span className="row-title">
        {running ? (
          <>
            <span className="dot dot-warn" aria-hidden="true" /> Running {running}: streaming live output…
          </>
        ) : (
          `Output${runId ? ` · ${runId}` : ''}`
        )}
      </span>
      {running && (
        <p className="row-meta" data-testid="jobs-live-status">
          Live — output streams here as the job runs. You can leave this view; the run continues.
        </p>
      )}
      {!running && runId && resultLine(tail) && (
        <p className="row-meta" data-testid="jobs-result">
          {resultLine(tail)}
        </p>
      )}
      <div className="actions">
        <input
          type="search"
          placeholder="Filter output…"
          aria-label="Filter output"
          data-testid="jobs-output-filter"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      </div>
      <p className="row-meta" data-testid="jobs-output-count">
        {filtering ? `${matched} of ${total} lines match` : `${total} lines`}
      </p>
      <div className="actions">
        <CopyButton text={tail} testid="jobs-output-copy" label="Copy output" />
      </div>
      <details open data-testid="jobs-output-wrap">
        <summary className="row-meta">Output</summary>
        <pre className="row-meta">
          {tail === ''
            ? 'Waiting for output…'
            : shownLines.length === 0
              ? 'No matching lines.'
              : shownLines.map((l, i) => (
                  <span key={i}>
                    <HighlightedLine line={l} query={query} />
                    {i < shownLines.length - 1 ? '\n' : ''}
                  </span>
                ))}
        </pre>
      </details>
    </div>
  );
}

const DIFF_TONE_CLASS: Record<DiffLineTone, string> = {
  add: 'tone-ok',
  del: 'tone-bad',
  hunk: 'tone-muted',
};

export function UnifiedDiffView({ diff }: { diff: string }) {
  if (diff === '') return <p className="row-meta">No differences.</p>;
  const lines = diff.split('\n');
  return (
    <>
      <div className="actions">
        <CopyButton text={diff} testid="run-compare-copy" label="Copy diff" />
      </div>
      <pre className="row-meta" data-testid="run-compare-diff">
        {lines.map((line, i) => {
          const tone = diffLineTone(line);
          return (
            <span key={i} className={tone ? DIFF_TONE_CLASS[tone] : undefined}>
              {line}
              {i < lines.length - 1 ? '\n' : ''}
            </span>
          );
        })}
      </pre>
    </>
  );
}

export function SideBySideDiffView({
  diff,
  aId,
  bId,
}: {
  diff: string;
  aId: string;
  bId: string;
}) {
  const rows = parseUnifiedDiffRows(diff);
  if (rows.length === 0) return <p className="row-meta">No differences.</p>;
  return (
    <table className="row-meta" data-testid="run-compare-side">
      <thead>
        <tr>
          <th>{aId}</th>
          <th>{bId}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) =>
          r.header ? (
            <tr key={i}>
              <td colSpan={2} className={DIFF_TONE_CLASS.hunk}>
                {r.left}
              </td>
            </tr>
          ) : (
            <tr key={i}>
              <td className={r.leftTone ? DIFF_TONE_CLASS[r.leftTone] : undefined}>
                {r.left ?? ''}
              </td>
              <td className={r.rightTone ? DIFF_TONE_CLASS[r.rightTone] : undefined}>
                {r.right ?? ''}
              </td>
            </tr>
          ),
        )}
      </tbody>
    </table>
  );
}

// Ephemeral pairwise output comparison (#657). Pickers default to
// the two latest finished runs (older first); the diff refetches
// whenever either pick changes. Hidden with fewer than two
// finished runs.
export function RunComparePanel({ jobs }: { jobs: JobRecord[] }) {
  const finished = jobs.filter((j) => j.done);
  const ids = finished.map((j) => j.id);
  const defaults = defaultComparePair(ids);
  const [aPick, setAPick] = useState<string | null>(null);
  const [bPick, setBPick] = useState<string | null>(null);
  const [mode, setMode] = useState<'unified' | 'side'>('unified');
  const [result, setResult] = useState<RunCompareResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  // Picks fall back to the defaults when the picked run is gone
  // (cleared) or was never picked.
  const a = aPick && ids.includes(aPick) ? aPick : (defaults?.[0] ?? null);
  const b = bPick && ids.includes(bPick) ? bPick : (defaults?.[1] ?? null);
  useEffect(() => {
    if (!a || !b) {
      setResult(null);
      return;
    }
    let live = true;
    setLoading(true);
    setError(null);
    fetchRunCompare(a, b).then(
      (r) => {
        if (!live) return;
        setResult(r);
        setLoading(false);
      },
      (err) => {
        if (!live) return;
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      },
    );
    return () => {
      live = false;
    };
  }, [a, b, nonce]);
  if (!defaults) return null;
  const optionLabel = (id: string) => {
    const j = finished.find((f) => f.id === id);
    return j ? `${id} · ${labelOf(j)}` : id;
  };
  return (
    <div className="detail jobs-compare" data-testid="run-compare">
      <span className="row-title">Compare runs</span>
      <div className="actions">
        <label className="row-meta">
          A{' '}
          <select
            data-testid="run-compare-a"
            value={a ?? ''}
            onChange={(e) => setAPick(e.target.value || null)}
          >
            {ids.map((id) => (
              <option key={id} value={id}>
                {optionLabel(id)}
              </option>
            ))}
          </select>
        </label>{' '}
        <label className="row-meta">
          B{' '}
          <select
            data-testid="run-compare-b"
            value={b ?? ''}
            onChange={(e) => setBPick(e.target.value || null)}
          >
            {ids.map((id) => (
              <option key={id} value={id}>
                {optionLabel(id)}
              </option>
            ))}
          </select>
        </label>{' '}
        <button
          type="button"
          data-testid="run-compare-mode"
          onClick={() => setMode((m) => (m === 'unified' ? 'side' : 'unified'))}
        >
          {mode === 'unified' ? 'Side-by-side' : 'Unified'}
        </button>
      </div>
      {loading && <p className="row-meta" role="status">Loading diff…</p>}
      {error && (
        <RetryableError
          testid="run-compare-error"
          message={`Couldn't load the diff: ${error}`}
          retryTestid="run-compare-retry"
          onRetry={() => {
            setError(null);
            setNonce((n) => n + 1);
          }}
        />
      )}
      {!loading && !error && result && (
        <>
          {result.truncated && (
            <p className="row-meta">Outputs truncated to 500K chars per side.</p>
          )}
          {mode === 'unified' ? (
            <UnifiedDiffView diff={result.unified_diff} />
          ) : (
            <SideBySideDiffView diff={result.unified_diff} aId={result.a_id} bId={result.b_id} />
          )}
        </>
      )}
    </div>
  );
}

// Collapsed-by-default compare wrapper (#1013): the toggle
// reserves one row and the heavy diff pane mounts only when
// opened (lazy), so idle Jobs visits never fetch diffs and the
// list below never shifts. Hidden with fewer than two runs.
export function CompareRunsSection({
  jobs,
  open,
  onToggle,
}: {
  jobs: JobRecord[];
  open: boolean;
  onToggle: () => void;
}) {
  if (jobs.filter((j) => j.done).length < 2) return null;
  return (
    <section aria-label="Compare runs" data-testid="run-compare-section">
      <div className="actions">
        <button
          type="button"
          data-testid="run-compare-toggle"
          aria-expanded={open}
          onClick={onToggle}
        >
          {open ? 'Hide compare' : 'Compare runs'}
        </button>
      </div>
      {open && <RunComparePanel jobs={jobs} />}
    </section>
  );
}

export function PlanCardPanel({
  card,
  open,
  content,
  onToggle,
  onExecute,
}: {
  card: { repo: string; name: string } | null;
  open: boolean;
  content: string | null;
  onToggle: () => void;
  onExecute: () => void;
}) {
  if (!card) return null;
  return (
    <div className="detail" data-testid="jobs-plan">
      <span className="row-title">Plan written</span>
      <p className="row-meta">
        {card.repo}/.agents/plans/{card.name}
      </p>
      <div className="actions">
        <button type="button" data-testid="jobs-plan-toggle" onClick={onToggle}>
          {open ? 'Hide plan' : 'View plan'}
        </button>{' '}
        <button type="button" data-testid="jobs-plan-execute" onClick={onExecute}>
          Execute plan
        </button>{' '}
        {content && <CopyButton text={content} testid="jobs-plan-copy" label="Copy plan" />}
      </div>
      {open && <pre className="row-meta">{content ?? 'Loading plan…'}</pre>}
    </div>
  );
}

// Finding groups from the latest audit report (#850).
export function UxAuditGroups({ site }: { site: string }) {
  const [groups, setGroups] = useState<UxAuditGroup[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    if (useMock()) {
      setGroups([]);
      return;
    }
    setError(null);
    try {
      const r = await fetchUxAuditGroups(site);
      setGroups(r.groups);
    } catch (err) {
      setGroups(null);
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [site]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div>
      <p className="row-meta">
        Latest findings for {site}
        {groups !== null ? ` (${groups.length} group${groups.length === 1 ? '' : 's'})` : ''} ·{' '}
        <button type="button" data-testid="ux-audit-refresh" onClick={() => void load()}>
          Refresh
        </button>
      </p>
      {error && (
        <p role="alert" data-testid="ux-audit-groups-error">
          Couldn&apos;t load findings: {error}
        </p>
      )}
      {groups === null && !error && (
        <p className="row-meta" data-testid="ux-audit-groups-loading" role="status">
          Loading findings…
        </p>
      )}
      {groups !== null && groups.length > 0 && (
        <ul>
          {groups.map((g) => (
            <li key={g.index} className="detail" data-testid={`ux-audit-group-${g.index}`}>
              <span className="row-title">
                Group {g.index}: {g.category}
              </span>
              <p className="row-meta">
                {g.count} finding{g.count === 1 ? '' : 's'} · worst: {g.worst}
              </p>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// Dispatched UX audit launcher (#850): site picker + page cap +
// Launch through the same launch path as td commands, so live
// output streams via the run subscription and the finished row
// inherits re-run, cancel, and scheduling.
export function UxAuditSection({
  onDispatch,
}: {
  onDispatch: (site: string, maxPages: number) => void;
}) {
  const [site, setSite] = useState<string>(UX_AUDIT_SITES[0]);
  const [pages, setPages] = useState('25');
  return (
    <section aria-label="UX audit">
      <h3>UX audit</h3>
      <p className="row-meta">
        Multi-page impeccable audit; files one findings issue to the site&apos;s repo.
      </p>
      <div className="actions">
        <label className="row-meta" htmlFor="ux-audit-site">
          Site{' '}
          <select
            id="ux-audit-site"
            data-testid="ux-audit-site"
            value={site}
            onChange={(e) => setSite(e.target.value)}
          >
            {UX_AUDIT_SITES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>{' '}
        <label className="row-meta" htmlFor="ux-audit-pages">
          Pages{' '}
          <input
            id="ux-audit-pages"
            data-testid="ux-audit-pages"
            value={pages}
            onChange={(e) => setPages(e.target.value)}
            inputMode="numeric"
            size={4}
          />
        </label>{' '}
        <button
          type="button"
          data-testid="dispatch-ux-audit"
          onClick={() => onDispatch(site, uxAuditPagesFromInput(pages))}
        >
          Run UX audit
        </button>
      </div>
      <UxAuditGroups site={site} />
    </section>
  );
}

// Triage fanout launcher (#670): a one-repo sweep for the current
// repo. Dispatches through the same launch path as td commands, so
// live output streams via the run subscription and the finished row
// inherits re-run, cancel, and scheduling.
export function TriageFanoutSection({
  repo,
  onDispatch,
}: {
  repo: string;
  onDispatch: () => void;
}) {
  return (
    <section aria-label="Triage fanout">
      <h3>Triage fanout</h3>
      <p className="row-meta">
        Per-repo triage sweep for {repo}; local runs can take 10+ minutes.
      </p>
      <div className="actions">
        <button type="button" data-testid="dispatch-triage-fanout" onClick={onDispatch}>
          Run triage fanout
        </button>
      </div>
    </section>
  );
}

export function JobsListPanel({
  list,
  repo,
  cursor,
  onSelect,
  onRerun,
  onCancel,
  onSchedule,
  onOpenChat,
}: {
  list: JobRecord[];
  repo: string;
  cursor: number | null;
  onSelect: (id: string) => void;
  onRerun: (job: JobRecord, confirmed: boolean) => void;
  onCancel: (job: JobRecord) => void;
  onSchedule: (job: JobRecord) => void;
  onOpenChat?: () => void;
}) {
  // List cap (2026-11-02 functional review): the registry only grows,
  // so render the newest runs and expand on demand. Hooks stay above
  // the empty-list return; a fresh list load re-collapses the view.
  const [showAll, setShowAll] = useState(false);
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [grouped, setGrouped] = useState(true);
  // Passing notification checks run for every repo every few minutes.
  // They hide by default so a real run is not buried under them.
  const [showRoutine, setShowRoutine] = useState(false);
  // The registry holds every repo's runs. The page is opened on one
  // repo, so it lists that repo's runs unless asked for the rest.
  const [showOtherRepos, setShowOtherRepos] = useState(false);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  useEffect(() => {
    setShowAll(false);
  }, [list.length]);
  if (list.length === 0) {
    return (
      <div data-testid="jobs-empty">
        <h3>No batch runs</h3>
        <p className="row-meta">
          Dispatch one above. Agent chat runs live under Chat → Past runs.
        </p>
        {onOpenChat && (
          <div className="actions">
            <button type="button" data-testid="jobs-empty-chat" onClick={onOpenChat}>
              Open Chat past runs
            </button>
          </div>
        )}
      </div>
    );
  }
  const q = query.trim().toLowerCase();
  const scopeRepo = isRollupRepo(repo) ? '' : repo;
  const otherRepos = list.filter((j) => !inRepoScope(j.repo, scopeRepo)).length;
  const scoped = showOtherRepos ? list : list.filter((j) => inRepoScope(j.repo, scopeRepo));
  const routine = scoped.filter((j) => j.done && isRoutinePassingJob(j)).length;
  const filtered = scoped.filter((j) => {
    if (!showRoutine && j.done && isRoutinePassingJob(j)) return false;
    if (statusFilter !== 'all' && jobStatusBucket(j) !== statusFilter) return false;
    if (!q) return true;
    return [labelOf(j), j.id, j.repo || '', jobStatusBucket(j), jobTimestamp(j)]
      .join(' ').toLowerCase().includes(q);
  });
  const groups = grouped ? groupIdenticalJobs(filtered) : filtered.map((j) => [j]);
  const visible = showAll ? groups : groups.slice(0, 20);
  const hidden = groups.length - visible.length;
  return (
    <ul className="session-list" data-testid="jobs-list">
        <li className="detail">
          <label>Filter runs{' '}
            <input aria-label="Filter job runs" value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Name, status, repo, id, or time…" />
          </label>{' '}
          <label>Status{' '}
            <select aria-label="Filter runs by status" value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}>
              <option value="all">All statuses</option>
              <option value="succeeded">Succeeded</option>
              <option value="failed">Failed</option>
              <option value="running">Running</option>
            </select>
          </label>{' '}
          <label>
            <input type="checkbox" checked={grouped}
              onChange={(e) => setGrouped(e.target.checked)} /> Group identical runs
          </label>{' '}
          {routine > 0 && (
            <label>
              <input type="checkbox" data-testid="jobs-show-routine" checked={showRoutine}
                onChange={(e) => setShowRoutine(e.target.checked)} /> Show {routine} passing notification check{routine === 1 ? '' : 's'}
            </label>
          )}
          {otherRepos > 0 && (
            <label>
              <input type="checkbox" data-testid="jobs-show-other-repos" checked={showOtherRepos}
                onChange={(e) => setShowOtherRepos(e.target.checked)} /> Show {otherRepos} run{otherRepos === 1 ? '' : 's'} from other repos
            </label>
          )}
          <p className="muted">{filtered.length} of {scoped.length} runs{grouped ? ` in ${groups.length} groups` : ''}</p>
        </li>
        
      {scoped.length === 0 && (
          <li className="detail" data-testid="jobs-none-for-repo">
            No runs for {repo}.{' '}
            <button type="button" onClick={() => setShowOtherRepos(true)}>
              Show other repos&apos; runs
            </button>
          </li>
        )}
      {scoped.length > 0 && filtered.length === 0 && (
          <li className="detail" data-testid="jobs-none-match">
            {!q && statusFilter === 'all' ? 'Only passing notification checks have run.' : 'No runs match this filter.'}{' '}
            <button type="button" onClick={() => { setQuery(''); setStatusFilter('all'); setShowRoutine(true); }}>
              {!q && statusFilter === 'all' ? 'Show them' : 'Clear filter'}
            </button>
          </li>
        )}
        {visible.map((group) => {
          const first = group[0];
          const item = (j: JobRecord) => (
            <JobListItem key={j.id} job={j} repo={repo}
              kbdFocus={cursor === filtered.indexOf(j)}
              onSelect={onSelect} onRerun={onRerun}
              onCancel={onCancel} onSchedule={onSchedule} />
          );
          if (group.length === 1) return item(first);
          const key = group.map((j) => j.id).join(',');
          const open = !!expanded[key];
          return (
            <li key={key} className="detail">
              <p><strong>{labelOf(first)}</strong>{first.repo ? ` · ${first.repo}` : ''} × {group.length} identical runs · {jobStatusBucket(first)} · latest {jobTimestamp(first)}</p>
              <button type="button" aria-expanded={open}
                onClick={() => setExpanded((e) => ({ ...e, [key]: !open }))}>
                {open ? 'Hide runs' : `Show ${group.length} runs`}
              </button>
              {open && <ul className="session-list">{group.map(item)}</ul>}
            </li>
          );
        })}
        {hidden > 0 && (
        <li className="detail">
          <button
            type="button"
            data-testid="jobs-show-more"
            onClick={() => setShowAll(true)}
          >
            Show {hidden} more run{hidden === 1 ? '' : 's'}
          </button>
        </li>
      )}
    </ul>
  );
}

export default function JobsView({
  repo,
  defaultBranch,
  historyErrors = null,
  triageSuspended = false,
  onAskAgent,
  initialPr = null,
  onOpenChat,
  pendingTdCommand = null,
  onPendingTdHandled,
}: {
  repo: string;
  // Checkout branch of the viewed repo: seeds the launch branch
  // field (#708, #435).
  defaultBranch?: string;
  historyErrors?: number | null;
  // Drawer-open flag: while true (agent drawer / PTY terminal open),
  // triage keys are disabled.
  triageSuspended?: boolean;
  onAskAgent: (seed: string) => void;
  // Review row selection from Now: seeds the PR field on mount.
  // Jobs remounts per section visit, so each visit picks up the latest.
  initialPr?: number | null;
  // Empty-state hop to Chat past runs (#907).
  onOpenChat?: () => void;
  // Palette-dispatched td command (#1057): launched once through the
  // same progress/notice path as the Jobs buttons.
  pendingTdCommand?: { command: string; nonce: number } | null;
  onPendingTdHandled?: (nonce: number) => void;
}) {
  const [jobs, setJobs] = useState<JobRecord[] | null>(null);
  const [branch, setBranch] = useBranchField(repo, defaultBranch);
  const [error, setError] = useState<string | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [running, setRunning] = useState<string | null>(null);
  const [tail, setTail] = useState('');
  const [notice, setNotice] = useState<string | null>(null);
  const [pr, setPr] = useState(prFieldSeed(initialPr));
  // Relevance state. null = unknown (fail open: buttons stay enabled).
  const prState = usePrRefState(pr, repo);
  const [planCard, setPlanCard] = useState<{ repo: string; name: string } | null>(null);
  // Prefill for the schedules section, carried from a finished
  // run's Schedule control (same replay params as re-run).
  const [schedDraft, setSchedDraft] = useState<ScheduleDraft | null>(null);
  const [planOpen, setPlanOpen] = useState(false);
  const [planContent, setPlanContent] = useState<string | null>(null);
  // Detail drawer + compare collapse (#1013): output lives in the
  // side drawer, the diff pane mounts only when opened.
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [compareOpen, setCompareOpen] = useState(false);
  const progressRef = useRef<HTMLDivElement | null>(null);
  // Live list for the triage opener (hook subscribes once, reads via ref).
  const jobsRef = useRef(jobs);
  jobsRef.current = jobs;
  const [cursor] = useTriageKeys({
    count: jobs?.length ?? 0,
    suspended: triageSuspended,
    onOpen: (i) => {
      const j = jobsRef.current?.[i];
      if (j) void guarded(() => onSelectRun(j.id), 'select run');
    },
    rowTestId: (i) => `job-${jobsRef.current?.[i]?.id ?? ''}`,
  });

  async function tryLoadPlan(card: { repo: string; name: string }): Promise<string> {
    try {
      return (await fetchPlan(card.repo, card.name)).content;
    } catch (err) {
      return `Couldn't load plan: ${err instanceof Error ? err.message : String(err)}`;
    }
  }

  async function onTogglePlan() {
    if (!planCard) return;
    if (planOpen) {
      setPlanOpen(false);
      return;
    }
    setPlanOpen(true);
    if (planContent !== null) return;
    setPlanContent(await tryLoadPlan(planCard));
  }

  async function onExecutePlan() {
    if (!planCard) return;
    let content = planContent;
    if (content === null) {
      content = await tryLoadPlan(planCard);
      setPlanContent(content);
    }
    if (content.startsWith("Couldn't load plan:")) return;
    onAskAgent(planExecuteSeed(planCard.name, content));
  }

  // Contextual error surface (#965): backend failures render
  // inline with the action that caused them, never silent and
  // never mislabeled as a load error. Callers pass the verb phrase
  // for their action; the default keeps today's load copy.
  // Re-entry guard (issue #1070): a slow in-flight call absorbs
  // rapid re-taps (repair/triage/danger double-dispatch) and
  // overlapping poll ticks instead of running them twice.
  const guardRef = useRef<ReturnType<typeof createReentryGuard> | null>(null);
  if (!guardRef.current) guardRef.current = createReentryGuard();
  async function guarded(fn: () => Promise<void>, action = 'load jobs') {
    setError(null);
    try {
      await guardRef.current!(fn, action);
    } catch (err) {
      setError(`Couldn't ${action}: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  const load = useCallback(async () => {
    if (useMock()) {
      setJobs(loadJobs().jobs);
      return;
    }
    const live = await fetchJobs();
    setJobs(live.jobs);
  }, []);

  const { trackRun } = useRunSubscription({
    setTail,
    setRunning,
    setNotice,
    setPlanCard,
    reload: load,
  });

  // Push-first list: the jobs stream replaces polling while the
  // channel is live (Now embeds this view, so it inherits push).
  const pushLive = useJobsPush(setJobs);

  useEffect(() => {
    void guarded(load);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [load]);

  // Fallback list poll: re-fetch while a run is active and the push
  // channel is down, so completion lands without a manual Refresh.
  // Paused in a hidden tab; a returning tab refreshes immediately.
  useEffect(() => {
    if (useMock()) return;
    if (pushLive) return;
    if (!jobs || (!jobsListActive(jobs) && !running)) return;
    const stopPoll = startAuthedInterval(() => {
      if (isTabVisible()) void guarded(load);
    }, 5000);
    const stopResume = onTabVisible(() => void guarded(load));
    return () => {
      stopPoll();
      stopResume();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobs, running, load, pushLive]);

  async function onSelectRun(id: string) {
    const r = await fetchJobRun(id);
    setRunId(id);
    setRunning(null);
    setTail(r.output || 'No output yet.');
    setDrawerOpen(true);
  }

  async function onRerun(job: JobRecord, confirmed: boolean) {
    // Liveness gate: the registry is in-memory, so a run cleared
    // or restarted away since the list snapshot 404s here instead
    // of launching from a corpse. Params replay from the row, which
    // carries them without a second fetch.
    try {
      await fetchJobRun(job.id);
    } catch (err) {
      if (isNotFoundError(err instanceof Error ? err.message : String(err))) {
        setNotice(`Run ${job.id} is no longer available.`);
        await load();
        return;
      }
      throw err;
    }
    const action = job.kind || job.name || '';
    const argv = job.td_argv ?? [];
    const target = job.repo || repo;
    // The branch field seeds from the viewed repo: only send it
    // when the re-run targets that same repo, otherwise omit and
    // keep today's server behavior.
    const targetBranch = target === repo ? branch : undefined;
    await launch(`re-run ${job.id}`, () =>
      rerunJob(action, target, argv, confirmed, targetBranch),
    );
  }

  function onScheduleJob(job: JobRecord) {
    setSchedDraft({
      action: job.kind || job.name || '',
      td_argv: job.td_argv ?? [],
      repo: job.repo || repo,
    });
    setNotice(`Scheduling ${job.id} — pick a repeat below.`);
  }

  async function onCancelRun(job: JobRecord) {
    // No confirm: cancel stops spend. Stale rows resolve to
    // notices instead of errors: 404 when the record is gone,
    // 409 when the run finished between render and tap.
    try {
      await cancelJobRun(job.id);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (isNotFoundError(message)) {
        setNotice(`Run ${job.id} is no longer available.`);
        await load();
        return;
      }
      if (isConflictError(message)) {
        setNotice(`Run ${job.id} already finished.`);
        await load();
        return;
      }
      throw err;
    }
    setNotice(`Cancelled ${job.id}.`);
    await load();
  }

  async function launch(label: string, start: () => Promise<{ id: string }>) {
    setNotice(null);
    setTail('');
    setPlanCard(null);
    setPlanOpen(false);
    setPlanContent(null);
    let id: string;
    try {
      id = (await start()).id;
    } catch (err) {
      // Single-flight conflict: attach to the run already going
      // instead of erroring (double-tap, slow poll).
      const attached = attachIdFromConflict(
        err instanceof Error ? err.message : String(err),
      );
      if (!attached) throw err;
      setRunId(attached);
      setNotice(`Already running — attached to ${attached}.`);
      setDrawerOpen(true);
      if (!useMock()) trackRun(attached, label, repo);
      return;
    }
    setRunId(id);
    setNotice(`Started ${label}: ${id}`);
    setDrawerOpen(true);
    if (useMock()) return;
    if (/^[0-9a-f]{12}$/.test(id)) trackRun(id, label, repo);
    else await load();
  }

  // Palette-dispatched td command (#1057): launch once through the
  // same progress/notice path as the Jobs buttons. Nonce-guarded so a
  // revisit never refires a stale request.
  const handledTdNonce = useRef(0);
  useEffect(() => {
    if (pendingTdCommand && pendingTdCommand.nonce !== handledTdNonce.current) {
      handledTdNonce.current = pendingTdCommand.nonce;
      const { command, nonce } = pendingTdCommand;
      onPendingTdHandled?.(nonce);
      void guarded(
        () => launch(tdCommandLabel(command), () => startTdRun(command, repo, branch)),
        command,
      );
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingTdCommand]);

  // Bring the progress panel into view once it renders for a new run.
  useEffect(() => {
    if (!running) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    progressRef.current?.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'nearest' });
  }, [running]);

  function onDispatchTd(cmd: TdCommand) {
    const n = pr.trim();
    if (cmd.needsPr && !/^\d+$/.test(n)) {
      setError('Enter a PR number first.');
      return;
    }
    void guarded(() => launch(cmd.label, () => startTdRun(cmd.build(n), repo, branch)), cmd.label);
  }

  async function onClear(all: boolean) {
    const r = await clearJobs(all);
    setNotice(`Cleared ${r.cleared} job(s).`);
    if (shouldResetPaneOnClear(r.cleared, running)) {
      setRunId(null);
      setTail('');
      setPlanCard(null);
      setPlanOpen(false);
      setPlanContent(null);
      setDrawerOpen(false);
    }
    await load();
  }

  async function onTakeover() {
    const r = await requestTakeover();
    setNotice(r.matched === false
      ? 'No active client to take over from.'
      : 'Takeover requested.');
  }

  function onDangerAction(action: string, label: string) {
    void guarded(() => launch(label, () => startJobRun(action, repo, true, branch)), label);
  }

  function handleClear(all: boolean) {
    void guarded(() => onClear(all), 'clear runs');
  }

  function handleTakeover() {
    void guarded(onTakeover, 'request terminal takeover');
  }

  if (!jobs && !error) return <section data-testid="jobs-loading" role="status">Loading jobs…</section>;

  const prOk = /^\d+$/.test(pr.trim());
  const prStateCurrent = prState && String(prState.n) === pr.trim() ? prState : null;
  const list = jobs ?? [];
  const finishedCount = list.filter((j) => j.done).length;
  const conflictBlock = conflictBlockReason(prStateCurrent);

  return (
    <section data-testid="jobs-view">
      <JobsHeader list={list} repo={repo} running={running} historyErrors={historyErrors} onRefresh={() => void guarded(load)} />
      {error && (
        <p role="alert" data-testid="jobs-error">
          {error}
        </p>
      )}
      {notice && (
        <p className="jobs-notice" data-testid="jobs-notice" role="status" aria-live="polite">
          {notice}
        </p>
      )}
      {running && (
        <p className="row-meta" data-testid="jobs-running-banner" role="status" aria-live="polite">
          Running {running} — live output below.
        </p>
      )}
      <div className="actions">
        <BranchField
          id="jobs-branch"
          testid="jobs-branch"
          value={branch}
          onChange={setBranch}
        />
      </div>
      <RunOutputDrawer
        key={runId ?? 'none'}
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        tail={tail}
        runId={runId}
        running={running}
        panelRef={progressRef}
      />
      <CompareRunsSection
        jobs={list}
        open={compareOpen}
        onToggle={() => setCompareOpen((o) => !o)}
      />
      <PlanCardPanel
        card={planCard}
        open={planOpen}
        content={planContent}
        onToggle={() => void onTogglePlan()}
        onExecute={() => void onExecutePlan()}
      />

      <section className="jobs-workflows" data-testid="jobs-workflows" aria-label="Agent Workflows & Diagnostics">
        <h3>Agent Workflows &amp; Diagnostics</h3>

        <details>
          <summary>Triage fanout</summary>
          <TriageFanoutSection
            repo={repo}
            onDispatch={() =>
              void guarded(() => launch('triage fanout', () => startJobRun('triage-fanout', repo, false, branch)), 'triage fanout')
            }
          />
        </details>

        <details>
          <summary>UX audit</summary>
          <UxAuditSection
            onDispatch={(site, maxPages) =>
              void guarded(() => launch(`ux audit ${site}`, () => startUxAuditRun(site, maxPages)), `ux audit ${site}`)
            }
          />
        </details>

        <details aria-label="Briefing plan">
          <summary>Briefing plan</summary>
          <p className="row-meta">Writes a dated plan file into .agents/plans for the briefing.</p>
          <div className="actions">
            <button
              type="button"
              data-testid="dispatch-create-plan"
              onClick={() => onDangerAction('create-plan', 'Write briefing plan')}
            >
              Write briefing plan
            </button>
          </div>
        </details>

        <details>
          <summary>Agent commands</summary>
          <TdCommands
            pr={pr}
            onPrChange={setPr}
            prStateCurrent={prStateCurrent}
            prOk={prOk}
            conflictBlock={conflictBlock}
            onDispatch={onDispatchTd}
            repo={repo}
          />
        </details>

        <details>
          <summary>Scheduled runs</summary>
          <JobSchedulesSection
            repo={repo}
            draft={schedDraft}
            onScheduled={(s) => setNotice(`Scheduled ${s.action}: ${s.id}`)}
            onClearDraft={() => setSchedDraft(null)}
          />
        </details>
      </section>

      <details>
        <summary>Danger / System Operations</summary>
        <DangerZone
          finishedCount={finishedCount}
          runCount={list.length}
          onDangerAction={onDangerAction}
          onClear={handleClear}
          onTakeover={handleTakeover}
        />
      </details>

      <TriageHint />
      <JobsListPanel
        list={list}
        repo={repo}
        cursor={cursor}
        onSelect={(id) => void guarded(() => onSelectRun(id), 'select run')}
        onRerun={(job, confirmed) => void guarded(() => onRerun(job, confirmed), 'rerun job')}
        onCancel={(job) => void guarded(() => onCancelRun(job), 'cancel job')}
        onSchedule={onScheduleJob}
        onOpenChat={onOpenChat}
      />
    </section>
  );
}
