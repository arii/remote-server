"""Execute approved chat proposals server-side (#823).

``propose_action`` (backend/agents/deep_chat.py) only formats a proposal;
the chat approve path validated it via ``--validate-proposal`` and
dead-ended, so every approved proposal needed a human to retype the
action by hand. This module runs the supported kinds exactly once after
approval, on the existing resume path (no new endpoints):

- issue:    ``gh issue create`` in the chat repo, returns the URL
- td:       one allowlisted td command via ``s5tools.run``, returns output
- comment:  ``gh pr comment`` on an arii PR, returns the URL
- review:   ``gh pr review --comment|--request-changes`` (never
  ``--approve``: unrepresentable by construction), returns the URL
- browser:  site approval for browser_act input (#2066). deep_chat.py
  records it on the approve resume, so this only reports whether the
  record is there

Validation mirrors ``deep_chat.validate_proposal`` — the
approval-time gate, still authoritative — so the executor never runs
an unvalidated shape even if a pending entry was seeded by another
path. Requests that fail it are *skipped* (ledgered, never surfaced
as executions); every attempted execution returns an outcome dict
the caller ledgers and surfaces. Runners are module attributes so
tests can stub them; ``execute_*`` never raises for bad input or
runner failures (a spent approval must still answer, never 500).
"""

from backend.core.repos import get_checkout_path
from backend.core.validation import validate_repo_name
from backend.exec.engine import validate_td_command
from backend.gh import run_gh, validate_gh

from backend.shared import browser_origins  # noqa: E402
from backend.shared import s5tools  # noqa: E402

# Mirrors deep_chat.validate_proposal limits (the approval-time gate).
ISSUE_TITLE_LIMIT = 120
ISSUE_BODY_LIMIT = 4000
TD_COMMAND_LIMIT = 300
COMMENT_BODY_LIMIT = 4000
REVIEW_EVENTS = ("comment", "request-changes")
# Cap on surfaced/ledgered execution detail (td output can be long).
OUTCOME_DETAIL_LIMIT = 1000


def td_run_timeout() -> int:
    """Configurable td budget (D2): TD_RUN_TIMEOUT env override wins
    via the shared resolver; the default mirrors engine.TD_RUN_TIMEOUT
    (one td budget, no second constant)."""
    from backend.exec import turn_engine
    from backend.exec.engine import TD_RUN_TIMEOUT as TD_DEFAULT

    return turn_engine.resolve_timeout(TD_DEFAULT, "TD_RUN_TIMEOUT")


GH_TIMEOUT = 120


def _valid_pr_number(value) -> bool:
    from backend.exec.validate import valid_pr_number

    return valid_pr_number(value)


def _valid_pr_repo(args: dict) -> str:
    """arii/ owner/name for a PR-discussion proposal. Raises ValueError."""
    repo = args.get("repo")
    try:
        gh = validate_gh(repo)
    except (ValueError, AttributeError):
        raise ValueError("needs a repo (owner/name)")
    if not gh.startswith("arii/"):
        raise ValueError("repo must be under arii/")
    try:
        validate_repo_name(gh.partition("/")[2])
    except ValueError:
        raise ValueError("needs a repo (owner/name)")
    return gh


def _capped(text, limit: int = OUTCOME_DETAIL_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated: showing first {limit} chars]"


def validate_issue(args: dict) -> tuple[str, str]:
    """(title, body) for an issue proposal. Raises ValueError."""
    if not isinstance(args, dict):
        raise ValueError("proposal must be an object")
    title = args.get("title")
    body = args.get("body")
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > ISSUE_TITLE_LIMIT
    ):
        raise ValueError("issue needs a title (1-120 chars)")
    if not isinstance(body, str) or not body.strip() or len(body) > ISSUE_BODY_LIMIT:
        raise ValueError("issue needs a body (1-4000 chars)")
    return title.strip(), body.strip()


def validate_td(args: dict) -> list:
    """argv tokens for a td proposal. Raises ValueError.

    Shape authority is the engine allowlist itself (the truth per
    #477), exactly like the approval-time validator derives from it.
    """
    if not isinstance(args, dict):
        raise ValueError("proposal must be an object")
    command = args.get("command")
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > TD_COMMAND_LIMIT
    ):
        raise ValueError("td needs a command (1-300 chars)")
    tokens = validate_td_command(" ".join(command.split()))
    if tokens is None:
        raise ValueError("td command is not an allowlisted shape")
    return tokens


