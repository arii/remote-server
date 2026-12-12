import { useState } from 'react';
import { fetchVerifyCommand } from '../apiClient';
import type { RepairVerifyPreview } from '../apiClient';
import { tdBlockReason } from './jobsUtils';
import type { PrRefState } from './jobsUtils';

export interface TdCommand {
  slug: string;
  label: string;
  desc: string;
  needsPr: boolean;
  build: (pr: string) => string;
}

const TD_COMMANDS: TdCommand[] = [
  // fix-ci was the first entry until #428 retired it: `td agent
  // fix-ci --execute` dispatches to a dead backend.
  {
    slug: 'read-reviews',
    label: 'Read PR reviews',
    desc: 'Review verdicts and threads for the PR.',
    needsPr: true,
    build: (pr) => `python3 -m dev_tools.maintenance list-pr-reviews --pr ${pr}`,
  },
  {
    slug: 'read-comments',
    label: 'Read PR comments',
    desc: 'All comments on the PR.',
    needsPr: true,
    build: (pr) => `python3 -m dev_tools.maintenance list-pr-comments --pr ${pr}`,
  },
  {
    slug: 'resolve-conflicts',
    label: 'Resolve conflicts',
    desc: 'Attempts merge-conflict resolution on the PR.',
    needsPr: true,
    build: (pr) => `python3 -m dev_tools.maintenance resolve-conflicts --pr ${pr}`,
  },
  // #1016: doctor/preflight demoted out of the Jobs whole-repo grid —
  // they live on in the command palette (run-doctor/run-preflight) and
  // the td CLI. No whole-repo entries remain, so the group below is gone.
  {
    slug: 'audit-pr',
    label: 'Audit PR',
    desc: 'Headless PR audit: context plus findings. Never submits.',
    needsPr: true,
    build: (pr) => `python3 -m dev_tools.maintenance audit-pr --pr ${pr} --fetch --audit`,
  },
  {
    slug: 'ai-review',
    label: 'AI review',
    desc: 'Quick heuristic review pass.',
    needsPr: true,
    build: (pr) => `python3 -m dev_tools.maintenance review-pr ${pr}`,
  },
];

export default function TdCommands({
  pr,
  onPrChange,
  prStateCurrent,
  prOk,
  conflictBlock,
  onDispatch,
  repo,
}: {
  pr: string;
  onPrChange: (value: string) => void;
  prStateCurrent: PrRefState | null;
  prOk: boolean;
  conflictBlock: string | null;
  onDispatch: (cmd: TdCommand) => void;
  repo?: string;
}) {
  const [issue, setIssue] = useState('');
  const [verdict, setVerdict] = useState<RepairVerifyPreview | null>(null);
  const [verr, setVerr] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const issueReady = issue.trim() !== '' && !checking;

  async function onValidateIssue() {
    const target = issue.trim();
    if (target === '' || checking) return;
    setChecking(true);
    setVerr(null);
    try {
      setVerdict(await fetchVerifyCommand(target, repo));
    } catch (e) {
      setVerdict(null);
      setVerr(e instanceof Error ? e.message : 'Validate failed');
    } finally {
      setChecking(false);
    }
  }

  return (
    <section aria-label="Agent commands">
      <h3>Agent commands</h3>
      <div className="cmd-group" data-testid="td-issue-group">
        <p className="row-meta">For an issue</p>
        <div className="actions">
          <label className="row-meta" htmlFor="td-issue">
            Issue number{' '}
            <input
              id="td-issue"
              data-testid="td-issue"
              inputMode="numeric"
              value={issue}
              onChange={(e) => setIssue(e.target.value)}
              placeholder="Issue number"
            />
          </label>
        </div>
        <div className="actions">
          <button
            type="button"
            data-testid="dispatch-td-validate-issue"
            title="Preview the allowlisted verification command for the issue. Read-only; nothing executes."
            disabled={!issueReady}
            onClick={() => void onValidateIssue()}
          >
            {checking ? 'Validating…' : 'Validate issue'}
          </button>
          {!issue.trim() && <span className="row-meta">Enter an issue number to validate.</span>}
        </div>
        {verdict && (
          <p className="row-meta" data-testid="td-verify-verdict">
            {verdict.allowlisted
              ? `Allowlisted: yes — ${verdict.command}`
              : `Allowlisted: no — ${verdict.error || verdict.command || 'verification command rejected'}`}
          </p>
        )}
        {verr && (
          <p className="row-meta" data-testid="td-verify-error">
            {verr}
          </p>
        )}
      </div>
      <div className="cmd-group" data-testid="td-pr-group">
        <p className="row-meta">For a PR</p>
        <div className="actions">
          <label className="row-meta" htmlFor="td-pr">
            PR number{' '}
            <input
              id="td-pr"
              data-testid="td-pr"
              inputMode="numeric"
              value={pr}
              onChange={(e) => onPrChange(e.target.value)}
              placeholder="PR number"
            />
          </label>
        </div>
        {prStateCurrent && (
          <p className="row-meta" data-testid="td-pr-state">
            PR #{prStateCurrent.n}: CI {prStateCurrent.ci} ·{' '}
            {prStateCurrent.conflicted ? 'conflicted' : 'clean'}
          </p>
        )}
        <div className="actions">
          {!prOk && <span className="row-meta">Enter a valid PR number to run a PR command.</span>}
          {TD_COMMANDS.filter((c) => c.needsPr).map((c) => (
            <button
              key={c.slug}
              type="button"
              data-testid={`dispatch-td-${c.slug}`}
              title={c.desc}
              disabled={!prOk || tdBlockReason(c.slug, prStateCurrent) !== null}
              onClick={() => onDispatch(c)}
            >
              {c.label}
            </button>
          ))}
        </div>
        {conflictBlock && (
          <p className="row-meta" data-testid="td-change-block">
            {conflictBlock}
          </p>
        )}
      </div>
    </section>
  );
}
