export interface RepoInfo {
  name: string;
  full: string;
  branch: string;
  clean: boolean;
  // Workspace lag overview (#937): optional on older payloads and
  // fixtures; missing reads as 0 / unknown.
  ahead?: number;
  behind?: number;
  status_count?: number;
  // Tool-runtime clutter filtered out of clean/status_count (#1386);
  // optional on older payloads.
  ignored_status_count?: number;
}

export interface ReposResponse {
  repos: RepoInfo[];
}

export interface PrRow {
  number: number;
  title: string;
  author: string;
  branch: string;
  isDraft: boolean;
  ciStatus: string;
  ciLabel: string;
  reviewDecision: string;
  mergeable: string;
  url: string;
  // #848: false when GitHub reports no review decision, meaning no
  // required-review rule is in play — the merge gate must not demand
  // an approval then. Missing (older payloads, fixtures) means strict.
  reviewRequired?: boolean;
  // #938: diff size + 2-line risk summary from the backend list.
  // Optional so older payloads/fixtures still render (the card
  // falls back to the client mirror of the same heuristic).
  additions?: number;
  deletions?: number;
  changedFiles?: number;
  riskSummary?: string;
  riskLevel?: 'low' | 'medium' | 'high' | string;
}

export interface PrListResponse {
  repo: string;
  prs: PrRow[];
  // #848: login gh acts as; VIEWER_UNKNOWN when the backend could
  // not determine it (gh outage/auth failure) — Approve stays
  // disabled then, endpoint 400 is backstop.
  viewer?: string;
}

interface PrFileStat {
  path: string;
  additions: number;
  deletions: number;
  changes: number;
}

interface AiPrompt {
  id: string;
  label: string;
  prompt: string;
}

export interface PrDetailsResponse {
  repo: string;
  number: number;
  title: string;
  branch: string;
  base: string;
  ci: string;
  failing: string[];
  merge: string;
  conflicted: boolean;
  draft: boolean;
  url: string;
  files: PrFileStat[];
  stats: { total_files: number; additions: number; deletions: number };
  ai_prompts: AiPrompt[];
  // #938: 2-line risk summary for the details pane (snake to match
  // ai_prompts); optional for older backends/fixtures.
  risk_summary?: string;
  risk_level?: string;
}

export interface IssueRow {
  number: number;
  title: string;
  repo?: string;
  state?: string;
  assignees?: Array<{ login: string } | string>;
  labels?: Array<{ name: string } | string>;
  updatedAt?: string;
  url?: string;
  body?: string;
}

export interface IssueListResponse {
  repo: string;
  issues: IssueRow[];
}

export interface IssueDraftResponse {
  ok: boolean;
  title: string;
  body: string;
}

export interface DeferredRow {
  kind: 'pr' | 'issue';
  number: number;
  deferred_at?: number;
}

export interface DeferredListResponse {
  deferred: DeferredRow[];
}

// Merge relevance, mirroring the server gates (td evaluate_pr_merge_readiness
// for batch merge; pulls._pr_action for single merge). Buttons stay enabled
// when state is unknown — these gate only on known-bad state, fail open.
// Sync guard (#553): mergeReadiness.fixtures.json pins this predicate to the
// backend port (inbox.merge_block_reason) via exact-equality tests on both
// sides — update the table with any semantic change.
export function mergeBlockReason(p: PrRow): string | null {
  if (p.isDraft) return 'is a draft';
  // #848: only demand an approval the target repo actually requires.
  // A missing reviewRequired (fixtures, older payloads) stays strict
  // so the #553 cross-language pin still holds; false with no
  // negative review signal fails open. An explicit CHANGES_REQUESTED
  // — or GitHub's own REVIEW_REQUIRED — still blocks either way.
  const reviewRequired = p.reviewRequired ?? true;
  if (p.reviewDecision !== 'APPROVED') {
    if (reviewRequired) return `review is ${p.reviewDecision || 'unapproved'}`;
    if (p.reviewDecision === 'CHANGES_REQUESTED' || p.reviewDecision === 'REVIEW_REQUIRED') {
      return `review is ${p.reviewDecision}`;
    }
  }
  if (!ciAllowsMerge(p.ciStatus)) return `CI is ${p.ciStatus || 'unknown'}`;
  if (p.mergeable !== 'MERGEABLE') return `merge state is ${p.mergeable || 'unknown'}`;
  return null;
}

