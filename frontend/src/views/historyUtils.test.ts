import { describe, expect, it } from 'vitest';
import {
  facetCounts,
  historyRowMatches,
  kindBadge,
  rowInFacet,
  sentenceCase,
  toHistoryRows,
  visibleFacets,
} from './historyUtils';
import type { HistoryRow } from './historyUtils';

function row(over: Partial<HistoryRow> = {}): HistoryRow {
  return {
    key: 'k',
    kind: 'run',
    summary: 's',
    at: 't',
    repeat: 1,
    recovery: '',
    tone: 'ok',
    detail: '',
    members: [],
    ...over,
  };
}

describe('pipeline outcomes (issue #1576)', () => {
  it('keeps each run visible with its own result, tests, and ledger count', () => {
    const failure = { kind: 'pipeline-run', status: 'CHANGES_REQUESTED', ledger_rows: 0 } as const;
    const opened = 'https://github.com/arii/remote-server/pull/42';
    const rows = toHistoryRows([], [
      { kind: 'pipeline-run', prompt: 'Fix #1576', status: 'APPROVED', submit_url: opened, test_status: 'passed', ledger_rows: 2, ts: 3 },
      { ...failure, test_status: 'failed', ts: 2 },
      { ...failure, test_status: 'failed', ts: 1 },
    ]);
    expect(rows.map((r) => [r.summary, r.tone, r.submitUrl])).toEqual([
      ['Fix #1576 · PR opened · tests passed · 2 ledger rows', 'ok', opened],
      ['Failed · tests failed · 0 ledger rows', 'bad', undefined],
      ['Failed · tests failed · 0 ledger rows', 'bad', undefined],
    ]);
    expect(historyRowMatches(rows[0], '/pull/42')).toBe(true);
    expect(rowInFacet(rows[0], 'agents')).toBe(true);
  });
});

describe('history facets (issue #839)', () => {
  const rows = [
    row({ key: 'a', kind: 'run', tone: 'bad' }),
    row({ key: 'b', kind: 'agent-turn', tone: 'ok' }),
    row({ key: 'c', kind: 'webhook', tone: 'ok' }),
    row({ key: 'd', kind: 'cron', tone: 'ok' }),
    row({ key: 'e', kind: 'chat', tone: 'muted' }),
  ];

  it('routes rows to facets by tone and kind', () => {
    expect(rows.filter((r) => rowInFacet(r, 'errors')).map((r) => r.key)).toEqual(['a']);
    expect(rows.filter((r) => rowInFacet(r, 'agents')).map((r) => r.key)).toEqual(['b']);
    expect(rows.filter((r) => rowInFacet(r, 'ci')).map((r) => r.key)).toEqual(['a', 'c']);
    expect(rows.filter((r) => rowInFacet(r, 'cron')).map((r) => r.key)).toEqual(['d']);
    expect(rows.filter((r) => rowInFacet(r, 'all')).length).toBe(5);
  });

  it('counts facets over the same rows', () => {
    expect(facetCounts(rows)).toEqual({ all: 5, errors: 1, agents: 1, ci: 2, cron: 1 });
    expect(facetCounts([])).toEqual({ all: 0, errors: 0, agents: 0, ci: 0, cron: 0 });
  });

  it('always chips All + Errors, others only with rows', () => {
    expect(visibleFacets(facetCounts(rows)).map((f) => f.id)).toEqual([
      'all',
      'errors',
      'agents',
      'ci',
      'cron',
    ]);
    expect(visibleFacets(facetCounts([])).map((f) => f.id)).toEqual(['all', 'errors']);
    expect(
      visibleFacets(facetCounts([row({ kind: 'run', tone: 'ok' })])).map((f) => f.id),
    ).toEqual(['all', 'errors', 'ci']);
  });
});

const TURN_DETAIL = [
  'asked: list files',
  'ran: muse turn (fresh session)',
  'verdict: exit 0 in 1.2s',
  'said: yo',
].join('\n');

describe('agent-turn decisions (issue #414)', () => {
  it('expands the History entry to the recorded decision lines', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-dec',
        prompt: 'list files',
        exit: 0,
        detail: TURN_DETAIL,
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].detail).toContain('asked: list files');
    expect(rows[0].detail).toContain('verdict: exit 0');
    expect(rows[0].members[0].detail).toContain('said: yo');
  });

  it('summarizes a failed turn with the recorded reason', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-fail',
        exit: 3,
        error: 'muse turn failed (exit 3): oops',
        detail: 'asked: hi\nverdict: exit 3 in 1.0s\nwhy: oops',
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toContain('oops');
    expect(rows[0].tone).toBe('bad');
  });
});

