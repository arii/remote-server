"""Multi-turn chat slice on create_deep_agent (spike).

Usage:
  deep_chat.py owner/repo <thread-id> <b64-prompt>
  deep_chat.py owner/repo <thread-id> --resume <approve|reject> [b64-message]
  deep_chat.py --validate-proposal <b64-json-proposal>

What this proves over a stateless one-shot on create_agent:

- create_deep_agent with a persistent SqliteSaver checkpointer keyed
  by thread_id, so conversation memory AND HITL pause state survive
  across one-shot processes (the server spawns per turn / per tap).
- a lean chat profile of at most 8 custom tools (D1): the read-only
  repo set (read_repo_file, grep_repo, list_dir), doc search
  (search_docs), PR reads (pr_read), one allowlisted
  run_repo_command for verify-after-reason, and the single gated
  write tool propose_action — flat schemas only, because schema
  weight is what locks the 8b model up (Gemini round 2026-11-09).
  build_tools builds the tool surface (14 base custom tools + 4
  opt-in visual impact tools, #849), and can be scoped by mode
  (e.g. mode="repo" / include_browser=False for the 10 repo/web tools,
  mode="browser" for the 4 browser tools, #1470);
  build_chat_tools selects the chat profile from it, and
  build_agent mounts only that.
- interrupt_on={"propose_action": approve/reject} mirrors the buttons
  Approve/Reject taps; resume is Command(resume={"decisions": [...]}).

Stdout contract (turn/resume modes): PURE answer text, token chunks
printed as they stream, so the server's existing SSE chunk reader
works unchanged. On a HITL pause the last stdout line is exactly:

  INTERRUPT: {"thread_id": ..., "interrupts": [...]}

and the exit code is 3. Progress/diagnostics go to stderr. Every
invocation is ledgered.

Stdlib-only at import (like s5tools/model_router): langchain,
deepagents, and retrieval import lazily inside the functions that
need them, so system python can import the validators and run
--validate-proposal. Building/running the agent needs the venv.

Harness note: create_deep_agent also installs its built-in tools
(write_todos, ls/read_file/write_file/edit_file/glob/grep, task).
Those run on the default ephemeral StateBackend — scratch state that
never touches disk or the checkout. gate_chat_harness drops them all
from the 8b chat profile (D1): write_todos and the virtual-fs set
are schema weight with no job on this console, and task is ungated
subagent spend. The only repo-write path is propose_action, and it
only formats a proposal; execution stays server-side behind the
existing validated endpoints.
"""

import base64
import json
import os
import re
import sys
import time

from backend.shared import cli

from backend.shared import s5tools  # noqa: E402
from backend.shared import model_router  # noqa: E402
from backend.shared import ledger  # noqa: E402
from backend.shared import browser_origins  # noqa: E402
from backend.agents import observe  # noqa: E402
from backend.shared import runs  # noqa: E402
from backend.agents import tracing  # noqa: E402
from backend.agents import intent  # noqa: E402
from backend.agents import skills_registry  # noqa: E402
from backend.agents import decisions  # noqa: E402
from backend.agents import impact  # noqa: E402
from backend.agents import cobrowse_handoff  # noqa: E402

THREAD_DB = os.path.join(ledger.state_dir(), ".chat_threads", "chat.db")

THREAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Trace middleware nodes consume budget (~4 steps per tool call,
# measured); 40 preserves room for ~9 tool calls per turn.
RECURSION_LIMIT = 40
# Tool-call budget per turn (ToolMessages in thread state). Past this
# the model sees only propose_action plus a nudge: looper models that
# would investigate to the recursion cutoff must propose-or-answer
# instead, and the cutoff becomes near-unreachable (#307). Legit
# repo turns use 1-3 tools; a browser errand needs notes + snapshot +
# several acts, so 8 splits the difference. Counts whole-thread
# history, so a post-approval continuation stays narrowed (it only
# needs to summarize).
CHAT_TOOL_BUDGET = 8
# Past budget the model keeps the read tools plus propose_action, not
# propose_action alone (D1 fix to #307): summarizing "what you already
# gathered" still needs the read tools to re-check a detail.
BUDGET_KEEP_TOOLS = frozenset(
    {
        "read_repo_file",
        "grep_repo",
        "list_dir",
        "search_docs",
        "pr_read",
        "propose_action",
    }
)
BUDGET_SPENT_NUDGE = (
    "Tool budget spent. Investigate further or finish from the evidence "
    "you have: the read tools and propose_action are still available — "
    "call propose_action once with the exact change and stop."
)

# The lean chat profile (D1): the tool names mounted on every chat
# turn, in schema order. Nine or fewer, each flat (top-level scalars,
# no nested objects or arrays-of-objects, at most 6 parameters —
# propose_action and browser_act are exceptions to the parameter
# cap, still flat). Schema weight is what locks qwen3:8b up, so the
# profile is deliberately narrower than the full build_tools surface:
# no web discovery (fetch_url/search_web), no past-turn recall
# (search_turns), and no visual-impact
# tools (they stay on the eval path). Pinned by tests/test_deep_chat.py.
CHAT_TOOL_NAMES = (
    "read_repo_file",
    "grep_repo",
    "list_dir",
    "search_docs",
    "pr_read",
    "run_repo_command",
    "propose_action",
    "browser_snapshot",
    "browser_act",
)
CHAT_MAX_TOOLS = 9
# Default parameter cap; action exceptions remain flat.
CHAT_MAX_TOOL_PARAMS = 6
CHAT_TOOL_PARAM_CAPS = {"propose_action": 10**6, "browser_act": 10}
# browser_act ops that send no input to the page. Every other op
# needs the page's site approved for the chat thread (#2066).
BROWSER_UNGATED_OPS = ("navigate", "wheel")
# Sliding window over checkpoint history, applied at turn start.
# Checkpoints append indefinitely; without this long threads blow
# the context window. ~5-10 turns of history. The count is a guard
# on top of the derived history token share (context_budget), not
# an independent budget.
MAX_HISTORY_MESSAGES = 40
# Tool results carried into the salvage pass after a recursion cutoff.
SALVAGE_TOOL_TAIL = 12

# Propose-only maintainer sweep (roadmap item 7): read-only checks
# the agent can actually run, findings via propose_action (which
# always needs human approval). Scheduling is a deploy concern;
# this is the runnable mode.
SUPERVISOR_BRIEF = (
    "You are the repo maintainer on a scheduled sweep. Work read-only "
    "with list_dir/grep_repo/read_repo_file; no task tracking tools — "
    "just work the checks in order. Checks: (1) TODO/FIXME/XXX/HACK "
    "markers — report file:line for each; (2) docs drift — docs/*.md "
    "paths that no longer exist in the checkout. Then either report "
    "all-clean or call propose_action(kind='issue') once per real "
    "finding (title + file:line evidence). Propose, never fix; end "
    "with a summary."
)
EXIT_NEEDS_APPROVAL = 3

# Single-sourced from backend/exec/engine.py ALLOWED_TD_COMMANDS
# (the truth): the hand mirror drifted — it accepted a shape the
# engine rejected, so an approved proposal could never run (#477).
# ALLOWED_TD is the engine's list itself, never a copy (same
# pattern as ask_investigator.py #521).
# engine.py is stdlib-only, so the stdlib-only import contract holds.
# Imported lazily in _td_res(): CLI validation paths (bad prompt/repo)
# must run with stdlib+siblings only, no repo root on sys.path.
_TD_RES_CACHE = None


def _td_res():
    """Compiled allowlist shapes, loaded on first proposal validation."""
    global _TD_RES_CACHE
    if _TD_RES_CACHE is None:
        from backend.exec.engine import ALLOWED_TD_COMMANDS as ALLOWED_TD

        _TD_RES_CACHE = [_td_shape_re(s) for s in ALLOWED_TD]
    return _TD_RES_CACHE


# The buttons confirm pattern: Approve tap -> approve, Decline tap ->
# reject. Batched mode (deepagents default): one interrupt per model
# turn, value is a HITLRequest, resumed with {"decisions": [...]}
# matched to action_requests by position.
INTERRUPT_ON = {
    "propose_action": {
        "allowed_decisions": ["approve", "reject"],
        "description": "Review the proposed write action before it runs.",
    }
}

# deepagents resolves harness profiles by the BUILT instance's
# (provider, identifier): ChatOllama -> ollama:<model>, ChatOpenAI
# (our Nebius path) -> openai:<model>. Translate our spec provider
# names; anything else passes through for custom model classes.
PROFILE_PROVIDERS = model_router.PROFILE_PROVIDERS


def gate_chat_harness(spec):
    """Drop the deepagents built-ins for one chat model (D1).

    Venv-only. Registers an exact provider:model harness profile
    excluding the built-in tools: task (spawns an ungated
    general-purpose subagent — unbounded spend with no approval
    gate), write_todos, and the whole virtual-fs set (scratch the
    model could mistake for repo state; schema weight with no job
    on this console). The deny-write permission stays as defense
    in depth in case a fs tool is ever re-enabled. (#306, D1)
    """
    from deepagents import HarnessProfileConfig, register_harness_profile
    from deepagents.middleware.filesystem import FilesystemPermission

    provider = PROFILE_PROVIDERS.get(spec["provider"], spec["provider"])
    register_harness_profile(
        f"{provider}:{spec['model']}",
        HarnessProfileConfig(
            excluded_tools={
                "task",
                "write_todos",
                "ls",
                "read_file",
                "write_file",
                "edit_file",
                "delete",
                "glob",
                "grep",
            }
        ),
    )
    return [FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")]


SYSTEM = (
    "You are helping Ari from his phone. Be terse, no filler. "
    "Answer the question directly; when it is about the repo, "
    "investigate read-only first "
    "(list_dir, grep_repo, read_repo_file, search_docs; "
    'pr_read for GitHub questions: number="open" lists the open pull '
    'requests, "issues" the open issues, a number reads one PR; '
    "run_repo_command for an "
    "allowlisted verification command). "
    "You cannot change, deploy, or post anything yourself — the only "
    "repo write path is the propose_action tool: call it once with the "
    "exact change and STOP; a human approves or rejects it. The shared "
    "browser (the Buttons browser view) is human-driven; if asked about "
    "it, say what you would check there and let the human drive. "
    "browser_act may type, click, or press keys only on a site the human "
    "approved for this chat: call propose_action(kind='browser', "
    "origin='https://host') once for that site and STOP. "
    "Always invoke tools through the function-calling interface. "
    "Never write a tool call out as JSON text. "
    "If a grep pattern has no matches, retry with a shorter distinctive "
    "fragment. "
    "Keep replies readable on a phone: short paragraphs or a short "
    "list, no wide tables."
)

# Trivial-turn system prompt: no tools, no repo context, no history.
TRIVIAL_SYSTEM = (
    "You are helping Ari from his phone. Be terse, no "
    "filler. Answer briefly in one or two sentences."
)


def _short_err(exc, limit=160):
    """Cap exception detail for Sorry lines (the prefix is kept verbatim,
    so eval gates still classify the run as invalid, not failed)."""
    text = str(exc)
    return text if len(text) <= limit else text[:limit] + "…"


DECISION_TYPES = ("approve", "edit", "reject", "respond")


def valid_thread_id(tid):
    """Thread ids double as chat session ids (same charset as before)."""
    return isinstance(tid, str) and bool(THREAD_RE.match(tid))


def _td_shape_re(shape):
    parts = []
    for tok in shape.split():
        if tok == "N":
            parts.append(r"[1-9][0-9]*")
        else:
            parts.append(re.escape(tok))
    return re.compile(r"\s+".join(parts) + r"\Z")


DISPATCH_TASK_LIMIT = 4000


def _valid_pr_number(value):
    """Positive-int PR number — single-sourced (D4)."""
    from backend.exec.validate import valid_pr_number

    return valid_pr_number(value)


REVIEW_EVENTS = ("comment", "request-changes")

# Structured review verdict (issue #1268): fixed task, no format
# instructions — the schema binds at the protocol layer, so the
# prompt carries zero JSON scaffolding. Keep flat: qwen3:8b locks
# up on nested schemas (Gemini round 2026-11-09).
REVIEW_PR_TASK = (
    "Review this PR for bugs. Reply APPROVE when the diff is sound, "
    "BLOCK with the exact reason when it is not.\n\n{pr}"
)


def validate_proposal(payload):
    """Validate a propose_action payload. Returns (ok, text).

    ok=True: text is the formatted PROPOSE block (the same shape the
    server already parses for Ask proposals). ok=False: text is a
    REJECTED reason. Never raises on odd inputs; never executes.
    """
    if not isinstance(payload, dict):
        return False, "REJECTED: proposal must be an object"
    kind = payload.get("kind")
    if kind == "issue":
        title = payload.get("title")
        body = payload.get("body")
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            return False, "REJECTED: issue needs a title (1-120 chars)"
        if not isinstance(body, str) or not body.strip() or len(body) > 4000:
            return False, "REJECTED: issue needs a body (1-4000 chars)"
        return True, (
            f"PROPOSE issue\nTITLE: {title.strip()}\nBODY:\n{body.strip()}\nEND PROPOSE"
        )
    if kind == "td":
        command = payload.get("command")
        if not isinstance(command, str) or not command.strip() or len(command) > 300:
            return False, "REJECTED: td needs a command (1-300 chars)"
        command = " ".join(command.split())
        for rx in _td_res():
            if rx.match(command):
                return True, (f"PROPOSE td\nCOMMAND: {command}\nEND PROPOSE")
        return False, (
            "REJECTED: td command is not an allowlisted shape "
            "(verbatim, changing only N to digits)"
        )
    if kind == "comment":
        repo = payload.get("repo")
        pr = payload.get("pr_number")
        body = payload.get("body")
        if not s5tools.valid_repo(repo):
            return False, "REJECTED: comment needs a repo (owner/name)"
        if not _valid_pr_number(pr):
            return False, ("REJECTED: comment needs a PR number (positive int)")
        if not isinstance(body, str) or not body.strip() or len(body) > 4000:
            return False, "REJECTED: comment needs a body (1-4000 chars)"
        return True, (
            f"PROPOSE comment\nREPO: {repo}\nPR: {pr}\n"
            f"BODY:\n{body.strip()}\nEND PROPOSE"
        )
    if kind == "review":
        repo = payload.get("repo")
        pr = payload.get("pr_number")
        event = payload.get("review_event")
        body = payload.get("body")
        if not s5tools.valid_repo(repo):
            return False, "REJECTED: review needs a repo (owner/name)"
        if not _valid_pr_number(pr):
            return False, ("REJECTED: review needs a PR number (positive int)")
        if event not in REVIEW_EVENTS:
            return False, (
                "REJECTED: review event must be 'comment' or 'request-changes'"
            )
        if not isinstance(body, str) or not body.strip() or len(body) > 4000:
            return False, "REJECTED: review needs a body (1-4000 chars)"
        return True, (
            f"PROPOSE review\nREPO: {repo}\nPR: {pr}\nEVENT: {event}\n"
            f"BODY:\n{body.strip()}\nEND PROPOSE"
        )
    if kind == "browser":
        try:
            origin = browser_origins.normalize_origin(payload.get("origin"))
        except ValueError as exc:
            return False, f"REJECTED: browser {exc}"
        return True, f"PROPOSE browser\nORIGIN: {origin}\nEND PROPOSE"
    return False, (
        "REJECTED: kind must be 'issue', 'td', 'comment', 'review', or 'browser'"
    )


def decision_for_verdict(verdict, message=""):
    """Map a buttons tap to one HITL decision. Raises ValueError."""
    if verdict == "approve":
        return {"type": "approve"}
    if verdict == "reject":
        note = (
            message
            if isinstance(message, str) and message.strip()
            else "Declined by reviewer."
        )
        return {"type": "reject", "message": note[:500]}
    raise ValueError(f"bad verdict {verdict!r}: want 'approve'/'reject'")


def approved_proposal_blocks(action_requests):
    """Validated PROPOSE/REJECTED texts for approved interrupt requests.

    Pure: the model decides what to SAY after approval, so the server
    cannot rely on the reply carrying anything machine-readable.
    This re-validates the approved args deterministically so _cmd_resume
    can print the executable blocks itself.
    """
    texts = []
    for req in action_requests or []:
        if not isinstance(req, dict):
            continue
        _ok, text = validate_proposal(req.get("args", {}))
        texts.append(text)
    return texts


def record_browser_approvals(thread_id, action_requests):
    """Record the sites of approved kind='browser' requests (#2066).

    Runs on an approve resume, before the agent continues, so
    browser_act can send input to the site in the same turn.
    """
    for req in action_requests or []:
        args = req.get("args") if isinstance(req, dict) else None
        if isinstance(args, dict) and args.get("kind") == "browser":
            ok, _text = validate_proposal(args)
            if ok:
                browser_origins.approve(thread_id, args["origin"])


def browser_input_refusal(thread_id, target):
    """Why browser input is refused on the target's current page, or "".

    Reads the live page URL through the snapshot route and allows
    input only when its origin is approved for this thread. A page
    whose origin cannot be read is refused.
    """
    if not thread_id:
        return "REJECTED: browser input needs a chat thread with an approved site"
    snap = cobrowse_handoff.browser_snapshot_impl(target=target)
    try:
        origin = browser_origins.origin_of_url(json.loads(snap)["url"])
    except (ValueError, KeyError, TypeError):
        return (
            "REJECTED: cannot tell which site the browser is on, so input "
            f"is not allowed ({snap[:200]})"
        )
    if browser_origins.is_approved(thread_id, origin):
        return ""
    return (
        f"REJECTED: the human has not approved typing and clicking on {origin} "
        f"in this chat. Call propose_action(kind='browser', origin='{origin}') "
        "once, then STOP and wait."
    )


def resume_payload(decisions):
    """Wrap per-request decisions for Command(resume=...)."""
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("decisions must be a non-empty list")
    for d in decisions:
        if not isinstance(d, dict) or d.get("type") not in DECISION_TYPES:
            raise ValueError(f"bad decision: {d!r}")
    return {"decisions": decisions}


def format_tool_error(error: str, **kwargs) -> str:
    """Format an actionable structured error diagnostic for agent tools (#1470).

    Returns a JSON string `{"ok": false, "error": ..., ...}` so models receive
    structured failure metadata instead of unformatted error tokens.
    """
    payload = {"ok": False, "error": str(error)}
    payload.update(kwargs)
    return json.dumps(payload)


def build_tools(
    checkout,
    *,
    impact_tools=False,
    mode="all",
    include_browser=None,
    thread_id=None,
):
    """The custom tools. Venv-only (imports langchain + retrieval).

    Modes and scopes (#1470):
    - Default mode="all" (or include_browser=True): registers 14 base tools
      (10 repo/web inspection tools plus 4 browser tools: browser_snapshot,
      browser_act, browser_notes, request_human_cobrowse_handoff).
    - mode="repo" / mode="code" or include_browser=False: registers the lean
      10 repo/web inspection tools (excluding browser-driving tools).
    - mode="browser" / mode="cobrowse": registers the 4 browser-driving tools.
    - impact_tools=True: adds the 4 visual-impact tools (run_ux_capture,
      diff_versions, ask_diff, lighthouse_read) for UI impact passes (#849).

    Tool failures return standardized structured JSON diagnostics
    ({"ok": false, "error": ...}) so models receive actionable error
    contracts rather than unstructured error strings.
    """
    valid_modes = {"all", "repo", "code", "browser", "cobrowse"}
    if mode not in valid_modes:
        raise ValueError(f"unknown mode: {mode!r}; choose from {sorted(valid_modes)}")

    with_browser = (
        include_browser
        if include_browser is not None
        else (mode in ("all", "browser", "cobrowse"))
    )
    with_repo = mode in ("all", "repo", "code")

    from langchain_core.tools import tool  # noqa: E402

    from backend.agents import retrieval  # noqa: E402

    allowed = s5tools.allowed_commands_text()

    @tool
    def read_repo_file(path: str, offset: int = 0) -> str:
        """Read a file from the repo checkout (read-only).

        Args:
            path: Repo-relative path, e.g. buttons/server.py.
            offset: Char offset for windows past the head (#1249).
        """
        res = s5tools.read_repo_file(checkout, path, offset=offset)
        if res.startswith("REJECTED:"):
            return format_tool_error(res, path=path, offset=offset)
        return res

    @tool
    def grep_repo(pattern: str) -> str:
        """Search file contents in the repo checkout (read-only grep).

        If a long pattern has no matches, retry with a shorter
        distinctive fragment.

        Args:
            pattern: Literal search text.
        """
        return s5tools.grep_repo(checkout, pattern)

    @tool
    def list_dir(path: str = "") -> str:
        """List files in a repo checkout directory (read-only).

        Args:
            path: Repo-relative directory, '' for the checkout root.
        """
        return s5tools.list_dir(checkout, path or "")

    @tool
    def search_docs(query: str, repo: str = "") -> str:
        """Search S5 runbooks and docs for how-to and process answers.

        Args:
            query: Short question (2-10 words).
            repo: Optional owner/name (or bare checkout name) to
                search one repo; blank searches this checkout.
        """
        try:
            if repo:
                target = s5tools.checkout_for(retrieval.normalize_repo(repo))
            else:
                target = checkout
        except ValueError as exc:
            return format_tool_error(
                f"doc search unavailable: {exc}", query=query, repo=repo
            )
        try:
            return retrieval.search_td(query, target, top_k=3)
        except Exception as exc:
            return format_tool_error(
                f"doc search unavailable: {exc}", query=query, repo=repo
            )

    @tool
    def propose_action(
        kind: str,
        title: str = "",
        body: str = "",
        command: str = "",
        repo: str = "",
        pr_number: int = 0,
        review_event: str = "",
        origin: str = "",
    ) -> str:
        """Propose the ONE write action this turn needs (human-approved).

        Call at most once per turn, after read-only investigation, then
        STOP and wait for the human's approve/reject decision. Never
        executes anything: on approval this only returns the validated
        proposal text for the server to run.

        Args:
            kind: 'issue' (file a GitHub issue), 'td' (run one
                allowlisted td command), 'comment' (post a PR comment), 'review' (submit a
                PR review: comment or request-changes only, never
                approve), or 'browser' (allow browser_act to type,
                click and press keys on one site for this chat).
            title: Issue title (kind='issue').
            body: Issue body markdown (kind='issue'), PR comment
                markdown (kind='comment'), or review body
                (kind='review').
            command: Exact td command (kind='td'; allowlisted shapes
                only, changing N to digits).
            repo: Target repo owner/name (kind='comment' or 'review').
            pr_number: Target PR number, positive int
                (kind='comment', 'review').
            review_event: 'comment' or 'request-changes'
                (kind='review').
            origin: Site as http(s)://host[:port], no path
                (kind='browser').
        """
        ok, text = validate_proposal(
            {
                "kind": kind,
                "title": title,
                "body": body,
                "command": command,
                "repo": repo,
                "pr_number": pr_number,
                "review_event": review_event,
                "origin": origin,
            }
        )
        if not ok:
            return format_tool_error(text, kind=kind)
        return text

    @tool
    def run_repo_command(command: str) -> str:
        """Run an allowlisted verification command in the repo checkout.

        Use AFTER reasoning to verify a claim — run the failing test,
        check git state — not to explore; read and grep first. Never
        executes anything else: anything outside the allowlist comes
        back as REJECTED text. Read-only in effect (tests may write
        caches); source edits still go through propose_action.

        Args:
            command: Full command line; must start with one of:
                {allowed}.
        """
        res = s5tools.run_repo_command(checkout, command)
        if res.startswith("REJECTED:"):
            return format_tool_error(
                res,
                command=command,
                allowed=s5tools.allowed_commands_text(),
                hint="Use an allowlisted command prefix or test path; do not retry with arbitrary shell operators.",
            )
        if res.startswith("TIMEOUT"):
            return format_tool_error(
                res, command=command, timeout_s=s5tools.CHECK_TIMEOUT
            )
        if res.startswith("exec failed:"):
            return format_tool_error(res, command=command)
        return res

    run_repo_command.description = run_repo_command.description.format(allowed=allowed)

    @tool
    def fetch_url(url: str) -> str:
        """Fetch a URL's text: upstream docs, API references, changelogs.

        Use when you have a URL in hand (never guess deep links;
        use search_web to discover one). Returns decoded text capped
        at 256KB with a truncation marker; private/loopback/metadata
        addresses, non-http(s) schemes, and failures come back as
        FETCH_ERROR text. No search, no JS rendering, no auth, no POST.

        Args:
            url: Full http(s) URL to GET.
        """
        res = s5tools.fetch_url(url)
        if res.startswith("FETCH_ERROR:"):
            return format_tool_error(res, url=url)
        return res

    @tool
    def search_web(query: str, limit: int = 5) -> str:
        """Search the web for URLs about a topic (keyless discovery).

        Use when you need upstream docs, changelogs, or references
        you don't already have a URL for. Returns ranked
        title/URL/snippet hits; then call fetch_url on a hit to read
        it. Failures come back as SEARCH_ERROR text, no matches as
        "no results".

        Args:
            query: Search keywords, e.g. "ollama changelog".
            limit: Max hits, 1-10 (default 5).
        """
        res = s5tools.search_web(query, limit=limit)
        if res.startswith("SEARCH_ERROR:"):
            return format_tool_error(res, query=query)
        return res

    @tool
    def search_turns(query: str, kind: str = "", limit: int = 5) -> str:
        """Search past agent turns for prior outcomes (read-only recall).

        Use when the user asks about earlier work: how something was
        fixed before, what triage concluded, whether this failure was
        seen already — or what the browser did before ("what did we
        do on linkedin"). Keyword match over each turn's script,
        model, thread, prompt, final answer, and tool names, newest
        first, capped lines.

        Args:
            query: Keywords from the earlier outcome, e.g. "triage verdict".
            kind: Optional row-kind filter, e.g. "deep-agent-run".
            limit: Max hits, 1-5 (default 5).
        """
        if not isinstance(query, str) or not query.strip():
            return format_tool_error(
                "usage: search_turns(query='...') requires non-empty query",
                query=query,
            )
        return runs.search_turns(query, kind=kind, limit=limit)

    @tool
    def pr_read(number: str, repo: str = "", diff: bool = False) -> str:
        """Read GitHub PRs and issues: list what is open, or one PR.

        number="open" lists the repo's open pull requests with draft,
        CI, review and merge state: use it for "which PRs are open /
        ready to merge". number="issues" lists the open issues. A PR
        number reads that one PR: title, author, state, reviews, checks.
        Read-only; never comments or edits. Reviewers: pass diff=True
        with a PR number to also get the capped patch.

        Args:
            number: "open", "issues", or a PR number as digits, e.g. "9826".
            repo: Optional owner/name (or bare checkout name); blank
                reads the turn's repo.
            diff: Also return the capped unified diff (one PR only).
        """
        target = repo or s5tools.repo_for_checkout(checkout)
        word = str(number or "").strip().lower()
        if word in s5tools.PR_LIST_WORDS or word in s5tools.ISSUE_LIST_WORDS:
            kind = "issues" if word in s5tools.ISSUE_LIST_WORDS else "prs"
            res = s5tools.list_open(kind, target)
            if res.startswith("PR_ERROR:"):
                return format_tool_error(res, number=number, repo=repo)
            return res
        res = s5tools.read_pr(number, target, diff=diff)
        if res.startswith("PR_ERROR:"):
            return format_tool_error(res, number=number, repo=repo)
        return res

    @tool
    def browser_snapshot(target: str = "grid") -> str:
        """See the selected browser page (read-only).

        Use when the user asks about the browser view or before
        driving it: returns the live page URL, title, and up to 100
        click targets with coordinates. Grid uses the live shared
        viewer; paired uses the connected Buttons pair Chrome tab.
        Returns page text.

        Args:
            target: 'grid' for the shared viewer or 'paired' for My Chrome.
        """
        res = cobrowse_handoff.browser_snapshot_impl(target=target)
        if (
            res.startswith("SNAPSHOT_ERROR:")
            or res.startswith("BROWSER_ERROR:")
            or res.startswith("REJECTED:")
        ):
            return format_tool_error(res, target=target)
        return res

    @tool
    def browser_act(
        op: str,
        url: str = "",
        x: int = 0,
        y: int = 0,
        text: str = "",
        key: str = "",
        code: str = "",
        dx: int = 0,
        dy: int = 0,
        target: str = "grid",
    ) -> str:
        """Drive the selected browser page (announce-then-act).

        Say what you are about to do in chat, then call once per
        step, then report what the page shows. Refuses while the
        human drives (PAUSED) — narrate instead of retrying. Never
        automates past login walls, payments, or sends: hand those
        to the human in chat. click, type and key are refused until
        the human approves the page's site for this chat through
        propose_action(kind='browser'); navigate and wheel are not.

        Args:
            op: 'navigate' (http(s) url required), 'click' (x, y
                from browser_snapshot targets), 'type' (text into
                the focused field), 'key' (key + code, e.g. Enter),
                'wheel' (scroll at x, y by dx, dy).
            url: Full http(s) URL for navigate.
            x: Target center-x for click/wheel.
            y: Target center-y for click/wheel.
            text: Text to type into the focused field.
            key: Key name for key, e.g. 'Enter'.
            code: Physical code, e.g. 'Enter' (defaults to key).
            dx: Horizontal scroll amount for wheel.
            dy: Vertical scroll amount for wheel.
            target: 'grid' for the shared viewer or 'paired' for My Chrome.
        """
        if op not in BROWSER_UNGATED_OPS:
            refusal = browser_input_refusal(thread_id, target)
            if refusal:
                return format_tool_error(refusal, op=op, target=target)
        res = cobrowse_handoff.browser_drive_impl(
            op,
            url=url,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            text=text,
            key=key,
            code=code,
            target=target,
        )
        if (
            res.startswith("REJECTED:")
            or res.startswith("PAUSED:")
            or res.startswith("DRIVE_ERROR:")
            or res.startswith("BROWSER_ERROR:")
        ):
            return format_tool_error(res, op=op, target=target)
        return res

    @tool
    def browser_notes(site: str = "", note: str = "") -> str:
        """Per-site browser memory: read before driving, save lessons.

        Read first (blank site lists everything): what worked here
        before — login quirks, selectors that land, pages that fight
        automation. Save after the human confirms a lesson (handoff
        outcomes are the main source): one or two sentences.

        Args:
            site: Page host or purpose, e.g. 'linkedin'; blank to
                list all notes.
            note: Lesson text to save; blank to read.
        """
        res = cobrowse_handoff.browser_notes_impl(site, note)
        if res.startswith("REJECTED:") or res.startswith("BROWSER_ERROR:"):
            return format_tool_error(res, site=site)
        return res

    @tool
    def request_human_cobrowse_handoff(
        thread_id: str, reason: str, current_url: str = ""
    ) -> str:
        """Park the browser agent on a human handoff (#1097).

        Call IMMEDIATELY on a login wall, MFA/2FA prompt, CAPTCHA,
        payment confirmation, or ambiguous UI you cannot resolve
        after one retry — do not keep retrying or guess credentials.
        Pauses agent driving and shows the human a waiting banner;
        their Hand Back resumes you with a mandatory re-snapshot.

        Args:
            thread_id: Co-browse session/thread owning the browser.
            reason: Why a human is needed (shown in the banner).
            current_url: Page the agent is stuck on (may be blank).
        """
        res = cobrowse_handoff.request_human_cobrowse_handoff_impl(
            thread_id, reason, current_url=current_url
        )
        if res.startswith("HANDOFF_ERROR:") or res.startswith("REJECTED:"):
            return format_tool_error(res, thread_id=thread_id)
        return res

    repo_tools = [
        read_repo_file,
        grep_repo,
        list_dir,
        search_docs,
        propose_action,
        run_repo_command,
        fetch_url,
        search_web,
        search_turns,
        pr_read,
    ]
    browser_tools = [
        browser_snapshot,
        browser_act,
        browser_notes,
        request_human_cobrowse_handoff,
    ]

    tools = []
    if with_repo:
        tools.extend(repo_tools)
    if with_browser:
        tools.extend(browser_tools)

    if not impact_tools:
        return tools

    @tool
    def run_ux_capture(
        route: str = "",
        all_routes: bool = False,
        desktop: bool = False,
        mobile: bool = False,
        screenshots_only: bool = False,
    ) -> str:
        """Capture the checkout's UI via td ux (Playwright).

        Runs in the repo checkout (which must carry scripts/ux-*.ts;
        baseUrl comes from its ux-audit.config.json) and writes
        artifacts/ux-audit. Slow (minutes over many viewports):
        capture base, snapshot, deploy, capture head, then diff.

        Args:
            route: Single route to capture, e.g. "/hrm".
            all_routes: Capture every discovered route.
            desktop: Desktop viewports only.
            mobile: Mobile viewports only.
            screenshots_only: Screenshots without the audit checks.
        """
        try:
            result = impact.run_ux_capture(
                checkout,
                route=route or "",
                all_routes=all_routes,
                desktop=desktop,
                mobile=mobile,
                screenshots_only=screenshots_only,
            )
        except ValueError as exc:
            return f"REJECTED: {exc}"
        if not result.get("ok"):
            return f"CAPTURE_ERROR: {result.get('error', 'unknown')}"
        rows = result.get("results", [])
        done = sum(
            1 for r in rows if isinstance(r, dict) and r.get("status") == "success"
        )
        return (
            f"captured {done}/{len(rows)} route(s) to "
            f"{impact.UX_DIR} (snapshot before the next run)"
        )

    @tool
    def diff_versions(before: str, after: str) -> str:
        """Diff two ux captures into severity-ranked findings.

        Pure JSON + screenshot comparison, no model: compares
        DOM-side audit JSON (overflow, axe violations, images, tap
        targets, above-the-fold) and screenshot pairs (changed
        regions) plus lighthouse drops.

        Args:
            before: Base capture dir (checkout-relative or tmp).
            after: Head capture dir (checkout-relative or tmp).
        """
        base_dir = impact.resolve_capture_dir(checkout, before)
        head_dir = impact.resolve_capture_dir(checkout, after)
        if base_dir is None or head_dir is None:
            return (
                "REJECTED: capture dirs must be existing dirs "
                "inside the checkout or tmp"
            )
        try:
            return impact.format_diff_text(impact.diff_versions(base_dir, head_dir))
        except ValueError as exc:
            return f"REJECTED: {exc}"

    @tool
    def ask_diff(question: str, before: str, after: str) -> str:
        """Ask a local model about a capture diff (zero Gemini).

        Sends the ranked diff findings plus downscaled crops of
        the changed screenshot regions to the chat model (Ollama
        first, Nebius fallback); full-res screenshots never ride
        the turn.

        Args:
            question: What to judge, e.g. "what visually changed".
            before: Base capture dir (checkout-relative or tmp).
            after: Head capture dir (checkout-relative or tmp).
        """
        base_dir = impact.resolve_capture_dir(checkout, before)
        head_dir = impact.resolve_capture_dir(checkout, after)
        if base_dir is None or head_dir is None:
            return (
                "REJECTED: capture dirs must be existing dirs "
                "inside the checkout or tmp"
            )
        try:
            base_snap = impact.collect_capture(base_dir)
            head_snap = impact.collect_capture(head_dir)
            result = impact.diff_versions(base_snap, head_snap)
            evidence = impact.format_evidence_for_model(question, result)
            crops = impact.changed_crops(base_snap, head_snap)
        except ValueError as exc:
            return f"REJECTED: {exc}"
        return impact.ask_diff(question, evidence, images=crops)

    @tool
    def lighthouse_read(capture: str = "") -> str:
        """Summarize one capture's lighthouse scores.

        Args:
            capture: Capture dir (checkout-relative or tmp);
                '' reads the checkout's current artifacts/ux-audit.
        """
        target = impact.resolve_capture_dir(checkout, capture or impact.UX_DIR)
        if target is None:
            return "REJECTED: capture dir must exist inside the checkout or tmp"
        return impact.lighthouse_read(target)["text"]

    return tools + [run_ux_capture, diff_versions, ask_diff, lighthouse_read]


def flat_schema_violations(args: dict, *, max_params: int) -> list[str]:
    """Schema violations for one tool's args mapping (D1 flat rule).

    Pure: takes {param_name: annotation} (langchain BaseTool.args
    shape) and names every violation — non-scalar annotations
    (dicts, lists, sets, tuples, Any) and, past the cap, the count
    itself. The build-time check and the venv tests share this one
    implementation so they can never disagree about what "flat"
    means.
    """
    import typing

    violations = []
    if len(args) > max_params:
        violations.append(f"{len(args)} params exceeds cap {max_params}")
    for name, annotation in args.items():
        origin = typing.get_origin(annotation)
        if origin is not None or annotation in (dict, list, set, tuple, typing.Any):
            violations.append(f"param {name!r} is not a top-level scalar")
    return violations


def build_chat_tools(checkout, thread_id=None):
    """The lean chat profile (D1): CHAT_TOOL_NAMES selected from
    build_tools, flat-schema checked at build time.

    Venv-only. Fails loudly (RuntimeError) when the full surface and
    the profile drift apart — a renamed tool or a schema that grew
    nested structure names itself here, on every turn build, instead
    of silently re-weighting the 8b model's window.
    """
    built = {t.name: t for t in build_tools(checkout, thread_id=thread_id)}
    missing = [name for name in CHAT_TOOL_NAMES if name not in built]
    if missing:
        raise RuntimeError(f"chat profile tools missing from build_tools: {missing}")
    tools = [built[name] for name in CHAT_TOOL_NAMES]
    problems = []
    for tool in tools:
        cap = CHAT_TOOL_PARAM_CAPS.get(tool.name, CHAT_MAX_TOOL_PARAMS)
        problems.extend(
            f"{tool.name}: {v}"
            for v in flat_schema_violations(tool.args, max_params=cap)
        )
    if problems:
        raise RuntimeError("chat profile schema is not flat: " + "; ".join(problems))
    return tools


def build_model(prefer=None):
    """Chat model via model_router. Returns (model, spec). Venv-only.

    prefer is the per-turn provider override; None keeps
    today's ladder (env contract applies)."""
    spec = model_router.resolve_llm(prefer=prefer)
    # No-think is the production setting: on this CPU-only box a qwen3
    # thinking trace takes 15+ min per prompt. CHAT_THINK=1 re-enables.
    # Bounded context for the same reason: the default Ollama window
    # lets long turns blow out CPU latency. The window default lives
    # in context_budget (16384, matching .env.example) — OLLAMA_NUM_CTX
    # overrides, and every share derives from this one number.
    think = os.environ.get("CHAT_THINK", "") == "1"
    num_ctx = None
    if spec["provider"] == "ollama":
        from backend.exec import context_budget  # noqa: E402

        num_ctx = context_budget.num_ctx()
    return model_router.build_chat_model(spec=spec, think=think, num_ctx=num_ctx)


def _invoke_with_failover(model, spec, messages):
    """model.invoke with one local retry on retryable cloud errors.

    Returns (answer, failover): failover is None when the primary
    leg served, else {"from", "to", "error"} recording which legs
    ran. Local-primary calls never enter the helper (single hop, no
    ping-pong); local-unreachable surfaces the ORIGINAL cloud error.
    """
    failover = {}

    def _note(exc):
        failover["error"] = _short_err(exc)
        print(
            f"model: {spec['provider']} {_short_err(exc)} — retrying locally",
            file=sys.stderr,
        )

    def _make_local():
        local_model, local_spec = build_model(prefer="ollama")
        failover["from"] = f"{spec['provider']}:{spec['model']}"
        failover["to"] = f"{local_spec['provider']}:{local_spec['model']}"
        return lambda: local_model.invoke(messages)

    answer = model_router.with_local_fallback(
        lambda: model.invoke(messages),
        _make_local,
        _note,
        primary_is_local=(spec.get("provider") == "ollama"),
    )
    return answer, (failover or None)


def open_checkpointer(path=THREAD_DB):
    """Persistent checkpointer; falls back to per-process memory.

    Returns (saver, persistent, holder). The caller MUST keep holder
    referenced for the checkpointer's whole lifetime — it owns the DB
    connection, and dropping it closes the database.
    """
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
    except ImportError:
        from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

        print("sqlite saver unavailable; memory is per-process only", file=sys.stderr)
        return InMemorySaver(), False, None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cm = SqliteSaver.from_conn_string(path)
    return cm.__enter__(), True, cm


def _cmd_check_approval(thread_id):
    if not valid_thread_id(thread_id) or not os.path.isfile(THREAD_DB):
        return 1
    expected = json.load(sys.stdin)
    saver, persistent, holder = open_checkpointer()
    if not persistent:
        return 1
    try:
        saved = saver.get_tuple({"configurable": {"thread_id": thread_id}})
        if not saved:
            return 1
        interrupts = [
            {"id": interrupt.id, "value": interrupt.value}
            for _, channel, values in saved.pending_writes or []
            if channel == "__interrupt__"
            for interrupt in values
        ]
        if interrupts != [expected]:
            return 1
        print(saved.config["configurable"]["checkpoint_id"])
        return 0
    finally:
        holder.__exit__(None, None, None)


def tool_budget_middleware():
    """ToolBudgetMiddleware instance. Venv-only (langchain import).

    Counts ToolMessages in the thread: within budget the request
    passes through; past CHAT_TOOL_BUDGET the model sees the read
    tools plus propose_action (BUDGET_KEEP_TOOLS, D1) plus the spent
    nudge, and stray other calls are rejected at the tool boundary
    instead of executing (#307).
    Sync hooks only: chat turns use sync invoke/stream.
    """
    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.messages import SystemMessage, ToolMessage

    def _spent(state):
        try:
            messages = state.get("messages", [])
        except AttributeError:
            return 0
        return sum(isinstance(m, ToolMessage) for m in messages)

    def _name(tool):
        return (
            tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", None)
        )

    class ToolBudget(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            if _spent(request.state) < CHAT_TOOL_BUDGET:
                return handler(request)
            narrowed = [t for t in request.tools if _name(t) in BUDGET_KEEP_TOOLS]
            return handler(
                request.override(
                    tools=narrowed,
                    messages=[
                        *request.messages,
                        SystemMessage(content=BUDGET_SPENT_NUDGE),
                    ],
                )
            )

        def wrap_tool_call(self, request, handler):
            if request.tool_call["name"] == "propose_action":
                return handler(request)
            if _spent(request.state) < CHAT_TOOL_BUDGET:
                return handler(request)
            call = request.tool_call
            return ToolMessage(
                content="Error: tool budget spent, call propose_action "
                "or answer from gathered evidence.",
                tool_call_id=call["id"] or "",
                name=call["name"],
                status="error",
            )

    return ToolBudget()


def _check_static_budget(system: str, tools: list):
    """Static-input budget report at agent build (D2).

    System prompt and tool schemas are fixed per build: a share
    overage logs to stderr — the schema weight is exactly what D1
    slims, so visibility beats a bricked turn — while a total that
    cannot fit the window at all raises, at build time, with the
    measured numbers instead of failing every turn opaquely."""
    from backend.exec import context_budget as cb

    warnings, fatal = cb.check_static(system, str(tools))
    for line in warnings:
        print(f"context budget: {line}", file=sys.stderr)
    if fatal:
        raise RuntimeError(f"context budget: {fatal}")


def build_agent(
    repo,
    checkpointer,
    model=None,
    recorder=None,
    intent_hint=None,
    spec=None,
    thread_id=None,
):
    """create_deep_agent chat slice. Venv-only. Model injectable."""
    from deepagents import create_deep_agent  # noqa: E402

    if model is None:
        model, spec = build_model()
    stack = [tool_budget_middleware()]
    if recorder is not None:
        stack.extend(observe.trace_middleware(recorder))
    kwargs = {"middleware": stack}
    permissions = gate_chat_harness(spec) if spec is not None else None
    system = f"Repo: {repo}. " + SYSTEM
    if intent_hint:
        system += " " + intent_hint
    tools = build_chat_tools(s5tools.checkout_for(repo), thread_id=thread_id)
    _check_static_budget(system, tools)
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=system,
        interrupt_on=dict(INTERRUPT_ON),
        permissions=permissions,
        checkpointer=checkpointer,
        **kwargs,
    )


def _pending_interrupts(agent, config):
    found = []
    snap = agent.get_state(config)
    for task in snap.tasks:
        for iv in getattr(task, "interrupts", None) or []:
            found.append({"id": iv.id, "value": iv.value})
    return found


def _message_role(message):
    """human/system/other by class name (no langchain import)."""
    name = message.__class__.__name__
    if name == "HumanMessage":
        return "human"
    if name == "SystemMessage":
        return "system"
    return "other"


def trim_history_by_count(messages, keep=MAX_HISTORY_MESSAGES):
    """(kept_messages, drop_ids) after the count trim. Pure, no
    langchain import.

    Keeps a leading SystemMessage plus the newest `keep` messages,
    snapped to start at a HumanMessage boundary so a ToolMessage is
    never orphaned from its AI tool call. Returns the list unchanged
    when within budget or when no safe boundary exists (trim skipped,
    not forced)."""
    messages = list(messages or [])
    rest = (
        messages[1:]
        if messages and _message_role(messages[0]) == "system"
        else messages
    )
    if len(rest) <= keep:
        return rest, []
    window = rest[-keep:]
    starts = [i for i, m in enumerate(window) if _message_role(m) == "human"]
    if not starts:
        return rest, []
    keep_ids = {id(m) for m in window[starts[0] :]}
    kept = window[starts[0] :]
    drop_ids = [m.id for m in rest if id(m) not in keep_ids and getattr(m, "id", None)]
    return kept, drop_ids


def _content_text(message):
    """Message content as str (multimodal content str()-ed)."""
    return str(getattr(message, "content", "") or "")


def _history_token_drops(kept):
    """Extra drop ids so the kept window fits the history token share.

    Groups are human-boundary turns (trim_history_by_count already snapped
    the window to one), dropped oldest-first via the budget module's
    pure arithmetic. Raises ContextBudgetError when even the newest
    turn alone exceeds the share — the turn fails loudly with the
    reason, never silently squeezed mid-conversation (D2)."""
    from backend.exec import context_budget as cb

    if not kept:
        return []
    groups: list[list] = []
    for m in kept:
        if _message_role(m) == "human" or not groups:
            groups.append([m])
        else:
            groups[-1].append(m)
    group_tokens = [
        sum(cb.token_estimate(_content_text(m)) for m in group) for group in groups
    ]
    budget = cb.derive_budget()["history"]
    drop_n, fits = cb.plan_group_trim(group_tokens, budget)
    if not fits:
        raise cb.ContextBudgetError(
            "history", group_tokens[-1], budget, ctx=cb.num_ctx()
        )
    return [m.id for group in groups[:drop_n] for m in group if getattr(m, "id", None)]


def _remove_message(mid):
    """One checkpoint removal (langchain import stays lazy: stdlib-only
    at module import). Test seam: patch to inspect update payloads."""
    from langchain_core.messages import RemoveMessage  # noqa: E402

    return RemoveMessage(id=mid)


def trim_thread_history(agent, config, keep=MAX_HISTORY_MESSAGES):
    """Drop aged-out checkpoint messages. Best-effort on failure —
    with one contract: a thread whose newest safe window still
    exceeds the history token share raises ContextBudgetError, so
    the turn fails loudly with the reason instead of the model
    silently squeezing an oversized window (D2)."""
    from backend.exec import context_budget as cb

    try:
        snap = agent.get_state(config)
        messages = (snap.values or {}).get("messages", []) or []
        kept, count_drops = trim_history_by_count(messages, keep=keep)
        drop_ids = list(count_drops) + _history_token_drops(kept)
        if not drop_ids:
            return 0
        agent.update_state(config, {"messages": [_remove_message(i) for i in drop_ids]})
        return len(drop_ids)
    except cb.ContextBudgetError:
        raise
    except Exception:
        return 0


def _salvage_input(agent, config, first_input, tool_messages):
    """Message list for the post-cutoff final-answer pass. Pure shape."""
    from langchain_core.messages import HumanMessage  # noqa: E402

    if isinstance(first_input, dict) and "messages" in first_input:
        base = list(first_input["messages"])
        evidence = list(tool_messages[-SALVAGE_TOOL_TAIL:])
    else:
        try:
            thread = (agent.get_state(config).values or {}).get("messages", []) or []
        except Exception:
            thread = []
        base, evidence = [], list(thread[-SALVAGE_TOOL_TAIL:])
    return (
        base
        + evidence
        + [
            HumanMessage(
                content="Answer now using only the conversation and tool "
                "results above. Do not make any more tool calls."
            )
        ]
    )


def _stream(agent, first_input, config, model=None, spec=None, failover=None):
    """Stream one agent invocation.

    Returns (reply, tool_msgs, msgs, salvaged). On a tool-loop
    recursion cutoff with a model available, one final no-tools
    pass answers from gathered evidence instead of dying (same
    tail-cap salvage pattern); without a model the error propagates.
    With a spec, the salvage pass gets one local retry on retryable
    cloud errors, recorded into the failover dict when given.
    """
    from langchain_core.messages import AIMessage, AIMessageChunk  # noqa: E402
    from langgraph.errors import GraphRecursionError  # noqa: E402

    text_parts = []
    tool_messages = []
    last_ai = ""
    try:
        stream = agent.stream(
            first_input,
            config={
                **config,
                "recursion_limit": RECURSION_LIMIT,
                "callbacks": tracing.tracing_callbacks(),
            },
            stream_mode=["messages", "updates"],
        )
        for mode, payload in stream:
            if mode == "messages":
                chunk = payload[0]
                if (
                    isinstance(chunk, AIMessageChunk)
                    and isinstance(chunk.content, str)
                    and chunk.content
                ):
                    print(chunk.content, end="", flush=True)
                    text_parts.append(chunk.content)
            elif mode == "updates":
                for update in payload.values():
                    # Updates are usually {messages: [...]} dicts, but
                    # some nodes (e.g. around interrupts) emit tuples
                    # instead.
                    msgs = (
                        update.get("messages", []) if isinstance(update, dict) else []
                    )
                    for m in msgs:
                        if m.__class__.__name__ == "ToolMessage":
                            tool_messages.append(m)
                        elif isinstance(m, AIMessage) and isinstance(m.content, str):
                            # The newest message wins even when it is empty,
                            # so an old reply never stands in for a new one.
                            last_ai = "" if m.tool_calls else m.content.strip()
    except GraphRecursionError:
        if model is None:
            raise
        try:
            salvage_msgs = _salvage_input(agent, config, first_input, tool_messages)
            if spec is None:
                answer = model.invoke(salvage_msgs)
            else:
                answer, info = _invoke_with_failover(model, spec, salvage_msgs)
                if info is not None and failover is not None:
                    failover.update(info)
            salvaged = (answer.content or "").strip()
        except Exception:
            salvaged = ""
        if not salvaged:
            raise
        print(salvaged, flush=True)
        return salvaged, tool_messages, [AIMessage(content=salvaged)], True
    # Streaming models feed text_parts and are printed above; the router's
    # models answer whole, only in updates, so print that reply here.
    streamed = "".join(text_parts).strip()
    reply = last_ai or streamed
    print("" if streamed.endswith(reply) else reply, flush=True)
    return reply, tool_messages, [AIMessage(content=reply)], False


EMPTY_REPLY = "Sorry, the model returned an empty reply. Try again."


def _emit_interrupt(thread_id, interrupts):
    try:
        blob = json.dumps({"thread_id": thread_id, "interrupts": interrupts})
    except (TypeError, ValueError) as exc:
        print(f"interrupt payload not JSON: {exc}", file=sys.stderr)
        return 1
    print(f"INTERRUPT: {blob}", flush=True)
    return EXIT_NEEDS_APPROVAL


def _cmd_validate(raw):
    try:
        payload = json.loads(cli.b64decode(raw))
    except Exception:
        print(json.dumps({"ok": False, "text": "REJECTED: bad input"}))
        return 2
    ok, text = validate_proposal(payload)
    print(json.dumps({"ok": ok, "text": text}))
    return 0


def _cmd_review_pr(repo, number, prefer=None):
    """Structured single-shot PR verdict (issue #1268). Returns exit code.

    Reads the PR with diff, invokes the natively-bound verdict schema
    with the fixed task (zero format instructions), prints the verdict,
    ledgers the run. Deterministic failures print a Sorry line and exit
    1 — never a fake verdict.
    """
    from pydantic import BaseModel  # noqa: E402

    from backend.shared import ledger  # noqa: E402

    if s5tools.valid_number(number) is None:
        return cli.usage_error(f"bad PR number: {number!r}")

    class ReviewVerdict(BaseModel):
        verdict: str
        reason: str

    started = time.time()
    thread_id = f"review-pr-{number}"
    pr_text = s5tools.read_pr(number, repo, diff=True)
    if pr_text.startswith("PR_ERROR:"):
        return cli.sorry(f"Sorry, cannot read PR #{number} in {repo}.")
    try:
        spec = model_router.resolve_llm(prefer=prefer)
        model, spec = model_router.build_structured_chat_model(
            spec=spec, schema=ReviewVerdict, include_raw=True
        )
    except ImportError as exc:
        return cli.sorry(f"Sorry, the chat backend is not installed: {_short_err(exc)}")
    except RuntimeError as exc:
        return cli.sorry(f"Sorry, no model is available right now: {_short_err(exc)}")
    print(f"deep_chat via {spec['provider']}:{spec['model']}", file=sys.stderr)
    recorder = observe.TraceRecorder(observe.default_trace_path("deep_chat", thread_id))
    recorder.run_start("deep_chat.py", thread_id, f"{spec['provider']}:{spec['model']}")
    raw = None
    try:
        recorder.model_request(1)
        answer = model.invoke(REVIEW_PR_TASK.format(pr=pr_text))
        raw = answer["raw"]
        recorder.model_response(ledger._usage_total([raw]))
        if answer["parsing_error"] is not None:
            raise answer["parsing_error"]
        verdict = ReviewVerdict.model_validate(answer["parsed"])
    except Exception as exc:
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "deep_chat.py",
            spec["model"],
            thread_id,
            [raw] if raw is not None else [],
            started,
            provider=spec["provider"],
            usage=ledger._usage_total([raw])
            if raw is not None
            else ledger.error_usage(exc),
            extra={
                "repo": repo,
                "mode": "review-pr",
                "llm_call": True,
                "trace": recorder.path,
                "error": str(exc)[:200],
            },
        )
        return cli.sorry(f"Sorry, the review failed: {_short_err(exc)}")
    recorder.run_end(True)
    recorder.close()
    _usage, _calls = recorder.totals()
    _usage.update(ledger._usage_total([raw]))
    text = f"{verdict.verdict}: {verdict.reason}"
    print(text, flush=True)
    ledger.record(
        "deep_chat.py",
        f"{spec['provider']}:{spec['model']}",
        thread_id,
        [
            {"type": "human", "content": REVIEW_PR_TASK.format(pr=pr_text)},
            {
                "type": "ai",
                "content": text,
                "usage_metadata": getattr(raw, "usage_metadata", None),
                "response_metadata": getattr(raw, "response_metadata", None),
            },
        ],
        started,
        extra={
            "repo": repo,
            "mode": "review-pr",
            "trace": recorder.path,
            "prompt": "REVIEW_PR_TASK",
            "decisions": decisions.build_decisions(
                [], [], text, reason="structured review verdict"
            ),
        },
        usage=_usage,
        calls=_calls,
        provider=spec["provider"],
    )
    return 0


def _cmd_trivial_turn(repo, thread_id, prompt, started, model, spec):
    """Fast path for greetings: one direct model call, no tools, no
    history. Still ledgered (usage when reported) with a minimal
    run_start/model_request/model_response/run_end trace so the run
    expands in Past runs like full turns."""
    from langchain_core.messages import (  # noqa: E402
        HumanMessage,
        SystemMessage,
    )

    recorder = observe.TraceRecorder(observe.default_trace_path("deep_chat", thread_id))
    recorder.run_start("deep_chat.py", thread_id, f"{spec['provider']}:{spec['model']}")
    messages = [SystemMessage(content=TRIVIAL_SYSTEM), HumanMessage(content=prompt)]
    try:
        recorder.model_request(len(messages))
        answer, failover = _invoke_with_failover(model, spec, messages)
        reply = (answer.content or "").strip()
        empty = not reply
        reply = reply or EMPTY_REPLY
    except Exception as exc:
        reply = f"Sorry, the assistant failed: {_short_err(exc)}"
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "deep_chat.py",
            f"{spec['provider']}:{spec['model']}",
            thread_id,
            messages,
            started,
            extra={
                "repo": repo,
                "mode": "turn",
                "intent": "trivial",
                "prompt": prompt,
                "trace": recorder.path,
                "decisions": decisions.build_decisions([], [], reply, error=str(exc)),
                "error": str(exc)[:200],
            },
            usage=ledger.error_usage(exc),
        )
        return cli.sorry(reply)
    print(reply, flush=True)
    usage = ledger._usage_total([answer])
    recorder.model_response(usage)
    if failover:
        recorder.event("model_failover", **failover)
    recorder.run_end(not empty)
    recorder.close()
    served = failover["to"] if failover else f"{spec['provider']}:{spec['model']}"
    ledger.record(
        "deep_chat.py",
        served,
        thread_id,
        messages + [answer],
        started,
        extra={
            "repo": repo,
            "mode": "turn",
            "intent": "trivial",
            "prompt": prompt,
            "trace": recorder.path,
            "decisions": decisions.build_decisions(
                [], [], reply, reason="trivial greeting, fast path"
            ),
            **({"error": "empty reply"} if empty else {}),
            **({"failover": failover} if failover else {}),
        },
        usage=usage,
        calls=[],
    )
    return int(empty)


