import { Fragment, useEffect, useRef, useState } from 'react';
import StatusStrip, { type StripHealthState } from '../components/StatusStrip';
import CopyButton from '../components/CopyButton';
import TapToFire from '../components/TapToFire';
import {
  abortChat,
  clearAgentRuns,
  deleteAgentRun,
  fetchAgentRun,
  fetchAgentRuns,
  fetchBudget,
  fetchChatSessionStatus,
  fetchRepoFiles,
  fetchRepoMetrics,
  fetchRouteHint,
  fetchSiteApprovals,
  postChatStream,
  reattachChatStream,
  resumeChat,
  revokeSiteApproval,
} from '../apiClient';
import type {
  AgentRun,
  AgentRunDetail,
  ApprovalPayload,
  BudgetStatus,
  ChatBackend,
  RepoMetricsResponse,
  RouteHintResponse,
  SiteApproval,
  TraceEvent,
} from '../apiClient';
import { loadChat, useMock, type ChatMessage } from './mockViews';
import { createSseReconciler, createTokenFlusher, parseJson, pumpSse } from './sse';
import type { SseReconciler } from './sse';
import AgentDrawer from './AgentDrawer';
import RepoLabel from '../components/RepoLabel';

// Standard chat send: Ctrl+Enter / Cmd+Enter sends from the
// prompt box; plain Enter keeps its newline.
export function isKeyboardSend(e: {
  key: string;
  ctrlKey: boolean;
  metaKey: boolean;
}): boolean {
  return e.key === 'Enter' && (e.ctrlKey || e.metaKey);
}

// Composer backend picker options: Auto keeps today's ladder and
// Cloud allowed sends the turn to the TwT gateway and nowhere else. There is no local-only
// choice: S5 has no GPU, so a forced Ollama turn took minutes.
export const CHAT_BACKEND_OPTIONS: Array<{ value: ChatBackend; label: string }> = [
  { value: 'auto', label: 'Auto (default)' },
  { value: 'cloud', label: 'Cloud allowed' },
];

// Prompt starters above the composer (#664, #1491). A tap fills the
// composer and focuses it; sending takes Enter or the Send button.
// Static set by design.
export const CHAT_PROMPT_CHIPS: Array<{ id: string; label: string; prompt: string }> = [
  { id: 'review', label: 'Review uncommitted changes', prompt: 'Review my uncommitted changes' },
  { id: 'todos', label: 'Find active TODOs', prompt: 'Find active TODOs' },
  { id: 'diff', label: 'Summarize branch diff', prompt: 'Summarize this branch diff' },
];

export const CHAT_PROMPT_CHIPS_HINT = 'Tap a starter to fill the prompt. Press Enter or Send to send it.';

export function chipPickAction(text: string, streaming: boolean): 'fill' | 'none' {
  if (streaming || !text.trim()) return 'none';
  return 'fill';
}

// Prefetched worklist metrics (issue #897): uncommitted count,
// TODO markers, and diff size with zero taps and zero model turns.
// Sourced from local reads only, so it can warm on repo select.
export function repoMetricsLine(m: RepoMetricsResponse): string {
  const dirty = m.status_count === 0 ? 'Clean' : `${m.status_count} uncommitted`;
  const todos = `${m.todo_count} TODO${m.todo_count === 1 ? '' : 's'}`;
  const diff = m.diff_files === 0 ? 'no diff' : `${m.diff_files} file${m.diff_files === 1 ? '' : 's'} changed`;
  return `${dirty} · ${todos} · ${diff}`;
}

export function RepoMetricsStrip({
  metrics,
  onOpenDiff,
}: {
  metrics: RepoMetricsResponse;
  onOpenDiff?: () => void;
}) {
  const dirty = metrics.status_count > 0 || metrics.diff_files > 0;
  return (
    <p
      className="row-meta"
      data-testid="chat-metrics-strip"
      title={metrics.diff_stat.trim() === '' ? 'No uncommitted changes' : metrics.diff_stat}
    >
      {repoMetricsLine(metrics)}{' '}
      {dirty && onOpenDiff && (
        <button
          type="button"
          className="btn-secondary"
          data-testid="chat-metrics-diff"
          onClick={onOpenDiff}
        >
          View diff
        </button>
      )}
    </p>
  );
}

export function PromptChips({
  disabled,
  onPick,
}: {
  disabled: boolean;
  onPick: (prompt: string) => void;
}) {
  return (
    <>
      <div
        className="actions"
        role="group"
        aria-label="Prompt starters"
        aria-describedby="chat-prompt-chips-hint"
        data-testid="chat-prompt-chips"
      >
        {CHAT_PROMPT_CHIPS.map((c) => (
          <button
            key={c.id}
            type="button"
            data-testid={`chat-chip-${c.id}`}
            disabled={disabled}
            onClick={() => onPick(c.prompt)}
          >
            {c.label}
          </button>
        ))}
      </div>
      <p className="row-meta" id="chat-prompt-chips-hint" data-testid="chat-prompt-chips-hint">
        {CHAT_PROMPT_CHIPS_HINT}
      </p>
    </>
  );
}

// @-mention file attach (#653): typing "@" in the composer opens
// repo-file completions; accepting inserts plain "@path" text (no
// rich chips) and POST turns resolve it server-side.
export interface MentionQuery {
  start: number;
  query: string;
}

