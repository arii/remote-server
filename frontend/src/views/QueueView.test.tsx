import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { DispatchItem } from '../apiTypes';
import QueueView, { QueueHeader, QueueRow } from './QueueView';

function mkItem(over: Partial<DispatchItem> = {}): DispatchItem {
  return { repo: 'remote-server', issue: 853, state: 'queued', detail: '', ...over };
}

const noop = () => {};

describe('queue view loading (issue #853)', () => {
  it('renders the loading state before the first fetch', () => {
    const loading = renderToStaticMarkup(<QueueView />);
    expect(loading).toContain('data-testid="queue-loading"');
  });

  it('names the wait (issue #907)', () => {
    const loading = renderToStaticMarkup(<QueueView />);
    expect(loading).toContain('Loading queue history…');
  });
});

describe('queue titles (issue #882)', () => {
  it('renders the issue title beside repo#issue when present', () => {
    const titled = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ title: 'Fix the flake' })}
      />,
    );
    expect(titled).toContain('remote-server#853 — Fix the flake');
    const untitled = renderToStaticMarkup(
      <QueueRow
        item={mkItem()}
      />,
    );
    expect(untitled).toContain('remote-server#853');
    expect(untitled).not.toContain('—');
  });

});

describe('queue completion loop (issue #883)', () => {
  it('renders titles from enqueue through terminal states', () => {
    const queued = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ title: 'Fix the flake' })}
      />,
    );
    expect(queued).toContain('remote-server#853 — Fix the flake');
    const done = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ state: 'done', title: 'Fix the flake' })}
      />,
    );
    expect(done).toContain('remote-server#853 — Fix the flake');
  });

  it('links terminal rows to the artifact in one tap', () => {
    const url = 'https://github.com/arii/remote-server/issues/853';
    const done = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ state: 'done', title: 'Fix the flake', artifact_url: url })}
      />,
    );
    expect(done).toContain('data-testid="queue-artifact-remote-server-853"');
    expect(done).toContain(`href="${url}"`);
    expect(done).toContain('target="_blank"');
    const failed = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ state: 'failed', detail: 'exit 3', artifact_url: url })}
      />,
    );
    expect(failed).toContain('data-testid="queue-artifact-remote-server-853"');
    expect(failed).toContain('failed · exit 3');
  });

  it('keeps live and linkless terminal rows as plain text', () => {
    const queued = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ artifact_url: 'https://github.com/arii/remote-server/issues/853' })}
      />,
    );
    expect(queued).not.toContain('queue-artifact-remote-server-853');
    const legacy = renderToStaticMarkup(
      <QueueRow
        item={mkItem({ state: 'done' })}
      />,
    );
    expect(legacy).not.toContain('queue-artifact-remote-server-853');
    expect(legacy).toContain('remote-server#853');
  });
});

describe('queue resume and freshness handling (issue #1569)', () => {
  it('renders updated timestamp freshness indicator in header', () => {
    const fixedTime = 1700000000000;
    const header = renderToStaticMarkup(
      <QueueHeader
        active={1}
        total={2}
        lastUpdated={fixedTime}
        onRefresh={noop}
      />,
    );
    expect(header).toContain('Updated');
    expect(header).toContain(new Date(fixedTime).toLocaleTimeString());
  });

  it('renders reachability error banner when server cannot be reached', () => {
    const header = renderToStaticMarkup(
      <QueueHeader
        active={0}
        total={2}
        reachError="Network timeout"
        onRefresh={noop}
      />,
    );
    expect(header).toContain('data-testid="queue-reach-error"');
    expect(header).toContain('Cannot reach server — view may be out of date (Network timeout)');
  });
});
