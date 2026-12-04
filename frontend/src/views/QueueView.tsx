import { useCallback, useEffect, useState } from 'react';
import {
  cancelDispatch,
  enqueueDispatch,
  fetchAllIssues,
  fetchDispatchGates,
  fetchDispatchQueue,
  retryDispatch,
  startAuthedInterval,
  startDispatch,
} from '../apiClient';
import type { DispatchItem } from '../apiTypes';
import type { IssueRow } from '../reviewTypes';
import { isTabVisible, onTabVisible } from './jobsUtils';
import type { DispatchRepoGroup } from './queueUtils';
import {
  allQueuedAcrossGroups,
  gateBlocked,
  groupQueueByRepo,
  nextDispatchable,
  parseIssueNumber,
  queueItemKey,
  queueListActive,
  queueRowActions,
  queueRowMeta,
  splitBlockReasons,
} from './queueUtils';
import { loadDispatchQueue, useMock } from './mockViews';

export function QueueHeader({
  count,
  live,
  dispatchable,
  lastUpdated,
  reachError,
  onRefresh,
  onDispatchAll,
}: {
  count: number;
  live: boolean;
  dispatchable: DispatchItem[];
  lastUpdated?: number | null;
  reachError?: string | null;
  onRefresh: () => void;
  onDispatchAll: () => void;
}) {
  return (
    <>
      <header className="page-head">
        <div>
          <h3>Lane queue history</h3>
          <p className="row-meta">
            Issue dispatch is retired. Use the BoomTick issue-coder skill for approved work.
          </p>
          <p className="row-meta">
            {count} item{count === 1 ? '' : 's'}
            {count > 0 ? ` · ${dispatchable.length} ready to dispatch` : ''}
            {live ? ' · Live' : ''}
            {lastUpdated ? ` · Updated ${new Date(lastUpdated).toLocaleTimeString()}` : ''}
          </p>
        </div>
        <button
          type="button"
          data-testid="queue-dispatch-all"
          disabled={dispatchable.length === 0}
          title={
            dispatchable.length === 0
              ? count > 0
                ? 'Nothing ready to dispatch'
                : 'Nothing queued'
              : 'Dispatch queued items whose gates report ready'
          }
          onClick={onDispatchAll}
        >
          Dispatch all ({dispatchable.length})
        </button>{' '}
        {dispatchable.length === 0 && (
          <span className="row-meta">
            {count > 0
              ? `${count} item${count === 1 ? ' is' : 's are'} not ready to dispatch (running, blocked or done).`
              : 'Nothing queued to dispatch.'}
          </span>
        )}
        <button type="button" data-testid="queue-refresh" onClick={onRefresh}>
          Refresh
        </button>
      </header>
      {reachError && (
        <div className="alert-banner alert-warning" data-testid="queue-reach-error" role="alert">
          Cannot reach server — view may be out of date ({reachError})
        </div>
      )}
    </>
  );
}