describe('agent-turn latency (issue #801)', () => {
  it('details the recorded duration when present', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-lat',
        provider: 'ollama',
        duration_s: 12.5,
        exit: 0,
        detail: TURN_DETAIL,
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].detail).toContain('duration: 12.5s');
    expect(rows[0].tone).toBe('ok');
  });

  it('drops duration and cost when the turn records neither', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-bare',
        exit: 0,
        detail: TURN_DETAIL,
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].detail).not.toContain('duration:');
    expect(rows[0].detail).not.toContain('cost:');
  });
});

describe('collapsed outcome clauses (issue #423)', () => {
  it('shows the skipped reason on a repeated webhook row', () => {
    const rows = toHistoryRows(
      [],
      [0, 1, 2, 3].map((i) => ({
        kind: 'webhook',
        repo: 'remote-server',
        ok: true,
        detail: 'skipped: tree not ff-able',
        ts: 1700000000 - i,
      })),
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toContain('skipped: this checkout has commits of its own, so it was not updated');
    expect(rows[0].summary).toMatch(/×4/);
  });

  it('names provider and task on agent-turn rows', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-1',
        provider: 'ollama',
        prompt: 'list files',
        exit: 0,
        detail: TURN_DETAIL,
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toContain('ollama');
    expect(rows[0].summary).toContain('list files');
  });

  it('names the td command on run rows', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'run-td',
        command: 'python3 -m dev_tools.maintenance --json preflight',
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toContain('python3 -m dev_tools.maintenance --json preflight');
  });

  it('leaves routine rows bare', () => {
    const rows = toHistoryRows([], [
      { kind: 'chat', event: 'chat started', prompt: 'hi', ts: 2 },
      { kind: 'chat', event: 'chat finished', prompt: 'hi', ts: 1 },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toMatch(/Chat session activity ×2/);
  });

  it('keeps backend error summaries verbatim without a clause', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'agent-turn',
        session_id: 's-f',
        exit: 3,
        error: 'muse turn failed (exit 3): oops',
        detail: 'asked: hi\nverdict: exit 3 in 1.0s\nwhy: oops',
        ts: 1700000000,
      },
    ]);
    // #572 sentence-cases the first letter at display; the rest of
    // the error stays verbatim and no outcome clause is appended.
    expect(rows[0].summary).toBe('Muse turn failed (exit 3): oops');
  });

  it('sanitizes raw git fatal stderr and /tmp paths from summaries (issue #1431)', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'webhook',
        detail: "fatal: cannot change to '/tmp/retry855-90o1nbpb': No such file or directory",
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).not.toContain('/tmp/');
    expect(rows[0].summary).not.toContain('fatal:');
    expect(rows[0].summary).toContain('Repository path was not found');
  });

  it('sanitizes raw stderr in e.error without leaking machine paths (issue #1431)', () => {
    const rows = toHistoryRows([], [
      {
        kind: 'webhook',
        error: "fatal: cannot change to '/tmp/retry855-90o1nbpb': No such file or directory",
        ts: 1700000000,
      },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).not.toContain('/tmp/');
    expect(rows[0].summary).not.toContain('fatal:');
    expect(rows[0].summary).toBe('Repository path was not found');
  });

  it('does not show a skipped pull as a green success (#1489)', () => {
    const rows = toHistoryRows([], [
      { kind: 'webhook', ok: true, advanced: false, detail: 'skipped: tree dirty', ts: 3 },
      { kind: 'webhook', ok: true, advanced: true, detail: 'fast-forwarded', ts: 2 },
      { kind: 'webhook', ok: false, detail: 'merge conflict', ts: 1 },
    ]);
    expect(rows).toHaveLength(3);
    expect(rows[0].summary).toContain('skipped: this checkout has uncommitted changes, so it was not updated');
    expect(rows[0].tone).toBe('muted');
    expect(rows[0].recovery).not.toBe('');
    expect(rows[1].tone).toBe('ok');
    expect(rows[2].tone).toBe('bad');
    // The pull's own outcome sentence is shown, not rewritten.
    expect(rows[1].summary).toContain('fast-forwarded');
    expect(rows[1].summary).not.toMatch(/could not/i);
    expect(rows[2].summary).toContain('merge conflict');
  });
  it('splits rows whose outcomes differ', () => {
    const rows = toHistoryRows([], [
      { kind: 'webhook', detail: 'skipped: tree dirty', ts: 2 },
      { kind: 'webhook', detail: 'up to date', ts: 1 },
    ]);
    expect(rows).toHaveLength(2);
    expect(rows[0].summary).toContain('skipped: this checkout has uncommitted changes, so it was not updated');
    expect(rows[1].summary).toContain('up to date');
  });
});

