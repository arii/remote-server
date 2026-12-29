import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import NowView, {
  ActionControl,
  AskAgentControl,
  askAgentPrompt,
  askAgentSeed,
  AttentionGroupRow,
  AttentionRow,
  attentionGroupKey,
  attentionTargetName,
  cardDisplayTitle,
  DEPLOY_ACTION,
  groupAttentionItems,
  groupSeenText,
  issuesByRepo,
  lastDeployAt,
  mergeServerSnoozed,
  NowEmptyState,
  nameSome,
  NowPrRow,
  partitionAttention,
  reconcileSnoozed,
  repoContextText,
  RepoTag,
  retryBlock,
  retryBlocked,
  sortAttentionGroups,
  isStaleGroup,
  SourceDestination,
  resolveAttentionTarget,
  SnoozedStub,
  SNOOZE_BUSY_NOTICE,
  snoozeBusyNotice,
  snoozedRows,
  snoozePresetLabel,
  ReportDialog,
  ToFixSection,
} from './NowView';
import { ALL_REPOS, isRollupRepo } from '../components/RepoPicker';
import type { NowIssue, NowPr } from '../apiClient';
import type { JobRecord } from '../apiTypes';
import type { AttentionItem } from '../attentionTypes';

describe('snooze presets (issue #614)', () => {
  it('offers 1h and 8h', () => {
    expect(snoozePresetLabel(60)).toBe('Snooze 1h');
    expect(snoozePresetLabel(480)).toBe('Snooze 8h');
  });
});

describe('snooze busy guard (issue #1010)', () => {
  it('stays quiet when idle', () => {
    expect(snoozeBusyNotice(null)).toBeNull();
  });

  it('surfaces a visible notice while a snooze is in flight', () => {
    expect(snoozeBusyNotice('job-j1')).toBe(SNOOZE_BUSY_NOTICE);
    expect(snoozeBusyNotice('bulk')).toBe(SNOOZE_BUSY_NOTICE);
    expect(SNOOZE_BUSY_NOTICE.length).toBeGreaterThan(0);
  });
});

describe('reconcileSnoozed (issue #614)', () => {
  const entry = { until: 2000, title: 't' };

  it('keeps live stubs missing from the list', () => {
    expect(reconcileSnoozed({ a: entry }, [], 1000)).toEqual({ a: entry });
  });

  it('drops expired stubs so items resurface', () => {
    expect(reconcileSnoozed({ a: entry }, [], 2000)).toEqual({});
    expect(reconcileSnoozed({ a: entry }, [], 3000)).toEqual({});
  });

  it('drops stubs whose item is back in the list', () => {
    expect(reconcileSnoozed({ a: entry }, ['a'], 1000)).toEqual({});
  });
});

describe('mergeServerSnoozed (issue #1030)', () => {
  const NOW = 1000;

  it('hydrates stubs for server ids the session never snoozed', () => {
    const merged = mergeServerSnoozed(
      {},
      [{ id: 'a', title: 'Failed job', until: 2000, repo: 'remote-server' }],
      [],
      NOW,
    );
    expect(merged).toEqual({ a: { until: 2000, title: 'Failed job' } });
    expect(snoozedRows(merged, [])).toEqual([
      ['a', { until: 2000, title: 'Failed job' }],
    ]);
  });

  it('falls back to the id when the server title is empty', () => {
    const merged = mergeServerSnoozed({}, [{ id: 'a', title: '', until: 2000, repo: 'remote-server' }], [], NOW);
    expect(merged.a.title).toBe('a');
  });

  it('skips expired rows and ids back in the live list', () => {
    const rows = [
      { id: 'old', title: 't', until: 500, repo: 'remote-server' },
      { id: 'back', title: 't', until: 2000, repo: 'remote-server' },
    ];
    expect(mergeServerSnoozed({}, rows, ['back'], NOW)).toEqual({});
  });

  it('lets newer local optimism win over a stale server row', () => {
    const merged = mergeServerSnoozed(
      { a: { until: 3000, title: 'local' } },
      [{ id: 'a', title: 'server', until: 2000, repo: 'remote-server' }],
      [],
      NOW,
    );
    expect(merged.a).toEqual({ until: 3000, title: 'local' });
  });

  it('lets a newer server row replace local optimism', () => {
    const merged = mergeServerSnoozed(
      { a: { until: 2000, title: 'local' } },
      [{ id: 'a', title: 'server', until: 3000, repo: 'remote-server' }],
      [],
      NOW,
    );
    expect(merged.a).toEqual({ until: 3000, title: 'server' });
  });
});

