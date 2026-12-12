import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import DangerZone from './DangerZone';
import JobSchedulesSection, { draftLabel } from './JobSchedulesSection';
import TdCommands from './TdCommands';

describe('extracted jobs sections (issue #363)', () => {
  it('td commands render pr and whole-repo groups', () => {
    const html = renderToStaticMarkup(
      <TdCommands
        pr="12"
        onPrChange={() => {}}
        prStateCurrent={{ n: 12, ci: 'passing', conflicted: false }}
        prOk
        conflictBlock="No conflicts on this PR."
        onDispatch={() => {}}
      />,
    );
    expect(html).toContain('data-testid="td-pr-group"');
    // #1016: whole-repo group gone (doctor/preflight demoted to palette/CLI).
    expect(html).not.toContain('data-testid="td-repo-group"');
    expect(html).toContain('data-testid="td-pr"');
    // #428: fix-ci retired — no button.
    expect(html).not.toContain('dispatch-td-fix-ci');
    // #102: retired agent-backend commands — no buttons.
    expect(html).not.toContain('dispatch-td-list-sessions');
    expect(html).not.toContain('dispatch-td-feedback-check');
    expect(html).toContain('data-testid="dispatch-td-resolve-conflicts"');
    // #1016: demoted to command palette + CLI — no whole-repo buttons.
    expect(html).not.toContain('data-testid="dispatch-td-doctor"');
    expect(html).not.toContain('data-testid="dispatch-td-preflight"');
    expect(html).toContain('data-testid="dispatch-td-audit-pr"');
    expect(html).toContain('data-testid="dispatch-td-ai-review"');
    expect(html).toContain('data-testid="td-change-block"');
    expect(html).toContain('PR #12');
  });

  it('danger zone renders all rows with tap-to-fire actions', () => {
    const html = renderToStaticMarkup(
      <DangerZone
        finishedCount={1}
        runCount={3}
        onDangerAction={() => {}}
        onClear={() => {}}
        onTakeover={() => {}}
      />,
    );
    expect(html).toContain('data-testid="danger-clear-finished"');
    expect(html).toContain('data-testid="danger-clear-all"');
    expect(html).toContain('data-testid="danger-takeover"');
    expect(html).toContain('data-testid="tap-fire"');
  });

  it('schedules section renders empty state and draft form (issue #655)', () => {
    const empty = renderToStaticMarkup(
      <JobSchedulesSection repo="remote-server" draft={null} initialSchedules={[]} />,
    );
    expect(empty).toContain('data-testid="jobs-schedule-section"');
    expect(empty).toContain('data-testid="jobs-schedule-empty"');
    expect(empty).not.toContain('data-testid="jobs-schedule-confirm"');
    const drafted = renderToStaticMarkup(
      <JobSchedulesSection
        repo="remote-server"
        draft={null}
        initialSchedules={[]}
        initialDraft={{ action: 'run-td', td_argv: ['td', 'read-repo-context'], repo: 'remote-server' }}
      />,
    );
    expect(drafted).toContain('data-testid="jobs-schedule-draft"');
    expect(drafted).toContain('td read-repo-context');
    expect(drafted).toContain('data-testid="jobs-schedule-cadence"');
    expect(drafted).toContain('data-testid="jobs-schedule-confirm"');
    expect(drafted).toContain('data-testid="jobs-schedule-cancel"');
  });

  it('schedules section lists cadence, next run and disable (issue #655)', () => {
    const html = renderToStaticMarkup(
      <JobSchedulesSection
        repo="remote-server"
        draft={null}
        initialSchedules={[
          {
            id: 'abc123def456',
            action: 'logs',
            td_argv: [],
            repo: 'remote-server',
            cadence: 'daily',
            next_run: 1790000000,
            last_run: null,
            last_result: {},
            enabled: true,
          },
        ]}
      />,
    );
    expect(html).toContain('data-testid="jobs-schedule-list"');
    expect(html).toContain('data-testid="jobs-schedule-next"');
    expect(html).toContain('data-testid="jobs-schedule-disable"');
    expect(html).toContain('daily');
    expect(html).toContain('logs');
    expect(draftLabel({ action: 'logs', td_argv: [], repo: 'remote-server' })).toBe('logs');
    expect(
      draftLabel({ action: 'run-td', td_argv: ['td', 'doctor'], repo: 'remote-server' }),
    ).toBe('python3 -m dev_tools.maintenance doctor');
  });

  it('danger zone reports when no runs can be cleared', () => {
    const html = renderToStaticMarkup(
      <DangerZone
        finishedCount={0}
        runCount={0}
        onDangerAction={() => {}}
        onClear={() => {}}
        onTakeover={() => {}}
      />,
    );
    expect(html).toContain('Nothing finished to clear.');
    expect(html).toContain('No runs to clear.');
  });
});