export function QueueRow({
  item,
  gates,
  ready,
  onDispatch,
  onCancel,
  onGates,
  onRetry,
}: {
  item: DispatchItem;
  gates: string[] | null;
  ready: boolean | null;
  onDispatch: (item: DispatchItem) => void;
  onCancel: (item: DispatchItem, disposition?: 'ready' | 'parked') => void;
  onGates: (item: DispatchItem) => void;
  onRetry?: (item: DispatchItem, mode: 'fresh' | 'resume') => void;
}) {
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const [disposition, setDisposition] = useState<'ready' | 'parked'>('ready');
  const [confirmingRetry, setConfirmingRetry] = useState(false);
  const [retryMode, setRetryMode] = useState<'fresh' | 'resume'>('fresh');
  const actions = queueRowActions(item.state);
  const blocked = item.state === 'queued' && gateBlocked(ready);
  const terminal = item.state === 'done' || item.state === 'failed';
  const label = (
    <>
      {item.repo}#{item.issue}
      {item.title ? ` — ${item.title}` : ''}
    </>
  );
  return (
    <li
      key={`${item.repo}#${item.issue}`}
      className="detail"
      data-testid={`queue-${item.repo}-${item.issue}`}
    >
      {terminal && item.artifact_url ? (
        <a
          className="row-title"
          href={item.artifact_url}
          target="_blank"
          rel="noreferrer"
          data-testid={`queue-artifact-${item.repo}-${item.issue}`}
        >
          {label}
        </a>
      ) : (
        <span className="row-title">{label}</span>
      )}{' '}
      {ready === true && (
        <span className="row-meta" data-testid={`queue-ready-${item.repo}-${item.issue}`}>
          Ready
        </span>
      )}
      {ready === false && (
        <span className="row-meta" data-testid={`queue-blocked-${item.repo}-${item.issue}`}>
          Blocked
        </span>
      )}
      {item.state === 'queued' && ready === null && (
        <span className="row-meta">Readiness not checked.</span>
      )}
      <p className="row-meta">{queueRowMeta(item)}</p>
      {gates && gates.length > 0 && (
        <ul className="row-meta" data-testid={`queue-gates-${item.repo}-${item.issue}`}>
          {gates.map((g, i) => (
            <li key={i}>{g}</li>
          ))}
        </ul>
      )}
      <div className="actions">
        {actions.dispatch && (
          <button
            type="button"
            data-testid="queue-dispatch"
            disabled={blocked}
            onClick={() => onDispatch(item)}
          >
            {item.state === 'queued' ? 'Dispatch' : 'Re-dispatch'}
          </button>
        )}{' '}
        {actions.retry && !confirmingRetry && (
          <button
            type="button"
            data-testid="queue-retry"
            onClick={() => setConfirmingRetry(true)}
          >
            Retry
          </button>
        )}{' '}
        {confirmingRetry && (
          <div
            className="confirm-inline"
            data-testid={`queue-retry-confirm-${item.repo}-${item.issue}`}
          >
            <label className="row-meta">
              <input
                type="radio"
                name={`retry-mode-${item.repo}-${item.issue}`}
                value="fresh"
                checked={retryMode === 'fresh'}
                onChange={() => setRetryMode('fresh')}
                data-testid="queue-retry-mode-fresh"
              />{' '}
              Fresh branch
            </label>{' '}
            <label className="row-meta">
              <input
                type="radio"
                name={`retry-mode-${item.repo}-${item.issue}`}
                value="resume"
                checked={retryMode === 'resume'}
                onChange={() => setRetryMode('resume')}
                data-testid="queue-retry-mode-resume"
              />{' '}
              Resume existing branch
            </label>{' '}
            <button
              type="button"
              data-testid="queue-retry-confirm"
              onClick={() => {
                onRetry?.(item, retryMode);
                setConfirmingRetry(false);
              }}
            >
              Confirm retry
            </button>{' '}
            <button
              type="button"
              data-testid="queue-retry-abort"
              onClick={() => setConfirmingRetry(false)}
            >
              Dismiss
            </button>
          </div>
        )}{' '}
        {item.state === 'queued' && (
          <button type="button" data-testid="queue-gates-check" onClick={() => onGates(item)}>
            Check gates
          </button>
        )}{' '}
        {actions.cancel && !confirmingCancel && (
          <button
            type="button"
            data-testid="queue-cancel"
            onClick={() => {
              if (item.state === 'running') {
                setConfirmingCancel(true);
              } else {
                onCancel(item);
              }
            }}
          >
            {item.state === 'running' ? 'Cancel' : 'Remove'}
          </button>
        )}
        {confirmingCancel && (
          <div
            className="confirm-inline"
            data-testid={`queue-cancel-confirm-${item.repo}-${item.issue}`}
          >
            <label className="row-meta">
              <input
                type="radio"
                name={`cancel-disposition-${item.repo}-${item.issue}`}
                value="ready"
                checked={disposition === 'ready'}
                onChange={() => setDisposition('ready')}
                data-testid="queue-cancel-disposition-ready"
              />{' '}
              Return to ready
            </label>{' '}
            <label className="row-meta">
              <input
                type="radio"
                name={`cancel-disposition-${item.repo}-${item.issue}`}
                value="parked"
                checked={disposition === 'parked'}
                onChange={() => setDisposition('parked')}
                data-testid="queue-cancel-disposition-parked"
              />{' '}
              Park
            </label>{' '}
            <button
              type="button"
              data-testid="queue-cancel-confirm"
              onClick={() => {
                onCancel(item, disposition);
                setConfirmingCancel(false);
              }}
            >
              Confirm cancel
            </button>{' '}
            <button
              type="button"
              data-testid="queue-cancel-abort"
              onClick={() => setConfirmingCancel(false)}
            >
              Dismiss
            </button>
          </div>
        )}
      </div>
    </li>
  );
}