describe('snoozedRows (issue #614)', () => {
  it('returns only stubs missing from the live list', () => {
    const snoozed = {
      a: { until: 9, title: 'A' },
      b: { until: 9, title: 'B' },
    };
    expect(snoozedRows(snoozed, ['b', 'c'])).toEqual([['a', snoozed.a]]);
  });
});

describe('partitionAttention (issue #1109.6)', () => {
  const item = (id: string): AttentionItem => ({
    id,
    kind: 'workflow',
    title: 'console-e2e fails',
    detail: '',
    repo: 'remote-server',
    severity: 'warn',
    action: { label: 'x', method: 'GET', href: 'api/x', destructive: false, intent: 'x' },
    created_at: 1,
  });
  it('passes everything through when nothing is snoozed', () => {
    const items = [item('a'), item('b')];
    expect(partitionAttention(items, {})).toEqual({ active: items, snoozed: [] });
  });
  it('moves snoozed members out of the actionable list', () => {
    const items = [item('a'), item('b'), item('c')];
    const snoozed = { b: { until: 9, title: 'B' }, c: { until: 9, title: 'C' } };
    const { active, snoozed: moved } = partitionAttention(items, snoozed);
    expect(active.map((i) => i.id)).toEqual(['a']);
    expect(moved.map((i) => i.id)).toEqual(['b', 'c']);
  });
  it('keeps feed order within each side', () => {
    const items = [item('s1'), item('a1'), item('s2')];
    const snoozed = { s1: { until: 1, title: 'S1' }, s2: { until: 1, title: 'S2' } };
    const { active, snoozed: moved } = partitionAttention(items, snoozed);
    expect(active.map((i) => i.id)).toEqual(['a1']);
    expect(moved.map((i) => i.id)).toEqual(['s1', 's2']);
  });
});

describe('SnoozedStub (issue #614)', () => {
  it('collapses the card with an undo affordance', () => {
    const html = renderToStaticMarkup(
      <SnoozedStub itemId="job-j1" title="Failed job" until={1793760000} busy={false} onUnsnooze={() => {}} />,
    );
    expect(html).toContain('data-testid="now-snoozed-job-j1"');
    expect(html).toContain('Snoozed: Failed job');
    expect(html).toContain('Hidden until');
    expect(html).toContain('data-testid="unsnooze-job-j1"');
    expect(html).toContain('Unsnooze');
    expect(html).not.toContain('disabled');
  });

  it('disables undo while unsnoozing', () => {
    const html = renderToStaticMarkup(
      <SnoozedStub itemId="job-j1" title="Failed job" until={1793760000} busy onUnsnooze={() => {}} />,
    );
    expect(html).toContain('disabled');
    expect(html).toContain('Unsnoozing…');
  });
});

describe('rollup repo (issue #610)', () => {
  it('recognizes only the All repos pseudo-repo', () => {
    expect(ALL_REPOS).toBe('all');
    expect(isRollupRepo('all')).toBe(true);
    expect(isRollupRepo('remote-server')).toBe(false);
    expect(isRollupRepo('')).toBe(false);
  });

  it('RepoTag renders a stable per-repo chip', () => {
    const html = renderToStaticMarkup(<RepoTag repo="boomtick" />);
    expect(html).toContain('data-testid="now-repo-boomtick"');
    expect(html).toContain('repo-chip');
    expect(html).toContain('boomtick');
  });
});

describe('row scoping (issue #723)', () => {
  it('seeds Ask agent from the row repo, never the view repo', () => {
    const item: AttentionItem = {
      id: 'webhook-skip-1',
      kind: 'skipped-webhook',
      title: 'Webhook pull skipped — checkout lagging',
      detail: 'skipped: tree not ff-able',
      repo: 'remote-server',
      severity: 'info',
      action: { label: '', method: 'GET', href: '', destructive: false, intent: '' },
      created_at: 1,
    };
    expect(askAgentSeed(item)).toBe(
      'Webhook pull skipped — checkout lagging (remote-server): skipped: tree not ff-able',
    );
  });
});