def _prompt_budget_gate(prompt):
    """Exit value when the prompt exceeds its context share, else None.

    D2: the derived prompt share (context_budget) replaces the flat
    3000-char cap. chat.py's CHAT_MAX_PROMPT stays as the composer
    input cap and provably fits this share (tested). Only turn paths
    reach this — the venv spawn always has the repo root importable
    (deep_agent_env) — so there is no silent fallback: a broken
    deployment fails loudly instead of accepting oversized input."""
    from backend.exec import context_budget

    try:
        context_budget.require_fit("prompt", prompt)
    except context_budget.ContextBudgetError as exc:
        return cli.usage_error(f"prompt rejected: {exc}")
    return None


def _cmd_turn(repo, thread_id, raw_prompt, prefer=None):
    prompt = cli.b64decode(raw_prompt)
    if prompt is None:
        return cli.usage_error("bad base64 prompt")
    if not prompt.strip():
        return cli.usage_error("bad prompt")
    gate = _prompt_budget_gate(prompt)
    if gate is not None:
        return gate
    started = time.time()
    try:
        model, spec = build_model(prefer=prefer)
    except (RuntimeError, ValueError) as exc:
        return cli.sorry(f"Sorry, no model is available right now: {_short_err(exc)}")
    except ImportError as exc:
        # Stdout, like every other Sorry line: exit 1 promises the
        # reply on stdout so the SSE chunk reader shows it on the phone.
        return cli.sorry(f"Sorry, the chat backend is not installed: {_short_err(exc)}")
    print(f"deep_chat via {spec['provider']}:{spec['model']}", file=sys.stderr)
    turn_intent = intent.classify(prompt)
    if turn_intent == "trivial":
        return _cmd_trivial_turn(repo, thread_id, prompt, started, model, spec)
    from langchain_core.messages import HumanMessage  # noqa: E402

    recorder = observe.TraceRecorder(observe.default_trace_path("deep_chat", thread_id))
    recorder.run_start("deep_chat.py", thread_id, f"{spec['provider']}:{spec['model']}")
    saver, _, _holder = open_checkpointer()
    # Intent-routed skills now live in the unified registry
    # (skills/*.md with intent_* trigger nodes); the one-line intent
    # hint still prefixes the injection.
    skill_base = intent.hint(turn_intent) or ""
    # D1: the skills block is a short intent-keyed summary — full
    # runbooks load on demand via read_repo_file, keeping the
    # injection inside its token share on the 8b window.
    intent_hint = skills_registry.SkillsRegistry().inject_skills_for_node(
        f"intent_{turn_intent}", skill_base, compact=True
    )
    agent = build_agent(
        repo,
        saver,
        model=model,
        recorder=recorder,
        intent_hint=intent_hint or None,
        spec=spec,
        thread_id=thread_id,
    )
    config = {"configurable": {"thread_id": thread_id}}
    from backend.exec import context_budget

    try:
        # D2 loud gates: the skills block fits its share, and the
        # checkpoint history fits the history share after trim.
        if intent_hint:
            context_budget.require_fit("skills", intent_hint)
        trimmed = trim_thread_history(agent, config)
    except context_budget.ContextBudgetError as exc:
        return cli.sorry(f"Sorry, the turn exceeded the context budget: {exc}")
    if trimmed:
        print(f"trimmed {trimmed} aged-out history message(s)", file=sys.stderr)
    messages = [HumanMessage(content=prompt)]
    failover = {}
    try:
        reply, tool_msgs, _, salvaged = _stream(
            agent,
            {"messages": messages},
            config,
            model=model,
            spec=spec,
            failover=failover,
        )
    except Exception as exc:
        reply = f"Sorry, the assistant failed: {_short_err(exc)}"
        recorder.run_end(False)
        recorder.close()
        _usage, _calls = recorder.totals()
        ledger.record(
            "deep_chat.py",
            f"{spec['provider']}:{spec['model']}",
            thread_id,
            messages,
            started,
            extra={
                "repo": repo,
                "mode": "turn",
                "trace": recorder.path,
                "intent": turn_intent,
                "prompt": prompt,
                "decisions": decisions.build_decisions(
                    _calls, [], reply, error=str(exc)
                ),
                "error": str(exc)[:200],
            },
            usage=_usage,
            calls=_calls,
        )
        return cli.sorry(reply)
    from langchain_core.messages import AIMessage  # noqa: E402

    # A turn that stops for approval has no text yet, and that is fine.
    pending = _pending_interrupts(agent, config)
    empty = not reply and not pending
    if empty:
        reply = EMPTY_REPLY
        print(reply, flush=True)
    recorder.run_end(not empty)
    recorder.close()
    print(f"trace: {recorder.path}", file=sys.stderr)
    _usage, _calls = recorder.totals()
    tool_results = [decisions.tool_text(getattr(m, "content", "")) for m in tool_msgs]
    ledger.record(
        "deep_chat.py",
        f"{spec['provider']}:{spec['model']}",
        thread_id,
        messages + tool_msgs + [AIMessage(content=reply)],
        started,
        extra={
            "repo": repo,
            "mode": "turn",
            "trace": recorder.path,
            "intent": turn_intent,
            "prompt": prompt,
            "decisions": decisions.build_decisions(
                _calls, tool_results, reply, reason=f"{turn_intent} turn, full path"
            ),
            **({"error": "empty reply"} if empty else {}),
            **({"salvaged": True} if salvaged else {}),
            **({"failover": dict(failover)} if failover else {}),
        },
        usage=_usage,
        calls=_calls,
    )
    if pending:
        return _emit_interrupt(thread_id, pending)
    return int(empty)