const MENTION_QUERY_CHARS = /^[A-Za-z0-9_.\-/]*$/;
const MENTION_QUERY_BOUNDARY = /[\s([{>"']/;

export function mentionQueryAt(text: string, cursor: number): MentionQuery | null {
  if (cursor <= 0 || cursor > text.length) return null;
  const after = text[cursor];
  if (after !== undefined && !/\s/.test(after)) return null;
  const head = text.slice(0, cursor);
  const at = head.lastIndexOf('@');
  if (at === -1) return null;
  const query = head.slice(at + 1);
  if (!MENTION_QUERY_CHARS.test(query)) return null;
  const prev = at > 0 ? (head[at - 1] ?? '') : '';
  if (prev !== '' && !MENTION_QUERY_BOUNDARY.test(prev)) return null;
  return { start: at, query };
}

export function insertMention(
  text: string,
  cursor: number,
  path: string,
): { text: string; cursor: number } | null {
  const found = mentionQueryAt(text, cursor);
  if (!found) return null;
  const inserted = `@${path} `;
  const rest = text.slice(cursor);
  const tail = rest.startsWith(' ') ? rest.slice(1) : rest;
  const next = text.slice(0, found.start) + inserted + tail;
  return { text: next, cursor: found.start + inserted.length };
}

// Stays a listbox popup, not a Dialog (issue #1128): an inline
// mention list is not a dialog — a native <dialog> would trap
// focus and steal the composer caret on every keystroke.
export function MentionDropdown({
  files,
  truncated,
  active,
  onPick,
  onHover,
}: {
  files: string[];
  truncated: boolean;
  active: number;
  onPick: (path: string) => void;
  onHover: (index: number) => void;
}) {
  return (
    <div
      className="mention-list"
      role="listbox"
      aria-label="Attach a repo file"
      data-testid="chat-mention-list"
    >
      {files.map((f, i) => (
        <button
          key={f}
          type="button"
          role="option"
          aria-selected={i === active}
          data-testid="chat-mention-option"
          data-active={i === active ? 'true' : undefined}
          onMouseDown={(e) => {
            e.preventDefault();
            onPick(f);
          }}
          onMouseEnter={() => onHover(i)}
        >
          {f}
        </button>
      ))}
      {truncated && (
        <span className="row-meta" data-testid="chat-mention-more">
          Refine the prefix for more…
        </span>
      )}
    </div>
  );
}

// Composer slash commands (#669): client-only shortcuts over
// EXISTING UI actions (retry, clear, backend-picker focus,
// @-mention trigger, transcript export). Nothing new hits the
// backend; adding a command is one table entry + test.
export interface SlashActions {
  retry: () => void;
  clear: () => void;
  focusModel: () => void;
  attach: () => void;
  exportTranscript: () => void;
}

export interface SlashCommand {
  cmd: string;
  label: string;
  hint: string;
  run: (actions: SlashActions) => void;
}

export const SLASH_COMMANDS: SlashCommand[] = [
  { cmd: 'retry', label: 'Retry', hint: 'Re-send the last prompt', run: (a) => a.retry() },
  { cmd: 'clear', label: 'New chat', hint: 'Clear this conversation', run: (a) => a.clear() },
  { cmd: 'model', label: 'Model', hint: 'Focus the backend picker', run: (a) => a.focusModel() },
  { cmd: 'attach', label: 'Attach', hint: 'Mention a repo file with @', run: (a) => a.attach() },
  { cmd: 'export', label: 'Export', hint: 'Download transcript as Markdown', run: (a) => a.exportTranscript() },
];

// Leading-slash token only: the menu opens on "/re", never on
// mid-text slashes ("a/b") or once the token ends ("… --flag").
// Unknown tokens ("/foo") return the query but match nothing, so
// the menu stays shut and the text sends normally.
export function slashQueryAt(text: string): string | null {
  if (!text.startsWith('/')) return null;
  const query = text.slice(1);
  if (/\s/.test(query)) return null;
  return query;
}

export function matchSlashCommands(query: string): SlashCommand[] {
  const q = query.toLowerCase();
  return SLASH_COMMANDS.filter((c) => c.cmd.startsWith(q));
}

export function SlashMenu({
  commands,
  active,
  onPick,
  onHover,
}: {
  commands: SlashCommand[];
  active: number;
  onPick: (cmd: string) => void;
  onHover: (index: number) => void;
}) {
  return (
    <div
      className="mention-list"
      role="listbox"
      aria-label="Composer commands"
      data-testid="chat-slash-menu"
    >
      {commands.map((c, i) => (
        <button
          key={c.cmd}
          type="button"
          role="option"
          aria-selected={i === active}
          aria-label={`/${c.cmd}: ${c.hint}`}
          data-testid="chat-slash-option"
          data-active={i === active ? 'true' : undefined}
          onMouseDown={(e) => {
            e.preventDefault();
            onPick(c.cmd);
          }}
          onMouseEnter={() => onHover(i)}
        >
          /{c.cmd} <span className="row-meta">{c.hint}</span>
        </button>
      ))}
    </div>
  );
}

// Saved-template panel (#807): one-tap insert per template plus
// save-current-draft and per-template delete. Mouse-down is
// prevented like the mention/slash menus so the composer keeps
// focus (and its caret) across taps.
export function TemplatePanel({
  templates,
  canSave,
  disabled,
  onSave,
  onInsert,
  onDelete,
}: {
  templates: PromptTemplate[];
  canSave: boolean;
  disabled: boolean;
  onSave: () => void;
  onInsert: (text: string) => void;
  onDelete: (id: string) => void;
}) {
  return (
    <div
      className="actions"
      role="group"
      aria-label="Prompt templates"
      data-testid="chat-templates-panel"
    >
      <span className="control-with-hint">
        <button
          type="button"
          data-testid="chat-template-save"
          title={!canSave ? 'Enter a draft before saving a template.' : 'Save the current draft as a template'}
          aria-describedby={!canSave ? 'chat-template-save-reason' : undefined}
          disabled={!canSave || disabled}
          onMouseDown={(e) => {
            e.preventDefault();
          }}
          onClick={() => onSave()}
        >
          Save draft as template
        </button>
        {!canSave && (
          <span id="chat-template-save-reason" className="row-meta control-hint" data-testid="chat-template-save-reason">
            Enter a draft before saving a template.
          </span>
        )}
      </span>
      {templates.length === 0 && (
        <span className="row-meta" data-testid="chat-templates-empty">
          No templates yet — save the draft above.
        </span>
      )}
      {templates.map((t) => (
        <div key={t.id} className="actions">
          <button
            type="button"
            data-testid={`chat-template-insert-${t.id}`}
            aria-label={`Insert template: ${t.label}`}
            title={t.text}
            disabled={disabled}
            onMouseDown={(e) => {
              e.preventDefault();
            }}
            onClick={() => onInsert(t.text)}
          >
            {t.label}
          </button>
          <button
            type="button"
            data-testid={`chat-template-delete-${t.id}`}
            aria-label={`Delete template: ${t.label}`}
            title={`Delete template: ${t.label}`}
            disabled={disabled}
            onMouseDown={(e) => {
              e.preventDefault();
            }}
            onClick={() => onDelete(t.id)}
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}

// Voice dictation (#659): tap-to-dictate into the composer via the
// Web Speech API. Purely client-side: no backend, no deps, no keys.
// Chrome/Android ship SpeechRecognition; Firefox and iOS Safari do
// not — the capability check hides the button there (no polyfill,
// no dead button, nothing to explain in the UI).
export interface DictationRecognition {
  lang: string;
  interimResults: boolean;
  continuous: boolean;
  onresult: ((ev: DictationResultEvent) => void) | null;
  onerror: ((ev: DictationErrorEvent) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
}

export type DictationRecognitionCtor = new () => DictationRecognition;

// The dom lib has no SpeechRecognition types, so the constructor is
// read off window structurally. Standard name first, webkit-prefixed
// fallback second (older Chrome/Android).
export function dictationCtor(): DictationRecognitionCtor | null {
  if (typeof window === 'undefined') return null;
  const w = window as unknown as Record<string, unknown>;
  const ctor = w.SpeechRecognition ?? w.webkitSpeechRecognition;
  return typeof ctor === 'function'
    ? (ctor as unknown as DictationRecognitionCtor)
    : null;
}

export function dictationSupported(): boolean {
  return dictationCtor() !== null;
}

// One recognition result event, structurally typed: results from
// resultIndex on are new since the previous event; each carries
// isFinal plus transcript alternatives (first only is used).
export interface DictationResultEvent {
  resultIndex: number;
  results: ArrayLike<{ isFinal: boolean; 0: { transcript: string } }>;
}

interface DictationErrorEvent {
  error: string;
}

// Split one event's new results into final vs in-flight text.
// Interim text is a live preview of an utterance that a later final
// result replaces — never appended twice (see applyDictationResult).
export function extractDictationText(ev: DictationResultEvent): {
  finalText: string;
  interimText: string;
} {
  let finalText = '';
  let interimText = '';
  for (let i = ev.resultIndex; i < ev.results.length; i++) {
    const res = ev.results[i];
    const transcript = res[0]?.transcript ?? '';
    if (res.isFinal) finalText += transcript;
    else interimText += transcript;
  }
  return { finalText, interimText };
}

// Dictation lands as ordinary composer text: appended with a single
// separating space, editable before send. The backend picker, cost
// line, @-mentions, and send flow all behave identically.
export function appendDictationText(current: string, addition: string): string {
  const text = addition.trim();
  if (!text) return current;
  if (current.length === 0 || /\s$/.test(current)) return current + text;
  return `${current} ${text}`;
}

// Fold one result event into the composer: strip the previous
// event's interim preview first (an interim preview is replaced by
// its final, never duplicated), then append this event's new finals
// plus its new interim preview. Only the interim suffix is tracked
// for rebasing — committed finals are never stripped, so later
// utterances accumulate. Returns the composer text plus the exact
// interim suffix this call inserted. Typed-during-dictation text
// survives — the strip only fires when the composer still ends with
// our last preview — except the in-flight interim then stays AND its
// final appends; accepted (the text is editable before send, and
// tap-to-dictate sessions are short).
export function applyDictationResult(
  prev: string,
  inserted: string,
  finalText: string,
  interimText: string,
): { next: string; inserted: string } {
  const base =
    inserted.length > 0 && prev.endsWith(inserted)
      ? prev.slice(0, prev.length - inserted.length)
      : prev;
  const finalChunk = finalText.trim();
  const interimChunk = interimText.trim();
  let next = base;
  if (finalChunk) next = appendDictationText(next, finalChunk);
  if (!interimChunk) return { next, inserted: '' };
  const withPreview = appendDictationText(next, interimChunk);
  return { next: withPreview, inserted: withPreview.slice(next.length) };
}

// One-line composer hints for recognition failures: never toasts,
// never send-blocking. Denied-mic names the browser permission path.
// 'aborted' is tap-to-stop (and the stop behind unmount), not an
// error; unknown codes stay silent rather than guessing.
export function dictationErrorHint(error: string): string | null {
  switch (error) {
    case 'not-allowed':
    case 'service-not-allowed':
      return 'Mic blocked — allow microphone access in the browser site settings, then tap Dictate again.';
    case 'no-speech':
      return 'No speech heard — tap Dictate and try again.';
    case 'network':
      return 'Dictation needs a network connection — check connectivity and retry.';
    case 'audio-capture':
      return 'No microphone found — check the device input and retry.';
    default:
      return null;
  }
}

export function DictationHint({ text }: { text: string }) {
  return (
    <p className="row-meta" data-testid="chat-dictate-hint" role="status">
      {text}
    </p>
  );
}

// Mic button beside Send. Rendered ONLY where the API exists —
// elsewhere this returns null (no dead button, no polyfill). While
// live, the pulsing dot + aria-pressed carry the recording state.
export function DictateButton({
  recording,
  disabled,
  onToggle,
}: {
  recording: boolean;
  disabled: boolean;
  onToggle: () => void;
}) {
  if (!dictationSupported()) return null;
  return (
    <button
      type="button"
      data-testid="chat-dictate"
      aria-pressed={recording}
      aria-label={recording ? 'Stop dictation' : 'Dictate with voice'}
      title={recording ? 'Stop dictation' : 'Dictate with voice'}
      disabled={disabled}
      onClick={() => onToggle()}
    >
      {recording && <span className="dot dot-bad dictate-rec" aria-hidden="true" />}
      {recording ? 'Stop' : 'Dictate'}
    </button>
  );
}

// Transcript export (#669): turns in order as Markdown. Assistant
// turns reuse cleanAgentText (no INTERRUPT/trace blobs).
// ChatMessage carries no timestamps and no per-turn traces, so the
// export omits both rather than inventing them.
export function transcriptMarkdown(messages: ChatMessage[]): string {
  const lines = ['# Chat transcript', ''];
  for (const m of messages) {
    lines.push(m.role === 'user' ? '## You' : '## Assistant', '');
    lines.push(m.role === 'assistant' ? cleanAgentText(m.text) : m.text, '');
  }
  return lines.join('\n');
}

export function transcriptFilename(when: Date = new Date()): string {
  return `chat-${when.toISOString().slice(0, 10)}.md`;
}

function downloadTranscript(messages: ChatMessage[]): void {
  const blob = new Blob([transcriptMarkdown(messages)], { type: 'text/markdown' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = transcriptFilename();
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// Streamed tokens carry raw agent stdout, which ends with the
// INTERRUPT blob on approval turns. The backend strips markers
// from done.text; strip them here too so the chat log stays human.
export function cleanAgentText(text: string): string {
  return text
    .split('\n')
    .filter((ln) => !ln.startsWith('INTERRUPT:') && !ln.startsWith('trace:'))
    .join('\n')
    .trim();
}

function str(v: unknown): string {
  return typeof v === 'string' ? v : '';
}

function num(v: unknown): number {
  return typeof v === 'number' ? v : 0;
}

// One trace event as a terse timeline line (mirrors trace_view text).
export function traceLine(ev: TraceEvent, t0: number): string {
  const dt = num(ev.ts) - t0;
  const at = `+${dt >= 0 ? dt.toFixed(1) : '0.0'}s`;
  switch (ev.type) {
    case 'run_start':
      return `${at} START ${str(ev.script)} thread=${str(ev.thread)} model=${str(ev.model)}`;
    case 'model_request':
      return `${at} LLM req n_msgs=${num(ev.n_messages)}`;
    case 'model_response': {
      const u = (ev.usage ?? {}) as Record<string, unknown>;
      return `${at} LLM resp in=${num(u.input_tokens)} out=${num(u.output_tokens)} tot=${num(u.total_tokens)}`;
    }
    case 'tool_call': {
      const dur = num(ev.duration_s).toFixed(2);
      if (ev.ok) {
        return `${at} ok ${str(ev.name)} ${dur}s ${str(ev.args_preview)} -> ${str(ev.result_preview)}`.slice(0, 200);
      }
      return `${at} ERR ${str(ev.name)} ${dur}s err=${str(ev.error)}`.slice(0, 200);
    }
    case 'run_end':
      return `${at} END ok=${String(ev.ok)} dur=${num(ev.duration_s).toFixed(2)}s`;
    default:
      return `${at} ? ${ev.type}`;
  }
}

const NARROW_VIEWPORT_QUERY = '(max-width: 767px)';

export interface TraceSummary {
  action: string;
  timing: string;
  status: 'ok' | 'failed' | 'info';
}

function offsetClock(ev: TraceEvent, t0: number): string {
  const dt = num(ev.ts) - t0;
  return `+${dt >= 0 ? dt.toFixed(1) : '0.0'}s`;
}

// Collapsed summary row for narrow viewports: action + timing +
// ok/failed status, derived from existing event fields only.
export function traceSummary(ev: TraceEvent, t0: number): TraceSummary {
  const at = offsetClock(ev, t0);
  switch (ev.type) {
    case 'run_start':
      return { action: `START ${str(ev.script) || '?'}`, timing: at, status: 'info' };
    case 'model_request':
      return { action: 'LLM req', timing: at, status: 'info' };
    case 'model_response':
      return { action: 'LLM resp', timing: at, status: 'info' };
    case 'tool_call': {
      const dur = typeof ev.duration_s === 'number' ? `${ev.duration_s.toFixed(2)}s` : at;
      const status = ev.ok === true ? 'ok' : ev.ok === false ? 'failed' : 'info';
      return { action: str(ev.name) || '?', timing: dur, status };
    }
    case 'run_end': {
      const dur = typeof ev.duration_s === 'number' ? `${ev.duration_s.toFixed(2)}s` : at;
      const status = ev.ok === true ? 'ok' : ev.ok === false ? 'failed' : 'info';
      return { action: 'END', timing: dur, status };
    }
    default:
      return { action: `? ${ev.type}`, timing: at, status: 'info' };
  }
}

function useIsNarrowViewport(): boolean {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia(NARROW_VIEWPORT_QUERY);
    setNarrow(mq.matches);
    const onChange = (e: MediaQueryListEvent) => setNarrow(e.matches);
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', onChange);
      return () => mq.removeEventListener('change', onChange);
    }
    mq.addListener(onChange);
    return () => mq.removeListener(onChange);
  }, []);
  return narrow;
}

// Run-timeline trace: the full expanded log on desktop, collapsed
// per-event summary rows (tap to expand inline) on narrow viewports.
// The narrow prop overrides the media query (used by tests).
export function TraceTimeline({
  trace,
  t0,
  narrow,
}: {
  trace: TraceEvent[];
  t0: number;
  narrow?: boolean;
}) {
  const queryNarrow = useIsNarrowViewport();
  const isNarrow = narrow ?? queryNarrow;
  if (!isNarrow) {
    if (trace.length === 0) {
      return <pre className="row-meta">No trace events recorded.</pre>;
    }
    return (
      <>
        <div className="actions">
          <CopyButton
            text={trace.map((ev) => traceLine(ev, t0)).join('\n')}
            testid="chat-trace-copy"
            label="Copy trace"
          />
        </div>
        <pre className="row-meta">
          {trace.map((ev) => traceLine(ev, t0)).join('\n')}
        </pre>
      </>
    );
  }
  if (trace.length === 0) {
    return <p className="row-meta">No trace events recorded.</p>;
  }
  return (
    <>
      <div className="actions">
        <CopyButton
          text={trace.map((ev) => traceLine(ev, t0)).join('\n')}
          testid="chat-trace-copy"
          label="Copy trace"
        />
      </div>
      <ol className="trace-fold" data-testid="chat-trace-fold">
        {trace.map((ev, i) => {
          const s = traceSummary(ev, t0);
          const dotCls = s.status === 'ok' ? 'dot-ok' : s.status === 'failed' ? 'dot-bad' : '';
          return (
            // Trace events carry no ids; order is stable.
            // eslint-disable-next-line react/no-array-index-key
            <li key={i} className="trace-fold-row">
              <details>
                <summary>
                  <span className={`dot ${dotCls}`} aria-hidden="true" />
                  <span className={`trace-fold-action`}>{s.action}</span>
                  <span className={`trace-fold-timing`}>{s.timing}</span>
                  {s.status !== 'info' && (
                    <span className={`trace-fold-status ${s.status}`}>{s.status}</span>
                  )}
                </summary>
                <pre className="row-meta">{traceLine(ev, t0)}</pre>
              </details>
            </li>
          );
        })}
      </ol>
    </>
  );
}

// Row title fallback (#960): the recorded final preview first,
// else the user's own first prompt line, else the bare run id —
// never an empty slot or a lone id when words exist.
// Data-blob previews (issue #1109.7) read as dumps, not titles:
// triage-style runs record "**repo** - triage_counts: 'open_prs…".
// Those cards show the human action instead; the full blob stays
// one tap away in the run detail.
const BLOB_PREVIEW_RE = /^\*\*.+?\*\*\s*-\s*[A-Za-z_][\w]*\s*:/;

export function runActionLabel(run: AgentRun): string {
  const base = (run.script || '').split('/').pop()?.replace(/\.py$/, '') ?? '';
  const words = base
    .split('_')
    .filter(Boolean)
    .map((word) => word[0].toUpperCase() + word.slice(1));
  return words.length > 0 ? words.join(' ') : run.id;
}

export function runTitle(run: AgentRun): string {
  const preview = (run.preview || '').trim();
  if (preview && !BLOB_PREVIEW_RE.test(preview)) return preview;
  if (run.prompt_first_line) return run.prompt_first_line;
  if (!preview) return run.id;
  return runActionLabel(run);
}

export function runMeta(run: AgentRun): string {
  const when = run.started_ts
    ? new Date(run.started_ts * 1000).toLocaleString()
    : 'unknown time';
  const tools = run.tools.length > 0 ? ` · tools ${run.tools.join(',')}` : '';
  return `${run.script} · ${modelSlot(run)} · ${run.ok ? 'ok' : 'FAILED'} · ${runLatency(run)} · ${run.tokens} tok · ${runCost(run)}${tools} · ${when}`;
}

// Latency slot: recorded turn seconds, or an em dash when the
// ledger row predates duration tracking or the record failed.
export function runLatency(run: AgentRun): string {
  return typeof run.duration_s === 'number' ? `${run.duration_s}s` : '—';
}

// Model slot with a distinct provider lead: ledger labels read
// `{provider}:{model}`, so `ollama:qwen3:8b` renders as
// `ollama · qwen3:8b` instead of repeating the prefix. Rows
// without a known prefix show the model verbatim, no slot.
function modelSlot(run: AgentRun): string {
  // The receipt beats the request: "twt · default" was only the ask.
  if (run.served && run.served.length > 0) {
    return `${run.provider || 'twt'} → ${run.served.join(', ')}`;
  }
  if (run.provider && run.model.startsWith(`${run.provider}:`)) {
    const short = run.model.slice(run.provider.length + 1);
    if (short) return `${run.provider} · ${short}`;
  }
  return run.provider ? `${run.provider} · ${run.model}` : run.model;
}

// Compact token count for spoken labels: 11089 -> 11k, 96 -> 96.
function compactTokens(n: number): string {
  return n >= 1000 ? `${Math.round(n / 1000)}k` : `${n}`;
}

// Concise accessible name for a Past runs card button. The card's
// full preview + metadata line used to be the name (~250 chars per
// Tab stop); the label names id, status, duration, tokens, and day
// instead. Card text stays visible (and browse-readable): the label
// only replaces the Tab-stop name, so nothing is aria-hidden.
export function runButtonLabel(run: AgentRun): string {
  const when = run.started_ts
    ? new Date(run.started_ts * 1000).toISOString().slice(0, 10)
    : 'unknown time';
  return `Run ${run.id}, ${run.ok ? 'ok' : 'failed'}, ${runLatency(run)}, ${compactTokens(run.tokens)} tokens, ${when}`;
}

// Dollars trimmed for phone lines: $5 not $5.0000, $0.0008 kept.
function usd(n: number): string {
  return `$${n.toFixed(4).replace(/\.?0+$/, '')}`;
}

// Per-row cost slot: local runs are free, metered runs show the
// recorded/derived quote, unrated metered runs stay honest with a
// bare tag instead of an invented number.
export function runCost(run: AgentRun): string {
  if (!run.metered) return 'free';
  if (run.cost_usd === null || run.cost_usd === undefined) return 'metered';
  return run.cost_is_upper_bound && run.cost_usd > 0
    ? `up to ${usd(run.cost_usd)}`
    : usd(run.cost_usd);
}

// Pre-send composer line from a route hint: backend + cost signal.
// Same vocabulary as runCost (free / metered / $), with the card
// per-1M range since usage is unknown before generation. Failures
// stay visible but short: signal only, never a send block.
export function hintLine(hint: RouteHintResponse): string {
  if (!hint.ok) {
    const err = hint.error.trim().slice(0, 120) || 'unknown reason';
    return `Next reply unavailable (${err})`;
  }
  if (hint.dynamic) return 'Next reply via TwT · model picked at send';
  const via = `Next reply via ${hint.provider}:${hint.model}`;
  if (!hint.metered) return `${via} · free`;
  if (hint.rate_in_per_1m === null || hint.rate_out_per_1m === null) {
    return `${via} · metered`;
  }
  return `${via} · metered ~${usd(hint.rate_in_per_1m)}–${usd(hint.rate_out_per_1m)}/1M`;
}

// Remaining-budget line for the runs header. Uncapped is stated
// plainly (an unset cap is itself useful to see); a hit cap names
// the block and the figures.
export function budgetLine(budget: BudgetStatus): string {
  if (budget.cap_usd === null || budget.cap_usd === undefined) {
    return 'No spend cap set';
  }
  if (budget.blocked) {
    // Unverifiable spend is not a hit cap (#2043): say which trip
    // fired so this line and the Auto block never contradict.
    const reason = budget.blocked_reason ?? (budget.unknown > 0 ? 'unverifiable' : 'cap_hit');
    if (reason === 'unverifiable') {
      return `Metered spend unverifiable — ${budget.unknown} run${budget.unknown === 1 ? '' : 's'} without a rate; direct Nebius and OpenRouter calls blocked (${usd(budget.spent_usd)} of ${usd(budget.cap_usd)} cap)`;
    }
    return `Budget cap hit — direct Nebius and OpenRouter calls blocked (${usd(budget.spent_usd)} of ${usd(budget.cap_usd)} used)`;
  }
  return `Budget ${usd(budget.remaining_usd ?? 0)} left of ${usd(budget.cap_usd)}`;
}

export interface MeteredTotal {
  total: number;
  unknown: number;
  free: number;
}

// Running metered total over the listed runs. Rounded to whole
// microdollars so the total matches the row sums exactly.
export function meteredTotal(runs: AgentRun[]): MeteredTotal {
  let total = 0;
  let unknown = 0;
  let free = 0;
  for (const r of runs) {
    if (!r.metered) {
      free += 1;
    } else if (r.cost_usd === null || r.cost_usd === undefined) {
      unknown += 1;
    } else {
      total += r.cost_usd;
    }
  }
  return { total: Math.round(total * 1e6) / 1e6, unknown, free };
}

// One quiet Past-runs refetch after a completed send: the backend
// has recorded a new run, so the list would otherwise stay stale
// until a remount. The fresh list replaces, never appends (no
// duplicate rows); failures stay silent — a stale list beats a
// bogus chat error.
export async function refreshRunsQuiet(
  fetchRuns: () => Promise<{ runs: AgentRun[] }>,
  setRuns: (runs: AgentRun[]) => void,
): Promise<void> {
  try {
    setRuns((await fetchRuns()).runs);
  } catch {
    // Past runs stay as they were; live chat still works.
  }
}

export interface RunDecision {
  what: string;
  why: string;
}

// Per-turn what+why lines deep_chat records into extra.decisions.
// Older rows predate them; malformed entries never break the pane.
export function runDecisions(entry: Record<string, unknown>): RunDecision[] {
  const extra = entry.extra as Record<string, unknown> | undefined;
  const raw = extra?.decisions;
  if (!Array.isArray(raw)) return [];
  return raw
    .filter(
      (d): d is { what: unknown; why: unknown } =>
        typeof d === 'object' && d !== null,
    )
    .filter((d) => typeof d.what === 'string' && typeof d.why === 'string')
    .map((d) => ({ what: d.what as string, why: d.why as string }));
}

// Repo scope for Past runs (issue #933): ledger rows record the
// turn repo as "owner/name" while the chat view's repo is the
// short name, so badges show and matching compares the short
// name. Rows without a recorded repo (older turns, non-chat
// scripts) stay visible in the scoped view — unattributed, never
// hidden: absence of a tag must not strand history.
export function shortRunRepo(repo: string | null | undefined): string | null {
  if (!repo) return null;
  const short = repo.includes('/') ? repo.slice(repo.lastIndexOf('/') + 1) : repo;
  return short || null;
}

export function runMatchesRepo(run: AgentRun, repo: string): boolean {
  const short = shortRunRepo(run.repo);
  return short === null || short === repo;
}

export function filterRunsByRepo(
  runs: AgentRun[],
  repo: string,
  showAll: boolean,
): AgentRun[] {
  if (showAll) return runs;
  return runs.filter((r) => runMatchesRepo(r, repo));
}

// Expanded detail for one past run: decisions + full trace.
// Rendered as the list item right after its row so the trace lands
// adjacent to the click target instead of below the whole list.
function RunDetail({ detail, t0 }: { detail: AgentRunDetail; t0: number }) {
  return (
    <li className="detail" data-testid="chat-run-detail">
      <span className="row-title">{detail.id}</span>
      {runDecisions(detail.entry).length > 0 && (
        <div data-testid="chat-run-decisions">
          <span className="row-title">Decisions</span>
          <ul className="session-list">
            {runDecisions(detail.entry).map((d, i) => (
              <li key={i} data-testid={`chat-run-decision-${i}`}>
                <span>{d.what}</span>{' '}
                <span className="row-meta">{d.why}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      <TraceTimeline trace={detail.trace} t0={t0} />
    </li>
  );
}

export function RunsPane({
  runs,
  repo,
  showAllRepos,
  onToggleScope,
  selected,
  detail,
  onSelect,
  onContinue,
  onDelete,
  onClearFinished,
  notice,
  budget,
}: {
  runs: AgentRun[];
  repo: string;
  showAllRepos: boolean;
  onToggleScope: () => void;
  selected: string | null;
  detail: AgentRunDetail | null;
  onSelect: (id: string) => void;
  onContinue: (id: string) => void;
  onDelete: (id: string) => void;
  onClearFinished: () => void;
  notice: string | null;
  budget: BudgetStatus | null;
}) {
  if (runs.length === 0) return null;
  const visible = filterRunsByRepo(runs, repo, showAllRepos);
  const hidden = runs.length - visible.length;
  const t0 = detail && detail.trace.length > 0 ? num(detail.trace[0].ts) : 0;
  const metered = meteredTotal(visible);
  return (
    <section data-testid="chat-runs" className="chat-module">
      <h3>Past runs</h3>
      <p className="row-meta" data-testid="chat-runs-metered-total">
        {budget
          ? `Metered spend ${usd(budget.spent_usd)} (all runs)`
          : `Metered total ${usd(metered.total)} (shown runs)`}
        {!budget && metered.unknown > 0 &&
          ` (+${metered.unknown} unknown rate${metered.unknown === 1 ? '' : 's'})`}
      </p>
      {budget && (
        <p className="row-meta" data-testid="chat-runs-budget">
          {budgetLine(budget)}
        </p>
      )}
      <div className="actions">
        <button
          type="button"
          data-testid="chat-runs-scope"
          aria-pressed={showAllRepos}
          title={
            showAllRepos
              ? `Showing runs from all repos. Press to show only ${repo} runs`
              : `Showing only ${repo} runs. Press to show runs from all repos`
          }
          onClick={() => onToggleScope()}
        >
          All repos
        </button>
        <TapToFire
          label="Clear finished"
          confirm="This clears all finished runs."
          testid="chat-runs-clear"
          onFire={onClearFinished}
        />
      </div>
      {!showAllRepos && hidden > 0 && (
        <p className="row-meta" data-testid="chat-runs-scope-note">
          Scoped to {repo} · {hidden} other-repo run{hidden === 1 ? '' : 's'} hidden
        </p>
      )}
      {notice && (
        <p className="row-meta" data-testid="chat-runs-notice" role="status">
          {notice}
        </p>
      )}
      {visible.length === 0 ? (
        <p className="row-meta" data-testid="chat-runs-empty-scope">
          No runs for {repo} yet.
        </p>
      ) : (
      <ul className="session-list">
        {visible.map((r) => (
          <Fragment key={r.id}>
            <li className={`detail${selected === r.id ? ' selected' : ''}`}>
              <button
                type="button"
                data-testid={`chat-run-${r.id}`}
                aria-label={runButtonLabel(r)}
                aria-pressed={selected === r.id}
                onClick={() => onSelect(r.id)}
              >
                <span className="row-title">
                  {shortRunRepo(r.repo) && (
                    <span className="repo-chip" data-testid={`chat-run-repo-${r.id}`}>
                      {shortRunRepo(r.repo)}
                    </span>
                  )}{' '}
                  {runTitle(r)}
                </span>{' '}
                <span className="row-meta">
                  {r.id} · {runMeta(r)}
                </span>
              </button>
              <div className="actions">
                <button
                  type="button"
                  data-testid={`chat-run-continue-${r.id}`}
                  disabled={!r.has_prompt}
                  title={r.has_prompt ? undefined : 'No stored prompt for this run'}
                  aria-label={`Continue ${r.id}`}
                  onClick={() => onContinue(r.id)}
                >
                  Continue
                </button>
                {!r.has_prompt && <span className="row-meta">No stored prompt for this run.</span>}
                <TapToFire
                  label="Delete"
                  name={`Delete ${r.id}`}
                  confirm="This cannot be undone."
                  testid={`chat-run-delete-${r.id}`}
                  onFire={() => onDelete(r.id)}
                />
              </div>
            </li>
            {selected === r.id && detail && <RunDetail detail={detail} t0={t0} />}
          </Fragment>
        ))}
      </ul>
      )}
    </section>
  );
}

// Unix seconds as a local clock time, with the day when it is not today.
export function clockTime(seconds: number, now: Date = new Date()): string {
  const at = new Date(seconds * 1000);
  const time = at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (at.toDateString() === now.toDateString()) return time;
  return `${time} on ${at.toLocaleDateString([], { month: 'short', day: 'numeric' })}`;
}

function requestSummary(args: Record<string, unknown>): string {
  if (args.kind === 'td') return `Run: ${str(args.command)}`;
  if (args.kind === 'issue') return `File issue: ${str(args.title)}`;
  if (args.kind === 'browser') return `Allow typing and clicking on ${str(args.origin)} for 12 hours`;
  return 'Proposed write';
}

const approvalWarnings = [
  {
    matches: /(?:^|[;&|\s])rm\s+(?=[^;&|\n]*(?:--recursive\b|-[A-Za-z]*[rR]))(?=[^;&|\n]*(?:--force\b|-[A-Za-z]*f))/,
    reason: 'Recursive forced deletion',
  },
  {
    matches: /(?:^|[;&|\s])(?:curl|wget)\b[^;&|\n]*\|\s*(?:\/(?:[\w.-]+\/)+)?(?:bash|sh|zsh|dash|ksh)\b/,
    reason: 'Downloads code and pipes it into a shell',
  },
  {
    matches: /(?:^|[;&|\s])git\s+push\b[^;&|\n]*\s(?:--force(?:-with-lease)?(?:[=\s]|$)|-[A-Za-z]*f[A-Za-z]*(?:\s|$)|\+[^\s]+)/,
    reason: 'Force push can overwrite remote history',
  },
  {
    matches: /(?:^|[;&|\s])(?:cat|bat|head|tail|less|more|sed|awk|grep|source|\.)\s+[^;&|\n]*(?:\B\.env(?:\.[\w.-]+)?(?![\w.-])|\/run\/secrets\/\S+|\bsecrets?\.(?:json|ya?ml|toml|env)(?![\w.-]))/,
    reason: 'Reads a dotenv or secret file',
  },
];

export function ApprovalCard({
  approval,
  decided,
  onDecide,
}: {
  approval: ApprovalPayload;
  decided: string | null;
  onDecide: (decision: 'approve' | 'reject') => void;
}) {
  const reqs = approval.action_requests ?? [];
  return (
    <div className="detail" data-testid="chat-approval" role="alert">
      <span className="row-title">Approval needed</span>
      <ul className="session-list">
        {reqs.map((r, i) => {
          const args = r.args ?? {};
          const command = args.kind === 'td' ? str(args.command) : '';
          const warnings = approvalWarnings.filter(({ matches }) => matches.test(command));
          return (
            // eslint-disable-next-line react/no-array-index-key
            <li key={i} className="row-meta">
              {requestSummary(args)}
              {warnings.map(({ reason }) => (
                <strong className="tone-bad" key={reason}> — Warning: {reason}</strong>
              ))}
            </li>
          );
        })}
      </ul>
      {(approval.proposals ?? []).map((p, i) => (
        // eslint-disable-next-line react/no-array-index-key
        <pre key={i} className="row-meta">
          {p}
        </pre>
      ))}
      {decided ? (
        <p className="row-meta" data-testid="chat-approval-decided">
          {decided}
        </p>
      ) : (
        <div className="actions">
          <TapToFire
            label="Approve"
            confirm="The proposed actions will run."
            testid="chat-approve"
            onFire={() => onDecide('approve')}
          />
          <button type="button" data-testid="chat-reject" onClick={() => onDecide('reject')}>
            Reject
          </button>
        </div>
      )}
    </div>
  );
}

// True while the stream is open but no token has landed yet: the
// assistant placeholder is still empty, so show a typing indicator.
export function awaitingFirstToken(
  streaming: boolean,
  messages: ChatMessage[],
): boolean {
  if (!streaming || messages.length === 0) return false;
  const last = messages[messages.length - 1];
  return last.role === 'assistant' && last.text.length === 0;
}

export function TypingIndicator() {
  return (
    <li
      className="detail typing"
      data-testid="chat-typing"
      aria-live="polite"
      aria-label="Assistant is typing"
    >
      <span className="row-title">Assistant</span>
      <span className="typing-dots" aria-hidden="true">
        <span />
        <span />
        <span />
      </span>
    </li>
  );
}

// No-event watchdog: abort a stream that goes silent this long. Routine
// local prefill exceeds a minute; the backend bounds nothing on this
// path, so 3x that margin separates stall from slowness.
export const STALL_SECONDS = 180;

export function isStalled(lastEventMs: number, nowMs: number): boolean {
  return nowMs - lastEventMs > STALL_SECONDS * 1000;
}

// 409 attach (#1130): resumeStoredTurn only appends assistant-side
// entries, so the stripped user bubble must come back first —
// otherwise the prompt vanishes from the log, transcript, and
// persistence. Idempotent: leaves an existing trailing bubble alone.
export function restoreUserBubble(
  messages: ChatMessage[],
  text: string,
): ChatMessage[] {
  const last = messages[messages.length - 1];
  if (last && last.role === 'user' && last.text === text) return messages;
  return [...messages, { role: 'user' as const, text }];
}

// Retry re-sends the last prompt after a failed stream (deploy cut the
// connection, backend hiccup). Shown only when there is something to
// re-send and nothing running — never auto-runs.
export function shouldShowChatRetry(
  error: string | null,
  streaming: boolean,
  lastSent: string,
): boolean {
  return (
    !streaming && error !== null && error.length > 0 && lastSent.trim().length > 0
  );
}

// Retry reuses the pending exchange: drop the trailing failed pair
// (the last user message equal to lastSent plus its assistant entry,
// empty or partial) so the resend appends exactly one fresh pair.
// Anything else returns untouched — retry then falls back to a
// plain append rather than deleting the wrong messages.
export function stripFailedRetryExchange(
  messages: ChatMessage[],
  lastSent: string,
): ChatMessage[] {
  const n = messages.length;
  if (
    n >= 2 &&
    messages[n - 2].role === 'user' &&
    messages[n - 2].text === lastSent &&
    messages[n - 1].role === 'assistant'
  ) {
    return messages.slice(0, n - 2);
  }
  return messages;
}

// Live-conversation persistence (issue #573): App renders one tab
// at a time, so ChatView unmounts on every tab switch — messages
// used to die with it. The settled exchange persists to
// sessionStorage on every change and restores on mount, so
// Chat->Now->Chat keeps the conversation within the session. Past
// runs stay the archive; the /clear path empties the store along
// with the state. Mock mode neither reads nor writes, so ?mock=1
// demos never touch the real session. Storage failures (private
// mode) only drop persistence — the live conversation still works.
export const CHAT_MESSAGES_KEY = 'buttons.chat.messages.v1';

// A conversation belongs to one repo. With one shared key, a chat
// about backup stayed on screen after switching to glossy, and the
// next question went into backup's thread.
function repoKey(base: string, repo: string): string {
  return repo ? `${base}.${repo}` : base;
}

export function isChatMessage(value: unknown): value is ChatMessage {
  if (!value || typeof value !== 'object') return false;
  const m = value as Record<string, unknown>;
  return (m.role === 'user' || m.role === 'assistant') && typeof m.text === 'string';
}

export function loadChatMessages(repo = ''): ChatMessage[] {
  try {
    if (typeof sessionStorage === 'undefined') return [];
    const raw = sessionStorage.getItem(repoKey(CHAT_MESSAGES_KEY, repo));
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(isChatMessage);
  } catch {
    return [];
  }
}

export function saveChatMessages(messages: ChatMessage[], repo = ''): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.setItem(repoKey(CHAT_MESSAGES_KEY, repo), JSON.stringify(messages));
  } catch {
    // Persistence is best-effort; the live conversation still works.
  }
}

// Conversation thread id (issue #467): the deep_chat thread behind
// the visible log. Persisted beside the #573 message snapshot so a
// tab-switch remount restores the same thread instead of silently
// opening a cold one under the old log. Mock mode neither reads nor
// writes, matching the message snapshot.
export const CHAT_SESSION_KEY = 'buttons.chat.session.v1';

export function loadChatSessionId(repo = ''): string | null {
  try {
    if (typeof sessionStorage === 'undefined') return null;
    const raw = sessionStorage.getItem(repoKey(CHAT_SESSION_KEY, repo));
    return raw && raw.length > 0 ? raw : null;
  } catch {
    return null;
  }
}

export function saveChatSessionId(sessionId: string, repo = ''): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.setItem(repoKey(CHAT_SESSION_KEY, repo), sessionId);
  } catch {
    // Persistence is best-effort; the live conversation still works.
  }
}

export function clearChatSessionId(repo = ''): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.removeItem(repoKey(CHAT_SESSION_KEY, repo));
  } catch {
    // Persistence is best-effort; the live conversation still works.
  }
}

// Composer draft autosave (issue #402): the prompt textbox is local
// useState, so a tab switch (unmount/remount) used to destroy the
// draft. The draft persists to sessionStorage on every change and
// restores on mount; sending clears it. Mirrors the #573 message
// snapshot: same typeof/try-catch guards, mock mode neither reads
// nor writes, storage failures only drop persistence.
export const CHAT_DRAFT_KEY = 'buttons.chat.draft.v1';

export function loadChatDraft(): string {
  try {
    if (typeof sessionStorage === 'undefined') return '';
    return sessionStorage.getItem(CHAT_DRAFT_KEY) ?? '';
  } catch {
    return '';
  }
}

export function saveChatDraft(draft: string): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.setItem(CHAT_DRAFT_KEY, draft);
  } catch {
    // Persistence is best-effort; the live composer still works.
  }
}

export function clearChatDraft(): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    sessionStorage.removeItem(CHAT_DRAFT_KEY);
  } catch {
    // Persistence is best-effort; the live composer still works.
  }
}

// Saved prompt templates (#807): user-saved composer snippets in
// localStorage (survive reload + relaunch), seeded with starters on
// first run. One-tap insert at the caret; a {text} slot in the
// template lands the caret at the slot instead of past the insert.
// Seeds are ordinary entries once stored — deleting them all leaves
// an empty store (no reseed). Same typeof/try-catch guards as the
// sessionStorage snapshots above; mock mode neither reads nor writes.
export interface PromptTemplate {
  id: string;
  label: string;
  text: string;
}

export const CHAT_TEMPLATES_KEY = 'buttons.chat.templates.v1';
export const TEMPLATE_TEXT_SLOT = '{text}';

export const SEED_TEMPLATES: ReadonlyArray<PromptTemplate> = [
  {
    id: 'standup',
    label: 'Standup',
    text: 'Write a standup summary: finished, next, blockers. {text}',
  },
  {
    id: 'review',
    label: 'Review request',
    text: 'Review my uncommitted changes for bugs, edge cases, and missing tests. {text}',
  },
  {
    id: 'explain',
    label: 'Explain',
    text: 'Explain how {text} works in this repo, with file references.',
  },
];

function isPromptTemplate(value: unknown): value is PromptTemplate {
  if (!value || typeof value !== 'object') return false;
  const t = value as Record<string, unknown>;
  return (
    typeof t.id === 'string' &&
    typeof t.label === 'string' &&
    typeof t.text === 'string'
  );
}

export function loadPromptTemplates(): PromptTemplate[] {
  try {
    if (typeof localStorage === 'undefined') return [...SEED_TEMPLATES];
    const raw = localStorage.getItem(CHAT_TEMPLATES_KEY);
    if (!raw) return [...SEED_TEMPLATES];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...SEED_TEMPLATES];
    return parsed.filter(isPromptTemplate);
  } catch {
    return [...SEED_TEMPLATES];
  }
}

export function savePromptTemplates(templates: PromptTemplate[]): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(CHAT_TEMPLATES_KEY, JSON.stringify(templates));
  } catch {
    // Persistence is best-effort; the live panel still works.
  }
}

let templateSeq = 0;

function templateId(): string {
  templateSeq += 1;
  const rand = Math.floor(Math.random() * 1296).toString(36);
  return `t${Date.now().toString(36)}${templateSeq.toString(36)}${rand}`;
}

export function templateLabelForDraft(draft: string, max = 40): string | null {
  const first = draft.split('\n', 1)[0].trim();
  if (!first) return null;
  return first.length > max ? `${first.slice(0, max - 1)}…` : first;
}

export function makeTemplateFromDraft(draft: string): PromptTemplate | null {
  const text = draft.trim();
  const label = templateLabelForDraft(draft);
  if (!text || !label) return null;
  return { id: templateId(), label, text };
}

// Insert a template at the caret: the snippet splices in and the
// caret lands past the insert — or at the first {text} slot, whose
// markers are consumed so typing flows naturally. Markers stay
// intact in the stored template; only the insert consumes them.
export function insertTemplateAt(
  text: string,
  caret: number,
  snippet: string,
): { text: string; caret: number } {
  const at = Math.max(0, Math.min(caret, text.length));
  const slot = snippet.indexOf(TEMPLATE_TEXT_SLOT);
  const consumed = snippet.split(TEMPLATE_TEXT_SLOT).join('');
  const next = text.slice(0, at) + consumed + text.slice(at);
  return { text: next, caret: slot === -1 ? at + consumed.length : at + slot };
}

// Persisted snapshots hold the settled conversation only: a trailing
// empty assistant entry is the live typing placeholder (meaningless
// once streaming stops), so it never reaches sessionStorage. The live
// state keeps it — only the snapshot is trimmed. The transcript render
// uses the same settled view (issue #1434): after an abort or stall
// with zero tokens the placeholder would otherwise stay on screen as
// a dead empty Assistant card, and the in-flight case is unchanged
// because the typing indicator already stands in for the placeholder.
export function settledChatMessages(messages: ChatMessage[]): ChatMessage[] {
  const n = messages.length;
  if (n === 0) return messages;
  const last = messages[n - 1];
  if (last.role === 'assistant' && last.text === '') return messages.slice(0, n - 1);
  return messages;
}

// Interrupted-turn resume (#1015): a persisted log ending on a user
// message means the turn died mid-stream (reload, crash, stall-kill)
// with no reply recorded. Mount surfaces it as a resend banner
// instead of a silently dead prompt. Returns the stranded text.
export function interruptedPrompt(messages: ChatMessage[]): string | null {
  const n = messages.length;
  if (n === 0) return null;
  const last = messages[n - 1];
  if (last.role === 'user' && last.text.trim().length > 0) return last.text;
  return null;
}

// Stall auto-retry budget (#1015): exactly one automatic retry per
// turn — the second stall is a real failure and the error stands so
// the operator retries deliberately instead of burning the loop.
export function shouldAutoRetryStall(autoRetried: boolean): boolean {
  return !autoRetried;
}

// Edit recalls a sent prompt into the composer for fix-and-resend.
// Available on every user bubble once the stream settles.
export function shouldShowChatEdit(streaming: boolean): boolean {
  return !streaming;
}

// Regenerate offers a second chance on a completed reply (a weak
// local-model answer), reusing the retry/send path. Sibling to
// shouldShowChatRetry: never while streaming, never on an empty
// reply, never without a recoverable prompt — and still never
// auto-runs. The failure-retry gate above is untouched.
export function shouldShowChatRegenerate(
  streaming: boolean,
  replyText: string,
  promptText: string,
): boolean {
  return (
    !streaming && replyText.trim().length > 0 && promptText.trim().length > 0
  );
}

// Nearest user prompt above an assistant bubble: regenerate re-sends
// this turn's prompt, not the global lastSent, so older turns keep
// their own second chance. '' when no user turn precedes the bubble.
export function turnPrompt(messages: ChatMessage[], index: number): string {
  for (let i = index - 1; i >= 0; i--) {
    if (messages[i].role === 'user') return messages[i].text;
  }
  return '';
}

// Remount resume decision (#1015): maps a polled turn status to the
// one action the mount effect takes — stream (live turn: re-attach),
// backfill (finished while the page was gone), approval (restore the
// card), or none (unknown session, empty finish, error state keeps
// the interrupted-resend banner).
export type ResumeAction =
  | { kind: 'stream' }
  | { kind: 'backfill'; text: string }
  | { kind: 'approval' }
  | { kind: 'none' };

// 409 from POST /api/chat/stream means a turn is already live on the
// session (retry race, double-send). The caller must attach to that
// turn instead of erroring — the requested work is running. (#1130)
export function isTurnInProgressError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : String(err);
  return /: 409\b/.test(msg);
}

