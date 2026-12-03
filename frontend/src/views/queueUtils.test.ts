import { describe, expect, it } from 'vitest';
import type { DispatchItem } from '../apiTypes';
import {
  allQueuedAcrossGroups,
  gateBlocked,
  groupQueueByRepo,
  nextDispatchable,
  queueItemKey,
  queueListActive,
  queueRowActions,
  queueRowMeta,
  splitBlockReasons,
} from './queueUtils';

function mkItem(over: Partial<DispatchItem> = {}): DispatchItem {
  return { repo: 'remote-server', issue: 1, state: 'queued', detail: '', ...over };
}

describe('groupQueueByRepo (issue #853)', () => {
  it('groups by repo, sorted, queued first then by issue', () => {
    const groups = groupQueueByRepo([
      mkItem({ repo: 'tech-dancer', issue: 4850, state: 'queued' }),
      mkItem({ repo: 'remote-server', issue: 2, state: 'done' }),
      mkItem({ repo: 'tech-dancer', issue: 4848, state: 'running' }),
      mkItem({ repo: 'remote-server', issue: 1, state: 'queued' }),
    ]);
    expect(groups.map((g) => g.repo)).toEqual(['remote-server', 'tech-dancer']);
    expect(groups[0].items.map((i) => i.issue)).toEqual([1, 2]);
    expect(groups[1].items.map((i) => i.issue)).toEqual([4850, 4848]);
  });

  it('returns no groups for an empty queue', () => {
    expect(groupQueueByRepo([])).toEqual([]);
  });
});

describe('queueListActive (issue #853)', () => {
  it('is active while any item is queued or running', () => {
    expect(queueListActive([mkItem({ state: 'queued' })])).toBe(true);
    expect(queueListActive([mkItem({ state: 'running' })])).toBe(true);
    expect(queueListActive([mkItem({ state: 'done' })])).toBe(false);
    expect(queueListActive([mkItem({ state: 'failed' })])).toBe(false);
    expect(queueListActive([])).toBe(false);
  });
});

describe('nextDispatchable (issue #853)', () => {
  it('picks the first ready queued row, null when nothing is queued', () => {
    expect(
      nextDispatchable({ repo: 'r', items: [mkItem({ state: 'running' }), mkItem({ issue: 7 })] }, { 'remote-server#7': true }),
    ).toMatchObject({ issue: 7 });
    expect(nextDispatchable({ repo: 'r', items: [mkItem({ state: 'done' })] })).toBeNull();
  });

  it('skips both gate-blocked and unchecked rows', () => {
    const group = {
      repo: 'r',
      items: [
        mkItem({ repo: 'r', issue: 1 }),
        mkItem({ repo: 'r', issue: 2 }),
        mkItem({ repo: 'r', issue: 3 }),
      ],
    };
    expect(nextDispatchable(group, { 'r#1': false, 'r#2': true })).toMatchObject({ issue: 2 });
    expect(nextDispatchable(group, { 'r#1': false, 'r#2': false, 'r#3': false })).toBeNull();
    expect(nextDispatchable(group)).toBeNull();
  });
});

describe('gateBlocked', () => {
  it('allows only explicit readiness', () => {
    expect(gateBlocked(false)).toBe(true);
    expect(gateBlocked(true)).toBe(false);
    expect(gateBlocked(null)).toBe(true);
    expect(gateBlocked(undefined)).toBe(true);
  });
});

describe('queueRowMeta (issue #853)', () => {
  it('keeps live rows terse and surfaces terminal detail', () => {
    expect(queueRowMeta(mkItem({ state: 'queued' }))).toBe('queued');
    expect(queueRowMeta(mkItem({ state: 'running' }))).toBe('running');
    expect(queueRowMeta(mkItem({ state: 'failed', detail: 'exit 3' }))).toBe('failed · exit 3');
    expect(queueRowMeta(mkItem({ state: 'done', detail: '' }))).toBe('done');
  });
});

describe('queueRowActions (issue #853)', () => {
  it('dispatches queued rows, enables cancel on running, retries terminal', () => {
    expect(queueRowActions('queued')).toEqual({ dispatch: true, cancel: true, retry: false });
    expect(queueRowActions('running')).toEqual({ dispatch: false, cancel: true, retry: false });
    expect(queueRowActions('failed')).toEqual({ dispatch: false, cancel: true, retry: true });
    expect(queueRowActions('done')).toEqual({ dispatch: true, cancel: true, retry: false });
  });
});

describe('splitBlockReasons (issue #853)', () => {
  it('splits the joined 409 detail back into lines', () => {
    expect(splitBlockReasons('a; b ;c')).toEqual(['a', 'b', 'c']);
    expect(splitBlockReasons('')).toEqual([]);
  });
});

describe('cross-group dispatch sweep (issue #882)', () => {
  it('collects every queued row across groups in order, skipping the rest', () => {
    const groups = groupQueueByRepo([
      mkItem({ repo: 'tech-dancer', issue: 5, state: 'running' }),
      mkItem({ repo: 'tech-dancer', issue: 3 }),
      mkItem({ repo: 'portfolio', issue: 9 }),
      mkItem({ repo: 'portfolio', issue: 2, state: 'failed' }),
      mkItem({ repo: 'remote-server', issue: 7 }),
    ]);
    expect(allQueuedAcrossGroups(groups, {
      'portfolio#9': true, 'remote-server#7': true, 'tech-dancer#3': true,
    }).map((i) => `${i.repo}#${i.issue}`)).toEqual([
      'portfolio#9',
      'remote-server#7',
      'tech-dancer#3',
    ]);
  });

  it('sweeps nothing when no group has queued rows', () => {
    const groups = groupQueueByRepo([mkItem({ state: 'running' }), mkItem({ state: 'done' })]);
    expect(allQueuedAcrossGroups(groups)).toEqual([]);
    expect(allQueuedAcrossGroups([])).toEqual([]);
  });

  it('excludes gate-blocked rows from the dispatch-all sweep', () => {
    const groups = groupQueueByRepo([mkItem({ issue: 1 }), mkItem({ issue: 2 })]);
    expect(
      allQueuedAcrossGroups(groups, { 'remote-server#1': false, 'remote-server#2': true }).map((i) => i.issue),
    ).toEqual([2]);
  });

  it('keys rows stably for gates state', () => {
    expect(queueItemKey('tech-dancer', 4848)).toBe('tech-dancer#4848');
  });
});
