import { useEffect, useMemo, useRef, useState } from 'react';
import NowView from './views/NowView';
import ChatView from './views/ChatView';
import NowComposer from './components/NowComposer';
import HistoryView, { type HistoryFilterRequest } from './views/HistoryView';
import RepoPicker, { ALL_REPOS, isRollupRepo } from './components/RepoPicker';
import { stripHealthState } from './components/StatusStrip';
import SyncBanner from './components/SyncBanner';
import type { TriageSection } from './views/TriageDrawer';
import SessionBanner from './components/SessionBanner';

import CommandPalette from './components/CommandPalette';
import { buildCommands, type PaletteCommand } from './components/commandRegistry';
import {
  fetchContainerStats,
  fetchInbox,
  fetchAgentBrowserState,
  fetchJobs,
  fetchLedger,
  fetchPrs,
  fetchRepoDiff,
  fetchRepos,
  fetchSystemHealth,
  flushOutbox,
  resumeAgentBrowser,
  resolveHandoff,
  prefetchTabPayloads,
  repoAction,
  restartContainer,
  startJobRun,
  newBuildReady,
  startAuthedInterval,
  subscribeApiFailures,
  warmRepoMetrics,
} from './apiClient';
import type {
  AgentBrowserStatus,
  ContainerStatsRow,
  RepoAction,
  RepoActionResponse,
  SystemHealthResponse,
} from './apiClient';
import type { RepoInfo } from './reviewTypes';
import {
  loadContainerStats,
  loadHistory,
  loadJobs,
  loadPrs,
  loadRepoDiff,
  loadRepos,
  loadSystemHealth,
  useMock,
} from './views/mockViews';
import { loadInbox } from './mocks/inbox';
import {
  EMPTY_BADGE_COUNTS,
  HEALTH_POLL_MS,
  historyErrorCount,
  jobsActiveCount,
  navBadge,
  nowBadgeCount,
  reviewBadgeCount,
} from './tabBadges';
import type { NavBadge, NavBadgeCounts } from './tabBadges';
import RepoDiffModal from './views/RepoDiffModal';
import type { RepoDiffData } from './views/RepoDiffModal';
import ContainerDrawer, { mergeStatsRows, restartActionFor, serviceRestartable, statsRowsFromHealth } from './views/ContainerDrawer';
import ContainerLogsDrawer from './views/ContainerLogsDrawer';
import TriageDrawer from './views/TriageDrawer';
import { RollupGate } from './components/RollupGate';
import BrowserView from './views/BrowserView';
import { dangerEntryFor } from './views/DangerZone';
import { clickChatSend, useAppShortcuts } from './shortcuts';
import { ShortcutCheatsheet, ShortcutHint } from './components/ShortcutCheatsheet';

// Stack root for Terminal/Code links: relative in production (same host),
// VITE_STACK_URL override for `vite dev` on a port without those routes.
function stackBase(): string {
  return import.meta.env.VITE_STACK_URL ?? '';
}

// Header health revalidation cadence (issue #588): slow enough to
// never storm, fast enough that outages surface within a minute.
// Owned by tabBadges and re-exported so badge clocks and list polls
// share one definition (issue #1116).
export { HEALTH_POLL_MS };
// Shared-browser agent-state poll while the drawer is open
// (follow_up Issue 11): takeover must pause the agent within a
// couple of seconds in both directions.
const BROWSER_POLL_MS = 2_000;

// Single-in-flight async trigger: concurrent calls collapse into
// the in-flight run, so failure bursts can't stack refreshes. The
// guard releases on resolve and on reject alike.
export function singleFlight(fn: () => Promise<void>): () => void {
  let inflight = false;
  return () => {
    if (inflight) return;
    inflight = true;
    void fn().then(
      () => { inflight = false; },
      () => { inflight = false; },
    );
  };
}

function healthSummary(health: SystemHealthResponse | null): string {
  if (!health) return 'Status: loading…';
  if (health.containers_error) return 'Status: container list unavailable';
  const up = health.containers.filter((c) => c.state === 'running').length;
  return `Status: ${up}/${health.containers.length} containers up`;
}

export type Tab = 'now' | 'chat' | 'history' | 'browser';

// Repository memory persists across sessions; the tab survives session reloads only.
const NAV_MEMORY_KEY = 'console.nav-memory';
const NAV_TAB_KEY = 'console.nav-tab';

export interface NavMemory {
  repo: string;
  tab: Tab;
}

const NAV_MEMORY_TABS: readonly Tab[] = ['now', 'chat', 'history', 'browser'];

export function loadNavMemory(): NavMemory | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    const raw = localStorage.getItem(NAV_MEMORY_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null) return null;
    const { repo } = parsed as { repo?: unknown };
    if (typeof repo !== 'string' || repo === '') return null;
    const tab = sessionStorage.getItem(NAV_TAB_KEY);
    return { repo, tab: NAV_MEMORY_TABS.includes(tab as Tab) ? tab as Tab : 'now' };
  } catch {
    // Corrupt or unreadable memory behaves like none: defaults win.
    return null;
  }
}

export function saveNavMemory(memory: NavMemory): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(NAV_MEMORY_KEY, JSON.stringify({ repo: memory.repo }));
    sessionStorage.setItem(NAV_TAB_KEY, memory.tab);
  } catch {
    // Persistence is best-effort; the live console still works.
  }
}