describe('destructive POST actions (issue #508)', () => {
  const noop = () => {};
  function item(overrides: Partial<AttentionItem['action']>): AttentionItem {
    return {
      id: 'job-j1',
      kind: 'failed-job',
      title: 'Failed job',
      detail: 'd',
      repo: 'remote-server',
      severity: 'crit',
      action: { label: 'Cancel run', method: 'POST', href: 'api/jobs/j1/cancel', destructive: true, intent: 'cancel', ...overrides },
      created_at: 1,
    };
  }
  const handlers = { onDone: noop, onError: noop, onSection: noop, onTab: noop };

  it('uses tap-to-fire with an inline confirm, not hold-to-arm', () => {
    const html = renderToStaticMarkup(<ActionControl item={item({})} {...handlers} />);
    expect(html).toContain('data-testid="now-action-job-j1"');
    expect(html).toContain('asks for confirmation');
    expect(html).not.toContain('hold-disarmed');
    expect(html).not.toContain('Hold to arm');
  });

  it('keeps non-destructive POST actions as primary buttons (issue #896)', () => {
    const html = renderToStaticMarkup(
      <ActionControl item={item({ destructive: false })} {...handlers} />,
    );
    expect(html).not.toContain('tap-fire');
    expect(html).not.toContain('hold-disarmed');
    expect(html).toContain('class="btn-primary"');
  });

  it('keeps GET actions as primary buttons (issue #896)', () => {
    const html = renderToStaticMarkup(
      <ActionControl item={item({ method: 'GET', destructive: true })} {...handlers} />,
    );
    expect(html).not.toContain('tap-fire');
    expect(html).not.toContain('hold-disarmed');
    expect(html).toContain('class="btn-primary"');
  });

  it('renders nothing for actionless items (issue #1134)', () => {
    const noAction = item({ label: '', href: '' });
    const html = renderToStaticMarkup(<ActionControl item={noAction} {...handlers} />);
    expect(html).toBe('');
  });
});

describe('source destination links (issue #896)', () => {
  function item(href: string): AttentionItem {
    return {
      id: 'a1',
      kind: 'failed-job',
      title: 'Failed job',
      detail: 'd',
      repo: 'remote-server',
      severity: 'warn',
      action: { label: 'Open', method: 'GET', href, destructive: false, intent: '' },
      created_at: 1,
    };
  }
  const noop = () => {};

  it('renders in-app targets as buttons', () => {
    const html = renderToStaticMarkup(
      <SourceDestination item={item('api/jobs')} onSection={noop} onTab={noop} />,
    );
    expect(html).toContain('data-testid="now-source-open-a1"');
    expect(html).toContain('class="btn-link"');
    expect(html).toContain('>Jobs</button>');
  });

  it('renders nothing for fetch-only actions (issue #930)', () => {
    const html = renderToStaticMarkup(
      <SourceDestination item={item('api/unknown')} onSection={noop} onTab={noop} />,
    );
    expect(html).toBe('');
  });
});

describe('attention action navigation (issue #464)', () => {
  it('maps every backend GET href to an in-app target', () => {
    expect(resolveAttentionTarget('api/jobs')).toBe('jobs');
    expect(resolveAttentionTarget('api/notifications/status')).toBe('briefing');
    expect(resolveAttentionTarget('api/prs?repo=remote-server')).toBe('review');
    expect(resolveAttentionTarget('api/workflow-health?repo=remote-server')).toBe('history');
    expect(resolveAttentionTarget('api/agents/budget')).toBe('chat');
  });

  it('tolerates leading slashes, query strings, and fragments', () => {
    expect(resolveAttentionTarget('/api/jobs')).toBe('jobs');
    expect(resolveAttentionTarget('/api/prs?repo=x#frag')).toBe('review');
    expect(resolveAttentionTarget('api/workflow-health?repo=x&other=1')).toBe('history');
  });

  it('returns null for unknown hrefs so they keep the fetch fallback', () => {
    expect(resolveAttentionTarget('api/unknown')).toBeNull();
    expect(resolveAttentionTarget('')).toBeNull();
    expect(resolveAttentionTarget('https://example.com/x')).toBeNull();
  });
});

describe('last deploy age (issue #811)', () => {
  function job(overrides: Partial<JobRecord> = {}): JobRecord {
    return { id: 'j1', ...overrides };
  }

  it('lastDeployAt reads the newest deploy-buttons run start', () => {
    expect(DEPLOY_ACTION).toBe('deploy-buttons');
    expect(lastDeployAt([])).toBeNull();
    expect(lastDeployAt([job({ kind: 'briefing', at: 100 })])).toBeNull();
    const runs = [
      job({ id: 'old', kind: DEPLOY_ACTION, at: 100, done: true }),
      job({ id: 'new', name: DEPLOY_ACTION, created_at: 200, done: true }),
      job({ id: 'other', kind: 'briefing', at: 999, done: true }),
    ];
    expect(lastDeployAt(runs)).toBe(200);
  });

  it('lastDeployAt skips deploy runs without a timestamp', () => {
    expect(lastDeployAt([job({ kind: DEPLOY_ACTION, done: true })])).toBeNull();
    expect(lastDeployAt([
      job({ id: 'a', kind: DEPLOY_ACTION }),
      job({ id: 'b', kind: DEPLOY_ACTION, at: 50 }),
    ])).toBe(50);
  });
});

