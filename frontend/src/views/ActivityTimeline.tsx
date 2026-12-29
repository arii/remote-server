import { useEffect, useState } from 'react';
import { fetchAgentRuns, fetchJobs, fetchLedger, startAuthedInterval } from '../apiClient';
import type { AgentRun } from '../apiClient';
import type { JobRecord, LedgerEntry } from '../apiTypes';
import { loadHistory, useMock } from './mockViews';
import { isTabVisible, onTabVisible } from './jobsUtils';
import { shouldShowSnapshotContent, useSnapshotData } from './useSnapshotData';
import { StatusIcon } from './StatusIcon';
import { rowToneClass } from './historyUtils';
import { toTimelineItems } from './timelineUtils';
import type { TimelineItem } from './timelineUtils';

// Timeline refresh cadence: slow enough to never storm (four
// feeds per refresh), fast enough that new activity lands
// without a manual tap. Same hidden-tab gating as Jobs polling.
export const TIMELINE_POLL_MS = 15_000;
const TIMELINE_LIMIT = 50;

interface TimelineFeeds {
  jobs: JobRecord[];
  turns: AgentRun[];
  pulls: LedgerEntry[];
  merges: LedgerEntry[];
}

const EMPTY_FEEDS: TimelineFeeds = { jobs: [], turns: [], pulls: [], merges: [] };

async function loadTimelineFeeds(): Promise<TimelineFeeds> {
  if (useMock()) {
    const h = loadHistory();
    return {
      jobs: h.jobs,
      turns: [],
      pulls: h.entries.filter((e) => e.kind === 'webhook'),
      merges: h.entries.filter((e) => e.kind === 'pr-action'),
    };
  }
  const [j, t, p, m] = await Promise.all([
    fetchJobs(),
    fetchAgentRuns(TIMELINE_LIMIT),
    fetchLedger('webhook', TIMELINE_LIMIT),
    fetchLedger('pr-action', TIMELINE_LIMIT),
  ]);
  return { jobs: j.jobs, turns: t.runs, pulls: p.entries, merges: m.entries };
}

// Pure list for tests and preview harnesses. Rows reuse the
// History row classes verbatim (same icon, same title/meta
// slots), so the timeline refines the incumbent look instead
// of introducing a new one.
export function TimelineList({ items, query = '' }: { items: TimelineItem[]; query?: string }) {
  if (items.length === 0) {
    return (
      <p className="row-meta" data-testid="timeline-empty">
        {query.trim() ? `No activity matches “${query.trim()}”.` : 'No activity yet.'}
      </p>
    );
  }
  return (
    <ul className="session-list" data-testid="timeline-list">
      {items.map((item) => (
        <li
          key={item.key}
          className={`history-row${rowToneClass(item.tone)}`}
          data-testid={`timeline-item-${item.feed}`}
        >
          <details data-testid="timeline-detail">
            <summary>
              <span className="row-title">
                <StatusIcon tone={item.tone} /> {item.summary}
              </span>
              <span className="row-meta">
                {item.feed} · {item.at}
              </span>
            </summary>
            {item.detail && (
              <pre data-testid="timeline-detail-body">
                {item.detail}
              </pre>
            )}
          </details>
        </li>
      ))}
    </ul>
  );
}

// Rows shown before "Show all".
const TIMELINE_FIRST = 10;

export default function ActivityTimeline({
  active = true,
  repo = '',
  query = '',
}: {
  active?: boolean;
  // Selected repo and History search text narrow this feed too
  // (#1491 findings 5, 22).
  repo?: string;
  query?: string;
}) {
  const { data: feeds, error, loading, load } = useSnapshotData(loadTimelineFeeds, EMPTY_FEEDS);

  useEffect(() => {
    if (useMock() || !active) return;
    const stopPoll = startAuthedInterval(() => {
      if (isTabVisible()) void load();
    }, TIMELINE_POLL_MS);
    const stopResume = onTabVisible(() => void load());
    return () => {
      stopPoll();
      stopResume();
    };
  }, [load, active]);

  // The History list sits under this one. Unbounded, 80 rows of
  // activity pushed it and its filters six screens down.
  const [showAll, setShowAll] = useState(false);
  const items = toTimelineItems(feeds.jobs, feeds.turns, feeds.pulls, feeds.merges, { repo, query });
  // Stale-first (#907): the poll must not flash the list away —
  // rows persist with a Refreshing note while reloading.
  const initial =
    feeds.jobs.length + feeds.turns.length + feeds.pulls.length + feeds.merges.length === 0;
  const showContent = shouldShowSnapshotContent(initial, loading);

  return (
    <section aria-label="Activity" data-testid="timeline-view">
      <div className="page-head">
        <div>
          <h2>Activity</h2>
          <p className="row-meta">Runs, turns, pulls, and merges, newest first.</p>
        </div>
        <div className="actions" role="group" aria-label="Activity actions">
          <button type="button" data-testid="timeline-refresh" onClick={() => void load()}>
            Refresh
          </button>
        </div>
      </div>

      {error && (
        <div data-testid="timeline-error" role="alert">
          Activity unavailable: {error}
        </div>
      )}
      {loading && initial && <div data-testid="timeline-loading" role="status">Loading activity…</div>}
      {loading && !initial && (
        <div data-testid="timeline-refreshing" role="status" className="row-meta">
          Refreshing…
        </div>
      )}
      {showContent && (
        <TimelineList items={showAll ? items : items.slice(0, TIMELINE_FIRST)} query={query} />
      )}
      {showContent && items.length > TIMELINE_FIRST && (
        <button
          type="button"
          data-testid="timeline-show-all"
          onClick={() => setShowAll((v) => !v)}
        >
          {showAll ? `Show the latest ${TIMELINE_FIRST} only` : `Show all ${items.length}`}
        </button>
      )}
    </section>
  );
}
