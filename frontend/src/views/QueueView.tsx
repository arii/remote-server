import { useCallback, useEffect, useState } from 'react';
import { fetchDispatchQueue, startAuthedInterval } from '../apiClient';
import type { DispatchItem } from '../apiTypes';
import { isTabVisible, onTabVisible } from './jobsUtils';
import { loadDispatchQueue, useMock } from './mockViews';
import { groupQueueByRepo, queueCounts, queueListActive, queueRowMeta } from './queueUtils';

export function QueueHeader({
  active,
  total,
  lastUpdated,
  reachError,
  onRefresh,
}: {
  active: number;
  total: number;
  lastUpdated?: number | null;
  reachError?: string | null;
  onRefresh: () => void;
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
            {active} queued or running · {total} in history
            {lastUpdated ? ` · Updated ${new Date(lastUpdated).toLocaleTimeString()}` : ''}
          </p>
        </div>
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

export function QueueRow({ item }: { item: DispatchItem }) {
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
      )}
      <p className="row-meta">{queueRowMeta(item)}</p>
    </li>
  );
}

export default function QueueView() {
  const [items, setItems] = useState<DispatchItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      const data = useMock() ? loadDispatchQueue() : await fetchDispatchQueue();
      setItems(data.items);
      setLastUpdated(Date.now());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void load();
    if (!useMock()) return onTabVisible(() => void load());
  }, [load]);

  const live = items !== null && queueListActive(items);
  useEffect(() => {
    if (useMock() || !live) return;
    return startAuthedInterval(() => {
      if (isTabVisible()) void load();
    }, 5000);
  }, [live, load]);

  if (!items && !error)
    return (
      <section data-testid="queue-loading" role="status">
        Loading queue history…
      </section>
    );

  const groups = groupQueueByRepo(items ?? []);

  return (
    <section data-testid="queue-view" className={items && error ? 'view-stale' : undefined}>
      <QueueHeader
        {...queueCounts(items ?? [])}
        lastUpdated={lastUpdated}
        reachError={items ? error : null}
        onRefresh={() => void load()}
      />
      {!items && error && (
        <p role="alert" data-testid="queue-error">
          Couldn&apos;t load queue history: {error}
        </p>
      )}
      {items && (groups.length === 0 ? (
        <div data-testid="queue-empty">
          <h3>No lane items</h3>
          <p className="row-meta">No historical queue items to show.</p>
        </div>
      ) : groups.map((group) => (
        <section key={group.repo} aria-label={`Queue for ${group.repo}`}>
          <h3>{group.repo}</h3>
          <ul className="session-list" data-testid={`queue-group-${group.repo}`}>
            {group.items.map((item) => <QueueRow key={item.issue} item={item} />)}
          </ul>
        </section>
      )))}
    </section>
  );
}