describe('repo context (issue #930)', () => {
  it('repoContextText names the branch and flags dirty worktrees', () => {
    expect(repoContextText('remote-server', null)).toBe('repo: remote-server');
    expect(repoContextText('remote-server', undefined)).toBe('repo: remote-server');
    expect(
      repoContextText('remote-server', { name: 'remote-server', full: 'arii/remote-server', branch: 'main', clean: true }),
    ).toBe('repo: remote-server (main)');
    expect(
      repoContextText('boomtick', { name: 'boomtick', full: 'arii/boomtick', branch: 'feat', clean: false }),
    ).toBe('repo: boomtick (feat) · dirty worktree');
  });

  it('repoContextText respects item.branch and isolates remote runs from checkout branch (issue #1461)', () => {
    const localInfo = { name: 'remote-server', full: 'arii/remote-server', branch: 'fix/coder-verification-runtime-1368', clean: true };
    // failing-run on main should show main, not the checkout branch:
    expect(
      repoContextText('remote-server', localInfo, { kind: 'failing-run', branch: 'main' }),
    ).toBe('repo: remote-server (main)');

    // failing-run without branch should not inherit checkout branch:
    expect(
      repoContextText('remote-server', localInfo, { kind: 'failing-run' }),
    ).toBe('repo: remote-server');

    // pending-approval uses PR branch:
    expect(
      repoContextText('remote-server', localInfo, { kind: 'pending-approval', branch: 'feature-ui' }),
    ).toBe('repo: remote-server (feature-ui)');

    // local webhook items continue to show local checkout branch and dirty flag:
    expect(
      repoContextText('remote-server', { name: 'remote-server', full: 'arii/remote-server', branch: 'main', clean: false }, { kind: 'skipped-webhook' }),
    ).toBe('repo: remote-server (main) · dirty worktree');
  });
});

describe('guided empty state (issue #809)', () => {
  it('explains what lands here with a run-a-check action', () => {
    const html = renderToStaticMarkup(<NowEmptyState unchecked={0} onRunCheck={() => {}} />);
    expect(html).toContain('data-testid="now-empty"');
    expect(html).toContain('Nothing queued right now');
    expect(html).toContain('Failures, approvals and open pull requests will land here.');
    expect(html).toContain('data-testid="now-empty-jobs"');
    expect(html).toContain('>Run a check<');
  });

  it('never says nothing is queued while a repo is missing', () => {
    const html = renderToStaticMarkup(<NowEmptyState unchecked={2} onRunCheck={() => {}} />);
    expect(html).not.toContain('Nothing queued');
    expect(html).toContain('Nothing found in the repos checked so far. 2 are missing.');
  });

  it('names a few unchecked repos and counts the rest', () => {
    expect(nameSome(['a', 'b'])).toBe('a, b');
    expect(nameSome(['a', 'b', 'c', 'd', 'e'])).toBe('a, b, c, d, e');
    expect(nameSome(['a', 'b', 'c', 'd', 'e', 'f'])).toBe('a, b, c, d and 2 more');
  });
});