def _cmd_resume(repo, thread_id, verdict, raw_message):
    try:
        decision = decision_for_verdict(verdict)
    except ValueError as exc:
        return cli.usage_error(str(exc))
    message = ""
    if raw_message is not None:
        message = cli.b64decode(raw_message)
        if message is None:
            return cli.usage_error("bad base64 message")
        try:
            decision = decision_for_verdict(verdict, message)
        except ValueError as exc:
            return cli.usage_error(str(exc))
    started = time.time()
    try:
        model, spec = build_model()
    except (RuntimeError, ValueError) as exc:
        return cli.sorry(f"Sorry, no model is available right now: {_short_err(exc)}")
    except ImportError as exc:
        # Stdout, like every other Sorry line: exit 1 promises the
        # reply on stdout so the SSE chunk reader shows it on the phone.
        return cli.sorry(f"Sorry, the chat backend is not installed: {_short_err(exc)}")
    print(f"deep_chat resume via {spec['provider']}:{spec['model']}", file=sys.stderr)
    from langgraph.types import Command  # noqa: E402
    from langchain_core.messages import AIMessage  # noqa: E402

    recorder = observe.TraceRecorder(observe.default_trace_path("deep_chat", thread_id))
    recorder.run_start("deep_chat.py", thread_id, f"{spec['provider']}:{spec['model']}")
    saver, _, _holder = open_checkpointer()
    agent = build_agent(
        repo, saver, model=model, recorder=recorder, spec=spec, thread_id=thread_id
    )
    config = {"configurable": {"thread_id": thread_id}}
    pending = _pending_interrupts(agent, config)
    if not pending:
        print(f"no pending approval for thread {thread_id!r}", file=sys.stderr)
        recorder.run_end(False)
        recorder.close()
        return 1
    # Batched mode: one decision per action_request, by position.
    first = pending[0].get("value") or {}
    count = len(first.get("action_requests", []) or []) or 1
    if verdict == "approve":
        record_browser_approvals(thread_id, first.get("action_requests"))
    failover = {}
    try:
        reply, tool_msgs, _, salvaged = _stream(
            agent,
            Command(resume=resume_payload([decision] * count)),
            config,
            model=model,
            spec=spec,
            failover=failover,
        )
    except Exception as exc:
        reply = f"Sorry, the assistant failed: {_short_err(exc)}"
        recorder.run_end(False)
        recorder.close()
        _usage, _calls = recorder.totals()
        ledger.record(
            "deep_chat.py",
            f"{spec['provider']}:{spec['model']}",
            thread_id,
            [AIMessage(content=reply)],
            started,
            extra={
                "repo": repo,
                "mode": "resume",
                "verdict": verdict,
                "trace": recorder.path,
                "decisions": decisions.build_decisions(
                    _calls,
                    [],
                    reply,
                    verdict=verdict,
                    message=message,
                    error=str(exc),
                    proposals=approved_proposal_blocks(
                        first.get("action_requests", [])
                    ),
                ),
                "error": str(exc)[:200],
            },
            usage=_usage,
            calls=_calls,
        )
        return cli.sorry(reply)
    proposals = approved_proposal_blocks(first.get("action_requests", []))
    pending = _pending_interrupts(agent, config)
    # An approved proposal prints its own text, so only a turn with neither
    # is blank.
    empty = not reply and not pending and not (verdict == "approve" and proposals)
    if empty:
        reply = EMPTY_REPLY
        print(reply, flush=True)
    recorder.run_end(not empty)
    recorder.close()
    print(f"trace: {recorder.path}", file=sys.stderr)
    _usage, _calls = recorder.totals()
    ledger.record(
        "deep_chat.py",
        f"{spec['provider']}:{spec['model']}",
        thread_id,
        tool_msgs + [AIMessage(content=reply)],
        started,
        extra={
            "repo": repo,
            "mode": "resume",
            "verdict": verdict,
            "trace": recorder.path,
            "decisions": decisions.build_decisions(
                _calls,
                [decisions.tool_text(getattr(m, "content", "")) for m in tool_msgs],
                reply,
                verdict=verdict,
                message=message,
                proposals=proposals,
                reason=f"resumed after {verdict}, full path",
            ),
            **({"error": "empty reply"} if empty else {}),
            **({"salvaged": True} if salvaged else {}),
            **({"failover": dict(failover)} if failover else {}),
        },
        usage=_usage,
        calls=_calls,
    )
    if verdict == "approve":
        for text in proposals:
            print(text, flush=True)
    if pending:
        return _emit_interrupt(thread_id, pending)
    return int(empty)