def validate_comment(args: dict) -> tuple:
    """(gh, pr, body) for a comment proposal. Raises ValueError."""
    gh = _valid_pr_repo(args)
    pr = args.get("pr_number")
    if not _valid_pr_number(pr):
        raise ValueError("comment needs a PR number (positive int)")
    body = args.get("body")
    if not isinstance(body, str) or not body.strip() or len(body) > COMMENT_BODY_LIMIT:
        raise ValueError("comment needs a body (1-4000 chars)")
    return gh, pr, body.strip()


def validate_review(args: dict) -> tuple:
    """(gh, pr, event, body) for a review proposal. Raises ValueError."""
    gh = _valid_pr_repo(args)
    pr = args.get("pr_number")
    if not _valid_pr_number(pr):
        raise ValueError("review needs a PR number (positive int)")
    event = args.get("review_event")
    if event not in REVIEW_EVENTS:
        raise ValueError("review event must be 'comment' or 'request-changes'")
    body = args.get("body")
    if not isinstance(body, str) or not body.strip() or len(body) > COMMENT_BODY_LIMIT:
        raise ValueError("review needs a body (1-4000 chars)")
    return gh, pr, event, body.strip()


def run_gh_create_issue(gh: str, title: str, body: str) -> str:
    """File an issue; return its URL. Injectable for tests.

    Same argv shape as the /api/create-issue endpoint minus labels
    (proposals carry none, so the label-validation step is vacuous).
    """
    out = run_gh(
        gh,
        ["issue", "create", "--repo", gh, "--title", title, "--body", body],
        timeout=120,
    )
    lines = out.strip().splitlines()
    return (lines[-1] if lines else "")[:500]


def run_gh_pr_comment(gh: str, pr: int, body: str) -> str:
    """Post a PR comment; return its URL. Injectable for tests."""
    out = run_gh(
        gh, ["pr", "comment", str(pr), "--repo", gh, "--body", body], timeout=GH_TIMEOUT
    )
    lines = out.strip().splitlines()
    return (lines[-1] if lines else "")[:500]


def run_gh_pr_review(gh: str, pr: int, event: str, body: str) -> str:
    """Submit a PR review; return its URL. Injectable for tests.

    event is allowlisted: only --comment/--request-changes argv can be
    built here, so --approve is unrepresentable by construction.
    """
    if event not in REVIEW_EVENTS:
        raise ValueError("review event must be 'comment' or 'request-changes'")
    out = run_gh(
        gh,
        ["pr", "review", str(pr), "--repo", gh, f"--{event}", "--body", body],
        timeout=GH_TIMEOUT,
    )
    lines = out.strip().splitlines()
    return (lines[-1] if lines else "")[:500]


def run_td_command(tokens: list, repo: str) -> str:
    """Run validated td argv in the repo checkout. Injectable."""
    checkout = get_checkout_path(repo)
    return s5tools.run(list(tokens), cwd=str(checkout), timeout=td_run_timeout())