export function QueueRepoGroup({
  group,
  gatesByKey,
  readyByKey,
  onDispatch,
  onDispatchNext,
  onCancel,
  onGates,
  onRetry,
}: {
  group: DispatchRepoGroup;
  gatesByKey: Record<string, string[] | null>;
  readyByKey: Record<string, boolean>;
  onDispatch: (item: DispatchItem) => void;
  onDispatchNext: (group: DispatchRepoGroup) => void;
  onCancel: (item: DispatchItem, disposition?: 'ready' | 'parked') => void;
  onGates: (item: DispatchItem) => void;
  onRetry?: (item: DispatchItem, mode: 'fresh' | 'resume') => void;
}) {
  const next = nextDispatchable(group, readyByKey);
  return (
    <section aria-label={`Queue for ${group.repo}`}>
      <h3>{group.repo}</h3>
      <div className="actions">
        <button
          type="button"
          data-testid={`queue-dispatch-next-${group.repo}`}
          disabled={!next}
          title={next ? `Dispatch ${group.repo}#${next.issue}` : 'Nothing queued'}
          onClick={() => onDispatchNext(group)}
        >
          Dispatch next
        </button>
        {!next && <span className="row-meta">No lane items ready.</span>}
      </div>
      <ul className="session-list" data-testid={`queue-group-${group.repo}`}>
        {group.items.map((item) => (
          <QueueRow
            key={`${item.repo}#${item.issue}`}
            item={item}
            gates={gatesByKey[queueItemKey(item.repo, item.issue)] ?? null}
            ready={readyByKey[queueItemKey(item.repo, item.issue)] ?? null}
            onDispatch={onDispatch}
            onCancel={onCancel}
            onGates={onGates}
            onRetry={onRetry}
          />
        ))}
      </ul>
    </section>
  );
}