// Approve relevance, decided per merge-block reason (#616):
// drafts stay disabled (approving unfinished work is premature);
// an already-approved PR stays disabled (no duplicate-approval
// noise). The CI and merge-state reasons do NOT apply — a review
// is valid whatever the checks say. Request-changes is never
// row-disabled: any open PR, draft or not, can take feedback.
// #848: the console user cannot approve their own PR (GitHub rejects
// with "Can not approve your own pull request"). The backend reports
// its gh login as PrListResponse.viewer; a matching author means the
// Approve tap would fail, so the chip disables with the reason inline.
// Fail-closed: when the backend cannot determine the login it sends
// VIEWER_UNKNOWN (never "") — unknown is not "not yours", so Approve
// stays disabled instead of letting a gh outage lift the block.
export const VIEWER_UNKNOWN = 'unknown';

export function isViewerUnknown(viewer?: string): boolean {
  return typeof viewer === 'string' && viewer.toLowerCase() === VIEWER_UNKNOWN;
}

export function isOwnPr(p: PrRow, viewer?: string): boolean {
  if (!viewer || !p.author) return false;
  return p.author.toLowerCase() === viewer.toLowerCase();
}

export function approveBlockReason(p: PrRow, viewer?: string): string | null {
  if (p.isDraft) return 'is a draft';
  if (p.reviewDecision === 'APPROVED') return 'already approved';
  if (isViewerUnknown(viewer)) return 'viewer unknown — cannot rule out self-approval';
  if (isOwnPr(p, viewer)) return 'you authored this PR — GitHub forbids self-approval';
  return null;
}

// Dependabot detection (#932): the author login carries the bot
// marker ('dependabot[bot]' or bare 'dependabot').
export function isDependabotPr(p: PrRow): boolean {
  return (p.author ?? '').toLowerCase().includes('dependabot');
}

// Compound Approve & Merge eligibility (#932): CI green, mergeable,
// and the ONLY remaining blocker is a missing approval (blank or
// REVIEW_REQUIRED — never CHANGES_REQUESTED). Own PRs stay out
// (GitHub forbids self-approval); already-approved rows just Merge.
export function approveMergeEligible(p: PrRow, viewer?: string): boolean {
  const decision = p.reviewDecision ?? '';
  if (p.isDraft || decision === 'APPROVED') return false;
  if (decision !== '' && decision !== 'REVIEW_REQUIRED') return false;
  if (!ciAllowsMerge(p.ciStatus) || p.mergeable !== 'MERGEABLE') return false;
  if (approveBlockReason(p, viewer) !== null) return false;
  return mergeBlockReason(p) !== null;
}

// A repo with no CI has nothing to wait for: "no checks" does not
// hold a merge back. GitHub's merge state still has to be clean.
// release-please opens its pull requests from branches named like this.
// Merging one cuts a release, so the confirm says so.
export function mergeConfirm(branch: string): string {
  return branch.startsWith('release-please--')
    ? 'Release PR: merging it publishes a new version. This cannot be undone.'
    : 'This cannot be undone.';
}

function ciAllowsMerge(ci: string | null | undefined): boolean {
  return ci === 'passing' || ci === 'no checks';
}

export function detailsMergeBlockReason(d: PrDetailsResponse): string | null {
  if (!ciAllowsMerge(d.ci) || d.merge !== 'clean') {
    return `Not mergeable: CI ${d.ci}, merge ${d.merge}.`;
  }
  return null;
}