export function resumeActionForStatus(
  status: { session_id: string; state: string; text: string; approval?: unknown } | null | undefined,
  sessionId: string,
): ResumeAction {
  if (!status || status.session_id !== sessionId) return { kind: 'none' };
  if (status.state === 'live') return { kind: 'stream' };
  if ((status.state === 'done' || status.state === 'aborted') && status.text) {
    return { kind: 'backfill', text: status.text };
  }
  if (status.state === 'approval_pending' && status.approval) return { kind: 'approval' };
  return { kind: 'none' };
}

// Streaming progress line: elapsed always, plus phase and token count
// once known. "Working… 45s · prefill · 12 tok".
export function streamProgress(
  elapsedSec: number,
  phase: string | null,
  tokens: number,
): string {
  let line = `Working… ${elapsedSec}s`;
  if (phase) line += ` · ${phase}`;
  if (tokens > 0) line += ` · ${tokens} tok`;
  return line;
}

// First-token wait (issue #1434): while zero tokens have landed the
// stream is open but nothing is streaming yet, so the status line
// says that instead of repeating the backend's "Streaming response"
// phase. Local prefill routinely passes 30s, so past that the line
// escalates from waiting to still waiting, long before the 180s
// stall watchdog fires. The stall-retry phase and every phase after
// the first token pass through untouched.
export const FIRST_TOKEN_WARN_SECONDS = 30;