// Cross-repo open-issue discovery (issue #882): one tagged list
// across every checkout; rows already in the queue read Queued
// instead of offering a second enqueue tap.
export function QueueDiscovery({
  issues,
  queuedKeys,
  onEnqueue,
}: {
  issues: IssueRow[];
  queuedKeys: Set<string>;
  onEnqueue: (row: IssueRow) => void;
}) {
  return (
    <section aria-label="Open issues">
      <h3>Open issues</h3>
      {issues.length === 0 ? (
        <p className="row-meta" data-testid="queue-discovery-empty">
          No open issues across checkouts.
        </p>
      ) : (
        <ul className="session-list" data-testid="queue-discovery-list">
          {issues.map((row) => {
            const key = queueItemKey(row.repo ?? '', row.number);
            const queued = queuedKeys.has(key);
            return (
              <li key={key} className="detail">
                <span
                  className="repo-chip"
                  data-testid={`queue-discovery-repo-${row.repo}-${row.number}`}
                >
                  {row.repo}
                </span>{' '}
                <span className="row-title">
                  #{row.number} {row.title}
                </span>
                <div className="actions">
                  {queued ? (
                    <span
                      className="row-meta"
                      data-testid={`queue-discovery-queued-${row.repo}-${row.number}`}
                    >
                      Queued
                    </span>
                  ) : (
                    <button
                      type="button"
                      data-testid={`queue-discovery-queue-${row.repo}-${row.number}`}
                      onClick={() => onEnqueue(row)}
                    >
                      Queue
                    </button>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

// Cross-repo lane dispatch queue (issue #853): one worklist keyed
// by (repo, issue), grouped by repo with per-repo dispatch taps.
// Jobs patterns throughout: header + live poll-while-active gated
// on tab visibility, notice/error lines, row actions.
export default function QueueView({ repo }: { repo: string }) {
  const [items, setItems] = useState<DispatchItem[] | null>(null);
  const [issue, setIssue] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [gatesByKey, setGatesByKey] = useState<Record<string, string[] | null>>({});
  const [readyByKey, setReadyByKey] = useState<Record<string, boolean>>({});
  const [openIssues, setOpenIssues] = useState<IssueRow[] | null>(null);
  const [discoveryError, setDiscoveryError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<number | null>(null);
  const [reachError, setReachError] = useState<string | null>(null);

  async function guarded(fn: () => Promise<void>) {
    setError(null);
    try {
      await fn();
      setReachError(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(msg);
      setReachError(msg);
    }
  }

  const load = useCallback(async () => {
    if (useMock()) {
      setItems(loadDispatchQueue().items);
      setLastUpdated(Date.now());
      return;
    }
    const live = await fetchDispatchQueue();
    setItems(live.items);
    setLastUpdated(Date.now());
  }, []);

  const loadDiscovery = useCallback(async () => {
    if (useMock()) {
      setOpenIssues([]);
      return;
    }
    setDiscoveryError(null);
    try {
      const res = await fetchAllIssues();
      setOpenIssues(res.issues ?? []);
    } catch (err) {
      setDiscoveryError(err instanceof Error ? err.message : String(err));
      setOpenIssues([]);
    }
  }, []);

  useEffect(() => {
    void guarded(load);
    void loadDiscovery();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [load, loadDiscovery]);

  // Immediate resume: invokes load each time the tab turns visible again,
  // regardless of whether any queue item is active (issue #1569).
  useEffect(() => {
    if (useMock()) return;
    return onTabVisible(() => void guarded(load));
  }, [load]);

  // Fallback list poll while any item is live, paused in a hidden tab.
  useEffect(() => {
    if (useMock()) return;
    if (!items || !queueListActive(items)) return;
    const stopPoll = startAuthedInterval(() => {
      if (isTabVisible()) void guarded(load);
    }, 5000);
    return () => {
      stopPoll();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items, load]);

  // Gates auto-evaluate once per queued row (issue #882): rows
  // badge ready/blocked with zero taps, and the manual Check-gates
  // tap stays as re-check. Fetched keys never refetch on poll, so
  // the 5s list poll makes no gate traffic of its own.
  useEffect(() => {
    if (useMock()) return;
    if (!items) return;
    const missing = items.filter(
      (i) => i.state === 'queued' && gatesByKey[queueItemKey(i.repo, i.issue)] === undefined,
    );
    if (missing.length === 0) return;
    let cancelled = false;
    void (async () => {
      for (const item of missing) {
        try {
          const g = await fetchDispatchGates(item.repo, item.issue);
          if (cancelled) return;
          const key = queueItemKey(item.repo, item.issue);
          setGatesByKey((prev) => ({
            ...prev,
            [key]: g.ready ? ['Ready to dispatch.'] : g.reasons,
          }));
          setReadyByKey((prev) => ({ ...prev, [key]: g.ready }));
        } catch {
          // Leave the row unbadged; manual re-check recovers.
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items]);

  async function onEnqueue() {
    const n = parseIssueNumber(issue);
    if (n === null) {
      setError('Enter an issue number first.');
      return;
    }
    const row = await enqueueDispatch(repo, n);
    setIssue('');
    setNotice(`Queued ${row.repo}#${row.issue}.`);
    await load();
  }

  async function onEnqueueKnown(row: IssueRow) {
    const queued = await enqueueDispatch(row.repo ?? repo, String(row.number), row.title);
    setNotice(`Queued ${queued.repo}#${queued.issue} — ${queued.title || row.title}.`);
    await load();
  }

  // One dispatch attempt as a result line, shared by the per-row
  // tap and Dispatch-all. 409 carries the joined gate reasons:
  // surface each line instead of the raw status line (Jobs
  // stale-row notices).
  async function attemptDispatch(item: DispatchItem): Promise<string> {
    try {
      await startDispatch(item.repo, item.issue);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      const detail = message.split(' 409 ').slice(1).join(' 409 ').trim();
      const reasons = detail ? splitBlockReasons(detail) : [];
      return reasons.length > 0
        ? `Blocked ${queueItemKey(item.repo, item.issue)}: ${reasons.join(' · ')}`
        : `Couldn't dispatch ${queueItemKey(item.repo, item.issue)}: ${message}`;
    }
    return `Dispatched ${queueItemKey(item.repo, item.issue)}.`;
  }

  async function onDispatch(item: DispatchItem) {
    setNotice(await attemptDispatch(item));
    await load();
  }

  async function onDispatchAll(targets: DispatchItem[]) {
    const lines: string[] = [];
    for (const item of targets) {
      lines.push(await attemptDispatch(item));
    }
    setNotice(lines.join(' '));
    await load();
  }

  function onDispatchNext(group: DispatchRepoGroup) {
    const next = nextDispatchable(group, readyByKey);
    if (next) void guarded(() => onDispatch(next));
  }

  async function onCancel(item: DispatchItem, disposition: 'ready' | 'parked' = 'ready') {
    if (item.state === 'running') {
      await cancelDispatch(item.repo, item.issue, {
        intent: 'dispatch-cancel',
        confirmed: true,
        disposition,
      });
      setNotice(
        `Cancelled ${item.repo}#${item.issue} (${
          disposition === 'ready' ? 'returns to ready' : 'parked'
        }).`,
      );
    } else {
      await cancelDispatch(item.repo, item.issue);
      setNotice(`Removed ${item.repo}#${item.issue}.`);
    }
    await load();
  }

  async function onRetry(item: DispatchItem, mode: 'fresh' | 'resume' = 'fresh') {
    await retryDispatch(item.repo, item.issue, mode);
    setNotice(`Retried ${item.repo}#${item.issue} (${mode} branch).`);
    await load();
  }

  async function onGates(item: DispatchItem) {
    const key = queueItemKey(item.repo, item.issue);
    const g = await fetchDispatchGates(item.repo, item.issue);
    setGatesByKey((prev) => ({
      ...prev,
      [key]: g.ready ? ['Ready to dispatch.'] : g.reasons,
    }));
    setReadyByKey((prev) => ({ ...prev, [key]: g.ready }));
  }

  if (!items && !error)
    return (
      <section data-testid="queue-loading" role="status">
        Loading dispatch queue…
      </section>
    );

  const list = items ?? [];
  const groups = groupQueueByRepo(list);
  const dispatchable = allQueuedAcrossGroups(groups, readyByKey);
  const queuedKeys = new Set(list.map((i) => queueItemKey(i.repo, i.issue)));

  return (
    <section data-testid="queue-view" className={reachError ? 'view-stale' : undefined}>
      <QueueHeader
        count={list.length}
        live={queueListActive(list)}
        dispatchable={dispatchable}
        lastUpdated={lastUpdated}
        reachError={reachError}
        onRefresh={() =>
          void guarded(async () => {
            await load();
            await loadDiscovery();
          })
        }
        onDispatchAll={() => void guarded(() => onDispatchAll(dispatchable))}
      />
      {error && (
        <p role="alert" data-testid="queue-error">
          Couldn&apos;t load the queue: {error}
        </p>
      )}
      {notice && (
        <p className="row-meta" data-testid="queue-notice">
          {notice}
        </p>
      )}
      <div className="actions">
        <label className="row-meta">
          Issue{' '}
          <input
            type="text"
            inputMode="numeric"
            placeholder="#"
            aria-label="Issue number"
            data-testid="queue-issue"
            value={issue}
            onChange={(e) => setIssue(e.target.value)}
          />
        </label>{' '}
        <button
          type="button"
          data-testid="queue-enqueue"
          disabled={parseIssueNumber(issue) === null}
          title={parseIssueNumber(issue) === null ? 'Enter an issue number first' : undefined}
          onClick={() => void guarded(onEnqueue)}
        >
          Queue {repo} issue
        </button>
      </div>
      {discoveryError && (
        <p role="alert" data-testid="queue-discovery-error">
          Couldn&apos;t load open issues: {discoveryError}
        </p>
      )}
      {openIssues === null && !discoveryError ? (
        <p className="row-meta" data-testid="queue-discovery-loading">
          Loading open issues…
        </p>
      ) : (
        <QueueDiscovery
          issues={openIssues ?? []}
          queuedKeys={queuedKeys}
          onEnqueue={(row) => void guarded(() => onEnqueueKnown(row))}
        />
      )}
      {groups.length === 0 ? (
        <div data-testid="queue-empty">
          <h3>No lane items</h3>
          <p className="row-meta">No historical queue items to show.</p>
        </div>
      ) : (
        groups.map((group) => (
          <QueueRepoGroup
            key={group.repo}
            group={group}
            gatesByKey={gatesByKey}
            readyByKey={readyByKey}
            onDispatch={(item) => void guarded(() => onDispatch(item))}
            onDispatchNext={onDispatchNext}
            onCancel={(item) => void guarded(() => onCancel(item))}
            onGates={(item) => void guarded(() => onGates(item))}
            onRetry={(item, mode) => void guarded(() => onRetry(item, mode))}
          />
        ))
      )}
    </section>
  );
}