def extract_prefer(argv):
    """Per-turn backend override from --prefer=ollama|openrouter|nebius.

    Scanned (not positional) so it survives every argv shape; the
    b64 prompt slot can never match ('-' is outside the base64
    alphabet). Returns the provider or None. Raises ValueError on a
    value the router would reject, so misuse fails at the CLI, not
    as a confusing Sorry."""
    for arg in argv[1:]:
        if isinstance(arg, str) and arg.startswith("--prefer="):
            value = arg.split("=", 1)[1].strip().lower()
            if value not in model_router.PROVIDERS:
                raise ValueError(
                    f"bad --prefer={value!r}: want {', '.join(model_router.PROVIDERS)}"
                )
            return value
    return None


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    try:
        prefer = extract_prefer(argv)
    except ValueError as exc:
        return cli.usage_error(str(exc))
    # Strip before positional parsing so the flag never shifts the
    # resume/message slots.
    argv = [a for a in argv if not (isinstance(a, str) and a.startswith("--prefer="))]
    if len(argv) == 3 and argv[1] == "--validate-proposal":
        return _cmd_validate(argv[2])
    if len(argv) == 3 and argv[1] == "--check-approval":
        return _cmd_check_approval(argv[2])
    if len(argv) == 3 and argv[2] == "--supervise":
        if not s5tools.valid_repo(argv[1]):
            return cli.usage_error(f"bad repo: {argv[1]!r}")
        thread = f"supervise-{argv[1].split('/')[1]}"
        raw = base64.b64encode(SUPERVISOR_BRIEF.encode()).decode()
        return _cmd_turn(argv[1], thread, raw)
    if len(argv) == 4 and argv[2] == "--review-pr":
        if not s5tools.valid_repo(argv[1]):
            return cli.usage_error(f"bad repo: {argv[1]!r}")
        return _cmd_review_pr(argv[1], argv[3], prefer=prefer)
    if len(argv) < 4 or not s5tools.valid_repo(argv[1]):
        return cli.usage_error(
            "usage: deep_chat.py owner/repo <thread-id> <b64-prompt>"
            " [--prefer=ollama|nebius]",
            "   or: deep_chat.py owner/repo <thread-id> --resume "
            "approve|reject [b64-message]",
            "   or: deep_chat.py owner/repo --supervise",
            "   or: deep_chat.py owner/repo --review-pr <number>",
            "   or: deep_chat.py --validate-proposal <b64-json>",
        )
    if not valid_thread_id(argv[2]):
        return cli.usage_error("bad thread-id")
    repo, thread_id = argv[1], argv[2]
    try:
        s5tools.checkout_for(repo)
    except ValueError:
        return cli.usage_error(f"bad repo: {repo!r}")
    if argv[3] == "--resume":
        if len(argv) < 5:
            return cli.usage_error("resume needs a verdict")
        return _cmd_resume(repo, thread_id, argv[4], argv[5] if len(argv) > 5 else None)
    return _cmd_turn(repo, thread_id, argv[3], prefer=prefer)


if __name__ == "__main__":
    raise SystemExit(main())
