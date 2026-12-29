"""inbox router: aggregated triage inbox feed.

GET /api/inbox?repo= returns one ranked feed for a triage inbox:
{repo, updated_at, attention:[...], merge_ready:{count, top:[...]},
 runs:{active, recent:[...]}}. repo=all covers every checkout and adds
{prs:[...], issues:[...], unchecked:[...], older:[...]}, the Now page's
work list.

Reuses existing seams only (no rewrite, no new deps):
- attention items: attention.attention (its own injectable seams)
- merge-ready PRs: pulls.prs rows filtered by merge_block_reason,
  a port of the frontend mergeBlockReason predicate
  (frontend/src/reviewTypes.ts)
- issues (repo=all): issues.list_open_issues
- runs: the jobs registry (same records as GET /api/jobs)

All source readers are module-level functions so tests can
monkeypatch them (injectable seams).
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, wait

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.api.cache import SWRCache
from backend.api.routers import attention, deferred, issues, ops, pulls
from backend.api.routers.attention import AttentionItem
from backend.api.routers.jobs import registry
from backend.core.git_helpers import checkouts_with_remote
from backend.core.validation import validate_repo_name
from backend.gh import repo_gh
from backend.pr_gates import CI_OK
from backend.shared import s5tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["inbox"])

RECENT_RUNS_LIMIT = 5
MERGE_READY_TOP = 3

# Rollup pseudo-repo: GET /api/inbox?repo=all is the Now page's feed
# across every known checkout (issue #610).
ALL_REPOS = "all"

# Short-TTL SWR cache (#888): the attention + PR fan-out behind the
# feed (~1.2-2.1s) runs on every Now tab switch without it. Keys are
# validated short repo names. Mutations that change the lists (pr_action,
# deferred rows, webhook pulls) invalidate via invalidate_inbox_cache.
# Tests reset _INBOX_CACHE directly.
INBOX_CACHE_TTL = 45.0
INBOX_CACHE_MAX_STALE = 300.0
_INBOX_CACHE = SWRCache(ttl=INBOX_CACHE_TTL, max_stale=INBOX_CACHE_MAX_STALE)

# repo=all reads three lists per repo from GitHub. Each (repo, list) is
# cached on its own, read by at most one thread at a time, and never
# waited for past ROLLUP_WAIT, so one slow repo can't hold up the page and
# retries can't pile up. The page asks every 15 seconds; READ_FRESH is
# what keeps 22 repos inside GitHub's hourly limits.
ROLLUP_WAIT = 9.0  # so the page has its answer in about 10 seconds; it gives up at 30
READ_TIMEOUT = 12  # each gh or td call
READ_SLOTS = 24  # calls to GitHub at once
READ_FRESH = {  # newer than this: use it
    "prs": 120.0,
    "issues": 120.0,
    "failures": attention.WF_CACHE_TTL,
}
READ_USABLE = 600.0  # newer than this: use it and refresh in the background
READ_KEPT = 3600.0  # older than this: say the repo was not checked
READ_RETRY = 60.0  # after a failed read, leave the repo alone this long

_reads: dict[tuple, tuple[float, object]] = {}
_failed: dict[tuple, float] = {}
_reading: dict[tuple, Future] = {}
_outdated: set[tuple] = set()  # invalidated while being read, so read again
_reads_lock = threading.Lock()
_read_slots = threading.BoundedSemaphore(READ_SLOTS)


def invalidate_inbox_cache(repo: str | None = None, reads: bool = False) -> None:
    """Drop what is cached for one repo (short or full name), or for
    every repo when repo is None. reads=True also drops what GitHub said,
    for changes made there; a snooze or a deferred row keeps it. Never
    raises."""
    short = None if repo is None else str(repo).split("/")[-1].strip()
    if short is None:
        _INBOX_CACHE.clear()
    else:
        _INBOX_CACHE.invalidate(short)
    if not reads:
        return
    with _reads_lock:
        for store in (_reads, _failed):
            for key in [k for k in store if short is None or k[0] == short]:
                del store[key]
        _outdated.update(k for k in _reading if short is None or k[0] == short)


def list_repo_names() -> list:
    """Injectable seam: known checkout names in picker order. No git:
    a status of every checkout, one after another, took longer than the
    page waits."""
    return checkouts_with_remote()


def list_attention_items(repo: str) -> list:
    """Injectable seam: attention items in ranked feed order."""
    return attention.attention(repo).get("items", [])


def list_open_prs(repo: str) -> list:
    """Injectable seam: open PR rows shaped by the pulls router."""
    return pulls.prs(repo).get("prs", [])


def list_runs() -> list:
    """Injectable seam: run records, newest first (jobs registry)."""
    with registry._lock:
        return sorted(
            registry.runs.values(), key=lambda r: r.get("seq", 0), reverse=True
        )


def merge_block_reason(row: dict) -> str | None:
    """Port of frontend mergeBlockReason (reviewTypes.ts), applied
    to pulls.prs row dicts. Gates only on known-bad state.
    Sync guard (#553): mergeReadiness.fixtures.json pins this port
    to the TS original via exact-equality tests on both sides —
    update the table with any semantic change."""
    if row.get("isDraft"):
        return "is a draft"
    review = row.get("reviewDecision") or ""
    if review != "APPROVED":
        # A missing reviewRequired stays strict, as in the TS original.
        if row.get("reviewRequired", True):
            return f"review is {review or 'unapproved'}"
        if review in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
            return f"review is {review}"
    ci = row.get("ciStatus") or ""
    if ci not in CI_OK:
        return f"CI is {ci or 'unknown'}"
    mergeable = row.get("mergeable") or ""
    if mergeable != "MERGEABLE":
        return f"merge state is {mergeable or 'unknown'}"
    return None


class MergeReadySummary(BaseModel):
    count: int = 0
    top: list = Field(default_factory=list)


class ActiveRun(BaseModel):
    id: str = ""
    action: str = ""
    started: float | None = None


class FinishedRun(BaseModel):
    id: str = ""
    action: str = ""
    exit: int | None = None


class RunsSummary(BaseModel):
    active: ActiveRun | None = None
    recent: list[FinishedRun] = Field(default_factory=list)


class OlderRead(BaseModel):
    repo: str = ""
    read_at: float = 0.0


class InboxFeed(BaseModel):
    repo: str = ""
    updated_at: float = 0.0
    attention: list[AttentionItem] = Field(default_factory=list)
    merge_ready: MergeReadySummary = Field(default_factory=MergeReadySummary)
    runs: RunsSummary = Field(default_factory=RunsSummary)
    # repo=all only: open PRs in "do next" order, open issues, the repos
    # with a list that could not be read, and the repos shown from an
    # older read because the new one failed or is slow.
    prs: list = Field(default_factory=list)
    issues: list = Field(default_factory=list)
    unchecked: list[str] = Field(default_factory=list)
    older: list[OlderRead] = Field(default_factory=list)
    # Freshness markers (#888, same shape as briefing): True on
    # cache hits so the view can show a refresh indicator. Additive
    # only — older clients ignore the new keys.
    cached: bool = False
    stale: bool = False
    generated_at: float = 0.0


def _runs_summary() -> dict:
    """Active + recent runs from the jobs registry, shared by the
    per-repo and rollup builders."""
    runs = [r for r in list_runs() if isinstance(r, dict)]
    active = None
    for r in runs:
        if not r.get("done"):
            active = {
                "id": r.get("id", ""),
                "action": r.get("action", ""),
                "started": r.get("started_at"),
            }
            break
    recent = [
        {
            "id": r.get("id", ""),
            "action": r.get("action", ""),
            "exit": r.get("exit_code"),
        }
        for r in runs
        if r.get("done")
    ][:RECENT_RUNS_LIMIT]
    return {"active": active, "recent": recent}


def _build_inbox(name: str) -> dict:
    """Uncached per-repo feed assembly."""
    items = list_attention_items(name)
    ready = [
        r
        for r in list_open_prs(name)
        if isinstance(r, dict) and merge_block_reason(r) is None
    ]
    return {
        "repo": name,
        "updated_at": time.time(),
        "attention": items,
        "merge_ready": {
            "count": len(ready),
            "top": [
                {"number": r.get("number"), "title": r.get("title", "")}
                for r in ready[:MERGE_READY_TOP]
            ],
        },
        "runs": _runs_summary(),
    }


def get_inbox(name: str) -> dict:
    """Injectable seam: per-repo feed with SWR caching + markers."""
    return _INBOX_CACHE.read(name, lambda: _build_inbox(name))


def read_failures(name: str) -> dict:
    """Injectable seam: failing workflows for one repo."""
    return ops.fetch_workflow_health(
        name, repo_gh(name), timeout=READ_TIMEOUT, workers=3, slots=_read_slots
    )


def read_prs(name: str) -> list:
    """Injectable seam: open PR rows for one repo."""
    with _read_slots:
        return pulls.fetch_pr_rows(repo_gh(name), timeout=READ_TIMEOUT)


def read_issues(name: str) -> list:
    """Injectable seam: open issue rows for one repo."""
    try:
        with _read_slots:
            return issues.list_open_issues(name, timeout=READ_TIMEOUT)
    except RuntimeError as exc:
        if "disabled issues" in str(exc):
            return []
        raise


# In reading order. Failures take up to three calls in a row, so on a slow
# day they come last and the page still gets its pull requests.
LISTS = {
    "prs": lambda name: read_prs(name),
    "issues": lambda name: read_issues(name),
    "failures": lambda name: read_failures(name),
}


def _run_read(key: tuple, mine: Future) -> None:
    """Read one list and store it. Read it again if it was invalidated
    meanwhile, so whoever waits gets the new one."""
    name, part = key
    while True:
        try:
            value, error = LISTS[part](name), None
        except Exception as exc:
            value, error = None, getattr(exc, "detail", None) or exc
            logger.warning("inbox: reading %s of %s failed: %s", part, name, error)
        with _reads_lock:
            if key in _outdated:
                _outdated.discard(key)
                continue
            del _reading[key]
            if error is None:
                _reads[key] = (time.time(), value)
                _failed.pop(key, None)
            else:
                _failed[key] = time.time()
            break
    mine.set_result(None)


def _start_read(key: tuple, now: float) -> Future | None:
    """The running read for key, or a new one; None while it rests after
    a failure. Call with _reads_lock held."""
    if key in _reading:
        return _reading[key]
    if now - _failed.get(key, 0.0) < READ_RETRY:
        return None
    mine = Future()
    try:
        threading.Thread(target=_run_read, args=(key, mine), daemon=True).start()
    except RuntimeError as exc:  # no thread to spare
        logger.warning("inbox: reading %s of %s not started: %s", *reversed(key), exc)
        _failed[key] = now
        return None
    _reading[key] = mine
    return mine


def _fresh_for(key: tuple) -> float:
    """How long a read is good for. One without its failing jobs is not
    worth keeping as long."""
    value = _reads[key][1]
    if isinstance(value, dict) and value.get("partial"):
        return READ_RETRY
    return READ_FRESH[key[1]]


def _start_reads(keys: list) -> list:
    """Start what is due. Returns the reads worth waiting for: those for
    lists that are missing or too old to show."""
    needed = []
    now = time.time()
    with _reads_lock:
        for key in keys:
            age = now - _reads[key][0] if key in _reads else READ_KEPT
            if key in _reads and age < _fresh_for(key):
                continue
            read = _start_read(key, now)
            if read is not None and age >= READ_USABLE:
                needed.append(read)
    return needed


def _known(keys: list) -> dict:
    """{(repo, list): (read_at, value)}. A missing key was not read."""
    oldest = time.time() - READ_KEPT
    with _reads_lock:
        return {k: _reads[k] for k in keys if k in _reads and _reads[k][0] > oldest}


def _pr_rank(row: dict) -> int:
    """Ready to merge, then ready releases, then blocked, then drafts. A blocked pull request
    is waiting on a person; a draft is not asking for anything yet."""
    if row["blocked"] is None:
        # A release publishes on merge, so it is not the first button.
        return 1 if row.get("release") else 0
    return 3 if row["isDraft"] else 2


def _pr_sorted(rows) -> list:
    """By rank, and within a rank the one changed most recently first,
    so this week's work is not under a draft nobody touched in a month."""
    newest_first = sorted(rows, key=lambda r: r["updatedAt"], reverse=True)
    return sorted(newest_first, key=_pr_rank)


def _has_label(row: dict, name: str) -> bool:
    return any(
        isinstance(label, dict) and str(label.get("name", "")).lower() == name
        for label in row.get("labels") or []
    )


def rollup_inbox() -> dict:
    """All-repos feed (issue #610): what GitHub said per repo, plus this
    server's own items, which are read fresh every time. Rows deferred in
    Review stay out."""
    until = time.monotonic() + ROLLUP_WAIT
    known = list_repo_names()
    orphans = attention.orphan_repo_names(known)
    keys = [(name, part) for part in LISTS for name in known]
    # Orphans have no checkout: only their failures, in the same slots.
    keys += [(name, "failures") for name in orphans]
    needed = _start_reads(keys)
    # Up to 2 seconds with a cold ledger, so not after the wait.
    sources = attention.read_sources()
    wait(needed, timeout=max(0, until - time.monotonic()))
    reads = _known(keys)
    now = time.time()
    unchecked = [n for n in known if any((n, part) not in reads for part in LISTS)]
    read_at: dict = {}
    for (name, _), (at, _) in reads.items():
        read_at[name] = min(at, read_at.get(name, at))
    older = [
        {"repo": n, "read_at": at}
        for n, at in read_at.items()
        if now - at >= READ_USABLE
    ]
    health = {n: reads.get((n, "failures"), (0, None))[1] for n in known + orphans}
    items = attention.rollup_items(health, sources)
    prs = [
        {
            "repo": name,
            "number": row["number"],
            "title": row["title"],
            "url": row["url"],
            "isDraft": row["isDraft"],
            "release": str(row.get("branch") or "").startswith(
                s5tools.RELEASE_BRANCH_PREFIX
            ),
            "updatedAt": row["updatedAt"],
            "blocked": merge_block_reason(row),
        }
        for name in known
        for row in reads.get((name, "prs"), (0, []))[1]
    ]
    set_aside = {
        (name, row["kind"], row["number"])
        for name in known
        for row in deferred.list_deferred(name)["deferred"]
    }
    prs = _pr_sorted(r for r in prs if (r["repo"], "pr", r["number"]) not in set_aside)
    ready = [r for r in prs if r["blocked"] is None]
    # The heading's age is the oldest list shown, apart from those in older.
    updated_at = min(
        (at for at in read_at.values() if now - at < READ_USABLE), default=now
    )
    return {
        "repo": ALL_REPOS,
        "updated_at": updated_at,
        "generated_at": now,
        "attention": items,
        "merge_ready": {"count": len(ready), "top": ready[:MERGE_READY_TOP]},
        "runs": _runs_summary(),
        "prs": prs,
        "issues": [
            {
                "repo": name,
                "number": r.get("number"),
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "hold": _has_label(r, "hold"),
                "ready": _has_label(r, "ready"),
            }
            for name in known
            for r in reads.get((name, "issues"), (0, []))[1]
            if (name, "issue", r.get("number")) not in set_aside
        ],
        "unchecked": unchecked,
        "older": older,
    }


def warm_rollup() -> None:
    """Read every repo once at startup, so the first Now page after a
    restart joins reads already under way. Never raises."""
    try:
        rollup_inbox()
    except Exception as exc:
        print(f"inbox: startup warm failed: {exc}", flush=True)


@router.get("/inbox", response_model=InboxFeed)
def inbox(repo: str = "remote-server") -> dict:
    if repo == ALL_REPOS:
        return rollup_inbox()
    try:
        name = validate_repo_name(repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return get_inbox(name)