describe('Now work list', () => {
  const pr = (over: Partial<NowPr>): NowPr => ({
    repo: 'hrm', number: 9, title: 'Release', url: 'https://example.invalid/9', isDraft: false, blocked: null, ...over,
  });
  const issue = (repo: string, number: number, over: Partial<NowIssue> = {}): NowIssue => ({
    repo, number, title: `Issue ${number}`, url: `https://example.invalid/${number}`, hold: false, ready: false, ...over,
  });

  it.each([
    [pr({}), 'Ready to merge'],
    [pr({ isDraft: true, blocked: 'is a draft' }), 'Draft'],
    [pr({ blocked: 'CI is failing' }), 'Blocked: CI is failing'],
  ])('says what each pull request needs', (row, state) => {
    const html = renderToStaticMarkup(<NowPrRow pr={row} onReview={() => {}} />);
    expect(html).toContain(state);
    expect(html).toContain('href="https://example.invalid/9"');
    expect(html).toContain('data-testid="now-repo-hrm"');
  });

  it('counts held issues without listing them, most open first', () => {
    const issues = [issue('a', 1), issue('b', 2), issue('b', 3), issue('b', 4, { hold: true, ready: true })];
    expect(issuesByRepo(issues).map(([repo, rows]) => [repo, rows.length])).toEqual([['b', 2], ['a', 1]]);
    const html = renderToStaticMarkup(<ToFixSection issues={issues} onFix={() => {}} />);
    expect(html).toContain('To fix: 3 issues, 1 on hold');
    expect(html).toContain('Label an issue “ready” on GitHub to list it here');
    expect(html).not.toContain('Issue 4');
  });

  it('puts the worst failure first, then the oldest', () => {
    const group = (key: string, severity: string, firstSeen: number) => ({
      key, kind: 'failing-run', title: key, severity, items: [], firstSeen, lastSeen: firstSeen,
    });
    expect(sortAttentionGroups([group('info', 'info', 1), group('new', 'crit', 9), group('old', 'crit', 2)])
      .map((g) => g.key)).toEqual(['old', 'new', 'info']);
  });

  it('calls an alert stale once it has gone 14 days with no new failure', () => {
    const now = 100 * 86400;
    const group = (lastSeen: number) => ({
      key: 'k', kind: 'failing-run', title: 'k', severity: 'crit', items: [], firstSeen: 1, lastSeen,
    });
    expect(isStaleGroup(group(now - 13 * 86400), now)).toBe(false);
    expect(isStaleGroup(group(now - 15 * 86400), now)).toBe(true);
    // No timestamp at all is not proof of age.
    expect(isStaleGroup(group(0), now)).toBe(false);
  });
});

