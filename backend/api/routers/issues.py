"""issues router: issue read/write + verify preview.

Ports of the buttons/server.py handlers, same verbs under the
backend's /api prefix convention (buttons serves /buttons/api/*;
this backend serves /api/* like its sibling routers):

- GET  /api/issues?repo=          open issues, body truncated
  (repo=all rolls up every checkout with per-row repo tags)
- POST /api/create-issue          create an issue with optional labels
- POST /api/issue-draft           build a structured issue draft
- GET  /api/labels?repo=           repo label names (typeahead source)
- POST /api/issue-label            add/remove one label on an issue
- GET  /api/repair/verify-command parsed verify cmd + allowlist verdict
"""

from __future__ import annotations

import logging
import re
import threading
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.gh import repo_gh, run_gh, run_gh_json
from backend.parse_task_spec import parse_task_spec
from backend.verify_allowlist import (
    VERIFY_VERB_HELP,
    validate_verify_command,
)

router = APIRouter(prefix="/api", tags=["issues"])

logger = logging.getLogger(__name__)

ISSUE_LIST_FIELDS = "number,title,state,assignees,labels,updatedAt,url,body"
SCHEDULE_TICK_SECONDS = 60
_schedule_lock = threading.Lock()
_schedule_ticker = None


def parse_issue_number(val) -> int | None:
    """Port of buttons/server.py::_parse_issue_number: int, string
    ('123', '#123'), or issue URL. None when unparseable."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        if val.startswith("#"):
            val = val[1:].strip()
        if val.isdigit():
            n = int(val)
            return n if n > 0 else None
        m = re.search(r"/issues/(\d+)(?:[/?#]|$)", val)
        if m:
            n = int(m.group(1))
            return n if n > 0 else None
    return None


class IssueList(BaseModel):
    repo: str = ""
    issues: list = Field(default_factory=list)
    # repo=all only: repos whose issues could not be read.
    unchecked: list[str] = Field(default_factory=list)


class CreateIssueRequest(BaseModel):
    repo: str = "remote-server"
    title: str = ""
    body: str = ""
    labels: list = Field(default_factory=list)


class CreateIssueResult(BaseModel):
    ok: bool = True
    url: str = ""


class IssueDraftRequest(BaseModel):
    repo: str = "remote-server"
    source: str = "finding"
    title: str = "Issue report from findings"
    cause: str = ""
    details: str = ""


class IssueDraft(BaseModel):
    ok: bool = True
    title: str = ""
    body: str = ""


class LabelList(BaseModel):
    repo: str = ""
    labels: list = Field(default_factory=list)


class IssueLabelRequest(BaseModel):
    repo: str = "remote-server"
    issue: object = None
    label: str = ""
    op: str = ""


class IssueLabelResult(BaseModel):
    ok: bool = True
    issue: int = 0


LABEL_OPS = ("add", "remove")
LABEL_NAME_MAX = 100


def parse_label_name(val) -> str | None:
    """Trimmed label name, or None when missing/blank/too long.

    GitHub label names allow almost any characters, so only the
    shape is validated here; gh enforces that the label exists
    (unknown names fail the edit, surfaced as a 500 like other
    gh failures in this router).
    """
    if not isinstance(val, str):
        return None
    name = val.strip()
    if not name or len(name) > LABEL_NAME_MAX:
        return None
    return name


class RepairVerifyPreview(BaseModel):
    ok: bool = True
    issue: int = 0
    command: str = ""
    allowlisted: bool = False
    error: str = ""


def _repair_verify_preview(
    issue_number: int, repo: str = "remote-server", runner=None
) -> dict:
    """Parsed verification command + allowlist verdict for an issue.

    Scoped to the issue's repository.
    """
    try:
        gh = repo_gh(repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        row = run_gh_json(
            gh,
            ["issue", "view", str(issue_number), "--repo", gh, "--json", "body"],
            timeout=60,
            runner=runner,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    body = row.get("body", "") if isinstance(row, dict) else ""
    try:
        cmd = parse_task_spec(body or "").get("verification_command", "")
    except ValueError as exc:
        return {
            "ok": True,
            "issue": issue_number,
            "command": "",
            "allowlisted": False,
            "error": str(exc)[:300],
            "body": body,
        }
    if not validate_verify_command(cmd):
        return {
            "ok": True,
            "issue": issue_number,
            "command": cmd[:500],
            "allowlisted": False,
            "error": f"not allowlisted (allowed: {VERIFY_VERB_HELP})",
            "body": body,
        }
    return {
        "ok": True,
        "issue": issue_number,
        "command": cmd[:500],
        "allowlisted": True,
        "error": "",
        "body": body,
    }


def _schedule_tick_loop() -> None:
    while True:
        time.sleep(SCHEDULE_TICK_SECONDS)
        # Shared tick (see #636): scheduled digests ride this loop
        # rather than running a second ticker.
        # Read off the package (not the defining submodule): the import
        # re-runs every tick so schedule tests can patch
        # backend.notify.fire_due_digest and have it land here.
        try:
            from backend import notify as _notify_pkg

            _notify_pkg.fire_due_digest()
        except Exception as exc:
            logger.warning("schedule tick: fire_due_digest failed: %s", exc)
        # Third job on the shared tick (#652): budget-watch alerts
        # ride this loop like digests — never a second ticker.
        # Same package-attr read so backend.notify.fire_budget_watch
        # patches land here too.
        try:
            from backend import notify as _notify_pkg2

            _notify_pkg2.fire_budget_watch()
        except Exception as exc:
            logger.warning("schedule tick: fire_budget_watch failed: %s", exc)
        # Fourth job on the shared tick (#655): scheduled jobs
        # actions ride this loop like digests — never a second ticker.
        try:
            from backend.api.routers.jobs import fire_due_action_schedules

            fire_due_action_schedules()
        except Exception as exc:
            logger.warning("schedule tick: fire_due_action_schedules failed: %s", exc)
        # Fifth job on the shared tick (#1514): container restart
        # counts become History rows and feed the attention queue.
        try:
            from backend.core.container_restarts import record_container_restarts

            record_container_restarts()
        except Exception as exc:
            logger.warning("schedule tick: record_container_restarts failed: %s", exc)


def _ensure_schedule_ticker() -> None:
    global _schedule_ticker
    with _schedule_lock:
        if _schedule_ticker is not None:
            return
        _schedule_ticker = threading.Thread(target=_schedule_tick_loop, daemon=True)
        _schedule_ticker.start()


# Cross-repo open-issue discovery (issue #882): repo=all fans out
# like the #610 inbox rollup. ALL_ISSUES mirrors inbox.ALL_REPOS
# without importing the inbox router (no cycle).
ALL_ISSUES = "all"


def list_issue_repo_names() -> list:
    """Injectable seam: known checkout names in picker order."""
    from backend.core.git_helpers import list_repos

    return [
        r.get("name", "") for r in list_repos() if isinstance(r, dict) and r.get("name")
    ]


def list_open_issues(repo: str) -> list:
    """Open issue rows for one repo: the gh read + body truncation
    the per-repo endpoint has always served. Raises ValueError for
    an unknown repo (repo_gh) and anything else on gh failure."""
    gh = repo_gh(repo)
    rows = run_gh_json(
        gh,
        [
            "issue",
            "list",
            "--repo",
            gh,
            "--state",
            "open",
            "--limit",
            "50",
            "--json",
            ISSUE_LIST_FIELDS,
        ],
        timeout=60,
    )
    for row in rows if isinstance(rows, list) else []:
        if (
            isinstance(row, dict)
            and isinstance(row.get("body"), str)
            and len(row["body"]) > 600
        ):
            row["body"] = row["body"][:600] + "…"
    return rows


def rollup_issues() -> dict:
    """All-repos open-issue discovery: fan out per repo in parallel,
    tagging each row with its repo. A repo whose gh read fails is named in
    `unchecked`, so the caller can say so (the per-repo path 500s)."""
    import concurrent.futures

    repo_names = list_issue_repo_names()

    def _fetch_repo(name: str) -> list[dict] | None:
        try:
            rows = list_open_issues(name)
        except Exception:
            return None
        if not isinstance(rows, list):
            return None
        return [{**row, "repo": name} for row in rows if isinstance(row, dict)]

    tagged = []
    unchecked = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(len(repo_names) or 1, 8)
    ) as ex:
        for name, repo_rows in zip(repo_names, ex.map(_fetch_repo, repo_names)):
            if repo_rows is None:
                unchecked.append(name)
            else:
                tagged.extend(repo_rows)

    return {"repo": ALL_ISSUES, "issues": tagged, "unchecked": unchecked}


@router.get("/issues", response_model=IssueList)
def issues(repo: str = "remote-server") -> dict:
    if repo == ALL_ISSUES:
        return rollup_issues()
    # Validate first: an unknown repo is a 400, while any gh/read
    # failure below (including JSON decode, a ValueError) is a 500 —
    # the same split the inline read has always made.
    try:
        repo_gh(repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        rows = list_open_issues(repo)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    return {"repo": repo, "issues": rows}


def _repo_label_names(gh: str) -> list:
    """Sorted repo label names via gh (typeahead source)."""
    rows = run_gh_json(
        gh,
        ["label", "list", "--repo", gh, "--limit", "100", "--json", "name"],
        timeout=60,
    )
    return sorted(
        {
            r.get("name", "")
            for r in rows
            if isinstance(r, dict)
            and isinstance(r.get("name"), str)
            and r.get("name", "").strip()
        }
    )


def _validate_create_labels(labels, gh: str) -> list:
    """Canonical label names for create-issue, or HTTP 400.

    Each entry must be a well-formed name (same shape rule as
    /api/issue-label) and must exist on the repo — the repo's own
    label set is the allowlist, so unknown names fail here with a
    400 instead of failing inside gh as a 500. Matching is
    case-insensitive; the repo's canonical spelling is returned,
    deduplicated, order-preserving.
    """
    if not labels:
        return []
    wanted = []
    for item in labels:
        name = parse_label_name(item)
        if name is None:
            raise HTTPException(status_code=400, detail="invalid label name")
        wanted.append(name)
    try:
        repo_names = _repo_label_names(gh)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    canonical = {n.lower(): n for n in repo_names}
    out = []
    for name in wanted:
        hit = canonical.get(name.lower())
        if hit is None:
            raise HTTPException(status_code=400, detail=f"unknown label: {name[:100]}")
        if hit not in out:
            out.append(hit)
    return out


@router.post("/create-issue", response_model=CreateIssueResult)
def create_issue(body: CreateIssueRequest) -> dict:
    try:
        gh = repo_gh(body.repo)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad repo, title or body")
    if (
        not isinstance(body.title, str)
        or not body.title.strip()
        or len(body.title) > 200
        or not isinstance(body.body, str)
        or len(body.body) > 4000
    ):
        raise HTTPException(status_code=400, detail="bad repo, title or body")
    labels = _validate_create_labels(body.labels, gh)
    argv = [
        "issue",
        "create",
        "--repo",
        gh,
        "--title",
        body.title.strip(),
        "--body",
        body.body.strip(),
    ]
    for name in labels:
        argv += ["--label", name]
    try:
        out = run_gh(gh, argv, timeout=120)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    lines = out.strip().splitlines()
    return {"ok": True, "url": (lines[-1] if lines else "")[:500]}


# Scaffold sections required by the lane gate (maintenance validate-github-issue,
# `td gh scaffold-issue` skeleton). issue_draft must emit every one so
# the generated body validates clean as generated (#437).
DRAFT_SCAFFOLD_SECTIONS = (
    "Problem Statement",
    "Goal",
    "Non-Goals",
    "Proposed Approach",
    "Alternatives Considered",
    "Architectural Impact",
    "Scope",
    "UNDERSTAND THE ISSUE",
    "DETERMINE APPROACH",
    "SPECIFY SCOPE",
    "DEFINITION OF DONE",
)

DRAFT_DONE_CHECKLIST = (
    "- [ ] Investigate root cause\n"
    "- [ ] Apply automated or manual fix\n"
    "- [ ] Verify test suite passes\n"
)


@router.post("/issue-draft", response_model=IssueDraft)
def issue_draft(body: IssueDraftRequest) -> dict:
    try:
        repo_gh(body.repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    cause = body.cause.strip()
    details = body.details.strip()
    problem = f"Reported from {body.source} findings on {body.repo}." + (
        f"\n\n{cause}" if cause else ""
    )
    understand = cause if cause else "[Provide content for UNDERSTAND THE ISSUE]"
    scope = f"```\n{details}\n```" if details else "[Provide content for Scope]"
    sections = {
        "Problem Statement": problem,
        "Goal": "[Provide content for Goal]",
        "Non-Goals": "[Provide content for Non-Goals]",
        "Proposed Approach": "[Provide content for Proposed Approach]",
        "Alternatives Considered": "[Provide content for Alternatives Considered]",
        "Architectural Impact": "[Provide content for Architectural Impact]",
        "Scope": scope,
        "UNDERSTAND THE ISSUE": understand,
        "DETERMINE APPROACH": "[Provide content for DETERMINE APPROACH]",
        "SPECIFY SCOPE": "[Provide content for SPECIFY SCOPE]",
        "DEFINITION OF DONE": DRAFT_DONE_CHECKLIST.rstrip("\n"),
    }
    md = "".join(
        f"# {name}\n\n{sections[name]}\n\n" for name in DRAFT_SCAFFOLD_SECTIONS
    )
    return {"ok": True, "title": body.title, "body": md}


@router.get("/labels", response_model=LabelList)
def repo_labels(repo: str = "remote-server") -> dict:
    try:
        gh = repo_gh(repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        names = _repo_label_names(gh)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    return {"repo": repo, "labels": names}


@router.post("/issue-label", response_model=IssueLabelResult)
def issue_label(body: IssueLabelRequest) -> dict:
    issue_number = parse_issue_number(body.issue)
    if issue_number is None:
        raise HTTPException(status_code=400, detail="invalid issue number or url")
    label = parse_label_name(body.label)
    if body.op not in LABEL_OPS or label is None:
        raise HTTPException(
            status_code=400, detail="op must be add or remove with a label name"
        )
    try:
        gh = repo_gh(body.repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    flag = "--add-label" if body.op == "add" else "--remove-label"
    try:
        run_gh(
            gh,
            ["issue", "edit", str(issue_number), "--repo", gh, flag, label],
            timeout=60,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    return {"ok": True, "issue": issue_number}


@router.get("/repair/verify-command", response_model=RepairVerifyPreview)
def repair_verify_command(issue: str = "", repo: str = "remote-server") -> dict:
    issue_number = parse_issue_number(issue)
    if issue_number is None:
        raise HTTPException(status_code=400, detail="invalid issue number or url")
    return _repair_verify_preview(issue_number, repo)