def execute_proposal(
    args: dict,
    session_gh: str,
    session_repo: str,
    proposal_id: str,
    session_id: str = "",
) -> dict:
    """Run one approved request. Never raises.

    Returns an outcome {"proposal_id", "kind", "target", "ok",
    "detail", "skipped"}: skipped=True when the shape fails the
    approval-time mirror (ledger-only, never surfaced as an
    execution); otherwise ok/detail carry the attempt's result.
    """
    kind = args.get("kind") if isinstance(args, dict) else None
    if kind == "issue":
        try:
            title, body = validate_issue(args)
        except ValueError as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "issue",
                "target": "",
                "ok": False,
                "detail": f"skipped: {exc}",
                "skipped": True,
            }
        try:
            url = run_gh_create_issue(session_gh, title, body)
        except Exception as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "issue",
                "target": title[:100],
                "ok": False,
                "detail": _capped(f"issue create failed: {exc}"),
                "skipped": False,
            }
        return {
            "proposal_id": proposal_id,
            "kind": "issue",
            "target": title[:100],
            "ok": True,
            "detail": url or "(no url returned)",
            "skipped": False,
        }
    if kind == "td":
        try:
            tokens = validate_td(args)
        except ValueError as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "td",
                "target": "",
                "ok": False,
                "detail": f"skipped: {exc}",
                "skipped": True,
            }
        command = " ".join(tokens)
        try:
            out = run_td_command(tokens, session_repo)
        except Exception as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "td",
                "target": command,
                "ok": False,
                "detail": _capped(f"td run failed: {exc}"),
                "skipped": False,
            }
        return {
            "proposal_id": proposal_id,
            "kind": "td",
            "target": command,
            "ok": True,
            "detail": _capped(out.strip() or "(no output)"),
            "skipped": False,
        }
    if kind == "comment":
        try:
            gh, pr, body = validate_comment(args)
        except ValueError as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "comment",
                "target": "",
                "ok": False,
                "detail": f"skipped: {exc}",
                "skipped": True,
            }
        target = f"{gh}#{pr}"
        try:
            url = run_gh_pr_comment(gh, pr, body)
        except Exception as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "comment",
                "target": target,
                "ok": False,
                "detail": _capped(f"comment failed: {exc}"),
                "skipped": False,
            }
        return {
            "proposal_id": proposal_id,
            "kind": "comment",
            "target": target,
            "ok": True,
            "detail": url or "(no url returned)",
            "skipped": False,
        }
    if kind == "review":
        try:
            gh, pr, event, body = validate_review(args)
        except ValueError as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "review",
                "target": "",
                "ok": False,
                "detail": f"skipped: {exc}",
                "skipped": True,
            }
        target = f"{gh}#{pr} {event}"
        try:
            url = run_gh_pr_review(gh, pr, event, body)
        except Exception as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "review",
                "target": target,
                "ok": False,
                "detail": _capped(f"review failed: {exc}"),
                "skipped": False,
            }
        return {
            "proposal_id": proposal_id,
            "kind": "review",
            "target": target,
            "ok": True,
            "detail": url or "(no url returned)",
            "skipped": False,
        }
    if kind == "browser":
        try:
            origin = browser_origins.normalize_origin(args.get("origin"))
        except ValueError as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "browser",
                "target": "",
                "ok": False,
                "detail": f"skipped: browser {exc}",
                "skipped": True,
            }
        try:
            recorded = browser_origins.is_approved(session_id, origin)
        except Exception as exc:
            return {
                "proposal_id": proposal_id,
                "kind": "browser",
                "target": origin,
                "ok": False,
                "detail": _capped(f"approval lookup failed: {exc}"),
                "skipped": False,
            }
        return {
            "proposal_id": proposal_id,
            "kind": "browser",
            "target": origin,
            "ok": recorded,
            "detail": origin if recorded else f"no approval recorded for {origin}",
            "skipped": False,
        }
    return {
        "proposal_id": proposal_id,
        "kind": str(kind),
        "target": "",
        "ok": False,
        "detail": (
            "skipped: kind must be 'issue', 'td', 'comment', 'review', or 'browser'"
        ),
        "skipped": True,
    }


def execute_proposals(
    items: list, session_id: str, session_gh: str, session_repo: str
) -> list:
    """Run approved (index, args) items. Returns one outcome per item,
    in order (attempted executions plus skipped shapes; the caller
    surfaces the attempted ones and marks every index terminal so a
    retry never re-runs).
    """
    return [
        execute_proposal(
            args, session_gh, session_repo, f"{session_id}:{index}", session_id
        )
        for index, args in items
    ]


def format_suffix(outcomes: list) -> str:
    """Chat-text suffix surfacing attempted executions ("" when none).

    Skipped shapes stay out of the reply: they never ran, so there is
    nothing to show (the ledger keeps the audit trail).
    """
    attempted = [o for o in outcomes if not o.get("skipped")]
    if not attempted:
        return ""
    lines = ["", "", "---"]
    for o in attempted:
        if o["kind"] == "issue":
            lines.append(
                f"✓ issue filed: {o['detail']}"
                if o["ok"]
                else f"✗ issue failed: {o['detail']}"
            )
        elif o["kind"] == "td":
            lines.append(
                f"✓ td `{o['target']}`:\n{o['detail']}"
                if o["ok"]
                else f"✗ td `{o['target']}` failed: {o['detail']}"
            )
        elif o["kind"] == "comment":
            lines.append(
                f"✓ comment posted: {o['detail']}"
                if o["ok"]
                else f"✗ comment failed: {o['detail']}"
            )
        elif o["kind"] == "review":
            lines.append(
                f"✓ review submitted: {o['detail']}"
                if o["ok"]
                else f"✗ review failed: {o['detail']}"
            )
        elif o["kind"] == "browser":
            lines.append(
                f"✓ typing and clicking allowed on {o['detail']} for this chat"
                if o["ok"]
                else f"✗ site approval failed: {o['detail']}"
            )
    return "\n".join(lines)