describe('attention grouping (issue #839)', () => {
  function item(overrides: Partial<AttentionItem> = {}): AttentionItem {
    return {
      id: 'a1',
      kind: 'failed-job',
      title: 'check-notifications failed',
      detail: 'd',
      repo: 'remote-server',
      severity: 'warn',
      action: { label: 'Open', method: 'GET', href: 'api/jobs', destructive: false, intent: '' },
      created_at: 1000,
      ...overrides,
    };
  }

  it('keys groups on kind + title', () => {
    expect(attentionGroupKey(item())).toBe('failed-job‖check-notifications failed');
  });

  it.each([false, true])('renders snooze presets on the live row with busy=%s (#1317)', (busy) => {
    const noop = () => {};
    const html = renderToStaticMarkup(
      <AttentionRow item={item({ id: 'job-j1' })} busy={busy}
        onDone={noop} onError={noop} onSection={noop} onTab={noop} onAskAgent={noop} onSnooze={noop} />,
    );
    expect(html).toContain('Snooze 1h');
    expect(html).toContain('Snooze 8h');
    for (const minutes of [60, 480]) {
      const button = html.match(new RegExp(`<button[^>]*data-testid="snooze-job-j1-${minutes}"[^>]*>`))!;
      expect(button[0].includes('disabled')).toBe(busy);
    }
    expect(html.includes('Updating attention…')).toBe(busy);
  });

  it('derives a card title from a bracket tag when the title is blank', () => {
    expect(cardDisplayTitle(item({ title: '', detail: '[CI] 2 failing: build, e2e' }))).toBe('CI');
    expect(cardDisplayTitle(item({ title: 'Attention', detail: '[E2E] smoke red' }))).toBe('E2E');
    expect(cardDisplayTitle(item({ title: 'Failed job', detail: '[CI] x' }))).toBe('Failed job');
    expect(cardDisplayTitle(item({ title: '', detail: 'plain detail' }))).toBe('');
  });

  it('folds repeats into one group in feed order with worst severity', () => {
    const groups = groupAttentionItems([
      item({ id: 'a1', severity: 'warn', created_at: 1000 }),
      item({ id: 'other', kind: 'stale', title: 'Other', created_at: 2000 }),
      item({ id: 'a2', severity: 'crit', created_at: 3000 }),
    ]);
    expect(groups.length).toBe(2);
    expect(groups[0].items.map((i) => i.id)).toEqual(['a1', 'a2']);
    expect(groups[0].severity).toBe('crit');
    expect(groups[0].firstSeen).toBe(1000);
    expect(groups[0].lastSeen).toBe(3000);
    expect(groups[1].items.map((i) => i.id)).toEqual(['other']);
  });

  it('reads first/last seen, collapsing single sightings', () => {
    const [g] = groupAttentionItems([
      item({ id: 'a1', created_at: 1000 }),
      item({ id: 'a2', created_at: 3000 }),
    ]);
    expect(groupSeenText(g)).toContain('first ');
    expect(groupSeenText(g)).toContain('last ');
    const [solo] = groupAttentionItems([item({ id: 'a1', created_at: 1000 })]);
    expect(groupSeenText(solo)).not.toContain('first ');
    const [unknown] = groupAttentionItems([item({ id: 'a1', created_at: 0 })]);
    expect(groupSeenText(unknown)).toBe('unknown time');
  });

  it('names the action destination for the source line', () => {
    expect(attentionTargetName('api/jobs')).toBe('Jobs');
    expect(attentionTargetName('/api/prs?repo=x')).toBe('Review');
    expect(attentionTargetName('api/workflow-health')).toBe('History');
    expect(attentionTargetName('api/notifications/status')).toBe('Briefing');
    expect(attentionTargetName('api/agents/budget')).toBe('Chat');
    expect(attentionTargetName('api/unknown')).toBe('action');
  });

  it('AttentionRow surfaces snooze and dismiss inline, 8h in overflow (issue #935)', () => {
    const noop = () => {};
    const html = renderToStaticMarkup(
      <AttentionRow
        item={item({ id: 'job-j1' })}

        busy={false}

        onDone={noop}
        onError={noop}
        onSection={noop}
        onTab={noop}
        onAskAgent={noop}
        onSnooze={noop}
      />,
    );
    expect(html).toContain('data-testid="now-item-job-j1"');
    expect(html).not.toContain('type="checkbox"');
    expect(html).toContain('class="attention-head"');
    expect(html).toContain('data-testid="now-source-job-j1"');
    expect(html).toContain('repo: remote-server');
    expect(html).toContain('· opens');
    expect(html).toContain('data-testid="now-source-open-job-j1"');
    expect(html).toContain('>Jobs</button>');
    expect(html).toContain('data-testid="ask-agent-job-j1"');
    expect(html).toContain('class="btn-secondary"');
    expect(html).toContain('data-testid="now-more-job-j1"');
    expect(html).toContain('data-testid="snooze-job-j1-60"');
    expect(html).toContain('data-testid="snooze-job-j1-480"');
    expect(html).toContain('data-testid="dismiss-job-j1"');
    // Snooze 1h and Dismiss render before the More overflow.
    expect(html.indexOf('snooze-job-j1-60')).toBeLessThan(html.indexOf('now-more-job-j1'));
    expect(html.indexOf('dismiss-job-j1')).toBeLessThan(html.indexOf('now-more-job-j1'));
    // The overflow never carries Review/Jobs nav links.
    const overflow = html.slice(html.indexOf('now-more-job-j1'));
    expect(overflow).not.toContain('>Jobs<');
    expect(overflow).not.toContain('>Review<');
  });

  it('AttentionRow applies the 3-tier action hierarchy, h3 titles, and detail folding (issue #1245)', () => {
    const noop = () => {};
    const props = {

      busy: false,

      onDone: noop,
      onError: noop,
      onSection: noop,
      onTab: noop,
      onAskAgent: noop,
      onSnooze: noop,
    };
    const html = renderToStaticMarkup(<AttentionRow item={item({ id: 'job-j1' })} {...props} />);
    // Secondary snooze, tertiary dismiss; titles are headings.
    expect(html).toMatch(/<button[^>]*class="btn-secondary"[^>]*data-testid="snooze-job-j1-60"/);
    expect(html).toMatch(/<button[^>]*class="btn-link"[^>]*data-testid="dismiss-job-j1"/);
    expect(html).toContain('<h3 class="row-title">');
    expect(html).toContain('<p>d</p>');
    // Long diagnostics fold into a disclosure with a Copy button.
    const long = renderToStaticMarkup(
      <AttentionRow item={item({ id: 'job-j2', detail: 'x'.repeat(400) })} {...props} />,
    );
    expect(long).toContain('data-testid="now-detail-job-j2"');
    expect(long).toContain('>Copy</button>');
    expect(long).not.toContain('<p>' + 'x'.repeat(10));
  });

  it('AttentionRow shows repo context without an opens run for fetch-only actions (issue #930)', () => {
    const noop = () => {};
    const html = renderToStaticMarkup(
      <AttentionRow
        item={item({
          id: 'fetch-f1',
          action: { label: 'Retry pull', method: 'POST', href: 'api/unknown', destructive: false, intent: 'retry' },
        })}
        repoInfo={{ name: 'remote-server', full: 'arii/remote-server', branch: 'main', clean: false }}

        busy={false}

        onDone={noop}
        onError={noop}
        onSection={noop}
        onTab={noop}
        onAskAgent={noop}
        onSnooze={noop}
      />,
    );
    expect(html).toContain('repo: remote-server (main) · dirty worktree');
    expect(html).not.toContain('opens');
    expect(html).not.toContain('now-source-open-fetch-f1');
  });

  it('AttentionGroupRow shows the count, worst severity, and seen range', () => {
    const [g] = groupAttentionItems([
      item({ id: 'a1', severity: 'warn', created_at: 1000 }),
      item({ id: 'a2', severity: 'crit', created_at: 3000 }),
    ]);
    const html = renderToStaticMarkup(
      <AttentionGroupRow group={g} index={0}>
        <li>member</li>
      </AttentionGroupRow>,
    );
    expect(html).toContain('data-testid="now-group-0"');
    expect(html).toContain('check-notifications failed ×2');
    expect(html).toContain('sev-crit');
    expect(html).toContain('first ');
  });
});

