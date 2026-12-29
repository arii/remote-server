import { useEffect, useState } from 'react';
import { fetchStackHealth, fetchTwTObservability, fetchWorkflowHealth, TWT_ROUTES } from '../apiClient';
import type {
  ContainerStatus,
  SystemHealthResponse,
  WorkflowHealthResponse,
  WorkflowRun,
} from '../apiClient';
import { loadWorkflowHealth, useMock } from './mockViews';

export function StackHealth() {
  const [snapshot, setSnapshot] = useState<Awaited<ReturnType<typeof fetchStackHealth>>>();
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    let active = true;
    void fetchStackHealth().then(
      (data) => { if (active) setSnapshot(data); },
      () => { if (active) setUnavailable(true); },
    );
    return () => { active = false; };
  }, []);

  const checks = snapshot?.checks;
  const ledger = checks?.form_responses_1;
  const status = (items: { status: string }[]) => items.every((item) => item.status === 'ok') ? 'OK' : 'Failed';
  return (
    <section aria-label="Stack & Ledger Health" data-testid="now-stack-health" className="health">
      <div>
        <h2>Stack &amp; Ledger Health</h2>
        {unavailable && <p role="alert">S5 stack health is unavailable.</p>}
        {!unavailable && !checks && <p role="status">Checking S5 stack health…</p>}
        {checks && ledger && (
          <>
            <p>
              Agent Ledger: {ledger.status === 'ok' ? `PENDING ${ledger.PENDING} · FAILED ${ledger.FAILED}` : 'Counts unavailable'}
              {' · '}Docs OAuth: {status([checks.google_oauth_refresh, checks.agent_ledger_inbox, checks.factory_plan_tracker])}
              {' · '}TwT: {status([checks.twt_models, checks.twt_receipts, ...(checks.twt_spend_limits ? [checks.twt_spend_limits] : [])])}
              {' · '}MCP Parity: {status([checks.terminal_td_mcp_parity])}
            </p>
            {snapshot.status === 'error' && (
              <div role="alert">
                S5 stack health check failed.
                <ul>
                  {Object.entries(checks).flatMap(([name, check]) => (check && check.status !== 'ok' ? [[name, check] as const] : [])).map(([name, check]) => (
                    <li key={name}>{name.replace(/_/g, ' ')}: {check.diagnostic ?? check.status}</li>
                  ))}
                </ul>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

const settledUsd = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  useGrouping: false,
  // Float sums arrive as 0.014945849999999993. Six significant
  // digits drop that noise and still show a spend of $0.000000001.
  maximumSignificantDigits: 6,
});

export function TwTObservability() {
  const [snapshot, setSnapshot] = useState<Awaited<ReturnType<typeof fetchTwTObservability>>>();
  const [error, setError] = useState(false);

  useEffect(() => {
    let active = true;
    void fetchTwTObservability().then(
      (data) => { if (active) setSnapshot(data); },
      () => { if (active) setError(true); },
    );
    return () => { active = false; };
  }, []);

  return (
    <section aria-label="Tokens with Taste" data-testid="now-twt">
      <h2>Tokens with Taste</h2>
      {error ? (
        <p role="alert">TwT observability unavailable.</p>
      ) : !snapshot ? (
        <p role="status">Loading TwT observability…</p>
      ) : (
        <div className="row-meta">
          <h3>Today’s settled spend (UTC)</h3>
          {snapshot.spend_by_provider.length === 0 ? <p>No provider calls recorded today.</p> : (
            <ul>
              {snapshot.spend_by_provider.map((row) => (
                <li key={row.provider}>
                  {row.provider}: {settledUsd.format(row.settled_cost_usd)}
                  {row.unsettled_attempts > 0 && ` · ${row.unsettled_attempts} unsettled`}
                </li>
              ))}
            </ul>
          )}
          <h3>Last recorded route outcomes</h3>
          <ul>
            {TWT_ROUTES.map((route) => {
              const outcome = snapshot.routes[route];
              return (
                <li key={route}>
                  {route}: {outcome ? (
                    <>HTTP {outcome.http_status} · {outcome.model ?? 'no model'} · <code>{outcome.trace_id}</code></>
                  ) : 'No recorded outcomes'}
                </li>
              );
            })}
          </ul>
          <h3>Recent rejections today</h3>
          {snapshot.rejections.length === 0 ? <p>No rejections recorded today.</p> : (
            <ul>
              {snapshot.rejections.map((receipt) => (
                <li key={receipt.trace_id}>
                  {receipt.route} · HTTP {receipt.http_status}: {receipt.reason} · <code>{receipt.trace_id}</code>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

export function ContainerPills({
  containers,
  error,
  onOpenStats,
  onFilterHistory,
}: {
  containers: ContainerStatus[];
  error?: string | null;
  // Opens the container stats drawer (#896): every pill navigates.
  onOpenStats?: (service?: string) => void;
  // Filters the History feed to the pill's container (#931): the
  // History tab owns the chronological feed, so the pill's second
  // action navigates there instead of duplicating state here.
  onFilterHistory?: (service: string) => void;
}) {
  if (error) {
    return (
      <p className="row-meta" data-testid="container-pills-error" role="alert">
        Container list unavailable: {error}
      </p>
    );
  }
  if (containers.length === 0) {
    return (
      <p className="row-meta" data-testid="container-pills-empty">
        No containers reporting.
      </p>
    );
  }
  return (
    <ul className="pills" data-testid="container-pills">
      {containers.map((c, i) => {
        const running = (c.state ?? '').toLowerCase() === 'running';
        const sick = (c.health ?? '').toLowerCase() === 'unhealthy';
        const service = c.service ?? c.name ?? '';
        const label = `${c.service ?? c.name ?? 'container'}: ${c.state ?? '?'}${c.health ? ` (${c.health})` : ''}`;
        // eslint-disable-next-line react/no-array-index-key
        return (
          <li key={`${c.service ?? c.name ?? 'container'}-${i}`} data-testid="container-pill">
            <button
              type="button"
              className="repo-chip pill-dot"
              title={c.status ?? ''}
              aria-label={`${label} — open container logs`}
              onClick={() => onOpenStats?.(service)}
            >
              <span
                aria-hidden="true"
                className={running && !sick ? 'dot dot-ok' : 'dot dot-bad'}
              />
              {label}
            </button>
            {onFilterHistory && (
              <button
                type="button"
                className="btn-link"
                data-testid={`container-history-${service}`}
                aria-label={`${label} — filter history`}
                title="Show this container in the History feed"
                onClick={() => onFilterHistory(service)}
              >
                History
              </button>
            )}
          </li>
        );
      })}
    </ul>
  );
}

// Host Disk/Mem telemetry line (#931): one copy source for Now's
// Containers section and the Status drawer. Null when neither
// summary exists, so callers render nothing instead of an empty
// line.
export function telemetryText(
  disk?: string | null,
  mem?: string | null,
): string | null {
  const parts: string[] = [];
  if (disk) parts.push(`Disk: ${disk}`);
  if (mem) parts.push(`Mem: ${mem}`);
  return parts.length > 0 ? parts.join(' · ') : null;
}

export function HostTelemetry({ health }: { health: SystemHealthResponse | null }) {
  if (!health) {
    return (
      <p className="row-meta" data-testid="host-telemetry" role="status">
        Host telemetry: loading…
      </p>
    );
  }
  const text = telemetryText(health.disk.summary, health.memory.summary);
  if (!text) return null;
  return (
    <p className="row-meta" data-testid="host-telemetry">
      {text}
    </p>
  );
}

export function relativeStamp(epochSeconds: number): string {
  if (!epochSeconds) return 'unknown time';
  const mins = Math.max(0, Math.round((Date.now() / 1000 - epochSeconds) / 60));
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

export function runAge(iso: string | undefined): string {
  if (!iso) return 'unknown time';
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return 'unknown time';
  return relativeStamp(t / 1000);
}

export function RunRow({
  run,
  onFindInFeed,
}: {
  run: WorkflowRun;
  onFindInFeed?: (text: string) => void;
}) {
  const name = run.name ?? 'Workflow';
  const branch = run.branch ?? '?';
  const event = run.event ?? '';
  const cause = run.diagnosed_cause ?? 'Workflow failed.';
  // Failing-run edge (#964): the runs list holds failures only, so
  // every row reads red without expanding.
  return (
    <li key={run.id} className="runs-row tone-bad">
      <span className="row-title">
        {name} failed on {branch}
      </span>{' '}
      <span className="row-meta">
        {event} · {cause}
      </span>{' '}
      <span className="row-meta" data-testid={`observability-run-age-${run.id}`}>
        #{String(run.id)} · {runAge(run.created_at ?? run.updated_at)}
      </span>{' '}
      {run.url ? (
        <a href={run.url} target="_blank" rel="noreferrer">
          Open run trace
        </a>
      ) : onFindInFeed ? (
        <button
          type="button"
          className="btn-secondary"
          data-testid={`observability-find-${run.id}`}
          onClick={() => onFindInFeed(name)}
        >
          Find in feed
        </button>
      ) : null}
    </li>
  );
}

function RunsList({
  flow,
  onFindInFeed,
}: {
  flow: WorkflowHealthResponse;
  onFindInFeed?: (text: string) => void;
}) {
  if (flow.workflows.length === 0) {
    // Scoped claim (issue #1432): the feed excludes pull_request runs
    // by design (issue #1150, Briefing owns PR signal), so the empty
    // state names that scope instead of implying every run is green.
    return (
      <p className="row-meta" data-testid="workflow-runs-empty">
        No failing non-PR workflow runs.
      </p>
    );
  }
  return (
    <ul className="session-list" data-testid="workflow-runs">
      {flow.workflows.map((w) => (
        <RunRow key={w.id} run={w} onFindInFeed={onFindInFeed} />
      ))}
    </ul>
  );
}

// Failing-workflow body (#931): History keeps the chronological CI
// signal; live infra state (containers, Disk/Mem) lives in Now's
// Containers section and the Status drawer instead.
export function WorkflowRunsBody({
  flow,
  error,
  onFindInFeed,
}: {
  flow: WorkflowHealthResponse | null;
  error: string | null;
  // One-click feed search for URL-less runs (#907, re-threaded in
  // the #947 rebase): absent, those rows render no finder.
  onFindInFeed?: (text: string) => void;
}) {
  if (error) {
    return (
      <div data-testid="workflow-runs-error" role="alert">
        Automated runs unavailable: {error}
      </div>
    );
  }
  if (!flow) {
    return (
      <p className="row-meta" data-testid="workflow-runs-loading" role="status">
        Loading automated runs…
      </p>
    );
  }
  return <RunsList flow={flow} onFindInFeed={onFindInFeed} />;
}

export function WorkflowRunsSection({
  repo,
  onFindInFeed,
}: {
  repo: string;
  onFindInFeed?: (text: string) => void;
}) {
  const [flow, setFlow] = useState<WorkflowHealthResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    if (useMock()) {
      setFlow(loadWorkflowHealth());
      return;
    }
    (async () => {
      try {
        const w = await fetchWorkflowHealth(repo);
        if (cancelled) return;
        setFlow(w);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : String(err));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [repo]);

  return (
    <section aria-label="Automated runs" data-testid="workflow-runs-section">
      <h2>Automated runs</h2>
      <WorkflowRunsBody flow={flow} error={error} onFindInFeed={onFindInFeed} />
    </section>
  );
}