describe('summary casing (issue #572)', () => {
  it('capitalizes the first letter and leaves the rest verbatim', () => {
    expect(sentenceCase('chat started')).toBe('Chat started');
    expect(sentenceCase('Chat session activity ×3')).toBe('Chat session activity ×3');
    expect(sentenceCase('webhook — skipped: tree not ff-able')).toBe(
      'Webhook — skipped: tree not ff-able',
    );
    expect(sentenceCase('')).toBe('');
  });

  it('renders every collapsed summary capitalized', () => {
    const rows = toHistoryRows([], [
      { kind: 'webhook', detail: 'up to date', ts: 3 },
      { kind: 'chat', event: 'chat started', prompt: 'hi', ts: 2 },
      { kind: 'chat', event: 'chat finished', prompt: 'hi', ts: 1 },
    ]);
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      expect(row.summary.charAt(0)).toBe(row.summary.charAt(0).toUpperCase());
    }
    expect(rows[1].summary).toMatch(/Chat session activity ×2/);
  });

  it('keeps grouping and counts unchanged', () => {
    const rows = toHistoryRows(
      [],
      [0, 1, 2].map((i) => ({ kind: 'webhook', detail: 'up to date', ts: 3 - i })),
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toBe('Webhook — up to date ×3');
  });
});

describe('history text search (issue #608)', () => {
  function mkRow(over: Partial<HistoryRow> = {}): HistoryRow {
    return {
      key: 'k',
      kind: 'webhook',
      summary: 'Webhook — skipped: tree not ff-able',
      at: 'then',
      repeat: 1,
      recovery: '',
      tone: 'ok',
      detail: 'event: webhook',
      members: [{ at: 'then', detail: 'session: abc123' }],
      ...over,
    };
  }

  it('matches summary substrings case-insensitively', () => {
    expect(historyRowMatches(mkRow(), 'ff-able')).toBe(true);
    expect(historyRowMatches(mkRow(), 'SKIPPED')).toBe(true);
    expect(historyRowMatches(mkRow(), 'zzz-absent')).toBe(false);
  });

  it('matches kind and member detail, not just the summary', () => {
    expect(historyRowMatches(mkRow(), 'webhook')).toBe(true);
    expect(historyRowMatches(mkRow(), 'abc123')).toBe(true);
    expect(
      historyRowMatches(
        mkRow({ members: [{ at: 'a', detail: 'first' }, { at: 'b', detail: 'second hit' }] }),
        'second hit',
      ),
    ).toBe(true);
    expect(historyRowMatches(mkRow(), 'chat')).toBe(false);
  });

  it('matches everything on empty query', () => {
    expect(historyRowMatches(mkRow(), '')).toBe(true);
    expect(historyRowMatches(mkRow(), '   ')).toBe(true);
  });
});

describe('cli-turn rows (issue #590)', () => {
  const cli = {
    kind: 'cli-turn',
    ts: 1700000000,
    script: 'ask',
    model: 'qwen',
    thread_id: 't1',
    duration_s: 12.5,
    usage: { input_tokens: 100, output_tokens: 50, total_tokens: 150 },
    cost_usd: 0.0012,
    metered: false,
    tools: ['shell'],
  };

  it('badges cli-turn rows as cli, everything else verbatim', () => {
    expect(kindBadge('cli-turn')).toBe('cli');
    expect(kindBadge('run')).toBe('run');
    expect(kindBadge('chat')).toBe('chat');
  });

  it('summarizes script, model, duration, tokens, and cost', () => {
    const rows = toHistoryRows([], [cli]);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toContain('Ask');
    expect(rows[0].summary).toContain('qwen');
    expect(rows[0].summary).toContain('12.5s');
    expect(rows[0].summary).toContain('150 tok');
    expect(rows[0].kind).toBe('cli-turn');
  });

  it('details thread, tools, and usage without failing the row', () => {
    const rows = toHistoryRows([], [cli]);
    expect(rows[0].detail).toContain('t1');
    expect(rows[0].detail).toContain('shell');
    expect(rows[0].detail).toContain('150');
    expect(rows[0].tone).toBe('ok');
  });

  it('tolerates missing usage and cost', () => {
    const rows = toHistoryRows([], [{ kind: 'cli-turn', ts: 1700000000 }]);
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('ok');
  });
});

