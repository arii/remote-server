// TriageDrawer (D5): the Review, Jobs and Briefing surfaces live
// behind the nav and the StatusStrip tap instead of owning parallel tabs. One section
// mounted at a time — Review and Jobs each bind window triage keys,
// so mounting both would double-bind j/k/Enter.
import { useState, type ReactNode } from 'react';
import ReviewView from './ReviewView';
import JobsView from './JobsView';
import BriefingView from './BriefingView';
import LedgerTriageView from './LedgerTriageView';
import { isRollupRepo } from '../components/RepoPicker';
import { RollupGate } from '../components/RollupGate';
import Dialog from '../components/Dialog';

export type TriageSection = 'review' | 'jobs' | 'briefing' | 'ledger';

// The drawer covers the page header, so it carries its own tabs:
// without them the only way to another section was Close first.
const TRIAGE_TABS: Array<{ id: TriageSection; label: string }> = [
  { id: 'review', label: 'Review' },
  { id: 'jobs', label: 'Jobs' },
  { id: 'briefing', label: 'Briefing' },
  { id: 'ledger', label: 'Ledger triage' },
];

interface TriageDrawerProps {
  open: boolean;
  section: TriageSection;
  onSectionChange: (section: TriageSection) => void;
  onClose: () => void;
  repo: string;
  // For the All repos gate: one tap opens the section on a repo.
  repoNames?: string[];
  onPickRepo?: (name: string) => void;
  defaultBranch?: string;
  historyErrors?: number | null;
  onAskAgent: (seed: string) => void;
  onOpenChat: () => void;
  // New-issue form request (threaded through to ReviewView).
  createRequest?: number;
  // Palette-dispatched td command (#1057): handed to the Jobs view
  // so it launches through the same progress/notice path as the
  // Jobs buttons.
  pendingTdCommand?: { command: string; nonce: number } | null;
  onPendingTdHandled?: (nonce: number) => void;
  // Briefing section plumbing: the digest hops to History, the
  // pipeline pills hop to the drawer's Review section (#902), and
  // a palette nonce bumps the re-fetch while the section is open.
  onOpenHistory: () => void;
  reloadRequest?: number;
}

export default function TriageDrawer({
  open,
  section,
  onSectionChange,
  onClose,
  repo,
  repoNames = [],
  onPickRepo,
  defaultBranch,
  historyErrors,
  onAskAgent,
  onOpenChat,
  createRequest = 0,
  pendingTdCommand = null,
  onPendingTdHandled,
  onOpenHistory,
  reloadRequest = 0,
}: TriageDrawerProps): ReactNode {
  // Last Review row selection, surviving section switches so Jobs
  // can prefill its PR field from row context. Drawer-local: the
  // selection belongs to the drawer visit, not the app session.
  const [lastPr, setLastPr] = useState<number | null>(null);
  if (!open) return null;
  return (
    // Modal Dialog over the current view: Escape, backdrop tap, focus
    // containment, scroll lock and focus return to the status strip
    // (the Chat trigger) come from the shared wrapper. The view
    // underneath stays mounted.
    <Dialog
      open
      onClose={onClose}
      label="Triage"
      testId="triage-drawer"
      className="triage-drawer"
      returnFocusTo='[data-testid="status-strip"]'
    >
      <div className="triage-head">
        <span className="triage-repo" data-testid="triage-repo">
          {isRollupRepo(repo) ? 'All repos' : repo}
        </span>
        <nav className="triage-tabs" aria-label="Triage sections">
          {TRIAGE_TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              data-testid={`triage-tab-${t.id}`}
              aria-pressed={section === t.id}
              onClick={() => onSectionChange(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
        <button type="button" data-testid="triage-close" onClick={onClose}>
          Close
        </button>
      </div>
      {section === 'review' && (
        isRollupRepo(repo) ? (
          <RollupGate view="Review" repos={repoNames} onPick={onPickRepo} />
        ) : (
          <ReviewView
            repo={repo}
            defaultBranch={defaultBranch}
            onAskAgent={onAskAgent}
            onSelectPr={setLastPr}
            createRequest={createRequest}
          />
        )
      )}
      {section === 'jobs' && (
        isRollupRepo(repo) ? (
          <RollupGate view="Jobs" repos={repoNames} onPick={onPickRepo} />
        ) : (
          <JobsView
            repo={repo}
            defaultBranch={defaultBranch}
            historyErrors={historyErrors}
            onAskAgent={onAskAgent}
            initialPr={lastPr}
            onOpenChat={onOpenChat}
            pendingTdCommand={pendingTdCommand}
            onPendingTdHandled={onPendingTdHandled}
          />
        )
      )}
      {section === 'ledger' && <LedgerTriageView />}
      {section === 'briefing' && (
        isRollupRepo(repo) ? (
          <RollupGate view="Briefing" repos={repoNames} onPick={onPickRepo} />
        ) : (
          <BriefingView
            repo={repo}
            onAskAgent={onAskAgent}
            onOpenHistory={onOpenHistory}
            // Pipeline-pill fallback (#902): pills without a backend
            // URL hop to this drawer's Review section.
            onOpenReview={() => onSectionChange('review')}
            reloadRequest={reloadRequest}
            active={open}
          />
        )
      )}
    </Dialog>
  );
}