export type NavEntry =
  | { kind: 'tab'; id: Tab; label: string; key: string }
  | { kind: 'section'; id: 'review' | 'jobs' | 'briefing' | 'ledger'; label: string };

export const NAV_ENTRIES: NavEntry[] = [
  { kind: 'tab', id: 'chat', label: 'Chat', key: '1' },
  { kind: 'tab', id: 'now', label: 'Now', key: '2' },
  { kind: 'tab', id: 'history', label: 'History', key: '3' },
  { kind: 'tab', id: 'browser', label: 'Browser', key: '4' },
  { kind: 'section', id: 'review', label: 'Review' },
  { kind: 'section', id: 'jobs', label: 'Jobs' },
  { kind: 'section', id: 'briefing', label: 'Briefing' },
  { kind: 'section', id: 'ledger', label: 'Ledger triage' },
];

// An open section replaces the selected tab as the visible destination.
export function navPressed(tab: Tab, section: TriageSection | null, entry: NavEntry): boolean {
  if (section !== null) return entry.kind === 'section' && section === entry.id;
  if (entry.kind === 'tab') return tab === entry.id;
  return false;
}

function ShellNavButton({
  entry,
  pressed,
  badge,
  onGo,
}: {
  entry: NavEntry;
  pressed: boolean;
  badge: NavBadge | null;
  onGo: () => void;
}) {
  return (
    <button
      type="button"
      data-testid={`nav-${entry.id}`}
      aria-pressed={pressed}
      aria-current={pressed ? 'page' : undefined}
      aria-keyshortcuts={entry.kind === 'tab' ? entry.key : undefined}
      title={entry.kind === 'tab' ? `${entry.label} (${entry.key})` : entry.label}
      onClick={onGo}
    >
      {entry.label}
      {badge && (
        <span
          className="nav-badge"
          data-testid={`nav-badge-${entry.id}`}
          title={badge.label}
          aria-label={badge.label}
        >
          {badge.count}
        </span>
      )}
    </button>
  );
}

const FALLBACK_REPOS: RepoInfo[] = [
  { name: 'remote-server', full: 'arii/remote-server', branch: 'main', clean: true },
];