describe('now loading skeleton (issue #897)', () => {
  it('reads as Now while the first fetch lands', () => {
    const html = renderToStaticMarkup(
      <NowView
        repo="r"
        health={null}
        reportContext="c"
        onAskAgent={() => {}}
        onOpenTab={() => {}}
        onOpenHistoryQuery={() => {}}
        onOpenStats={() => {}}
        onViewDiff={() => {}}
        onOpenChat={() => {}}
        onRepoAction={async () => { throw new Error('Unexpected action in loading-state test'); }}
      />,
    );
    expect(html).toContain('data-testid="now-loading"');
    expect(html).toContain('>Now<');
    expect(html).toContain('Loading failures, pull requests and issues…');
  });
});

describe('triage card CTAs (issue #935)', () => {
  const noop = () => {};
  const rowHandlers = {

    onDone: noop,
    onError: noop,
    onSection: noop,
    onTab: noop,
    onAskAgent: noop,
    onSnooze: noop,
  };

  function skip(overrides: Partial<AttentionItem> = {}): AttentionItem {
    return {
      id: 'webhook-skip-1',
      kind: 'skipped-webhook',
      title: 'Webhook pull skipped — checkout lagging',
      detail: 'skipped: tree not ff-able — behind by 264 (local changes)',
      repo: 'remote-server',
      severity: 'info',
      action: {
        label: 'Retry pull',
        method: 'POST',
        href: 'api/webhook/retry?repo=remote-server',
        destructive: false,
        intent: '',
      },
      created_at: 1,
      ...overrides,
    };
  }

  function renderRow(itemToRender: AttentionItem, extra: Record<string, unknown> = {}): string {
    return renderToStaticMarkup(
      <AttentionRow
        item={itemToRender}

        busy={false}
        {...rowHandlers}
        {...(extra as object)}
      />,
    );
  }

  it('classifies blocked retries from the skip detail', () => {
    expect(retryBlock(skip())).toBe('diverged');
    expect(retryBlock(skip({ detail: 'skipped: tree dirty — behind by 3' }))).toBe('dirty');
    expect(retryBlock(skip({ detail: 'skipped: tree not ff-able' }))).toBe('diverged');
    expect(retryBlock(skip({ detail: 'skipped: fetch did not complete' }))).toBeNull();
    expect(retryBlock(skip({ kind: 'failed-job' }))).toBeNull();
  });

  it('blocks retry while the checkout is dirty even without a reason in the detail', () => {
    const vague = skip({ detail: 'skipped: pull skipped' });
    expect(retryBlocked(vague, null)).toBeNull();
    expect(
      retryBlocked(vague, {
        name: 'remote-server',
        full: 'arii/remote-server',
        branch: 'main',
        clean: false,
      }),
    ).toBe('dirty');
    expect(
      retryBlocked(vague, {
        name: 'remote-server',
        full: 'arii/remote-server',
        branch: 'main',
        clean: true,
      }),
    ).toBeNull();
  });

  it('demotes Retry pull and promotes Ask agent on a diverged card', () => {
    const html = renderRow(skip());
    expect(html).toContain('Ask agent to inspect &amp; rebase');
    expect(html).toContain('data-testid="now-retry-webhook-skip-1"');
    expect(html).toContain('disabled');
    expect(html).toContain('aria-disabled="true"');
    expect(html).toContain('Retry will fail until the local commits are rebased');
    expect(html).toContain('data-testid="now-retry-why-webhook-skip-1"');
    expect(html).toContain('<p class="row-meta"');
    expect(html).not.toContain('class="btn-primary">Retry pull');
    expect(html).not.toContain('class="btn-primary">');
  });

  it('demotes Retry pull on a dirty checkout flagged by repo info', () => {
    const html = renderRow(skip({ detail: 'skipped: pull skipped' }), {
      repoInfo: {
        name: 'remote-server',
        full: 'arii/remote-server',
        branch: 'main',
        clean: false,
      },
    });
    expect(html).toContain('data-testid="now-retry-webhook-skip-1"');
    expect(html).toContain('Retry will fail until the local changes are stashed or committed');
    expect(html).not.toContain('class="btn-primary">Retry pull');
  });

  it('keeps Retry pull primary when the skip can succeed', () => {
    const html = renderRow(skip({ detail: 'skipped: a racing git op held the ref lock' }));
    expect(html).toContain('>Retry pull</button>');
    expect(html).toContain('class="btn-primary"');
    expect(html).not.toContain('now-retry-webhook-skip-1');
    expect(html).not.toContain('Ask agent to inspect');
  });

  it('builds exact ask-agent prompts per mode from the row seed', () => {
    const itemToSend = skip();
    expect(askAgentPrompt(itemToSend, 'diagnose')).toBe(
      `Read-only diagnosis — do not modify any files. Inspect and explain: ${askAgentSeed(itemToSend)}`,
    );
    expect(askAgentPrompt(itemToSend, 'fix')).toBe(
      `Auto-fix in a worktree — inspect, fix, and verify: ${askAgentSeed(itemToSend)}`,
    );
  });

  it('AskAgentControl previews the prompt and context with the mode split', () => {
    const html = renderToStaticMarkup(<AskAgentControl item={skip()} onAskAgent={noop} />);
    expect(html).toContain('data-testid="ask-agent-webhook-skip-1"');
    expect(html).toContain('data-testid="ask-agent-preview-webhook-skip-1"');
    expect(html).toContain('data-testid="ask-agent-context-webhook-skip-1"');
    expect(html).toContain(askAgentSeed(skip()));
    expect(html).toContain('data-testid="ask-agent-prompt-diagnose-webhook-skip-1"');
    expect(html).toContain('Read-only diagnosis — do not modify any files.');
    expect(html).toContain('data-testid="ask-agent-prompt-fix-webhook-skip-1"');
    expect(html).toContain('Auto-fix in a worktree — inspect, fix, and verify:');
    expect(html).toContain('data-testid="ask-agent-diagnose-webhook-skip-1"');
    expect(html).toContain('>Read-Only Diagnosis</button>');
    expect(html).toContain('data-testid="ask-agent-fix-webhook-skip-1"');
    expect(html).toContain('>Auto-Fix in Worktree</button>');
  });
});