export function streamPhaseLabel(
  phase: string | null,
  tokens: number,
  elapsedSec: number,
): string | null {
  if (tokens > 0 || phase === 'retrying after stall') return phase;
  return elapsedSec >= FIRST_TOKEN_WARN_SECONDS
    ? 'still waiting for the first token'
    : 'waiting for the first token';
}

// Ticks every second while streaming, so deliberately not a live
// region (the sr-only phase announcer carries screen-reader updates).
export function StreamProgress({
  elapsed,
  phase,
  tokens,
}: {
  elapsed: number;
  phase: string | null;
  tokens: number;
}) {
  return (
    <p className="row-meta" data-testid="chat-progress">
      {streamProgress(elapsed, phase, tokens)}
    </p>
  );
}

// Turn list with per-bubble second chances: Edit on sent prompts,
// Regenerate on completed replies. Both hide while streaming;
// Regenerate also hides when the turn's prompt is not recoverable,
// so there are never dead buttons. Indexed testids follow the
// chat-msg-<role>-<i> neighbor convention.
export function ChatHistory({
  messages,
  streaming,
  onEdit,
  onRegenerate,
}: {
  messages: ChatMessage[];
  streaming: boolean;
  onEdit: (text: string) => void;
  onRegenerate: (text: string) => void;
}) {
  const typing = awaitingFirstToken(streaming, messages);
  const shown = settledChatMessages(messages);
  return (
    <ul className="session-list" data-testid="chat-history">
      {shown.map((m, i) => (
        <li key={i} className="detail" data-testid={`chat-msg-${m.role}-${i}`}>
          <span className="row-title">{m.role === 'user' ? 'You' : 'Assistant'}</span>
          <p>{m.role === 'assistant' ? cleanAgentText(m.text) : m.text}</p>
          {m.role === 'user' && shouldShowChatEdit(streaming) && (
            <div className="actions">
              <button type="button" data-testid={`chat-edit-${i}`} onClick={() => onEdit(m.text)}>
                Edit
              </button>
            </div>
          )}
          {m.role === 'assistant' &&
            shouldShowChatRegenerate(streaming, m.text, turnPrompt(shown, i)) && (
              <div className="actions">
                <button
                  type="button"
                  data-testid={`chat-regenerate-${i}`}
                  onClick={() => onRegenerate(turnPrompt(shown, i))}
                >
                  Regenerate
                </button>
              </div>
            )}
        </li>
      ))}
      {typing && <TypingIndicator />}
    </ul>
  );
}