describe('exit-aware failures (issue #473)', () => {
  const failedJob = (id: string, at: number) => ({
    id,
    kind: 'run-td',
    name: 'python3 -m dev_tools.maintenance preflight',
    done: true,
    exit_code: 1,
    at,
  });

  it('renders a nonzero-exit job as tone bad with recovery', () => {
    const rows = toHistoryRows([failedJob('a1', 3000)], []);
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('bad');
    expect(rows[0].recovery).not.toBe('');
    expect(rows[0].detail).toContain('exit: 1');
  });

  it('collapses repeated equal job failures into one incident row', () => {
    const rows = toHistoryRows(
      [failedJob('a3', 3000), failedJob('a2', 2000), failedJob('a1', 1000)],
      [],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('bad');
    expect(rows[0].summary).toMatch(/×3/);
    expect(rows[0].summary).toContain('same failure repeated');
    expect(rows[0].recovery).not.toBe('');
  });

  it('leaves exit-0 and pending jobs green', () => {
    const rows = toHistoryRows(
      [
        { id: 'ok', kind: 'run-td', name: 'python3 -m dev_tools.maintenance preflight', done: true, exit_code: 0, at: 3000 },
        { id: 'run', kind: 'run-td', name: 'td lint', done: false, exit_code: null, at: 2000 },
        { id: 'early', kind: 'run-td', name: 'td test', done: false, exit_code: 1, at: 1000 },
      ],
      [],
    );
    expect(rows).toHaveLength(3);
    for (const row of rows) {
      expect(row.tone).toBe('ok');
      expect(row.recovery).toBe('');
    }
  });

  it('keeps the status regex for jobs without exits', () => {
    const rows = toHistoryRows(
      [{ id: 's1', kind: 'job', name: 'nightly', status: 'failed', done: true, at: 1000 }],
      [],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('bad');
  });

  it('renders a bare nonzero ledger exit as tone bad with recovery', () => {
    const rows = toHistoryRows([], [
      { kind: 'run', action: 'logs', exit: 1, ts: 3000 },
      { kind: 'run', action: 'logs', exit: 1, ts: 2000 },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('bad');
    expect(rows[0].summary).toMatch(/×2/);
    expect(rows[0].summary).toContain('same failure repeated');
    expect(rows[0].recovery).not.toBe('');
  });
});

describe('webhook skip recovery (issue #855)', () => {
  const skip = (detail: string, over = {}) => ({
    kind: 'webhook',
    repo: 'remote-server',
    ok: true,
    detail,
    ts: 1700000000,
    ...over,
  });

  it('hints stash-or-commit on a dirty skip, as a neutral (non-green) row', () => {
    const rows = toHistoryRows(
      [],
      [skip('skipped: tree dirty — behind by 3 (local changes)')],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('muted');
    expect(rows[0].recovery).toBe(
      'stash or commit local changes, then retry the pull',
    );
  });

  it('says a skipped pull in plain words, with how far behind', () => {
    const rows = toHistoryRows([], [skip('skipped: tree not ff-able — behind by 38 (local changes)')]);
    expect(rows[0].summary).toBe(
      'Webhook — skipped: this checkout has commits of its own and is 38 commits behind, so it was not updated',
    );
    expect(rows[0].recovery).toBe('rebase local commits onto the remote default, then retry');
  });

  it('links the pull request a webhook pull brought in', () => {
    const pulled = { kind: 'webhook', ok: true, advanced: true, repo: 'arii/remote-server', ts: 5 };
    const [row] = toHistoryRows([], [{ ...pulled, detail: 'fix(chat): one conversation per repo (#2119)' }]);
    expect(row.submitUrl).toBe('https://github.com/arii/remote-server/pull/2119');
    expect(row.detail).toContain('pull request: https://github.com/arii/remote-server/pull/2119');
    const [plain] = toHistoryRows([], [{ ...pulled, detail: 'up to date' }]);
    expect(plain.submitUrl).toBeUndefined();
  });

  it('lists the files a pull changed', () => {
    const [row] = toHistoryRows([], [{
      kind: 'webhook', ok: true, advanced: true, repo: 'arii/remote-server', ts: 5,
      detail: 'fix(chat): one conversation per repo (#2119)',
      observed: { files: ['frontend/src/App.tsx', 'frontend/src/views/ChatView.tsx'], files_total: 5 },
    }]);
    expect(row.detail).toContain('files changed (5):\n  frontend/src/App.tsx\n  frontend/src/views/ChatView.tsx\n  … and 3 more');
  });

  it('hints rebase on a diverged skip', () => {
    const rows = toHistoryRows(
      [],
      [skip('skipped: tree not ff-able — behind by 1 (local changes)')],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('muted');
    expect(rows[0].recovery).toBe(
      'rebase local commits onto the remote default, then retry',
    );
  });

  it('hints the held stash on a stash-held skip', () => {
    const rows = toHistoryRows(
      [],
      [
        skip(
          'skipped: tree dirty — behind by 1 (local changes) — heal stash-held: '
            + 'pull applied but the stash (stash@{0}) needs a hand',
          {
            skip_reason: 'dirty-tree',
            heal: 'stash-held',
            stash_ref: 'stash@{0}',
            heal_note: 'pull applied but the stash (stash@{0}) needs a hand',
          },
        ),
      ],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].tone).toBe('muted');
    expect(rows[0].recovery).toBe(
      'resolve the held stash, then retry the pull',
    );
    expect(rows[0].detail).toContain('skip: dirty-tree');
    expect(rows[0].detail).toContain('heal: stash-held (stash@{0})');
    expect(rows[0].detail).toContain('note: pull applied but the stash');
  });

  it('hints the remote default on a no-default skip', () => {
    const rows = toHistoryRows(
      [],
      [skip('skipped: no remote default branch')],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].recovery).toBe(
      'set the remote default branch, then retry',
    );
  });

  it('keeps repeated skips folding into one ×N row with recovery', () => {
    const rows = toHistoryRows(
      [],
      [0, 1, 2].map((i) =>
        skip('skipped: tree dirty — behind by 3 (local changes)', {
          ts: 1700000000 - i,
        }),
      ),
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toMatch(/×3/);
    expect(rows[0].summary).not.toContain('same failure repeated');
    expect(rows[0].recovery).not.toBe('');
  });

  it('leaves healed and current pulls without recovery', () => {
    const rows = toHistoryRows(
      [],
      [
        skip('healed: Updating aaa..ooo (stash round-trip)', {
          skip_reason: 'dirty-tree',
          heal: 'stash-pull-pop',
          ts: 1700000002,
        }),
        { kind: 'webhook', detail: 'up to date', ts: 1700000001 },
      ],
    );
    expect(rows).toHaveLength(2);
    expect(rows[0].tone).toBe('ok');
    expect(rows[0].recovery).toBe('');
    expect(rows[1].recovery).toBe('');
  });
});

describe('routine scheduled-check collapsing (issue #1433)', () => {
  it('collapses repeated routine check jobs and ledger runs into one activity row', () => {
    const jobs = [
      { id: 'j1', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 3000 },
      { id: 'j2', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 2000 },
    ];
    const entries = [
      { kind: 'run', action: 'check-notifications', exit: 0, ts: 3001 },
      { kind: 'run', action: 'check-notifications', exit: 0, ts: 2001 },
    ];
    const rows = toHistoryRows(jobs, entries);
    expect(rows).toHaveLength(1);
    expect(rows[0].summary).toBe('Check-notifications activity ×4');
    expect(rows[0].tone).toBe('muted');
    expect(rows[0].repeat).toBe(4);
    expect(rows[0].kind).toBe('check-notifications');
    expect(rows[0].members).toHaveLength(4);
  });

  it('keeps failed check runs distinct from routine muted activity', () => {
    const jobs = [
      { id: 'j-ok1', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 3000 },
      { id: 'j-fail', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 1, at: 2000 },
      { id: 'j-ok2', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 1000 },
    ];
    const rows = toHistoryRows(jobs, []);
    expect(rows).toHaveLength(3);
    expect(rows[0].tone).toBe('muted');
    expect(rows[1].tone).toBe('bad');
    expect(rows[1].summary).toBe('Check-notifications: failed (exit 1)');
    expect(rows[2].tone).toBe('muted');
  });

  it('routes routine checks to the cron facet', () => {
    const jobs = [
      { id: 'j1', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 1000 },
      { id: 'j2', kind: 'check-notifications', name: 'check-notifications', done: true, exit_code: 0, at: 900 },
    ];
    const rows = toHistoryRows(jobs, []);
    expect(rows).toHaveLength(1);
    expect(rowInFacet(rows[0], 'cron')).toBe(true);
    const counts = facetCounts(rows);
    expect(counts.cron).toBe(1);
  });
});
