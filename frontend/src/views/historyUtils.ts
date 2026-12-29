import type { JobRecord, LedgerEntry } from '../apiTypes';

// Plain-language summarizer. Never surfaces raw stderr/log lines: known
// noisy patterns map to short human sentences; anything else falls back
// to a generic, non-technical label plus the kind.
const RULES: Array<[RegExp, string]> = [
  [/fast-?forward/i, 'Pull could not fast-forward: the remote has new commits'],
  [/fetch.?first|non-fast/i, 'Push was rejected: the remote has new commits'],
  [/connection refused|econnrefused|network unreachable|timeout/i, 'Network request failed: the service could not be reached'],
  [/playwright|chromium executable missing|browser.*crash/i, 'Automated browser test could not start: browser is missing or crashed'],
  [/annotation|check-run/i, 'Automated check reported a failure'],
  [/conflict/i, 'Changes conflict: manual review is needed'],
  [/permission|forbidden|unauthorized|401|403/i, 'Action was not permitted: check access'],
  [/fatal:\s*(?:cannot change to|no such file)/i, 'Repository path was not found'],
  [/fatal:/i, 'Git command failed: see detail trace'],
];

export function plainLanguage(raw: string, fallbackKind: string): string {
  const text = (raw ?? '').trim();
  for (const [re, label] of RULES) {
    if (re.test(text)) return label;
  }
  if (!text) return `${fallbackKind || 'Event'}: no details recorded`;
  const first = text.split('\n')[0].slice(0, 120);
  if (/fatal:|error|fail|exception|stderr|at\s+\S+\(|traceback|\/tmp\//i.test(first)) {
    return `${fallbackKind || 'Event'} failed — see detail trace`;
  }
  return first;
}

type HistoryTone = 'bad' | 'ok' | 'muted';

// One collapsed group member: its own time, full detail block, and the
// run id when it came from a job record (for lazy run-output fetch).
export interface HistoryMember {
  at: string;
  detail: string;
  runId?: string;
}

export interface HistoryRow {
  key: string;
  kind: string;
  summary: string;
  at: string;
  repeat: number;
  recovery: string;
  tone: HistoryTone;
  detail: string;
  submitUrl?: string;
  members: HistoryMember[];
}

// Inline status edge (#964): green/red left edge per row, readable
// without expanding. Muted rows carry no edge.
export function rowToneClass(tone: HistoryRow['tone']): string {
  if (tone === 'bad' || tone === 'ok') return ` tone-${tone}`;
  return '';
}

interface FlatEntry {
  kind: string;
  summary: string;
  at: string;
  rawAt: number;
  failed: boolean;
  routine: boolean;
  detail: string;
  submitUrl?: string;
  runId?: string;
}

// Routine lifecycle chatter (chat start/finish/abort, job step progress)
// and scheduled background checks (check-notifications, supervise, etc.):
// true but noisy. Consecutive routine rows collapse into one
// "<Kind> activity ×N" row (see toHistoryRows, issue #1433).
const ROUTINE_RE =
  /^(chat (started|finished|aborted)|step (auto-?done|done|started)|created|job$|(?:check-notifications|supervise|autofile-scan|impact-pass)(?::\s*(?:done|ok))?$)/i;

function isFailure(kind: string, raw: string, summary: string): boolean {
  if (/fail|error|refus|reject|conflict|not permitted|aborted/i.test(raw)) return true;
  if (/fail|error|refused|rejected|conflict|not permitted|aborted/i.test(summary)) return true;
  return kind === 'pr-action' && /failed/i.test(summary);
}

const RECOVERY_RULES: Array<[RegExp, string]> = [
  // Webhook skip causes (#855), most specific first: a held stash
  // names its own step, then divergence (before dirt: every skip
  // detail ends in "(local changes)", which would swallow the
  // diverged rows if the dirt rule ran first).
  [/stash.*held|held stash|earlier heal stash/, 'resolve the held stash, then retry the pull'],
  [/not ff-able|diverged/, 'rebase local commits onto the remote default, then retry'],
  [/local changes|tree dirty/, 'stash or commit local changes, then retry the pull'],
  [/no remote default/, 'set the remote default branch, then retry'],
  [/fetch failed/, 'retry the pull'],
  [/fast-forward|remote has new/, 'pull, resolve, push'],
  [/browser|playwright/, 'reinstall browsers and rerun'],
  [/network|could not be reached/, 'retry when the service is reachable'],
  [/not permitted|check access/, 'check access and retry'],
  [/conflict/, 'review and resolve conflicts'],
];

function recoveryFor(kind: string, summary: string): string {
  const s = `${kind} ${summary}`.toLowerCase();
  for (const [re, label] of RECOVERY_RULES) {
    if (re.test(s)) return label;
  }
  return 'check status and retry';
}

export function rowTime(at: number | string | undefined): string {
  if (at === undefined || at === null || at === '') return 'unknown time';
  const n = typeof at === 'string' ? Date.parse(at) : at;
  if (Number.isNaN(n)) return String(at);
  const ms = n < 1e12 ? n * 1000 : n;
  return new Date(ms).toLocaleString();
}

export function epochOf(at: number | string | undefined): number {
  if (typeof at === 'number') return at < 1e12 ? at * 1000 : at;
  if (typeof at === 'string' && at !== '') {
    const parsed = Date.parse(at);
    if (!Number.isNaN(parsed)) return parsed;
  }
  return 0;
}

function jobStatus(j: JobRecord): string {
  if (j.done === true && typeof j.exit_code === 'number') {
    return j.exit_code === 0 ? 'done' : `failed (exit ${j.exit_code})`;
  }
  if (j.status) return j.status;
  if (j.state) return j.state;
  return j.done ? 'done' : 'pending';
}

function jobTitle(j: JobRecord): string {
  return j.title ?? j.name ?? j.id;
}

function jobTime(j: JobRecord): number {
  return epochOf(j.at ?? j.created_at);
}

// Exit-aware failure (issue #473): /api/jobs rows carry no
// status/state field, so status is always "done"/"pending" and a
// status regex alone never matches. A finished job with a nonzero
// exit is a failure; keep the regex for kinds without exits.
function jobFailed(j: JobRecord, status: string): boolean {
  if (j.done === true && typeof j.exit_code === 'number' && j.exit_code !== 0) return true;
  return /fail|error/i.test(status);
}

function jobToEntry(j: JobRecord): FlatEntry {
  const status = jobStatus(j);
  const title = jobTitle(j);
  const failed = jobFailed(j, status);
  const summary = failed && typeof j.exit_code === 'number' && j.exit_code !== 0
    ? `${title}: failed (exit ${j.exit_code})`
    : plainLanguage(`${title}: ${status}`, title || 'Job');
  const lines = [`run: ${j.id}`, `kind: ${j.kind || 'job'}`, `status: ${status}`];
  if (j.repo) lines.push(`repo: ${j.repo}`);
  if (typeof j.exit_code === 'number') lines.push(`exit: ${j.exit_code}`);
  if (j.error) lines.push(`error: ${j.error}`.slice(0, 1500));
  const routine = !failed && ROUTINE_RE.test(summary);
  return {
    kind: j.kind || 'job',
    summary,
    at: rowTime(j.at ?? j.created_at),
    rawAt: jobTime(j),
    failed,
    routine,
    detail: lines.join('\n'),
    runId: j.id,
  };
}

function entryFailed(e: LedgerEntry, raw: string, summary: string): boolean {
  if (e.ok === false) return true;
  if (typeof e.exit === 'number' && e.exit !== 0) return true;
  if (e.status !== undefined && /fail|error/i.test(String(e.status))) return true;
  return isFailure(e.kind, raw, summary);
}

function firstLine(text: string | undefined): string {
  return (text ?? '').split('\n')[0].trim();
}

// Short outcome clause for collapsed non-routine rows, from the
// informative fields expansion already shows. Agent-turn details
// lead with an "asked:" echo of the prompt; drop the prefix so the
// clause reads as the task, led by the provider.
function outcomeTask(e: LedgerEntry): string {
  const detail = firstLine(e.detail).replace(/^asked:\s+/i, '');
  return detail || firstLine(e.prompt) || firstLine(e.command);
}

function outcomeClause(e: LedgerEntry): string {
  const task = outcomeTask(e);
  const clean = task ? plainLanguage(task, e.kind) : '';
  if (e.kind !== 'agent-turn') return clean;
  const who = (e.provider ?? '').trim();
  if (who && clean) return `${who}: ${clean}`;
  return who || clean;
}

// Display badge for the kind slot: CLI turns read as their source,
// every other kind verbatim.
export function kindBadge(kind: string): string {
  return kind === 'cli-turn' ? 'cli' : kind;
}

// Dollars trimmed for phone lines: $5 not $5.0000, $0.0008 kept.
// (Same trim as ChatView's run line; the history row only needs the
// number, not the full per-row cost slot.)
function usd(n: number): string {
  return `$${n.toFixed(4).replace(/\.?0+$/, '')}`;
}

function cliCost(e: LedgerEntry): string | null {
  if (e.metered === false) return 'free';
  if (typeof e.cost_usd !== 'number') return null;
  return usd(e.cost_usd);
}

// Collapsed summary for a CLI turn, mirroring ChatView's run-line
// shape (script · model · duration · tokens · cost). Segments drop
// out individually when the row lacks them.
function cliTurnSummary(e: LedgerEntry): string {
  const parts = [e.script, e.model].filter((v): v is string => !!v);
  if (typeof e.duration_s === 'number') parts.push(`${e.duration_s}s`);
  const total = e.usage?.total_tokens;
  if (typeof total === 'number') parts.push(`${total} tok`);
  const cost = cliCost(e);
  if (cost) parts.push(cost);
  return parts.join(' · ') || 'cli turn';
}

function cliTurnLines(e: LedgerEntry): string[] {
  const lines = [`event: cli-turn ${e.script ?? 'turn'}`];
  if (e.thread_id) lines.push(`thread: ${e.thread_id}`);
  if (e.model) lines.push(`model: ${e.model}`);
  if (typeof e.duration_s === 'number') lines.push(`duration: ${e.duration_s}s`);
  const u = e.usage;
  if (u && typeof u.total_tokens === 'number') {
    lines.push(`tokens: ${u.total_tokens} (in ${u.input_tokens ?? 0}, out ${u.output_tokens ?? 0})`);
  }
  const cost = cliCost(e);
  if (cost) lines.push(`cost: ${cost}`);
  if (e.tools && e.tools.length > 0) lines.push(`tools: ${e.tools.join(', ')}`);
  return lines;
}

// The word has to open the outcome: a pull row can quote a commit
// about skips.
export function isSkipText(summary: string): boolean {
  return /(^|— )skipped\b/i.test(summary);
}

function isRawStderr(text: string): boolean {
  return /fatal:|stderr:|\/tmp\/|traceback/i.test(text);
}

function ledgerToEntry(e: LedgerEntry): FlatEntry {
  if (e.kind === 'pipeline-run') {
    const submitUrl = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/\d+$/.test(e.submit_url ?? '')
      ? e.submit_url : undefined;
    const failed = e.status !== 'APPROVED';
    const result = failed ? 'Failed' : submitUrl ? 'PR opened' : 'Approved';
    const parts = [firstLine(e.prompt), result];
    if (e.test_status) parts.push(`tests ${e.test_status}`);
    if (typeof e.ledger_rows === 'number') {
      parts.push(`${e.ledger_rows} ledger row${e.ledger_rows === 1 ? '' : 's'}`);
    }
    return {
      kind: e.kind,
      summary: parts.filter(Boolean).join(' · '),
      at: rowTime(e.ts ?? e.at),
      rawAt: epochOf(e.ts ?? e.at),
      failed,
      routine: false,
      detail: [...parts.filter(Boolean), ...(submitUrl ? [submitUrl] : [])].join('\n'),
      submitUrl,
    };
  }
  if (e.kind === 'cli-turn') {
    return {
      kind: e.kind,
      summary: cliTurnSummary(e),
      at: rowTime(e.ts ?? e.at),
      rawAt: epochOf(e.ts ?? e.at),
      failed: entryFailed(e, 'cli-turn', cliTurnSummary(e)),
      routine: false,
      detail: cliTurnLines(e).join('\n').slice(0, 2000),
    };
  }
  const raw = e.event ?? e.action ?? e.kind;
  // Backend-supplied reasons are already human sentences; sanitize raw stderr/paths (#1431).
  const errText = e.error?.trim() ?? '';
  const base = errText && !isRawStderr(errText)
    ? errText.slice(0, 200)
    : plainLanguage(errText || raw || '', e.kind);
  const failed = entryFailed(e, raw ?? '', base);
  const routine = (!failed || /chat aborted/i.test(base)) && ROUTINE_RE.test(base);
  let summary = base;
  // Webhook pulls carry their own outcome sentence in detail (#1489):
  // show it verbatim instead of letting plain-language rewriting turn
  // a fast-forward into "could not fast-forward" or a failure into a
  // bare "Webhook".
  const rawDetail = e.kind === 'webhook' && !errText ? (e.detail ?? '').trim() : '';
  const pullDetail = rawDetail && isRawStderr(rawDetail)
    ? plainLanguage(rawDetail, e.kind)
    : rawDetail.slice(0, 200);
  if (pullDetail) {
    summary = failed ? `Webhook pull failed — ${pullDetail}` : `Webhook — ${pullDetail}`;
  } else if (!errText && !routine) {
    const clause = outcomeClause(e);
    const lower = clause.toLowerCase();
    const baseLower = base.toLowerCase();
    if (clause && lower !== baseLower && !lower.startsWith(baseLower)) {
      summary = `${base} — ${clause}`;
    }
  }
  const pullUrl = pulledPrUrl(e);
  const lines = [`event: ${raw ?? e.kind}`];
  if (e.error && e.error.trim()) lines.push(`error: ${e.error.trim()}`.slice(0, 1500));
  if (e.detail) lines.push(`detail: ${e.detail}`.slice(0, 1500));
  if (pullUrl) lines.push(`pull request: ${pullUrl}`);
  const files = e.observed?.files ?? [];
  if (files.length > 0) {
    const total = e.observed?.files_total ?? files.length;
    lines.push(`files changed (${total}):`, ...files.map((name) => `  ${name}`));
    if (total > files.length) lines.push(`  … and ${total - files.length} more`);
  }
  // Webhook heal/skip decision (#855): machine cause first so the
  // expansion reads as cause, then outcome, then note.
  if (e.skip_reason) lines.push(`skip: ${e.skip_reason}`);
  if (e.heal) {
    lines.push(`heal: ${e.heal}${e.stash_ref ? ` (${e.stash_ref})` : ''}`);
  } else if (e.stash_ref) {
    lines.push(`stash: ${e.stash_ref}`);
  }
  if (e.heal_note) lines.push(`note: ${e.heal_note}`.slice(0, 500));
  if (e.repo) lines.push(`repo: ${e.repo}`);
  if (e.session_id) lines.push(`session: ${e.session_id}`);
  if (e.prompt) lines.push(`prompt: ${e.prompt}`.slice(0, 500));
  if (e.command) lines.push(`command: ${e.command}`.slice(0, 1500));
  if (typeof e.exit === 'number') lines.push(`exit: ${e.exit}`);
  const elapsed = e.elapsed ?? e.elapsed_s;
  if (typeof elapsed === 'number') lines.push(`elapsed: ${elapsed}s`);
  // agent-turn rows record wall-clock latency in duration_s (the
  // cli-turn builder above renders its own); cost rides along when
  // present. Both drop out when absent — local turns show neither.
  if (typeof e.duration_s === 'number') lines.push(`duration: ${e.duration_s}s`);
  const cost = cliCost(e);
  if (cost) lines.push(`cost: ${cost}`);
  return {
    kind: e.kind,
    summary,
    at: rowTime(e.ts ?? e.at),
    rawAt: epochOf(e.ts ?? e.at),
    failed,
    routine,
    detail: lines.join('\n').slice(0, 2000),
    ...(pullUrl ? { submitUrl: pullUrl } : {}),
  };
}

// A pull that brought in a squashed pull request names it in its
// detail ("fix(x): … (#2120)"). Link it: the row otherwise expands
// to the same sentence and nothing to follow.
function pulledPrUrl(e: LedgerEntry): string | undefined {
  if (e.kind !== 'webhook' || !/^[\w.-]+\/[\w.-]+$/.test(e.repo ?? '')) return undefined;
  const m = /\(#(\d+)\)\s*$/.exec((e.detail ?? '').trim());
  return m ? `https://github.com/${e.repo}/pull/${m[1]}` : undefined;
}

function sameFailure(a: FlatEntry, b: FlatEntry): boolean {
  return a.kind !== 'pipeline-run' &&
    a.failed === b.failed && a.kind === b.kind && a.summary === b.summary;
}

function routineGroup(entry: FlatEntry): string {
  const text = `${entry.kind} ${entry.summary}`.toLowerCase();
  for (const name of ['check-notifications', 'supervise', 'autofile-scan', 'impact-pass', 'chat']) {
    if (text.includes(name)) return name;
  }
  return entry.kind;
}

function activityLabel(kind: string, count: number): string {
  if (kind === 'chat') return `Chat session activity ×${count}`;
  if (kind === 'job') return `Job activity ×${count}`;
  return `${sentenceCase(kind)} activity ×${count}`;
}

// One casing convention for collapsed summaries (issue #572):
// backend event text arrives lowercase ('chat started') while
// frontend labels are capitalized ('Chat session activity').
// Capitalize the first letter at display; the rest stays verbatim
// so model names, paths, and error detail are never mangled.
// Grouping still keys on the raw summary, so counts are unchanged.
export function sentenceCase(text: string): string {
  if (!text) return text;
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function jobPassesKindFilter(jobKind: string | undefined, filter: string): boolean {
  if (filter === 'all') return true;
  // Job rows are runs: they answer to the run filter whatever action ran.
  if (filter === 'run') return true;
  return (jobKind || 'job') === filter;
}

// Client-side text match over one collapsed row: summary, kind,
// and every member's detail block (the expansion text). Mirrors
// the Review row filter: case-insensitive substring, leading '#'
// ignored, empty query matches all.
// Repo scope (#1491 finding 5): a selected repo hides other repos'
// events. Rows with no repo are host-wide (deploys, schedulers) and
// stay visible, since hiding them would drop real activity.
export function inRepoScope(rowRepo: string | null | undefined, repo: string): boolean {
  // Agent runs record the repo with its owner ("arii/remote-server") and
  // the picker holds the short name, so compare the last path segment.
  const short = (name: string) => name.slice(name.lastIndexOf('/') + 1);
  return !rowRepo || !repo || short(rowRepo) === short(repo);
}

export function historyRowMatches(row: HistoryRow, query: string): boolean {
  const q = query.trim().replace(/^#+/, '').toLowerCase();
  if (!q) return true;
  if (row.summary.toLowerCase().includes(q)) return true;
  if (row.kind.toLowerCase().includes(q)) return true;
  return row.members.some((m) => m.detail.toLowerCase().includes(q));
}

// Faceted instant filters (issue #839): All plus Errors (tone
// bad), Agent runs (turn rows), CI (runs, pulls, merges), and
// Cron (scheduled rows). Kind-based over collapsed rows; counts
// derive from the same filtered rows the feed shows.
export type HistoryFacet = 'all' | 'errors' | 'agents' | 'ci' | 'cron';

export interface HistoryFacetDef {
  id: HistoryFacet;
  label: string;
}

export const HISTORY_FACETS: HistoryFacetDef[] = [
  { id: 'all', label: 'All' },
  { id: 'errors', label: 'Errors' },
  { id: 'agents', label: 'Agent runs' },
  { id: 'ci', label: 'CI' },
  { id: 'cron', label: 'Cron' },
];

const AGENT_FACET_KINDS = new Set(['agent-turn', 'cli-turn', 'pipeline-run']);
const CI_FACET_KINDS = new Set(['run', 'job', 'pr-action', 'webhook', 'repair']);
const CRON_FACET_KINDS = new Set([
  'cron',
  'schedule',
  'check-notifications',
  'supervise',
  'autofile-scan',
  'impact-pass',
]);

export function rowInFacet(row: HistoryRow, facet: HistoryFacet): boolean {
  switch (facet) {
    case 'all':
      return true;
    case 'errors':
      return row.tone === 'bad';
    case 'agents':
      return AGENT_FACET_KINDS.has(row.kind);
    case 'ci':
      return CI_FACET_KINDS.has(row.kind);
    case 'cron':
      return CRON_FACET_KINDS.has(row.kind);
  }
}

export function facetCounts(rows: readonly HistoryRow[]): Record<HistoryFacet, number> {
  const counts: Record<HistoryFacet, number> = {
    all: rows.length,
    errors: 0,
    agents: 0,
    ci: 0,
    cron: 0,
  };
  for (const row of rows) {
    if (row.tone === 'bad') counts.errors += 1;
    if (AGENT_FACET_KINDS.has(row.kind)) counts.agents += 1;
    if (CI_FACET_KINDS.has(row.kind)) counts.ci += 1;
    if (CRON_FACET_KINDS.has(row.kind)) counts.cron += 1;
  }
  return counts;
}

// Facets worth a chip: All + Errors always (the error count
// reassures at zero); the rest only when rows exist for them.
export function visibleFacets(counts: Record<HistoryFacet, number>): HistoryFacetDef[] {
  return HISTORY_FACETS.filter(
    (f) => f.id === 'all' || f.id === 'errors' || counts[f.id] > 0,
  );
}

// Keep run-output disclosures readable: show the last maxLines lines and
// say how many earlier lines were hidden. Empty output stays empty.
export function tailText(output: string, maxLines = 40): string {
  const text = (output ?? '').replace(/\n$/, '');
  if (!text) return '';
  const lines = text.split('\n');
  if (lines.length <= maxLines) return text;
  const hidden = lines.length - maxLines;
  return `… (${hidden} earlier line${hidden === 1 ? '' : 's'} hidden)\n${lines.slice(-maxLines).join('\n')}`;
}

// The webhook records a skipped pull in git's terms ("tree not
// ff-able — behind by 38 (local changes)"). Say what that means: why
// the checkout stayed put, and how far behind it is. Still opens
// with "skipped", which isSkipText reads.
function plainSkip(summary: string): string {
  const m = /skipped: tree (not ff-able|dirty)(?: — behind by (\d+) \(local changes\))?/.exec(summary);
  if (!m) return summary;
  const why = m[1] === 'dirty' ? 'has uncommitted changes' : 'has commits of its own';
  const n = m[2] ? Number(m[2]) : null;
  const lag = n === null ? '' : ` and is ${n} commit${n === 1 ? '' : 's'} behind`;
  return summary.replace(m[0], `skipped: this checkout ${why}${lag}, so it was not updated`);
}

function toRow(entry: FlatEntry, members: FlatEntry[], index: number): HistoryRow {
  const count = members.length;
  const routineRun = entry.routine && count > 1;
  const failed = entry.failed && !entry.routine;
  const group = routineGroup(entry);
  // Skipped pulls (#855) stay tone-ok (they are nudges, not
  // failures) but still render their recovery hint inline, so a
  // lagging checkout never shows a bare skip with no next step.
  // Repeated skips keep folding into the existing ×N collapse.
  const pipeline = entry.kind === 'pipeline-run';
  const skipped = !pipeline && !failed && isSkipText(entry.summary);
  const shown = skipped ? plainSkip(entry.summary) : entry.summary;
  const repeated = count > 1 && !routineRun
    ? failed
      ? `${entry.summary} ×${count} — same failure repeated`
      : `${shown} ×${count}`
    : null;
  return {
    key: `${entry.kind}-${entry.summary}-${index}`,
    kind: routineRun ? group : entry.kind,
    summary: sentenceCase(routineRun ? activityLabel(group, count) : (repeated ?? shown)),
    at: entry.at,
    repeat: count,
    recovery: !pipeline && (failed || skipped) ? recoveryFor(entry.kind, entry.summary) : '',
    // A skipped pull did not move the checkout (#1489): a neutral
    // dash, never the green check that reads as "pulled".
    tone: failed ? 'bad' : entry.routine || skipped ? 'muted' : 'ok',
    detail: entry.detail,
    ...(entry.submitUrl ? { submitUrl: entry.submitUrl } : {}),
    members: members.map((m) => ({
      at: m.at,
      detail: m.detail,
      ...(m.runId ? { runId: m.runId } : {}),
    })),
  };
}

/**
 * Merge jobs + ledger entries into display rows, newest first.
 *
 * Incident-collapse merges CONSECUTIVE equal failures only: rows with the
 * same kind + summary that sit next to each other in newest-first order
 * fold into one "×N" row. Equal failures separated by other rows stay
 * separate, so the count reflects one continuous incident, not a total.
 * Consecutive routine lifecycle rows of the same kind fold into one
 * "<Kind> activity ×N" row regardless of exact mix.
 */
export function toHistoryRows(
  jobs: JobRecord[],
  entries: LedgerEntry[],
): HistoryRow[] {
  const flat: FlatEntry[] = [
    ...jobs.map(jobToEntry),
    ...entries.map(ledgerToEntry),
  ];
  flat.sort((a, b) => b.rawAt - a.rawAt);
  const rows: HistoryRow[] = [];
  let i = 0;
  while (i < flat.length) {
    let count = 1;
    while (
      i + count < flat.length &&
      (sameFailure(flat[i + count], flat[i]) ||
        (flat[i].routine &&
          flat[i + count].routine &&
          routineGroup(flat[i + count]) === routineGroup(flat[i])))
    ) {
      count++;
    }
    rows.push(toRow(flat[i], flat.slice(i, i + count), i));
    i += count;
  }
  return rows;
}

export interface LastPullLine {
  repo: string;
  tone: HistoryTone;
  text: string;
}

function agoText(at: number | null, nowSec: number): string {
  if (at === null || !Number.isFinite(at)) return 'time unknown';
  const d = Math.max(0, Math.round(nowSec - at));
  if (d < 90) return 'just now';
  if (d < 5400) return `${Math.round(d / 60)} min ago`;
  if (d < 129600) return `${Math.round(d / 3600)} h ago`;
  return `${Math.round(d / 86400)} d ago`;
}

// One line per repo for the last webhook pull (#1489). A skipped pull
// is neutral (the checkout was not updated), a failed pull carries
// its detail, and only an advancing pull reads as ok.
export function lastPullLines(
  pulls: Record<string, { at: number | null; ok: boolean; advanced: boolean; detail: string; skip_reason?: string }>,
  nowSec: number,
): LastPullLine[] {
  return Object.keys(pulls)
    .sort()
    .map((repo) => {
      const p = pulls[repo];
      const when = agoText(p.at, nowSec);
      const detail = p.detail ? `: ${p.detail}` : '';
      if (!p.ok) return { repo, tone: 'bad' as const, text: `pull failed ${when}${detail || ' (no detail recorded)'}` };
      if (p.skip_reason) return { repo, tone: 'muted' as const, text: `pull skipped ${when} (${p.skip_reason}), checkout not updated` };
      if (p.advanced) return { repo, tone: 'ok' as const, text: `pulled new commits ${when}${detail}` };
      return { repo, tone: 'muted' as const, text: `pull ran ${when}, nothing new${detail}` };
    });
}