describe('report-a-bug dialog compactness (issue #1027)', () => {
  function renderDialog(): string {
    return renderToStaticMarkup(
      <ReportDialog
        initialBody=""
        availableLabels={['bug', 'enhancement', 'question']}
        onSubmit={() => {}}
        onCancel={() => {}}
      />,
    );
  }

  it('puts title and details before the label picker', () => {
    const html = renderDialog();
    expect(html).toContain('data-testid="report-close"');
    expect(html.indexOf('data-testid="report-title"')).toBeLessThan(
      html.indexOf('data-testid="report-labels"'),
    );
    expect(html.indexOf('data-testid="report-body"')).toBeLessThan(
      html.indexOf('data-testid="report-labels"'),
    );
  });

  it('collapses labels into chips with per-label testids intact', () => {
    const html = renderDialog();
    expect(html).toContain('<details');
    expect(html).toContain('Labels (optional)');
    expect(html).toContain('data-testid="report-label-bug"');
    expect(html).toContain('data-testid="report-label-enhancement"');
    expect(html).toContain('label-chip');
  });
});

describe('Now narrowed to the picked repo', () => {
  it('keeps the picked repo and host alerts, drops the rest', async () => {
    const { scopeFeed } = await import('./NowView');
    const feed = {
      repo: 'all',
      updated_at: 1,
      attention: [{ id: 'a', repo: 'boomtick' }, { id: 'b', repo: 'arii/remote-server' }, { id: 'c', repo: '' }],
      merge_ready: { count: 0, top: [] },
      runs: { active: null, recent: [] },
      prs: [{ repo: 'glossy', number: 1 }, { repo: 'remote-server', number: 2 }],
      issues: [{ repo: 'glossy', number: 3 }],
      unchecked: [],
      older: [],
    } as unknown as Parameters<typeof scopeFeed>[0];
    const scoped = scopeFeed(feed, 'remote-server')!;
    expect(scoped.attention.map((i) => i.id)).toEqual(['b', 'c']);
    expect(scoped.prs.map((p) => p.number)).toEqual([2]);
    expect(scoped.issues).toEqual([]);
    expect(scopeFeed(feed, '')).toBe(feed);
  });
});