// Deep links (issue #2053): #/<repo>/<view>, where view is a tab
// (chat/now/history/browser) or a triage section
// (review/jobs/briefing). #/<view> alone is also accepted.
const TAB_VIEWS: Tab[] = ['chat', 'now', 'history', 'browser'];
const TRIAGE_VIEWS: TriageSection[] = ['review', 'jobs', 'briefing'];
interface NavHash {
  repo?: string;
  tab?: Tab;
  section?: TriageSection;
}
function parseNavHash(hash: string): NavHash | null {
  const parts = hash
    .replace(/^#\/?/, '')
    .split('/')
    .filter(Boolean)
    .map((part) => {
      try {
        return decodeURIComponent(part);
      } catch {
        return part;
      }
    });
  if (parts.length === 0 || parts.length > 2) return null;
  const view = parts[parts.length - 1];
  const repo = parts.length === 2 ? parts[0] : undefined;
  if ((TAB_VIEWS as string[]).includes(view)) return { repo, tab: view as Tab };
  if ((TRIAGE_VIEWS as string[]).includes(view)) return { repo, section: view as TriageSection };
  return null;
}
function navHash(repo: string, tab: Tab, triageOpen: boolean, section: TriageSection | null): string {
  return `#/${encodeURIComponent(repo)}/${triageOpen ? (section ?? 'review') : tab}`;
}

export default function App() {
  const topbarRef = useRef<HTMLElement>(null);
  const mainRef = useRef<HTMLElement>(null);
  // New sessions start on Now; reloads restore the session's tab.
  const [bootMemory] = useState(() => loadNavMemory());
  const [bootHash] = useState(() =>
    typeof window === 'undefined' ? null : parseNavHash(window.location.hash),
  );
  const [tab, setTab] = useState<Tab>(bootHash?.tab ?? bootMemory?.tab ?? 'now');
  const [repos, setRepos] = useState<RepoInfo[]>(FALLBACK_REPOS);
  const [repo, setRepo] = useState(bootHash?.repo ?? bootMemory?.repo ?? 'remote-server');
  // Issue #2045: Chat stays mounted in the All repos rollup, bound to
  // the last concrete repo, so draft and history survive the switch.
  const [lastChatRepo, setLastChatRepo] = useState<string | null>(() => {
    const initial = bootHash?.repo ?? bootMemory?.repo ?? 'remote-server';
    return isRollupRepo(initial) ? null : initial;
  });
  const [health, setHealth] = useState<SystemHealthResponse | null>(null);
  const [newBuild, setNewBuild] = useState(false);
  const [chatSeed, setChatSeed] = useState<string | null>(null);
  const [nowPrompt, setNowPrompt] = useState('');
  const [nowFocusRequest, setNowFocusRequest] = useState(0);
  const [sendChatSeed, setSendChatSeed] = useState(false);
  // Repo for the Now prompt box while the picker shows All repos.
  const [composerRepo, setComposerRepo] = useState('');
  // Bug 3 write-back: every repo/tab change lands in the nav memory
  // so a reload restores them. Runs after mount too — seeding from
  // memory then writing it back is a no-op by value.
  useEffect(() => {
    saveNavMemory({ repo, tab });
  }, [repo, tab]);
  // Header overlays (issue #663): the dirty-repo diff is a real
  // modal (issue #942); the container health drawer stays inline
  // under the toolbar while open.
  const [diffRepo, setDiffRepo] = useState<string | null>(null);
  const [diffData, setDiffData] = useState<RepoDiffData | null>(null);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [statsOpen, setStatsOpen] = useState(false);
  const [statsRows, setStatsRows] = useState<ContainerStatsRow[]>([]);
  const [statsLoading, setStatsLoading] = useState(false);
  const [statsError, setStatsError] = useState<string | null>(null);
  const [statsDegraded, setStatsDegraded] = useState<string | null>(null);
  const [statsSeq, setStatsSeq] = useState(0);
  const [restartRequested, setRestartRequested] = useState<string | null>(null);
  const [serviceRestarted, setServiceRestarted] = useState<string | null>(null);
  const [restartError, setRestartError] = useState<string | null>(null);
  // Log slide-over selection (issue #928): which container's tail
  // is open atop the stats drawer, if any.
  const [logService, setLogService] = useState<string | null>(null);
  // Shared browser page (follow_up Issue 11): embedded
  // headed-Chromium head with takeover interception. Polls the agent
  // control API while the Browser tab is live; pause/resume POST
  // there too.
  const [agentBrowser, setAgentBrowser] = useState<AgentBrowserStatus | null>(null);
  const [browserError, setBrowserError] = useState<string | null>(null);
  // Cross-tab feed filter (issue #931): a container pill in Now or
  // the Status drawer navigates to History pre-filtered.
  const [historyFilter, setHistoryFilter] = useState<HistoryFilterRequest | null>(null);
  // Command palette (issue #810): open flag plus one nonce per
  // cross-view request, so a command lands even when its view is
  // already mounted (or mounts fresh on the tab switch).
  const [paletteOpen, setPaletteOpen] = useState(false);
  // Triage drawer (D5): where Review/Jobs live now — one
  // open flag plus the mounted section. The drawer mounts fresh
  // per open, so section switches need no nonce plumbing.
  const [triageOpen, setTriageOpen] = useState(Boolean(bootHash?.section));
  const [triageSection, setTriageSection] = useState<TriageSection | null>(bootHash?.section ?? 'review');
  useEffect(() => {
    if (!isRollupRepo(repo)) setLastChatRepo(repo);
  }, [repo]);
  // Issue #2053: mirror nav state into the URL hash. The first sync
  // and canonicalizations (bare #/<view>, a corrected repo) replace;
  // real navigation pushes, so Back steps through views. A popstate
  // update already matches the URL, so it never pushes a duplicate.
  const navSyncReady = useRef(false);
  useEffect(() => {
    const hash = navHash(repo, tab, triageOpen, triageSection);
    if (window.location.hash === hash) {
      navSyncReady.current = true;
      return;
    }
    const current = parseNavHash(window.location.hash);
    const view = triageOpen ? (triageSection ?? 'review') : tab;
    const sameView = current !== null && (current.section ?? current.tab) === view;
    const canonicalize =
      !navSyncReady.current ||
      (sameView &&
        (!current.repo ||
          (current.repo !== repo &&
            !isRollupRepo(current.repo) &&
            !repos.some((r) => r.name === current.repo))));
    if (canonicalize) window.history.replaceState(null, '', hash);
    else window.history.pushState(null, '', hash);
    navSyncReady.current = true;
  }, [repo, repos, tab, triageOpen, triageSection]);
  useEffect(() => {
    const apply = () => {
      const parsed = parseNavHash(window.location.hash);
      if (!parsed) return;
      if (parsed.repo) setRepo(parsed.repo);
      if (parsed.section) {
        setTriageSection(parsed.section);
        setTriageOpen(true);
      } else if (parsed.tab) {
        setTab(parsed.tab);
        setTriageOpen(false);
      }
    };
    window.addEventListener('popstate', apply);
    window.addEventListener('hashchange', apply);
    return () => {
      window.removeEventListener('popstate', apply);
      window.removeEventListener('hashchange', apply);
    };
  }, []);
  // Palette-dispatched td command (#1057): handed to the drawer's
  // Jobs view; consumed (dropped) once Jobs has it. The ref mints
  // fresh nonces per dispatch.
  const [pendingTd, setPendingTd] = useState<{ command: string; nonce: number } | null>(null);
  const tdNonce = useRef(0);
  const [reportRequest, setReportRequest] = useState(0);
  const [briefingReloadRequest, setBriefingReloadRequest] = useState(0);
  const [createRequest, setCreateRequest] = useState(0);
  // History deep-link search seed (issue #930): the Now hero's
  // deploy segment opens History filtered to deploy runs. Nonce
  // path like sectionRequest — History stays mounted (keepalive),
  // so a bump re-seeds even on revisit.
  const [historyQueryRequest, setHistoryQueryRequest] = useState<{
    query: string;
    nonce: number;
  } | null>(null);

  // Cheatsheet visibility for the app-level shortcuts (#808). Tab/send
  // shortcuts suspend while a diff or stats overlay owns the screen; the
  // cheatsheet and the palette stay reachable. Ctrl+K toggles the
  // palette through this one listener (#902) — no second keydown
  // subscription, so the chord can never double-fire.
  const [helpOpen, setHelpOpen] = useState(false);
  useAppShortcuts({
    suspended: diffRepo !== null || statsOpen,
    helpOpen,
    onTab: openTab,
    onSend: () => clickChatSend(),
    onToggleHelp: () => setHelpOpen((v) => !v),
    onCloseHelp: () => setHelpOpen(false),
    onPalette: () => setPaletteOpen((o) => !o),
  });

  const repoNames = repos.map((r) => r.name);

  function focusNow() {
    setTriageOpen(false);
    setDiffRepo(null);
    setNowFocusRequest((n) => n + 1);
    setTab('now');
  }

  // Now lists every repo, so its rows name the one they act on. A
  // repo without a checkout here keeps the picked one.
  function pickRepo(name?: string) {
    if (repos.some((r) => r.name === name)) setRepo(name!);
  }

  // send: the caller already showed the exact prompt and the person
  // chose it, so it goes to Chat now. Filling the box at the foot of
  // Now and waiting for a second Send read as a dead button.
  function askAgent(seed: string, forRepo?: string, send = false) {
    pickRepo(forRepo);
    const target = repos.some((r) => r.name === forRepo) ? forRepo : repo;
    if (send && target && !isRollupRepo(target)) {
      setTriageOpen(false);
      setDiffRepo(null);
      setChatSeed(seed);
      setSendChatSeed(true);
      setTab('chat');
      return;
    }
    setNowPrompt(seed);
    focusNow();
  }

  // Report-a-bug (#961): same path as the palette command —
  // land on Now first so the report dialog's nonce effect fires.
  function reportBugNow() {
    setTriageOpen(false);
    setTab('now');
    setReportRequest((n) => n + 1);
  }

  // Tabs and sections replace the main view.
  function openTab(nextTab: Tab) {
    setTriageOpen(false);
    setTab(nextTab);
  }

  function goNav(entry: NavEntry) {
    if (entry.kind === 'tab') {
      openTab(entry.id);
      return;
    }
    setTriageOpen(true);
    setTriageSection(entry.id);
  }

  const commands = useMemo(
    () =>
      buildCommands({
        go: openTab,
        openSection: (s) => {
          setTriageOpen(true);
          setTriageSection(s);
        },
        reportBug: reportBugNow,
        focusChat: focusNow,
        refreshBriefing: () => setBriefingReloadRequest((n) => n + 1),
        switchRepo: (name) => setRepo(name),
        syncNow: () => void flushOutbox(),
        openStats: () => openStats(),
        newIssue: () => setCreateRequest((n) => n + 1),
        openUrl: (url) => {
          window.location.href = url;
        },
        // Doctor/Preflight from anywhere (#1016, #1057): hand the
        // command to the triage drawer's Jobs section so it launches
        // through the same progress/notice path as the Jobs buttons.
        // Nothing runs here; a failed dispatch surfaces in Jobs
        // with visible errors.
        runCheck: (command) => {
          tdNonce.current += 1;
          setPendingTd({ command, nonce: tdNonce.current });
          setTriageOpen(true);
          setTriageSection('jobs');
        },
        terminalUrl: `${stackBase()}/`,
        codeUrl: `${stackBase()}/code`,
        repos,
        repo,
      }),
    [repos, repo],
  );

  function runCommand(cmd: PaletteCommand) {
    setPaletteOpen(false);
    // Section/report/chat/briefing commands navigate first: the nonce
    // effects in the target view fire on the tab switch. Review/
    // Jobs land in the triage drawer (D5); report-bug still
    // needs the Now tab (its dialog lives there).
    if (cmd.id === 'open-review' || cmd.id === 'open-jobs') {
      setTriageOpen(true);
      setTriageSection(cmd.id === 'open-review' ? 'review' : 'jobs');
    } else if (cmd.id === 'new-issue') {
      setTriageOpen(true);
      setTriageSection('review');
    } else if (cmd.id === 'report-bug') {
      setTab('now');
    } else if (cmd.id === 'focus-chat') {
      setTab('now');
    } else if (cmd.id === 'refresh-briefing') {
      // Briefing lives in the triage drawer now (D5): open it on
      // the Briefing section and bump the reload nonce.
      setTriageOpen(true);
      setTriageSection('briefing');
      setBriefingReloadRequest((n) => n + 1);
    }
    cmd.run();
  }

  useEffect(() => {
    if (useMock()) {
      const r = loadRepos();
      setRepos(r);
      if (repo !== ALL_REPOS && !r.some((x) => x.name === repo) && r.length > 0)
        setRepo(r[0].name);
      setHealth(loadSystemHealth());
      return;
    }
    // Repos + health fetch in parallel (#897): independent reads,
    // per-fetch errors preserved.
    (async () => {
      const [reposResult, healthResult] = await Promise.allSettled([
        fetchRepos(),
        fetchSystemHealth(),
      ]);
      if (reposResult.status === 'fulfilled') {
        const live = reposResult.value;
        if (live.repos.length > 0) {
          setRepos(live.repos);
          if (repo !== ALL_REPOS && !live.repos.some((x) => x.name === repo))
            setRepo(live.repos[0].name);
        }
      }
      // Keep fallback repo; header still renders the picker.
      if (healthResult.status === 'fulfilled') setHealth(healthResult.value);
      // Header pill stays in loading state; History shows the error.
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Revalidate the header snapshot past mount (issue #588): slow
  // poll plus a refresh on any API failure, so the pill stops
  // reading stale all-clear through outages. Single in-flight;
  // failures keep the last good snapshot and retry next tick.
  useEffect(() => {
    if (useMock()) return;
    let cancelled = false;
    const refresh = singleFlight(async () => {
      try {
        const next = await fetchSystemHealth();
        if (!cancelled) setHealth(next);
      } catch {
        // Keep the last good snapshot; the next tick retries.
      }
      if ((await newBuildReady()) && !cancelled) setNewBuild(true);
    });
    const stopPoll = startAuthedInterval(refresh, HEALTH_POLL_MS);
    const unsubscribe = subscribeApiFailures(refresh);
    return () => {
      cancelled = true;
      stopPoll();
      unsubscribe();
    };
  }, []);

  // Diff modal fetch: on open + after each one-click git action
  // (diffSeq); the modal is otherwise a point-in-time read (close
  // + reopen retries).
  const [diffSeq, setDiffSeq] = useState(0);
  useEffect(() => {
    if (!diffRepo) return;
    let cancelled = false;
    setDiffData(null);
    setDiffError(null);
    (async () => {
      try {
        const d = useMock() ? loadRepoDiff(diffRepo) : await fetchRepoDiff(diffRepo);
        if (cancelled) return;
        setDiffData({
          statusShort: d.status_short,
          statusTruncated: d.status_truncated,
          diffStat: d.diff_stat,
          diff: d.diff,
          truncated: d.truncated,
          files: d.files,
          filesTruncated: d.files_truncated,
        });
      } catch (err) {
        if (!cancelled) setDiffError(err instanceof Error ? err.message : String(err));
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [diffRepo, diffSeq]);

  // Per-repo git action for the dirty-repos strip (#937): the row's
  // repo rides the request, so the global picker never moves first.
  // Refreshes the header snapshot so every strip row re-reads.
  async function onRepoActionFor(
    name: string,
    action: RepoAction,
  ): Promise<RepoActionResponse> {
    const r = await repoAction(name, action);
    try {
      const live = await fetchRepos();
      if (live.repos.length > 0) setRepos(live.repos);
    } catch {
      // Strip keeps its prior rows; the row shows the result.
    }
    return r;
  }

  // Open in Chat from the strip (#937): the one strip action that
  // navigates — it selects the row's repo and opens Chat there.
  function openRepoInChat(name: string) {
    setRepo(name);
    setChatSeed(null);
    setTab('chat');
  }

  // One-click git action from the diff modal (#927): run it, then
  // refresh the modal payload and the header dirty pill.
  async function onRepoAction(action: RepoAction): Promise<RepoActionResponse> {
    if (!diffRepo) throw new Error('no repo selected');
    const r = await repoAction(diffRepo, action);
    setDiffSeq((n) => n + 1);
    try {
      const live = await fetchRepos();
      if (live.repos.length > 0) setRepos(live.repos);
    } catch {
      // Pill keeps its prior state; the modal shows the result.
    }
    return r;
  }

  // Stats drawer fetch (issue #928): rows always derive from the
  // header health snapshot (the History banner's store) with live
  // stats overlaid; a stats failure degrades to health rows with a
  // note instead of blanking the drawer on a 404. Refreshes on
  // open + manual refresh (statsSeq) + health arrival, never a
  // ticker — point-in-time CPU/RAM per the issue.
  useEffect(() => {
    if (!statsOpen) return;
    let cancelled = false;
    setStatsLoading(true);
    setStatsError(null);
    setStatsDegraded(null);
    const base = statsRowsFromHealth(health);
    (async () => {
      try {
        const s = useMock() ? loadContainerStats() : await fetchContainerStats();
        if (cancelled) return;
        setStatsRows(mergeStatsRows(base, s.containers));
      } catch (err) {
        if (cancelled) return;
        if (base.length > 0) {
          setStatsRows(base);
          setStatsDegraded(
            `Live CPU/RAM unavailable: ${err instanceof Error ? err.message : String(err)}`,
          );
        } else {
          setStatsError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (!cancelled) setStatsLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [statsOpen, statsSeq, health]);

  // Agent control poll while the Browser tab is live. Point-in-time
  // status, not a stream: tab open + 2s cadence only.
  useEffect(() => {
    if (tab !== 'browser') return;
    let cancelled = false;
    setBrowserError(null);
    const applyState = (status: AgentBrowserStatus) => {
      if (cancelled) return;
      setAgentBrowser(status);
      setBrowserError(null);
    };
    const failState = (err: unknown) => {
      if (!cancelled) setBrowserError(err instanceof Error ? err.message : String(err));
    };
    if (useMock()) {
      setAgentBrowser({
        state: 'IDLE',
        active_issue: null,
        current_step: '',
        requires_dom_refresh: false,
        updated_at: 0,
        handoff_reason: null,
        handoff_url: null,
        handoff_requested_at: null,
      });
      return () => {
        cancelled = true;
      };
    }
    void fetchAgentBrowserState().then(applyState, failState);
    const stopPoll = startAuthedInterval(() => {
      void fetchAgentBrowserState().then(applyState, failState);
    }, BROWSER_POLL_MS);
    return () => {
      cancelled = true;
      stopPoll();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  async function onResumeBrowser(): Promise<void> {
    setBrowserError(null);
    try {
      setAgentBrowser(await resumeAgentBrowser());
    } catch (err) {
      setBrowserError(err instanceof Error ? err.message : String(err));
    }
  }

  // Human hands back after an agent-initiated handoff (#1097): clear
  // the wait and resume with a DOM re-snapshot (post-handoff state).
  async function onHandBackBrowser(): Promise<void> {
    setBrowserError(null);
    try {
      setAgentBrowser(await resolveHandoff());
    } catch (err) {
      setBrowserError(err instanceof Error ? err.message : String(err));
    }
  }

  async function onRestartContainer(action: string) {
    // Same engine path + confirm text as DangerZone restarts; the
    // drawer only offers actions with a DangerZone entry.
    setRestartError(null);
    try {
      await startJobRun(action, repo, true);
      setRestartRequested(action);
    } catch (err) {
      setRestartError(err instanceof Error ? err.message : String(err));
    }
  }

  async function onRestartServiceContainer(service: string) {
    // Plain compose restart for services without an engine action.
    setRestartError(null);
    try {
      await restartContainer(service);
      setServiceRestarted(service);
    } catch (err) {
      setRestartError(err instanceof Error ? err.message : String(err));
    }
  }

  // One restart entry per service: the engine action where one
  // exists (buttons/code-server), else the plain system restart.
  function restartForService(service: string) {
    const action = restartActionFor(service);
    if (action) void onRestartContainer(action);
    else void onRestartServiceContainer(service);
  }

  function closeStats() {
    setStatsOpen(false);
    setRestartRequested(null);
    setServiceRestarted(null);
    setRestartError(null);
    setStatsDegraded(null);
    setLogService(null);
  }

  // Status pill / container pill entry: opens the drawer, focusing
  // the log slide-over on the pill's container when one was given.
  function openStats(service?: string) {
    setLogService(service || null);
    setStatsOpen(true);
  }

  // Container pill History action (issue #931): the History tab
  // owns the chronological feed, so the pill navigates there with
  // the feed pre-filtered to the pill's service.
  function openHistoryFilter(service: string) {
    setHistoryFilter((r) => ({ query: service, facet: 'all', nonce: (r?.nonce ?? 0) + 1 }));
    openTab('history');
  }

  // Prefetch repo metrics on select (issue #897): fire-and-forget
  // into the view cache so the Chat strip renders instantly with
  // zero taps and zero model turns. Skipped for the rollup pseudo
  // repo (Chat never mounts there — RollupGate).
  useEffect(() => {
    if (useMock() || isRollupRepo(repo)) return;
    void warmRepoMetrics(repo);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo]);

  // Live nav badges + background precache (issue #936, review
  // F1 on #954): every counter derives from the same payload its
  // destination renders. Boot + repo switch run a precache plus an
  // immediate refresh; a 60s poll, a tab-visible refresh, and a
  // refresh on any API failure keep the pills live afterwards —
  // single-flight, sharing the view cache, so each tick costs one
  // request per endpoint. Null means not loaded yet — the pill
  // stays hidden instead of flashing a wrong zero, and a failed
  // refresh keeps the last good counts.
  const [badgeCounts, setBadgeCounts] = useState<NavBadgeCounts>(EMPTY_BADGE_COUNTS);
  const rollup = isRollupRepo(repo);
  const chatRepo = rollup
    ? (lastChatRepo ?? repos.find((r) => !isRollupRepo(r.name))?.name ?? null)
    : repo;
  useEffect(() => {
    if (useMock()) {
      const feed = loadInbox();
      const jobs = loadJobs().jobs;
      const history = loadHistory();
      setBadgeCounts({
        now: nowBadgeCount(feed),
        review: reviewBadgeCount(loadPrs()),
        history: historyErrorCount(history.jobs, history.entries, repo),
        jobs: jobsActiveCount(jobs),
      });
      return;
    }
    let cancelled = false;
    const refresh = singleFlight(async () => {
      const rollup = isRollupRepo(repo);
      const [inboxRes, prsRes, jobsRes, ledgerRes] = await Promise.allSettled([
        fetchInbox(ALL_REPOS),
        rollup ? Promise.resolve(null) : fetchPrs(repo),
        fetchJobs(),
        fetchLedger('all', 100),
      ]);
      if (cancelled) return;
      setBadgeCounts((prev) => ({
        now: inboxRes.status === 'fulfilled' && inboxRes.value
          ? nowBadgeCount(inboxRes.value)
          : prev.now,
        review: prsRes.status === 'fulfilled'
          ? (prsRes.value ? reviewBadgeCount(prsRes.value.prs) : null)
          : prev.review,
        history: jobsRes.status === 'fulfilled' && ledgerRes.status === 'fulfilled'
          ? historyErrorCount(jobsRes.value.jobs, ledgerRes.value.entries, repo)
          : prev.history,
        jobs: jobsRes.status === 'fulfilled' ? jobsActiveCount(jobsRes.value.jobs) : prev.jobs,
      }));
    });
    void prefetchTabPayloads(repo);
    refresh();
    // Hidden tabs skip the poll: Now's feed reads every repo from GitHub.
    const stopPoll = startAuthedInterval(() => {
      if (!document.hidden) refresh();
    }, HEALTH_POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    document.addEventListener('visibilitychange', onVisible);
    const unsubscribe = subscribeApiFailures(refresh);
    return () => {
      cancelled = true;
      stopPoll();
      document.removeEventListener('visibilitychange', onVisible);
      unsubscribe();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo]);

  // Keep-alive tabs (issue #897): History mounts on
  // first visit and stays mounted hidden afterwards, so warm
  // switches render with zero remount and zero network. Now keeps
  // remounting (its section resets to the inbox on return); Chat
  // keeps remounting (#573 persistence restores the conversation).
  // Briefing lives in the triage drawer since D5, which mounts
  // its section fresh per visit.
  const [seenTabs, setSeenTabs] = useState<Set<string>>(() => new Set(['now']));
  useEffect(() => {
    setSeenTabs((prev) => (prev.has(tab) ? prev : new Set(prev).add(tab)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  const selectedRepo = repos.find((r) => r.name === repo) ?? null;
  const diffBranch = diffRepo ? (repos.find((r) => r.name === diffRepo)?.branch ?? '') : '';
  const logRow = logService ? (statsRows.find((r) => r.service === logService) ?? null) : null;
  const logUsage = logRow
    ? `${logRow.state} · ${(logRow.status ?? '').trim() || 'uptime unknown'} · CPU ${logRow.cpu_pct === null ? '—' : `${logRow.cpu_pct}%`} · RAM ${logRow.mem_used && logRow.mem_limit ? `${logRow.mem_used} / ${logRow.mem_limit}` : '—'}`
    : '';
  const logEngineAction = logService ? restartActionFor(logService) : null;
  const logRestartNote = !logService
    ? null
    : logEngineAction && restartRequested === logEngineAction
      ? 'restart requested: watch Jobs for the run.'
      : serviceRestarted === logService
        ? 'restart requested: the container is restarting.'
        : null;

  return (
    <div className="layout">
      <a
        href="#main-content"
        className="skip-link"
        onClick={() => {
          const main = mainRef.current;
          const header = topbarRef.current;
          if (!main || !header) return;
          // Measure on activation: wrapping and text zoom change the sticky bar's height.
          main.style.scrollMarginTop = window.getComputedStyle(header).position === 'sticky'
            ? `${header.getBoundingClientRect().height + 12}px`
            : '0px';
        }}
      >Skip to content</a>
      <header ref={topbarRef} className="topbar" data-testid="topbar">
        <div className="topbar-group">
          <RepoPicker repos={repos} value={repo} onChange={setRepo} />
          {selectedRepo && !selectedRepo.clean && (
            <button
              type="button"
              className="repo-chip"
              data-testid="repo-diff-chip"
              onClick={() => setDiffRepo(repo)}
            >
              dirty · view diff
            </button>
          )}
          <button
            type="button"
            className="repo-chip stack-status-chip"
            data-testid="stack-status"
            aria-expanded={statsOpen}
            onClick={() => (statsOpen ? closeStats() : openStats())}
          >
            {healthSummary(health)}
          </button>
        </div>
        <div className="topbar-group topbar-tools">
          <button type="button" data-testid="report-bug-header" onClick={reportBugNow}>
            Report a bug
          </button>
          <button
            type="button"
            data-testid="palette-open"
            title="Open command palette (Ctrl+K)"
            onClick={() => setPaletteOpen(true)}
          >
            Commands
          </button>
          <a data-testid="tool-terminal" href={`${stackBase()}/`}>
            Terminal
          </a>
          <a data-testid="tool-code" href={`${stackBase()}/code`}>
            Code
          </a>
        </div>
        <nav className="topnav" aria-label="Views">
          {NAV_ENTRIES.map((t) => (
            <ShellNavButton
              key={t.id}
              entry={t}
              pressed={navPressed(tab, triageOpen ? triageSection : null, t)}
              badge={navBadge(t.id, badgeCounts)}
              onGo={() => goNav(t)}
            />
          ))}
        </nav>
      </header>
      <main ref={mainRef} id="main-content" tabIndex={-1}>
        <h1 className="sr-only">Buttons operator console</h1>
        <SyncBanner />
        <SessionBanner />
        {newBuild && (
          <section data-testid="new-build" role="status" className="sync-banner">
            <span>A newer version of Buttons is ready. Send or copy anything you&apos;re typing first.</span>{' '}
            <button type="button" onClick={() => window.location.reload()}>
              Reload
            </button>
          </section>
        )}
        <CommandPalette
          open={paletteOpen}
          commands={commands}
          onClose={() => setPaletteOpen(false)}
          onRun={runCommand}
        />
        {diffRepo && (
          <RepoDiffModal
            repo={diffRepo}
            branch={diffBranch}
            data={diffData}
            error={diffError}
            onAction={(action) => onRepoAction(action)}
            onAskAgent={askAgent}
            onClose={() => setDiffRepo(null)}
          />
        )}
        {statsOpen && (
          <ContainerDrawer
            rows={statsRows}
            loading={statsLoading}
            error={statsError}
            degraded={statsDegraded}
            restartRequested={restartRequested}
            restartError={restartError}
            serviceRestarted={serviceRestarted}
            diskSummary={health?.disk.summary ?? null}
            memSummary={health?.memory.summary ?? null}
            onRestart={(action) => void onRestartContainer(action)}
            onRestartService={(service) => void onRestartServiceContainer(service)}
            onOpenLogs={(service) => setLogService(service)}
            onFilterHistory={openHistoryFilter}
            onRefresh={() => setStatsSeq((n) => n + 1)}
            onClose={closeStats}
          />
        )}
        {triageOpen && triageSection !== null && (
          <TriageDrawer
            open
            historyErrors={badgeCounts.history}
            section={triageSection}
            onSectionChange={setTriageSection}
            onClose={() => {
              setTriageOpen(false);
              // Chat stays mounted under the drawer: closing returns
              // to it; other views keep the return-to-Now behavior.
              setTab((t) => (t === 'chat' ? 'chat' : 'now'));
            }}
            repo={repo}
            repoNames={repoNames}
            onPickRepo={setRepo}
            defaultBranch={repos.find((r) => r.name === repo)?.branch}
            onAskAgent={(seed) => askAgent(seed)}
            onOpenChat={() => {
              setTriageOpen(false);
              setTab('chat');
            }}
            createRequest={createRequest}
            pendingTdCommand={pendingTd}
            onPendingTdHandled={() => setPendingTd(null)}
            onOpenHistory={() => {
              setTriageOpen(false);
              setTab('history');
            }}
            reloadRequest={briefingReloadRequest}
          />
        )}
        {seenTabs.has('browser') && (
          <div hidden={triageOpen || tab !== 'browser'} data-testid="keepalive-browser">
            <BrowserView
              browserState={agentBrowser?.state ?? 'IDLE'}
              currentStep={agentBrowser?.current_step || null}
              handoffReason={agentBrowser?.handoff_reason ?? null}
              handoffUrl={agentBrowser?.handoff_url ?? null}
              iframeSrc={`${stackBase()}/cdp-stream/`}
              error={browserError}
              onResume={() => void onResumeBrowser()}
              onHandBack={() => void onHandBackBrowser()}
            />
          </div>
        )}
        {statsOpen && logService && (
          <ContainerLogsDrawer
            service={logService}
            name={logRow?.name ?? logService}
            usage={logUsage}
            canRestart={logEngineAction !== null || serviceRestartable(logService)}
            restartConfirm={
              logEngineAction ? dangerEntryFor(logEngineAction)?.confirm : undefined
            }
            restartNote={logRestartNote}
            restartError={restartError}
            onRestart={restartForService}
            onClose={() => setLogService(null)}
          />
        )}
        <ShortcutHint />
        {!triageOpen && tab === 'now' && (
          <NowView
            repo={repo}
            repos={repos}
            health={health}
            reportContext={`${isRollupRepo(repo) ? 'All repos' : `Repo ${repo}`} · ${healthSummary(health)}`}
            onAskAgent={askAgent}
            composer={
              <NowComposer
                prompt={nowPrompt}
                onChange={setNowPrompt}
                focusRequest={nowFocusRequest}
                blockedReason={
                  isRollupRepo(repo) && !composerRepo ? 'Choose a repository before sending.' : null
                }
                repoChoices={isRollupRepo(repo) ? repoNames : null}
                chosenRepo={composerRepo}
                onChooseRepo={setComposerRepo}
                onSend={() => {
                  if (isRollupRepo(repo)) pickRepo(composerRepo);
                  setChatSeed(nowPrompt.trim());
                  setSendChatSeed(true);
                  setNowPrompt('');
                  setTab('chat');
                }}
              />
            }
            onOpenTab={(t, forRepo) => {
              pickRepo(forRepo);
              // Briefing is a drawer section now (D5): the attention
              // rows' briefing hop lands in the triage drawer.
              if (t === 'briefing') {
                setTriageOpen(true);
                setTriageSection('briefing');
              } else {
                setTab(t);
              }
            }}
            onOpenHistoryQuery={(q) => {
              setHistoryQueryRequest((r) => ({ query: q, nonce: (r?.nonce ?? 0) + 1 }));
              setTab('history');
            }}
            reportRequest={reportRequest}
            onReportHandled={() => setReportRequest(0)}
            onOpenSection={(s, forRepo) => {
              pickRepo(forRepo);
              setTriageOpen(true);
              setTriageSection(s);
            }}
            onOpenStats={openStats}
            onViewDiff={(name) => setDiffRepo(name)}
            onRepoAction={(name, action) => onRepoActionFor(name, action)}
            onOpenChat={openRepoInChat}
            onFilterHistory={openHistoryFilter}
          />
        )}
        {/* Chat stays mounted while the triage drawer is open over it, so the
            stream, draft prompt and scroll position survive. */}
        {tab === 'chat' &&
        (chatRepo ? (
          <>
            {rollup && (
              <p className="row-meta" role="status" data-testid="chat-rollup-banner">
                All repos: Chat stays on {chatRepo} so your draft and history are kept. Pick a
                repo above to send.
              </p>
            )}
            <ChatView
              // One conversation per repo: a new repo starts its own view.
              key={chatRepo}
              repo={chatRepo}
              seed={chatSeed}
              sendSeed={sendChatSeed}
              onSeedUsed={() => {
                setChatSeed(null);
                setSendChatSeed(false);
              }}
              onOpenDiff={() => setDiffRepo(chatRepo)}
              statusStrip={{
                state: stripHealthState(health),
                label: healthSummary(health),
                attentionCount: badgeCounts.now,
                openPrCount: badgeCounts.review,
                onOpenTriage: () => {
                  setTriageOpen(true);
                  setTriageSection((s) => s ?? 'review');
                },
              }}
            />
          </>
        ) : (
          <RollupGate view="Chat" repos={repoNames} onPick={setRepo} />
          ))}
        {!triageOpen && tab === 'history' && isRollupRepo(repo) && (
          <RollupGate view="History" repos={repoNames} onPick={setRepo} />
        )}
        {seenTabs.has('history') && !isRollupRepo(repo) && (
          <div hidden={triageOpen || tab !== 'history'} data-testid="keepalive-history">
            <HistoryView
              repo={repo}
              active={!triageOpen && tab === 'history'}
              queryRequest={historyQueryRequest}
              filterRequest={historyFilter}
            />
          </div>
        )}
        <ShortcutCheatsheet open={helpOpen} onClose={() => setHelpOpen(false)} />
      </main>
    </div>
  );
}
