import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import ActivityTimeline, { TIMELINE_POLL_MS, TimelineList } from './ActivityTimeline';
import { toTimelineItems } from './timelineUtils';

describe('activity timeline (issue #812)', () => {
  it('renders the section head, refresh action, and loading state', () => {
    const html = renderToStaticMarkup(<ActivityTimeline />);
    expect(html).toContain('data-testid="timeline-view"');
    expect(html).toContain('Runs, turns, pulls, and merges, newest first.');
    expect(html).toContain('data-testid="timeline-refresh"');
    expect(html).toContain('data-testid="timeline-loading"');
  });

  it('renders interleaved rows newest first with per-feed markers', () => {
    const items = toTimelineItems(
      [{ id: 'r1', title: 'briefing', status: 'done', done: true, at: 100 }],
      [{
        id: 't1', script: 'muse', model: 'qwen3:8b', provider: 'ollama', thread: 'th1',
        repo: 'arii/boomtick',
        started_ts: 300, duration_s: 12, ok: true, tools: [], tokens: 1500,
        preview: 'did the thing', prompt_first_line: '', has_prompt: true, cost_usd: null, metered: false,
      }],
      [{ kind: 'webhook', event: 'webhook pull ok', at: 200, ok: true }],
      [{ kind: 'pr-action', event: 'merge: PR #5 merged', ts: 400 }],
    );
    const html = renderToStaticMarkup(<TimelineList items={items} />);
    expect(html).toContain('data-testid="timeline-list"');
    const order = ['merge', 'turn', 'pull', 'run'].map((f) => html.indexOf(`timeline-item-${f}`));
    expect(order.every((i) => i >= 0)).toBe(true);
    expect([...order].sort((a, b) => a - b)).toEqual(order);
    expect(html).toContain('merge ·');
    expect(html).toContain('turn ·');
  });

  it('explains an empty timeline', () => {
    const html = renderToStaticMarkup(<TimelineList items={[]} />);
    expect(html).toContain('data-testid="timeline-empty"');
    expect(html).toContain('No activity yet.');
  });

  it('polls on a bounded cadence', () => {
    expect(TIMELINE_POLL_MS).toBeGreaterThan(0);
    expect(TIMELINE_POLL_MS).toBeLessThanOrEqual(60_000);
  });

  it('renders expandable details and trace bodies for items with detail (issue #1453)', () => {
    const items = toTimelineItems(
      [{ id: 'r-fail', title: 'check-notifications', status: 'done', done: true, exit_code: 1, at: 100 }],
      [],
      [],
      [],
    );
    const html = renderToStaticMarkup(<TimelineList items={items} />);
    expect(html).toContain('data-testid="timeline-detail"');
    expect(html).toContain('data-testid="timeline-detail-body"');
    expect(html).toContain('run: r-fail');
    expect(html).toContain('exit: 1');
    expect(html).toContain('Check-notifications: failed (exit 1)');
  });

  it('omits routine passing check-notifications while retaining failures (issue #1467)', () => {
    const items = toTimelineItems(
      [
        { id: 'r-pass', title: 'check-notifications', status: 'done', done: true, exit_code: 0, at: 100 },
        { id: 'r-fail', title: 'check-notifications', status: 'done', done: true, exit_code: 1, at: 101 },
      ],
      [],
      [],
      [],
    );
    const html = renderToStaticMarkup(<TimelineList items={items} />);
    expect(html).not.toContain('r-pass');
    expect(html).toContain('r-fail');
    expect(html).toContain('Check-notifications: failed (exit 1)');
  });
  it('distinguishes an empty search from no activity (#2051)', () => {
    const html = renderToStaticMarkup(<TimelineList items={[]} query="zzz" />);
    expect(html).toContain('No activity matches');
    expect(html).not.toContain('No activity yet');
  });
});