function newSessionId(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
    return crypto.randomUUID().replace(/-/g, '').slice(0, 12);
  }
  return Math.random().toString(16).slice(2, 14).padEnd(12, '0');
}

// One thread per conversation (issue #467): every send used to mint
// a fresh session id, so each message opened a cold deep_chat thread
// while the log implied one conversation. Sends now reuse the live
// id (restored from the session snapshot across remounts); only New
// chat resets it. Mirrors the AgentDrawer sidRef reuse pattern.
export function resolveChatSessionId(
  current: string | null,
  stored: string | null,
  mint: () => string,
): string {
  if (current) return current;
  if (stored) return stored;
  return mint();
}

export async function pumpStream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  onToken: (token: string) => void,
  onApproval: (payload: ApprovalPayload) => void,
  onPhase: (message: string | null) => void,
  onDone: (text: string) => void,
  onEvent: () => void,
  opts?: { reconciler?: SseReconciler },
): Promise<void> {
  // Default reconciler drops in-stream redeliveries; a caller-shared
  // one additionally drops frames an earlier pump already applied
  // (issue #1208). No-seq frames always pass (old servers). Error
  // frames always deliver (pumpSse) — a redelivered error still ends
  // the turn loudly instead of stranding it.
  const reconciler = opts?.reconciler ?? createSseReconciler();
  await pumpSse(
    reader,
    (ev) => {
      onEvent();
      if (ev.name === 'error') {
        const message = parseJson<{ error?: string }>(ev.data)?.error;
        throw new Error(message && message.length > 0 ? message : ev.data);
      }
      if (ev.name === 'token') {
        onToken(parseJson<{ token?: string }>(ev.data)?.token ?? '');
      }
      if (ev.name === 'approval') {
        const payload = parseJson<ApprovalPayload>(ev.data);
        if (payload) onApproval(payload);
      }
      if (ev.name === 'phase') {
        const msg = parseJson<{ message?: string }>(ev.data)?.message;
        onPhase(msg && msg.length > 0 ? msg : null);
      }
      if (ev.name === 'done') {
        onPhase(null);
        onDone(parseJson<{ text?: string }>(ev.data)?.text ?? '');
      }
    },
    { isFresh: (ev) => reconciler.fresh(ev) },
  );
}

export function stageSeed(seed: string | null, staged: boolean): string | null {
  if (!seed || staged) return null;
  return seed;
}

