// @vitest-environment happy-dom
// @vitest-environment-options {"happyDOM":{"settings":{"enableIframePageLoading":true}}}
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as api from '../apiClient';
import BrowserView from './BrowserView';

vi.mock('../apiClient', async (original) => ({
  ...await original<typeof import('../apiClient')>(),
  fetchBrowserTasks: vi.fn(),
  createBrowserTask: vi.fn(),
  cancelBrowserTask: vi.fn(),
  fetchPairedBrowserState: vi.fn(),
  fetchBrowserActivity: vi.fn(),
  fetchBrowserNotes: vi.fn(),
  runPersistenceProbe: vi.fn(),
}));
vi.mock('./AgentDrawer', () => ({ default: () => <div>Agent console</div> }));

let root: Root;
let host: HTMLDivElement;

async function mount() {
  await act(async () =>
    root.render(
      <BrowserView
        browserState="IDLE"
        currentStep={null}
        iframeSrc="about:blank"
        error={null}
        onResume={() => {}}
      />,
    ),
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.mocked(api.fetchBrowserTasks).mockResolvedValue([]);
  vi.mocked(api.fetchPairedBrowserState).mockResolvedValue({ connected: false, url: null, title: null });
  vi.mocked(api.fetchBrowserActivity).mockResolvedValue([]);
  vi.mocked(api.fetchBrowserNotes).mockResolvedValue({ notes: '', truncated: false });
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('sign-in persistence status (issue #1547)', () => {
  it('renders the Check sign-in persistence button in the grid tab', async () => {
    await mount();
    expect(host.querySelector('[data-testid="cobrowse-persist-check"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="cobrowse-persist-check"]')!.textContent).toBe(
      'Check sign-in persistence',
    );
  });

  it('shows "Sign-ins persist" after a present probe result', async () => {
    vi.mocked(api.runPersistenceProbe).mockResolvedValue({ status: 'present' });
    await mount();
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="cobrowse-persist-check"]')!.click();
    });
    // Allow the promise microtask to settle
    await act(async () => {});
    expect(host.querySelector('[data-testid="cobrowse-persist-text"]')!.textContent).toBe(
      'Sign-ins persist',
    );
  });

  it('shows the lost-session line after an absent probe result', async () => {
    vi.mocked(api.runPersistenceProbe).mockResolvedValue({ status: 'absent' });
    await mount();
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="cobrowse-persist-check"]')!.click();
    });
    await act(async () => {});
    const text = host.querySelector('[data-testid="cobrowse-persist-text"]')!.textContent ?? '';
    expect(text).toContain('Sign-ins are lost');
    expect(text).toContain('#1391');
  });

  it('calls runPersistenceProbe when the button is clicked', async () => {
    vi.mocked(api.runPersistenceProbe).mockResolvedValue({ status: 'present' });
    await mount();
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="cobrowse-persist-check"]')!.click();
    });
    await act(async () => {});
    expect(api.runPersistenceProbe).toHaveBeenCalledOnce();
  });
});