export default function ChatView({
  repo,
  seed,
  onSeedUsed,
  sendSeed = false,
  initialRuns,
  focusRequest = 0,
  onOpenDiff,
  statusStrip = null,
}: {
  repo: string;
  seed: string | null;
  onSeedUsed: () => void;
  sendSeed?: boolean;
  // Test seam (drawer-precedented): pins the composer-above-runs
  // order without waiting on the runs fetch.
  initialRuns?: AgentRun[];
  // Palette request (issue #810): a nonce bump focuses the prompt,
  // including on a fresh mount after the palette navigates here.
  focusRequest?: number;
  // Dirty-tree hop to the diff modal (#907).
  onOpenDiff?: () => void;
  // One-glance status above the composer (D5): facts arrive from
  // the App-level single sources (health snapshot, badge counts);
  // a tap opens the triage drawer. Absent in older callers/tests.
  statusStrip?: {
    state: StripHealthState;
    label: string;
    attentionCount: number | null;
    openPrCount: number | null;
    onOpenTriage: () => void;
  } | null;
}) {
  // Restored live exchange (#573): the initializer replays the
  // sessionStorage snapshot, so a tab switch (unmount/remount) keeps
  // the conversation. Mock mode starts empty; its effect below loads
  // the canned fixture instead.
  const [messages, setMessages] = useState<ChatMessage[]>(() =>
    useMock() ? [] : loadChatMessages(repo),
  );
  // Interrupted-turn banner (#1015): a persisted log ending on a
  // user message means the turn died mid-stream. Offer one-tap
  // resend instead of a silently dead prompt; cleared on send.
  const [interrupted, setInterrupted] = useState<string | null>(() =>
    useMock() ? null : interruptedPrompt(loadChatMessages(repo)),
  );
  // Stall auto-retry budget (#1015): exactly one automatic retry per
  // turn; reset on every fresh send.
  const autoRetriedRef = useRef(false);
  // Restored composer draft (#402): an explicit seed wins, else the
  // sessionStorage snapshot replays so a tab switch keeps the draft.
  // Mock mode starts empty, matching the message snapshot.
  const [prompt, setPrompt] = useState(
    seed ?? (useMock() ? '' : loadChatDraft()),
  );
  const promptRef = useRef<HTMLTextAreaElement>(null);
  // Shortcuts stage text; Now's explicit Send starts the turn (#1317).
  const seedStagedRef = useRef(false);
  // Palette focus request: each nonce handled once.
  const handledFocusNonce = useRef(0);
  useEffect(() => {
    if (focusRequest !== handledFocusNonce.current) {
      handledFocusNonce.current = focusRequest;
      if (focusRequest > 0) promptRef.current?.focus();
    }
  }, [focusRequest]);
  const [streaming, setStreaming] = useState(false);
  const [phase, setPhase] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Prefetched repo metrics (issue #897): refreshed per repo so
  // the strip above the chips shows current counts; a failed read
  // hides the strip instead of erroring (chips still work).
  const [metrics, setMetrics] = useState<RepoMetricsResponse | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(false);
  useEffect(() => {
    if (useMock()) return;
    let cancelled = false;
    setMetrics(null);
    setMetricsLoading(true);
    void fetchRepoMetrics(repo).then(
      (m) => {
        if (cancelled) return;
        setMetrics(m);
        setMetricsLoading(false);
      },
      () => {
        if (!cancelled) setMetricsLoading(false);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [repo]);
  const [lastSent, setLastSent] = useState('');
  const [runs, setRuns] = useState<AgentRun[]>(initialRuns ?? []);
  // Past-runs repo scope (issue #933): scoped to the selected repo
  // by default, one tap on All repos to widen.
  const [showAllRepos, setShowAllRepos] = useState(false);
  const [budget, setBudget] = useState<BudgetStatus | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<AgentRunDetail | null>(null);
  const [runsNotice, setRunsNotice] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  // @-mention completion (#653): caret-tracked query over the
  // repo-files endpoint; accepting inserts "@path" chip text.
  const [caret, setCaret] = useState<number | null>(null);
  const [mentionFiles, setMentionFiles] = useState<string[]>([]);
  const [mentionTruncated, setMentionTruncated] = useState(false);
  const [mentionActive, setMentionActive] = useState(0);
  const [mentionDismissed, setMentionDismissed] = useState<string | null>(null);
  const pendingCaretRef = useRef<number | null>(null);
  const mention = caret === null ? null : mentionQueryAt(prompt, caret);
  const mentionOpen =
    mention !== null &&
    !streaming &&
    mentionFiles.length > 0 &&
    mentionDismissed !== mention.query;
  // Slash-command menu (#669): leading-"/" token over SLASH_COMMANDS.
  // Unknown tokens match nothing, so the menu stays shut and the
  // text sends normally. Mirrors the mention dismissed/active pattern.
  const [slashActive, setSlashActive] = useState(0);
  const [slashDismissed, setSlashDismissed] = useState<string | null>(null);
  const backendGroupRef = useRef<HTMLDivElement>(null);
  const slashQuery = slashQueryAt(prompt);
  const slashMatches = slashQuery === null ? [] : matchSlashCommands(slashQuery);
  const slashOpen =
    slashQuery !== null &&
    !streaming &&
    slashMatches.length > 0 &&
    slashDismissed !== slashQuery;
  // Saved prompt templates (#807): seeds on first run, user store
  // after. Mock mode keeps seeds without touching localStorage.
  const [templates, setTemplates] = useState<PromptTemplate[]>(() =>
    useMock() ? [...SEED_TEMPLATES] : loadPromptTemplates(),
  );
  const [templatesOpen, setTemplatesOpen] = useState(false);
  // Voice dictation (#659): tap-to-dictate session state. The live
  // recognition object sits in a ref (mute, event-driven — never
  // state); inserted tracks this session's preview suffix for
  // applyDictationResult rebasing.
  const [dictating, setDictating] = useState(false);
  const [dictationHint, setDictationHint] = useState<string | null>(null);
  const dictationRecRef = useRef<DictationRecognition | null>(null);
  const dictationInsertedRef = useRef('');
  const [approval, setApproval] = useState<ApprovalPayload | null>(null);
  const [decided, setDecided] = useState<string | null>(null);
  // Sites this thread's agent may type and click on (#2094).
  const [sites, setSites] = useState<SiteApproval[]>([]);
  async function loadSites(sid: string) {
    setSites((await fetchSiteApprovals(sid)).approvals);
  }
  async function onRevokeSite(origin: string) {
    const sid = sessionRef.current ?? loadChatSessionId(repo);
    if (!sid) return;
    try {
      await revokeSiteApproval(sid, origin);
      await loadSites(sid);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }
  const [elapsed, setElapsed] = useState(0);
  const [tokenCount, setTokenCount] = useState(0);
  // Composer backend picker: per-turn override for the next reply.
  // View-level state, so the choice persists across sends for this
  // view session. Auto = today's ladder, untouched.
  const [backend, setBackend] = useState<ChatBackend>('auto');
  // Pre-send route hint for the composer line. Refetched whenever
  // the picker changes; cleared first so a stale backend never
  // shows under a new selection. Mock mode uses a canned local
  // hint (no network, deterministic ?mock=1).
  const [hint, setHint] = useState<RouteHintResponse | null>(null);
  // Send gate (#2042): the per-backend preflight above is the
  // authority — when it reports the selected backend unavailable,
  // Send stays disabled with the plain reason beside it, instead of
  // failing instantly after the click.
  const backendBlocked = hint !== null && !hint.ok;
  const backendBlockedReason = backendBlocked
    ? `Send unavailable — ${hint.error.trim().slice(0, 120) || 'backend unavailable'}`
    : null;
  // Conversation thread id (#467): one id spans the whole visible
  // conversation; aborts reuse it because only one turn streams at a
  // time. New chat resets it (see onClearChat).
  const sessionRef = useRef<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    if (useMock()) {
      setHint({
        ok: true,
        provider: 'ollama',
        model: 'qwen3:8b',
        metered: false,
        rate_in_per_1m: null,
        rate_out_per_1m: null,
        error: '',
      });
      return;
    }
    setHint(null);
    fetchRouteHint(backend).then(
      (h) => {
        if (!cancelled) setHint(h);
      },
      () => {
        if (!cancelled) {
          setHint({
            ok: false,
            provider: '',
            model: '',
            metered: false,
            rate_in_per_1m: null,
            rate_out_per_1m: null,
            error: 'hint unavailable',
          });
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [backend]);
  // @-mention completions: refetch as the query changes; a fresh
  // query re-arms after Escape. Mock mode stays offline (no
  // dropdown in ?mock=1).
  const mentionQuery = mention?.query;
  useEffect(() => {
    setMentionDismissed(null);
    if (mentionQuery === undefined || useMock()) {
      setMentionFiles([]);
      setMentionTruncated(false);
      return;
    }
    let cancelled = false;
    setMentionActive(0);
    fetchRepoFiles(repo, mentionQuery).then(
      (res) => {
        if (cancelled) return;
        setMentionFiles(res.files);
        setMentionTruncated(res.truncated);
      },
      () => {
        if (cancelled) return;
        setMentionFiles([]);
        setMentionTruncated(false);
      },
    );
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mentionQuery, repo]);
  // After a mention accept, land the caret past the inserted chip.
  useEffect(() => {
    if (pendingCaretRef.current === null) return;
    const pos = pendingCaretRef.current;
    pendingCaretRef.current = null;
    promptRef.current?.setSelectionRange(pos, pos);
    setCaret(pos);
  });
  // A fresh slash token re-arms the menu after Escape and resets
  // the highlight, mirroring the mention-query effect.
  useEffect(() => {
    setSlashDismissed(null);
    setSlashActive(0);
  }, [slashQuery]);
  // Leaving the view mid-dictation stops the mic: no orphan session
  // keeps appending into an unmounted composer.
  useEffect(() => {
    return () => {
      const rec = dictationRecRef.current;
      dictationRecRef.current = null;
      if (rec) {
        try {
          rec.stop();
        } catch {
          // Already ended.
        }
      }
    };
  }, []);
  const abortRef = useRef<AbortController | null>(null);
  const startRef = useRef(0);
  const lastEventRef = useRef(0);
  const stalledRef = useRef(false);

  useEffect(() => {
    const mock = useMock();
    if (mock) setMessages(loadChat().messages);
    let cancelled = false;
    const ctrl = new AbortController();
    (async () => {
      if (!mock) {
        try {
          const live = await fetchAgentRuns();
          if (!cancelled) setRuns(live.runs);
        } catch {
          // Past runs stay hidden; live chat still works.
        }
        try {
          const budget = await fetchBudget();
          if (!cancelled) setBudget(budget);
        } catch {
          // Budget line stays hidden; runs still render.
        }
        // Turn survival (#1015): a stored thread whose turn outlived
        // the page resumes here: live turns re-attach their stream,
        // finished ones backfill. Unknown sessions stay on the
        // interrupted-resend banner.
        try {
          const sid = loadChatSessionId(repo);
          if (sid && !cancelled) await resumeStoredTurn(sid, ctrl.signal, () => cancelled);
        } catch {
          // Resume is best-effort; the snapshot still renders.
        }
        // Not awaited: a staged prompt must not wait on this read.
        const stored = loadChatSessionId(repo);
        if (stored && !cancelled) {
          void loadSites(stored).catch(() => {
            // The line stays hidden; the server still enforces approvals.
          });
        }
      }
      // Resume must finish before a new turn claims the thread (#1317).
      if (cancelled) return;
      const staged = stageSeed(seed, seedStagedRef.current);
      if (staged === null) return;
      seedStagedRef.current = true;
      onSeedUsed();
      if (sendSeed) {
        await sendText(staged);
      } else {
        setPrompt(staged);
        promptRef.current?.focus();
      }
    })();
    return () => {
      cancelled = true;
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Persist the live exchange across tab switches (#573): the view
  // unmounts whenever the tab changes, so every settled change lands
  // in sessionStorage for the initializer above. Clearing the chat
  // persists the empty list, which resets the store.
  useEffect(() => {
    if (useMock()) return;
    saveChatMessages(settledChatMessages(messages), repo);
  }, [messages]);

  // Persist the composer draft across tab switches (#402): every
  // change lands in sessionStorage for the initializer above. An
  // empty composer removes the snapshot, so sending (which clears
  // the prompt) resets the store along with the composer.
  useEffect(() => {
    if (useMock()) return;
    if (prompt === '') clearChatDraft();
    else saveChatDraft(prompt);
  }, [prompt]);

  async function onSelectRun(id: string) {
    setSelected(id);
    setDetail(null);
    try {
      setDetail(await fetchAgentRun(id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function refreshRuns() {
    try {
      setRuns((await fetchAgentRuns()).runs);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function onContinueRun(id: string) {
    try {
      const d = selected === id && detail ? detail : await fetchAgentRun(id);
      const extra = d.entry.extra as Record<string, unknown> | undefined;
      const stored = str(extra?.prompt);
      if (!stored) {
        setRunsNotice('That run has no stored prompt to continue from.');
        return;
      }
      setPrompt(stored);
      setRunsNotice(null);
      promptRef.current?.focus();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function onDeleteRun(id: string) {
    try {
      await deleteAgentRun(id);
      if (selected === id) {
        setSelected(null);
        setDetail(null);
      }
      await refreshRuns();
      setRunsNotice(`Deleted ${id}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function onClearFinished() {
    try {
      const result = await clearAgentRuns();
      setSelected(null);
      setDetail(null);
      await refreshRuns();
      setRunsNotice(`Cleared ${result.cleared} finished run(s).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  // Burst batching (issue #1208): token callbacks coalesce into one
  // state commit per animation frame instead of one commit per token,
  // so a reattach replay burst renders once per frame. flush() lands
  // pending text synchronously — every stream exit flushes, so no
  // path strands text in the frame budget.
  const tokenFlusherRef = useRef<ReturnType<typeof createTokenFlusher> | null>(
    null,
  );
  function tokenFlusher() {
    if (tokenFlusherRef.current === null) {
      tokenFlusherRef.current = createTokenFlusher((text, count) => {
        setTokenCount((c) => c + count);
        setMessages((m) => {
          const next = [...m];
          const last = next[next.length - 1];
          if (!last || last.role !== 'assistant') return m;
          next[next.length - 1] = { role: 'assistant', text: last.text + text };
          return next;
        });
      });
    }
    return tokenFlusherRef.current;
  }

  function appendToken(token: string) {
    tokenFlusher().push(token);
  }

  function backfillDone(text: string) {
    tokenFlusher().flush();
    if (!text) return;
    setMessages((m) => {
      const next = [...m];
      const last = next[next.length - 1];
      if (!last || last.role !== 'assistant' || last.text.length > 0) return m;
      next[next.length - 1] = { role: 'assistant', text };
      return next;
    });
  }

  // One response handler for fresh sends and reattach (#2031): both
  // paths consume the stream with the same token, approval, phase,
  // completion-backfill, and last-event wiring. Callers keep their own
  // abort and error lifecycle around this pump.
  async function pumpIntoChat(reader: ReadableStreamDefaultReader<Uint8Array>) {
    await pumpStream(
      reader,
      appendToken,
      (payload) => {
        setApproval(payload);
        setDecided(null);
      },
      setPhase,
      backfillDone,
      () => {
        lastEventRef.current = Date.now();
      },
    );
  }

  async function streamLive(text: string, sessionId: string) {
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      const resp = await postChatStream(text, repo, sessionId, backend, ctrl.signal);
      if (!resp.ok || !resp.body) throw new Error(`Chat stream failed: ${resp.status}`);
      await pumpIntoChat(resp.body.getReader());
    } catch (err) {
      if ((err as Error).name !== 'AbortError') throw err;
    } finally {
      tokenFlusher().flush();
      abortRef.current = null;
    }
  }

  // Turn survival across page leave (#1015): the server buffers the
  // live turn and keeps finished records queryable, so a remount
  // picks up where the reload cut off instead of stranding an empty
  // reply. Unknown/TTL-swept sessions (404) fall through silently and
  // the interrupted-resend banner stands. The status-to-action mapping
  // is a pure exported helper so the resume branches stay unit-tested.
  async function resumeStoredTurn(
    sid: string,
    outerSignal: AbortSignal,
    isCancelled: () => boolean,
  ) {
    let status;
    try {
      status = await fetchChatSessionStatus(sid);
    } catch {
      return;
    }
    if (isCancelled()) return;
    // One mapping drives every branch below (unit-tested helper).
    const action = resumeActionForStatus(status, sid);
    if (action.kind === 'stream') {
      // The turn outlived the page: pump its replay + live tail with
      // the same mechanics as a fresh send, so tokens land in the
      // trailing placeholder and Stop/stall wiring keeps working.
      sessionRef.current = sid;
      setInterrupted(null);
      setMessages((m) => [...m, { role: 'assistant', text: '' }]);
      setStreaming(true);
      startRef.current = Date.now() - (status.elapsed ?? 0) * 1000;
      lastEventRef.current = Date.now();
      stalledRef.current = false;
      setElapsed(Math.floor(status.elapsed ?? 0));
      setTokenCount(0);
      tokenFlusher().cancel();
      setPhase(status.phase || null);
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      const onOuterAbort = () => ctrl.abort();
      outerSignal.addEventListener('abort', onOuterAbort);
      try {
        const resp = await reattachChatStream(sid, ctrl.signal);
        if (!resp.ok || !resp.body) throw new Error(`Reattach failed: ${resp.status}`);
        await pumpIntoChat(resp.body.getReader());
        await refreshRunsQuiet(fetchAgentRuns, setRuns);
      } catch (err) {
        if ((err as Error).name !== 'AbortError') {
          setError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        outerSignal.removeEventListener('abort', onOuterAbort);
        tokenFlusher().flush();
        if (abortRef.current === ctrl) abortRef.current = null;
        if (!isCancelled()) setStreaming(false);
      }
      return;
    }
    if (action.kind === 'backfill') {
      // The turn finished while the page was gone: backfill the
      // reply the snapshot could not persist (#573 drops the tail).
      const text = action.text;
      setInterrupted(null);
      setMessages((m) => {
        const last = m[m.length - 1];
        if (last?.role === 'assistant' && last.text === text) return m;
        if (last && last.role === 'assistant' && last.text === '') {
          const next = [...m];
          next[next.length - 1] = { role: 'assistant', text };
          return next;
        }
        return [...m, { role: 'assistant', text }];
      });
      return;
    }
    if (action.kind === 'approval' && status?.approval) {
      setInterrupted(null);
      setApproval(status.approval);
      setDecided(null);
      if (status.text) {
        const text = status.text;
        setMessages((m) => [...m, { role: 'assistant', text }]);
      }
    }
    // Error state and none: leave the interrupted banner to offer resend.
  }

  function mockReply() {
    const text = loadChat().messages.find((x) => x.role === 'assistant')?.text ?? 'Mock reply.';
    setMessages((m) => [...m, { role: 'assistant', text }]);
  }

  async function sendText(text: string) {
    setError(null);
    setPhase(null);
    setApproval(null);
    setDecided(null);
    setInterrupted(null);
    autoRetriedRef.current = false;
    setLastSent(text);
    // Reuse the conversation thread (#467): the stored snapshot
    // covers tab-switch remounts; mock mode skips storage (pure mint).
    const sessionId = resolveChatSessionId(
      sessionRef.current,
      useMock() ? null : loadChatSessionId(repo),
      newSessionId,
    );
    sessionRef.current = sessionId;
    if (!useMock()) saveChatSessionId(sessionId, repo);
    setMessages((m) => [...m, { role: 'user', text }]);
    setPrompt('');
    if (useMock()) {
      mockReply();
      return;
    }
    startRef.current = Date.now();
    lastEventRef.current = Date.now();
    stalledRef.current = false;
    setElapsed(0);
    setTokenCount(0);
    tokenFlusher().cancel();
    setStreaming(true);
    setMessages((m) => [...m, { role: 'assistant', text: '' }]);
    try {
      await streamLive(text, sessionId);
      await refreshRunsQuiet(fetchAgentRuns, setRuns);
    } catch (err) {
      if (isTurnInProgressError(err)) {
        // A turn is already live on this session (retry race or
        // double-send): attach to it instead of erroring. Drop the
        // pair just appended, then restore the user bubble (the
        // resume path only appends assistant-side entries) and reuse
        // the mount machinery — it reattaches to live output or
        // backfills the finished answer. If the turn vanished between
        // the 409 and the status poll, offer resend instead of
        // stranding silence. (#1130)
        const ctrl = new AbortController();
        abortRef.current = ctrl;
        try {
          let action: ResumeAction | null = null;
          try {
            action = resumeActionForStatus(
              await fetchChatSessionStatus(sessionId),
              sessionId,
            );
          } catch {
            action = null;
          }
          setMessages((m) => restoreUserBubble(stripFailedRetryExchange(m, text), text));
          if (!action || action.kind === 'none') {
            setInterrupted(text);
            return;
          }
          await resumeStoredTurn(sessionId, ctrl.signal, () => false);
        } finally {
          if (abortRef.current === ctrl) abortRef.current = null;
        }
        return;
      }
      setError(err instanceof Error ? err.message : String(err));
      // A failed turn must not strand the sender (#2042): drop the
      // empty assistant placeholder from state and put the draft
      // back in the composer so nothing typed is lost.
      setMessages((m) => settledChatMessages(m));
      setPrompt(text);
    } finally {
      setStreaming(false);
    }
  }

  async function onSend(e?: React.FormEvent) {
    e?.preventDefault();
    const text = prompt.trim();
    if (!text || streaming || backendBlocked) return;
    await sendText(text);
  }

  function onRetry() {
    if (!lastSent.trim() || streaming) return;
    // Reuse the pending exchange: strip the failed pair first so
    // the resend below appends exactly one fresh pair. Functional
    // updates queue in order, so the strip lands before the appends.
    setMessages((m) => stripFailedRetryExchange(m, lastSent));
    void sendText(lastSent);
  }

  function onPickChip(text: string) {
    if (chipPickAction(text, streaming) === 'fill') {
      setPrompt(text);
      promptRef.current?.focus({ preventScroll: true });
    }
  }

  // New-chat reset (#669): drops the visible conversation and its
  // pending state. Past runs on the backend are untouched. The
  // conversation thread resets too (#467), so the next send mints a
  // fresh session id: a new conversation explicitly starts a new
  // thread.
  function onClearChat() {
    if (streaming) return;
    setMessages([]);
    setPrompt('');
    setError(null);
    setInterrupted(null);
    autoRetriedRef.current = false;
    setLastSent('');
    setApproval(null);
    setDecided(null);
    setSites([]);
    setPhase(null);
    sessionRef.current = null;
    if (!useMock()) clearChatSessionId(repo);
    promptRef.current?.focus();
  }

  function onExportTranscript() {
    downloadTranscript(messages);
  }

  // Slash pick (#669): the token is always cleared first, then the
  // table entry runs its UI action. /attach seeds a bare "@" so the
  // mention dropdown opens; /model lands focus on the picker group.
  function onPickSlash(cmd: string) {
    const found = SLASH_COMMANDS.find((c) => c.cmd === cmd);
    if (!found) return;
    setPrompt('');
    found.run({
      retry: () => onRetry(),
      clear: () => onClearChat(),
      focusModel: () => backendGroupRef.current?.focus(),
      attach: () => {
        if (streaming) return;
        setPrompt('@');
        pendingCaretRef.current = 1;
        promptRef.current?.focus();
      },
      exportTranscript: () => onExportTranscript(),
    });
  }

  // Template save/insert/delete (#807): store mutations persist
  // (outside mock mode); inserts reuse the pending-caret effect so
  // the caret lands at the slot or past the insert.
  function onSaveTemplate() {
    if (streaming) return;
    const made = makeTemplateFromDraft(prompt);
    if (!made) return;
    const next = [...templates, made];
    setTemplates(next);
    if (!useMock()) savePromptTemplates(next);
    promptRef.current?.focus();
  }

  function onInsertTemplate(text: string) {
    if (streaming) return;
    const next = insertTemplateAt(prompt, caret ?? prompt.length, text);
    pendingCaretRef.current = next.caret;
    setPrompt(next.text);
    promptRef.current?.focus();
  }

  function onDeleteTemplate(id: string) {
    if (streaming) return;
    const next = templates.filter((t) => t.id !== id);
    setTemplates(next);
    if (!useMock()) savePromptTemplates(next);
  }

  // @-mention accept: swap the "@query" token for "@path" chip
  // text; the caret lands past the trailing space via the
  // pending-caret effect, which also closes the dropdown.
  function onAcceptMention(path: string) {
    if (caret === null) return;
    const next = insertMention(prompt, caret, path);
    if (!next) return;
    pendingCaretRef.current = next.cursor;
    setPrompt(next.text);
  }

  // Edit recalls a sent prompt into the composer for fix-and-resend;
  // the resend is a normal new turn (history stays append-only).
  // preventScroll keeps the recalled turn in view on phones.
  function onEditPrompt(text: string) {
    if (streaming) return;
    setPrompt(text);
    promptRef.current?.focus({ preventScroll: true });
  }

  // Regenerate re-sends a completed turn's prompt through the same
  // path as failure-retry — manual only, never mid-stream.
  function onRegenerate(text: string) {
    if (!text.trim() || streaming) return;
    void sendText(text);
  }

  // Tap toggles a recognition session: interim results stream into
  // the composer live, finals commit; tap again (or silence
  // auto-end — continuous is false) stops. Mic permission is
  // browser-mediated per tap; there is no app permission flow.
  function onToggleDictation() {
    const active = dictationRecRef.current;
    if (active) {
      try {
        active.stop();
      } catch {
        // Already ended; onend still resets the state below.
      }
      return;
    }
    const Ctor = dictationCtor();
    if (!Ctor) return;
    const rec = new Ctor();
    rec.lang =
      typeof navigator !== 'undefined' && navigator.language
        ? navigator.language
        : 'en-US';
    rec.interimResults = true;
    rec.continuous = false;
    dictationInsertedRef.current = '';
    rec.onresult = (ev) => {
      const { finalText, interimText } = extractDictationText(ev);
      setPrompt((prev) => {
        const applied = applyDictationResult(
          prev,
          dictationInsertedRef.current,
          finalText,
          interimText,
        );
        dictationInsertedRef.current = applied.inserted;
        return applied.next;
      });
      setCaret(null);
    };
    rec.onerror = (ev) => {
      const hintText = dictationErrorHint(ev.error);
      if (hintText) setDictationHint(hintText);
    };
    rec.onend = () => {
      dictationRecRef.current = null;
      dictationInsertedRef.current = '';
      setDictating(false);
    };
    dictationRecRef.current = rec;
    setDictationHint(null);
    try {
      rec.start();
    } catch {
      dictationRecRef.current = null;
      return;
    }
    setDictating(true);
  }

  function stopStream() {
    // Land pending burst text in the current bubble BEFORE aborting:
    // the abort rejects the pump asynchronously, and a late flush
    // would append the old turn's text to whatever bubble the retry
    // opens next.
    tokenFlusher().flush();
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setPhase(null);
  }

  async function onAbort() {
    stopStream();
    const sid = sessionRef.current;
    if (!sid || useMock()) return;
    try {
      await abortChat(sid);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  function onStall() {
    stopStream();
    const sid = sessionRef.current;
    if (
      shouldAutoRetryStall(autoRetriedRef.current) &&
      !useMock() &&
      lastSent.trim().length > 0
    ) {
      // One automatic retry per turn (#1015): the failed pair strips
      // first so the resend appends exactly one fresh pair, mirroring
      // manual retry. The progress line carries the attempt; a second
      // stall is a real failure and the error stands.
      autoRetriedRef.current = true;
      setPhase('retrying after stall');
      setMessages((m) => stripFailedRetryExchange(m, lastSent));
      void sendText(lastSent);
      return;
    }
    setError(
      autoRetriedRef.current
        ? `Stream stalled again after automatic retry — no response for ${STALL_SECONDS}s. Retry manually or pick Cloud.`
        : `Stream stalled — no response for ${STALL_SECONDS}s.`,
    );
    if (!sid || useMock()) return;
    void abortChat(sid).catch(() => {
      // Run already dead; the stall message stands.
    });
  }

  // Elapsed ticker + stall watchdog while streaming.
  useEffect(() => {
    if (!streaming) return;
    const t = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - startRef.current) / 1000));
      if (!stalledRef.current && isStalled(lastEventRef.current, Date.now())) {
        stalledRef.current = true;
        onStall();
      }
    }, 1000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streaming]);

  async function onDecide(decision: 'approve' | 'reject') {
    if (!approval || decided) return;
    if (!approval.approval_id) {
      setError('This approval is no longer available.');
      return;
    }
    setDecided(decision === 'approve' ? 'Approved — running…' : 'Rejected.');
    try {
      const result = await resumeChat(approval.session_id, approval.approval_id, decision);
      setMessages((m) => [...m, { role: 'assistant', text: result.text }]);
      if ((approval.action_requests ?? []).some((r) => r.args?.kind === 'browser')) {
        await loadSites(approval.session_id);
      }
      if (result.approval) {
        setApproval(result.approval);
        setDecided(null);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/: 409\b/.test(msg)) {
        setDecided('Already decided.');
      } else {
        setError(msg);
        setDecided(null);
      }
    }
  }

  // Pin the live reply in view while streaming: the reply renders
  // at the list end and used to demand a manual scroll back up past
  // the runs after every send (#594). Nearest-scroll only moves when
  // the tail is actually out of view.
  useEffect(() => {
    if (!streaming) return;
    bottomRef.current?.scrollIntoView({ block: 'nearest' });
  }, [streaming, messages]);

  return (
    <section data-testid="chat-view">
      <header className="page-head">
        <div>
          <h2>Chat</h2>
          <RepoLabel repo={repo} />
        </div>
        {streaming && (
          <button type="button" data-testid="chat-abort" onClick={() => void onAbort()}>
            Abort
          </button>
        )}
      </header>
      {error && (
        <p className="row-meta" data-testid="chat-error" role="alert">
          Chat failed: {error}
        </p>
      )}
      {shouldShowChatRetry(error, streaming, lastSent) && (
        <button type="button" data-testid="chat-retry" onClick={() => onRetry()}>
          Retry
        </button>
      )}
      {interrupted !== null && !streaming && (
        <p className="row-meta" data-testid="chat-interrupted" role="status">
          Previous turn was interrupted before the reply arrived.{' '}
          <button
            type="button"
            data-testid="chat-interrupted-resend"
            onClick={() => {
              const text = interrupted;
              setInterrupted(null);
              void sendText(text);
            }}
          >
            Resend
          </button>{' '}
          <button
            type="button"
            data-testid="chat-interrupted-dismiss"
            onClick={() => setInterrupted(null)}
          >
            Dismiss
          </button>
        </p>
      )}
      {streaming && (
        <StreamProgress
          elapsed={elapsed}
          phase={streamPhaseLabel(phase, tokenCount, elapsed)}
          tokens={tokenCount}
        />
      )}
      <span className="sr-only" role="status" data-testid="chat-phase">
        {streaming ? streamPhaseLabel(phase, tokenCount, elapsed) : null}
      </span>
      {/* Split console (#839): the conversation canvas keeps the
          main column; past runs and the agent launcher ride the
          side rail instead of stacking below the composer. */}
      <div className="split">
      <div className="chat-main">
      <ChatHistory
        messages={messages}
        streaming={streaming}
        onEdit={(text) => onEditPrompt(text)}
        onRegenerate={(text) => onRegenerate(text)}
      />
      <div ref={bottomRef} data-testid="chat-bottom" aria-hidden="true" />
      {messages.length === 0 && (
        <p className="row-meta" data-testid="chat-empty">
          Ask anything about this repo.
        </p>
      )}
      {approval && (
        <ApprovalCard approval={approval} decided={decided} onDecide={(d) => void onDecide(d)} />
      )}
      {sites.map((site) => (
        <p className="row-meta" data-testid="chat-site-approval" key={site.origin}>
          The agent may type and click on {site.origin} until {clockTime(site.expires_at)}.{' '}
          <button
            type="button"
            className="repo-chip link-chip"
            data-testid="chat-site-revoke"
            onClick={() => void onRevokeSite(site.origin)}
          >
            Stop allowing
          </button>
        </p>
      ))}
      {/* Starters only start conversations: once a thread
          exists the chips would be a third button row (#839). */}
      {messages.length === 0 && (
        <PromptChips disabled={streaming} onPick={onPickChip} />
      )}
      {/* One-glance status (D5): the strip rides above the composer;
          its facts come from the App-level single sources and a tap
          opens the triage drawer. */}
      {statusStrip && (
        <StatusStrip
          healthState={statusStrip.state}
          healthLabel={statusStrip.label}
          attentionCount={statusStrip.attentionCount}
          openPrCount={statusStrip.openPrCount}
          onTap={statusStrip.onOpenTriage}
        />
      )}
      <form className="composer" onSubmit={(e) => void onSend(e)}>
        <label className="row-meta" htmlFor="chat-prompt">
          Prompt{' '}
          <textarea
            id="chat-prompt"
            data-testid="chat-prompt"
            ref={promptRef}
            value={prompt}
            onChange={(e) => {
              setPrompt(e.target.value);
              setCaret(e.target.selectionStart);
            }}
            onSelect={(e) => setCaret(e.currentTarget.selectionStart)}
            onKeyDown={(e) => {
              if (mentionOpen && e.key === 'ArrowDown') {
                e.preventDefault();
                setMentionActive((a) => (a + 1) % mentionFiles.length);
                return;
              }
              if (mentionOpen && e.key === 'ArrowUp') {
                e.preventDefault();
                setMentionActive(
                  (a) => (a - 1 + mentionFiles.length) % mentionFiles.length,
                );
                return;
              }
              if (
                mentionOpen &&
                (e.key === 'Enter' || e.key === 'Tab') &&
                !(e.ctrlKey || e.metaKey)
              ) {
                e.preventDefault();
                onAcceptMention(
                  mentionFiles[mentionActive] ?? mentionFiles[0] ?? '',
                );
                return;
              }
              if (mentionOpen && e.key === 'Escape') {
                e.preventDefault();
                setMentionDismissed(mention?.query ?? '');
                return;
              }
              if (slashOpen && e.key === 'ArrowDown') {
                e.preventDefault();
                setSlashActive((a) => (a + 1) % slashMatches.length);
                return;
              }
              if (slashOpen && e.key === 'ArrowUp') {
                e.preventDefault();
                setSlashActive(
                  (a) => (a - 1 + slashMatches.length) % slashMatches.length,
                );
                return;
              }
              if (
                slashOpen &&
                (e.key === 'Enter' || e.key === 'Tab') &&
                !(e.ctrlKey || e.metaKey)
              ) {
                e.preventDefault();
                onPickSlash(
                  slashMatches[slashActive]?.cmd ?? slashMatches[0]?.cmd ?? '',
                );
                return;
              }
              if (slashOpen && e.key === 'Escape') {
                e.preventDefault();
                setSlashDismissed(slashQuery ?? '');
                return;
              }
              if (isKeyboardSend(e)) {
                e.preventDefault();
                void onSend();
              }
            }}
            disabled={streaming}
          />
        </label>
        {mentionOpen && (
          <MentionDropdown
            files={mentionFiles}
            truncated={mentionTruncated}
            active={mentionActive}
            onPick={(path) => onAcceptMention(path)}
            onHover={(i) => setMentionActive(i)}
          />
        )}
        {slashOpen && (
          <SlashMenu
            commands={slashMatches}
            active={slashActive}
            onPick={(cmd) => onPickSlash(cmd)}
            onHover={(i) => setSlashActive(i)}
          />
        )}
        {templatesOpen && (
          <TemplatePanel
            templates={templates}
            canSave={prompt.trim().length > 0}
            disabled={streaming}
            onSave={() => onSaveTemplate()}
            onInsert={(text) => onInsertTemplate(text)}
            onDelete={(id) => onDeleteTemplate(id)}
          />
        )}
        {/* Composer chrome shed into the agent drawer (D5): the
            pre-send route line and repo metrics render there, one
            glance from the composer, without claiming its rows. */}
        {dictationHint && <DictationHint text={dictationHint} />}
        {/* One composer action row (#839): backend pills ride
            inline with Send instead of owning a second row. */}
        <div className="actions">
          <div
            className="inline-pills"
            role="group"
            aria-label="Chat backend"
            data-testid="chat-backend-picker"
            ref={backendGroupRef}
            tabIndex={-1}
          >
            {CHAT_BACKEND_OPTIONS.map((o) => (
              <button
                key={o.value}
                type="button"
                data-testid={`chat-backend-${o.value}`}
                aria-pressed={backend === o.value}
                disabled={streaming}
                onClick={() => setBackend(o.value)}
              >
                {o.label}
              </button>
            ))}
          </div>
          <span className="control-with-hint">
            <button
              type="submit"
              data-testid="chat-send"
              title="Send (Ctrl+Enter or Cmd+Enter)"
              aria-describedby={!prompt.trim() || streaming || backendBlocked ? 'chat-send-reason' : undefined}
              disabled={streaming || !prompt.trim() || backendBlocked}
            >
              {streaming ? 'Sending…' : 'Send'}
            </button>
            {!streaming && backendBlocked && prompt.trim() && (
              <span id="chat-send-reason" className="row-meta control-hint" data-testid="chat-send-reason">
                {backendBlockedReason}
              </span>
            )}
            {!streaming && !backendBlocked && !prompt.trim() && (
              <span id="chat-send-reason" className="row-meta control-hint" data-testid="chat-send-reason">
                Enter a prompt to send.
              </span>
            )}
            {streaming && (
              <span id="chat-send-reason" className="row-meta control-hint" data-testid="chat-send-reason">
                Reply streaming. Chat controls unlock when it finishes.
              </span>
            )}
          </span>
          {/* Session utilities trail the pills + Send behind a
              hairline divider (#897): one row, three groups. */}
          <div
            className="composer-utils"
            role="group"
            aria-label="Chat utilities"
            data-testid="chat-utils"
          >
          <DictateButton
            recording={dictating}
            disabled={streaming}
            onToggle={() => onToggleDictation()}
          />
          <button
            type="button"
            data-testid="chat-clear"
            title="Clear this conversation (or type /clear)"
            disabled={streaming}
            onClick={() => onClearChat()}
          >
            New chat
          </button>
          <span className="control-with-hint">
            <button
              type="button"
              data-testid="chat-export"
              title={messages.length === 0 ? 'No messages to export.' : 'Download transcript as Markdown (or type /export)'}
              aria-describedby={messages.length === 0 ? 'chat-export-reason' : undefined}
              disabled={messages.length === 0}
              onClick={() => onExportTranscript()}
            >
              Export
            </button>
            {messages.length === 0 && (
              <span id="chat-export-reason" className="row-meta control-hint" data-testid="chat-export-reason">
                No messages to export.
              </span>
            )}
          </span>
          <button
            type="button"
            data-testid="chat-templates"
            title="Saved prompt templates"
            aria-expanded={templatesOpen}
            onClick={() => setTemplatesOpen((o) => !o)}
          >
            Templates
          </button>
          </div>
        </div>
      </form>
      </div>
      <aside className="chat-side" aria-label="Past runs and agent launcher">
      <AgentDrawer
        repo={repo}
        routeHint={hint ? hintLine(hint) : 'Next reply via …'}
        metricsSlot={
          metricsLoading && !metrics ? (
            <p className="row-meta" data-testid="chat-metrics-loading" role="status">
              Loading repo metrics…
            </p>
          ) : metrics ? (
            <RepoMetricsStrip metrics={metrics} onOpenDiff={onOpenDiff} />
          ) : null
        }
      />
      <details data-testid="chat-past-runs">
        <summary>Past runs ({filterRunsByRepo(runs, repo, showAllRepos).length})</summary>
        <RunsPane
          runs={runs}
          repo={repo}
          showAllRepos={showAllRepos}
          onToggleScope={() => setShowAllRepos((s) => !s)}
          selected={selected}
          detail={detail}
          onSelect={(id) => void onSelectRun(id)}
          onContinue={(id) => void onContinueRun(id)}
          onDelete={(id) => void onDeleteRun(id)}
          onClearFinished={() => void onClearFinished()}
          notice={runsNotice}
          budget={budget}
        />
      </details>
      </aside>
      </div>
    </section>
  );
}
