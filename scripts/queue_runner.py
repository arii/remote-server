#!/usr/bin/env python3
"""Restart-safe supervisor for the existing deep-agent CLI.

Host mode reads --config. Worker mode runs in the configured Python runtime,
which may be reached through docker exec -i with this source on stdin.
No provider credentials belong in queue configuration.
"""

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
import datetime
from decimal import Decimal, ROUND_FLOOR
import fcntl
import functools
import importlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zoneinfo


MAX_ISSUE_CAP_USD = 1.0
OPENAI_PILOT_ISSUE = "arii/boomtick#1550"
RELOAD_FACTORY_REVISION = object()
ANSI_ESCAPE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])"
)


class SafetyStop(RuntimeError):
    """A ledger inconsistency that should park the issue."""

    llm_not_dispatched = True


class LedgerError(SafetyStop):
    """A ledger inconsistency that should park the issue."""


class IssueReceiptStop(LedgerError):
    pass


class ReceiptReconciliationTimeout(IssueReceiptStop):
    pass


class ReceiptOwnershipStop(IssueReceiptStop):
    pass


class IssueClosed(SafetyStop):
    pass


class ClarificationLabelError(SafetyStop):
    pass


INFEASIBLE_HEADING = "Blocked on a prerequisite outside the coder's reach:"
CLARIFICATION_HEADING = "Clarification needed before work can continue:"


def clarification_lines(result):
    if report := result.get("infeasible"):
        return [
            INFEASIBLE_HEADING,
            "",
            report["blocker"],
            "",
            f"Evidence: {report['evidence']}",
        ]
    report = result["needs_clarification"]
    evidence = "; ".join(report["evidence"]) or "no repository reads recorded."
    return [
        CLARIFICATION_HEADING,
        "",
        report["question"],
        "",
        f"Evidence from this attempt: {evidence}",
    ]


class BudgetStop(RuntimeError):
    llm_not_dispatched = True


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value, owner=None):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=2, default=str, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    if owner is not None and os.geteuid() == 0:
        os.chown(temporary, *owner)
    os.replace(temporary, path)


def receipt_total(ids, local_ids, receipts):
    from backend.shared.twt_receipts import receipt_cost

    expected = set(ids)
    found = {}
    for row in receipts:
        if not isinstance(row, dict):
            raise LedgerError("malformed TwT receipt")
        trace = row.get("trace_id")
        if trace not in expected or trace in found:
            raise LedgerError("unexpected or duplicate TwT receipt")
        found[trace] = row
    total = 0.0
    for trace in expected:
        row = found.get(trace)
        if row is None and trace in local_ids:
            continue
        if row is None:
            raise LedgerError("missing hosted TwT receipt: " + trace)
        cost = receipt_cost(row)
        if cost is None:
            raise LedgerError("unknown or incomplete TwT cost: " + trace)
        if trace in local_ids and cost != 0:
            raise LedgerError("local TwT receipt has paid cost: " + trace)
        total += cost
    return total


def refresh_spend(scope):
    """Refresh existing owners, reserving unowned live receipts without writing them."""
    from backend.shared import ledger
    from backend.shared import runs
    from backend.shared import twt_receipts

    unowned_cost = 0.0
    if scope is not None and scope.ids:
        ids, local = set(scope.ids), set(scope.local_ids)
        try:
            receipts = twt_receipts.fetch(
                scope.base_url,
                sorted(ids),
                uds=scope.uds,
                timeout=10 + min(len(ids), 1000) / 10,
            )
        except TimeoutError as error:
            raise ReceiptReconciliationTimeout(
                f"refresh TwT spend for {len(ids)} trace receipts: {error}"
            ) from error
        except ValueError as error:
            raise LedgerError(
                f"refresh TwT spend for {len(ids)} trace receipts: {error}"
            ) from error
        receipt_total(ids, local, receipts)
        represented = set()
        path = Path(ledger.current_path())
        with ledger.locked(path):
            rows = ledger_rows_at(path)
        for row in rows:
            if not twt_receipts._owns_receipts(row):
                continue
            owned = set(row["usage"]["twt_trace_ids"])
            if not owned.intersection(ids):
                continue
            if (
                not ledger.owns_row(row)
                or not owned.issubset(ids)
                or represented.intersection(owned)
            ):
                raise ReceiptOwnershipStop("receipt ownership overlaps rows or runs")
            represented.update(owned)
        if represented:
            missing = twt_receipts.merge_receipts(
                represented,
                {row["trace_id"]: row for row in receipts},
                scope.run_id,
                scope.started,
                local_ids=local,
            )
            if missing:
                raise IssueReceiptStop("unsettled owned TwT receipts")
        unowned = ids - represented
        unowned_cost = receipt_total(
            unowned, local, [row for row in receipts if row["trace_id"] in unowned]
        )
    total = runs.total_metered_spend()
    if total["unknown"]:
        raise LedgerError("unknown recorded spend before dispatch")
    return total["spent"] + unowned_cost


def check_budget(scope, cap):
    try:
        paid = refresh_spend(scope)
    except IssueReceiptStop:
        raise
    except (LedgerError, ValueError, KeyError, TypeError) as error:
        raise IssueReceiptStop(str(error)) from error
    if paid >= cap:
        raise BudgetStop(f"recorded spend cap reached: ${paid:.8f} / ${cap:.2f}")
    return paid


def ceiling_text(cap, paid):
    """Headroom under the cap, rounded down to a nanodollar, as header text."""
    headroom = (Decimal(repr(float(cap))) - Decimal(repr(float(paid)))).quantize(
        Decimal("0.000000001"), rounding=ROUND_FLOOR
    )
    return str(headroom) if headroom > 0 else None


def proven_amount(amount):
    return (
        type(amount) in (int, float)
        and math.isfinite(amount)
        and amount > 0
        and f"{amount:.4f}" != "0.0000"
    )


def require_run_receipt(run_id, reconciliation, *, direct=False):
    if run_id not in reconciliation["proven_run_ids"] and not (
        direct and reconciliation["proven_direct_response_ids"]
    ):
        raise IssueReceiptStop("unproven run: no nonzero, settled receipt")


def install_budget_guard(
    cap, directory, fatal, stops=None, audit=None, receipt_stops=None
):
    """Per-issue cap: recorded spend plus each call's estimated worst case stays <= cap.

    The worst case is TwT's heuristic upper bound (catalog prices, one token per
    request byte, full output limit), not certified provider billing.

    Before each model call the guard settles recorded spend (every earlier TwT
    trace must have an actual or upper-bound receipt), then sends the remaining
    headroom as X-Max-Cost-Usd. TwT never dispatches a paid attempt whose worst
    case, added to the request's earlier attempts, exceeds it. One call at a
    time, so headroom is never handed out twice.
    """
    from backend.shared import model_router
    from backend.shared import twt_receipts

    def guard():
        if (directory.parent / "STOP").exists():
            if stops is not None:
                stops.append("stop")
            raise BudgetStop("queue stop requested before dispatch")
        if fatal:
            raise SafetyStop(fatal[0])
        if receipt_stops:
            raise IssueReceiptStop(receipt_stops[0])
        if audit is not None:
            audit.require_valid()
        try:
            return check_budget(twt_receipts.current.get(), cap)
        except IssueReceiptStop as error:
            if receipt_stops is not None:
                receipt_stops.append(str(error))
            raise
        except BudgetStop:
            if stops is not None:
                stops.append("cap")
            raise
        except Exception as error:
            fatal.append(str(error))
            raise SafetyStop(str(error)) from error

    def headroom():
        limit = ceiling_text(cap, guard())
        if limit is None:
            if stops is not None:
                stops.append("cap")
            raise BudgetStop(f"no headroom left under the ${cap:.2f} cap")
        return limit

    gate = threading.Lock()
    active = []

    def admit(model):
        with gate:
            if audit is not None and twt_receipts.current.get() is None:
                audit.hold("model dispatch has no TwT receipt journal")
            if active:
                error = "concurrent model calls are refused under the hard spend cap"
                if audit is not None:
                    audit.hold(error)
                raise IssueReceiptStop(error)
            first = [headroom()]
            active.append(model)

        def limit():
            # The first request uses the admitted headroom; any further request in
            # the same call (a retry) re-settles spend first.
            return first.pop() if first else headroom()

        return limit

    def release():
        with gate:
            active.clear()

    def refused(error):
        if "request cost ceiling" not in str(error):
            return None
        body = twt_receipts.gateway_error(error)
        if body and any(attempt.get("called") for attempt in body["attempts"]):
            return None
        if stops is not None:
            stops.append("cap")
        stop = BudgetStop(f"TwT refused every attempt under the ${cap:.2f} cap")
        # Keep the trace link so the ledger row reconciles against its $0 receipt.
        stop.twt_trace_id = getattr(error, "twt_trace_id", None)
        stop.response = getattr(error, "response", None)
        return stop

    @contextmanager
    def attempt_ceiling(limit):
        token = twt_receipts.ceiling.set(limit)
        try:
            yield
        finally:
            twt_receipts.ceiling.reset(token)

    def guarded(original):
        @functools.wraps(original)
        def call(provider, model, base_url):
            guard()
            return original(provider, model, base_url, check_spend=provider != "twt")

        return call

    def gated(original):
        @functools.wraps(original)
        def call(self, *args, **kwargs):
            limit = admit(self)
            scope = twt_receipts.current.get()
            previous = set(scope.ids) if scope is not None else set()
            completed = False
            try:
                with attempt_ceiling(limit):
                    result = original(self, *args, **kwargs)
                    completed = True
                    return result
            except Exception as error:
                stop = refused(error)
                if stop is not None:
                    raise stop from error
                raise
            finally:
                try:
                    if audit is not None and scope is not None:
                        audit.model(scope, previous, completed=completed)
                finally:
                    release()

        return call

    def agated(original):
        @functools.wraps(original)
        async def call(self, *args, **kwargs):
            limit = admit(self)
            scope = twt_receipts.current.get()
            previous = set(scope.ids) if scope is not None else set()
            completed = False
            try:
                with attempt_ceiling(limit):
                    result = await original(self, *args, **kwargs)
                    completed = True
                    return result
            except Exception as error:
                stop = refused(error)
                if stop is not None:
                    raise stop from error
                raise
            finally:
                try:
                    if audit is not None and scope is not None:
                        audit.model(scope, previous, completed=completed)
                finally:
                    release()

        return call

    model_router._remote_spec = guarded(model_router._remote_spec)
    history = model_router._BoundedHistory
    history._generate = gated(history._generate)
    history._agenerate = agated(history._agenerate)


def open_ledger_issues(repo, gh=("gh",), timeout=30):
    pages = json.loads(
        subprocess.check_output(
            [
                *gh,
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/issues?state=open&per_page=100",
            ],
            text=True,
            timeout=timeout,
        )
    )
    if not isinstance(pages, list) or any(
        not isinstance(page, list) or any(not isinstance(row, dict) for row in page)
        for page in pages
    ):
        raise ValueError("GitHub issue listing did not return issue pages")
    return [
        row
        for page in pages
        for row in page
        if "pull_request" not in row
        and any(label.get("name") == "ledger-intake" for label in row.get("labels", []))
    ]


def eligible_ledger_issue(config, repo, number, labels):
    return (
        "ledger-intake" in labels
        and not {"needs-info", "hold"} & labels
        and not configured_hold(config, repo, number)
    )


def discover_ledger_issues(config, completed=()):
    """Return eligible open ledger issues from all configured checkouts.

    A repo whose listing fails is logged and skipped.
    """
    found = []
    for repo in config["repo_paths"]:
        try:
            listed = open_ledger_issues(repo, config.get("gh_command", ["gh"]))
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            print(f"DISCOVERY {repo} skipped: {error}", flush=True)
            continue
        for item in listed:
            labels = {label.get("name") for label in item.get("labels", [])}
            number = item["number"]
            if type(number) is not int or number <= 0:
                print(
                    f"DISCOVERY {repo}: skipped issue with an invalid number",
                    flush=True,
                )
                continue
            if f"{repo}#{number}" in completed or not eligible_ledger_issue(
                config, repo, number, labels
            ):
                continue
            found.append(
                {"repo": repo, "number": number, "created_at": item["created_at"]}
            )
    return sorted(found, key=lambda issue: issue["created_at"])


def configured_hold(config, repo, number):
    holds = config.get("holds", {})
    return holds.get(f"{repo}#{number}") or holds.get(f"#{number}")


def active_claims(status):
    if active := status.get("active"):
        return active
    if status.get("current"):
        return {status["current"]: status.get("started_at", 0)}
    return {}


def update_claim(status, key, started_at=None):
    active = status["active"] = active_claims(status)
    if started_at is None:
        active.pop(key, None)
    else:
        active[key] = started_at
    status["current"] = next(iter(active), None)
    status["started_at"] = active.get(status["current"])


@contextmanager
def issue_safety(status, status_path, key, *, park=True):
    try:
        yield
    except IssueReceiptStop as error:
        defer_receipts(status, status_path, key, str(error), resume=park)
    except SafetyStop as error:
        reason = ci_fetch_error(error)
        failures = status.setdefault("issue_failures", {})
        if park:
            for field in ("deferred", "stall_retries"):
                status.get(field, {}).pop(key, None)
            if key in status.get("resume", []):
                status["resume"].remove(key)
            if status.get("retry") == key:
                status.pop("retry")
            status.setdefault("skipped", {})[key] = reason
        if park or failures.get(key) != reason:
            failures[key] = reason
            write_json(status_path, status)
            print(f"BLOCKED {key}: {reason}", flush=True)


def only_issue_keys(value):
    """`only_issues` config: a list of exactly one "owner/repo#N". The pass dispatches
    only that issue (still subject to ledger and budget checks), then ends."""
    if (
        not isinstance(value, list)
        or len(value) != 1
        or not all(
            isinstance(key, str)
            and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*#[1-9][0-9]*",
                key,
            )
            for key in value
        )
    ):
        raise ValueError('only_issues must be a list of exactly one "owner/repo#N"')
    return set(value)


def checked_cap(value, *, maximum=MAX_ISSUE_CAP_USD):
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not 0 < value <= maximum
    ):
        raise ValueError(
            f"cap_usd must be finite, positive, and at most ${maximum:.2f}"
        )
    return float(value)


def issue_cap(config, key):
    if config.get("issue_harnesses", {}).get(key):
        from backend.shared.openai_direct import PILOT_CAP

        if key != OPENAI_PILOT_ISSUE:
            raise ValueError(f"direct OpenAI is not authorized for {key}")
        return float(PILOT_CAP)
    return checked_cap(config["cap_usd"])


LEDGER_AGENT = "S5-Queue"
LEDGER_STALE_HOURS = 6
# Form timestamps are naive, in the Agent Ledger Sheet's timezone.
LEDGER_TIMEZONE = "America/Los_Angeles"
STATUS_CODE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")


def ledger_module(name):
    """Import a sibling script, as a package module or as a top-level script."""
    return importlib.import_module(f"{__package__}.{name}" if __package__ else name)


def ledger_write(agent, note, status, link):
    return ledger_module("ledger_post").post_entry(
        agent, note, status=status, link=link
    )


def ledger_rows():
    reader = ledger_module("ledger_read")
    return reader.read_bookkeeping(
        os.environ.get("AGENT_LEDGER_SHEET_ID", reader.DEFAULT_SHEET_ID),
        os.environ.get("GOOGLE_TOKEN_FILE", reader.DEFAULT_TOKEN_PATH),
    )


def audit_failures(config):
    if not (database := config.get("failure_audit_db")):
        return
    try:
        ledger_module("twt_failure_audit").audit(config, database, poster=ledger_write)
    except Exception as error:
        print(f"S5 failure audit failed: {type(error).__name__}: {error}", flush=True)


def ledger_log(message):
    print("LEDGER " + message, flush=True)


def ledger_age_hours(stamp, now):
    for form in ("%m/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            then = datetime.datetime.strptime(stamp.strip(), form)
        except ValueError:
            continue
        zone = zoneinfo.ZoneInfo(LEDGER_TIMEZONE)
        return (now - then.replace(tzinfo=zone)).total_seconds() / 3600
    return None


def is_spend_cap(result):
    return "recorded spend cap reached" in str(result.get("detail") or "")


class QueueLedger:
    """Agent Ledger rows for queue runs. A failed post never fails the run; a
    failed read skips the issue, because an unchecked claim may be someone else's.

    Rows are keyed by Link = issue URL, because ledger_read folds the latest row
    per Link. The PR URL goes in the note so the key stays stable.
    """

    def __init__(self, config, status, status_path):
        self.stale_hours = config.get("ledger_stale_hours", LEDGER_STALE_HOURS)
        if not isinstance(self.stale_hours, (int, float)) or self.stale_hours <= 0:
            raise ValueError("ledger_stale_hours must be positive")
        self.gh = config.get("gh_command", ["gh"])
        self.session_base_url = config.get("session_base_url")
        self.status, self.status_path = status, status_path
        self.run_id = uuid.uuid4().hex[:12]
        self.review_pool = None
        self.pending_review = None
        self.finished_review = None

    @contextmanager
    def dispatch_reviews(self):
        self.status.pop("reviewing_pr", None)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.review_pool = pool
                yield
            self.collect_review()
        finally:
            self.review_pool = None
            if self.status.pop("reviewing_pr", None) is not None:
                write_json(self.status_path, self.status)

    def review_result(self, config, key, entry, view):
        target = (key, view["headRefOid"], view["baseRefOid"])
        if self.finished_review and self.finished_review[0] == target:
            return self.finished_review[1]
        if self.pending_review is not None:
            return None
        future = self.review_pool.submit(review_pr, config, key, dict(entry), view)
        self.pending_review = (target, future)
        self.status["reviewing_pr"] = key
        write_json(self.status_path, self.status)
        return None

    def collect_review(self):
        self.finished_review = None
        if self.pending_review is None or not self.pending_review[1].done():
            return
        target, future = self.pending_review
        self.pending_review = None
        self.status.pop("reviewing_pr", None)
        write_json(self.status_path, self.status)
        with issue_safety(self.status, self.status_path, target[0], park=False):
            self.finished_review = (target, future.result())

    @staticmethod
    def url(key):
        repo, number = key.rsplit("#", 1)
        return f"https://github.com/{repo}/issues/{number}"

    def post(self, note, state, link):
        try:
            ledger_write(LEDGER_AGENT, note, state, link)
        except Exception as error:
            self.defer({"note": note, "status": state, "link": link}, error)

    def defer(self, row, error):
        ledger_log(f"post failed, queued for one retry: {type(error).__name__}")
        self.status.setdefault("ledger_pending", []).append(row)
        write_json(self.status_path, self.status)

    def boundary(self):
        """Retry queued posts once (a second failure is dropped)."""
        pending = self.status.pop("ledger_pending", [])
        if pending:
            write_json(self.status_path, self.status)
        for row in pending:
            try:
                if "claim" in row:
                    ledger_module("ledger_post").post_claim_row(
                        row["claim"], row["run_id"]
                    )
                else:
                    ledger_write(LEDGER_AGENT, row["note"], row["status"], row["link"])
            except Exception as error:
                ledger_log(f"retry failed, dropped: {type(error).__name__}")

    def record_pr_review(self, key, entry, review):
        supersedes_unprepared_verify = unprepared_review_verify(entry.get("review"))
        entry.pop("review_retry_at", None)
        entry["review"] = review
        if review["verdict"]["unmet"]:
            if key in self.status["completed"]:
                self.status["completed"].remove(key)
            if key not in self.status.setdefault("resume", []):
                self.status["resume"].append(key)
        elif supersedes_unprepared_verify:
            if key in self.status.get("resume", []):
                self.status["resume"].remove(key)
            if key not in self.status["completed"]:
                self.status["completed"].append(key)
        write_json(self.status_path, self.status)
        print(review["line"], flush=True)

    def reconcile_prs(self, config, only):
        from backend.merge_gated import merge_hold_labels
        from backend.shared.done_review import verdict_schema_errors

        self.collect_review()
        self.reconcile_post_merge_ci(config, only)
        waiting = False
        for key, entry in list(self.status.get("ledger_open_prs", {}).items()):
            if (Path(config["state_dir"]) / "STOP").exists():
                return True
            if only is not None and key not in only:
                continue
            if key == self.status.get("retry") or key in active_claims(self.status):
                continue
            if key in self.status.get("receipt_retries", {}):
                waiting = True
                continue
            if key == self.status.get("reviewing_pr"):
                waiting = True
                continue
            with issue_safety(self.status, self.status_path, key, park=False):
                repo, number = key.rsplit("#", 1)
                url = entry["pr"]
                view = pr_head(config, repo, url)
                worktree = entry.get("worktree")
                if view["headRefName"] != f"agent/issue-{number}":
                    raise SafetyStop(f"unexpected issue branch for {url}")
                if view["state"] == "OPEN":
                    if issue_view(config, key)["state"] == "CLOSED":
                        drop_closed_issue(
                            config, Path(config["state_dir"]), self.status, key
                        )
                        self.status["ledger_open_prs"].pop(key)
                        write_json(self.status_path, self.status)
                        continue
                    if entry.get("needs_clarification"):
                        try:
                            issue = issue_view(config, key, "state,labels")
                            state = issue["state"]
                            labels = {label["name"] for label in issue["labels"]}
                        except (
                            SafetyStop,
                            OSError,
                            ValueError,
                            KeyError,
                            TypeError,
                        ) as error:
                            print(
                                f"SKIP {key} clarification check failed: {error}",
                                flush=True,
                            )
                            continue
                        if (
                            state != "OPEN"
                            or "ledger-intake" not in labels
                            or "needs-info" in labels
                        ):
                            continue
                        entry.pop("needs_clarification")
                        review = entry.get("review", {})
                        if (
                            review.get("head") == view["headRefOid"]
                            and review.get("base") == view["baseRefOid"]
                            and review.get("verdict", {}).get("unmet")
                        ):
                            self.record_pr_review(key, entry, review)
                        else:
                            if key not in self.status["completed"]:
                                self.status["completed"].append(key)
                            write_json(self.status_path, self.status)
                        print(
                            f"ACK CLARIFICATION {key}: no needs-info label",
                            flush=True,
                        )
                    if not worktree:
                        raise SafetyStop(f"missing issue worktree for {url}")
                    if view["isDraft"]:
                        raise SafetyStop(f"factory PR is still a draft: {url}")
                    if (
                        entry.get("upstream_ci_refresh", {}).get("previous_head")
                        == view["headRefOid"]
                    ):
                        waiting = True
                        continue
                    findings = comment_review(config, key, view)
                    if findings:
                        if entry.get("review") != findings:
                            self.record_pr_review(key, entry, findings)
                    ci = head_ci(view)
                    if (
                        view.get("mergeStateStatus") == "BEHIND"
                        and ci != "failed"
                        and not findings
                        and (
                            ci == "green"
                            or approved_pr_review(entry.get("review", {}), view)
                        )
                        and update_pr_from_default(config, key, entry, view)
                    ):
                        entry.pop("review_retry_at", None)
                        write_json(self.status_path, self.status)
                        waiting = True
                        continue
                    if ci == "failed":
                        head = view["headRefOid"]
                        if update_pr_from_default(
                            config, key, entry, view, failed_ci=True
                        ):
                            entry.pop("ci_repair", None)
                            entry.pop("failed_head", None)
                            if key not in self.status["completed"]:
                                self.status["completed"].append(key)
                            write_json(self.status_path, self.status)
                            waiting = True
                            continue
                        if entry.get("ci_repair", {}).get("head") != head:
                            entry["ci_repair"] = {
                                "head": head,
                                "checks": failed_ci_feedback(self.gh, repo, view),
                            }
                            refresh = entry.get("upstream_ci_refresh", {})
                            if refresh.get("head") == head and refresh.get("workflows"):
                                entry["ci_repair"]["upstream_refresh_head"] = head
                            write_json(self.status_path, self.status)
                        if entry.get("failed_head") != head:
                            entry["failed_head"] = head
                            write_json(self.status_path, self.status)
                            self.post(
                                f"Later: current-head CI failed, {url}",
                                "Later",
                                entry["issue"],
                            )
                            print(
                                f"CI FAILED {key} {view['headRefOid']} {url}",
                                flush=True,
                            )
                        if only is not None and entry["ci_repair"].get("dispatched"):
                            raise SafetyStop(
                                f"current-head CI failed: {url}; use --retry {key}"
                            )
                        continue
                    if entry.pop("failed_head", None):
                        write_json(self.status_path, self.status)
                    if findings:
                        continue
                    if ci != "green":
                        waiting = True
                        continue
                    head = view["headRefOid"]
                    review = entry.get("review", {})
                    verdict = review.get("verdict", {})
                    if (
                        review.get("head") != head
                        or review.get("base") != view["baseRefOid"]
                        or "verify" not in review
                        or unprepared_review_verify(review)
                        or (not verdict.get("unmet") and verdict_schema_errors(verdict))
                    ):
                        if entry.get("review_retry_at", 0) > time.time():
                            waiting = True
                            continue
                        invalid = {
                            "head": head,
                            "base": view["baseRefOid"],
                            "revision": self.status.get("verify_canary", {}).get(
                                "revision"
                            ),
                        }
                        if entry.get("invalid_review") == invalid:
                            continue
                        review = self.review_result(config, key, entry, view)
                        if review is None:
                            waiting = True
                            continue
                        if review.get("stopped") is True:
                            print(review["line"], flush=True)
                            return True
                        if "retry_at" in review:
                            entry["review_retry_at"] = review["retry_at"]
                            write_json(self.status_path, self.status)
                            print(review["line"], flush=True)
                            waiting = True
                            continue
                        if review.get("invalid") is True:
                            entry["invalid_review"] = invalid
                            write_json(self.status_path, self.status)
                            print(review["line"], flush=True)
                            continue
                        entry.pop("invalid_review", None)
                        if not review["verdict"]["unmet"]:
                            review = comment_review(config, key, view) or review
                        self.record_pr_review(key, entry, review)
                    if review["verdict"]["unmet"]:
                        continue
                    fresh_issue = issue_view(config, key, "state,labels")
                    if (
                        fresh_issue["state"] != "OPEN"
                        or configured_hold(config, repo, number)
                        or any(
                            label["name"] == "hold" for label in fresh_issue["labels"]
                        )
                    ):
                        continue
                    merge_view = pr_head(config, repo, url)
                    if (
                        merge_view["state"] != "OPEN"
                        or merge_view["headRefOid"] != head
                        or merge_view["baseRefOid"] != view["baseRefOid"]
                        or head_ci(merge_view) != "green"
                        or merge_view["mergeStateStatus"] != "CLEAN"
                    ):
                        waiting = True
                        continue
                    if held := merge_hold_labels(merge_view["labels"]):
                        print(
                            f"MERGE HOLD {key}: {', '.join(sorted(held))}", flush=True
                        )
                        continue
                    if review["verdict"]["post_merge_default_branch_ci"]:
                        target = review.get("post_merge_ci") or {}
                        if target.get("branch") != view[
                            "baseRefName"
                        ] or not target.get("required_contexts"):
                            entry.pop("review")
                            entry["review_retry_at"] = review_retry_at(None)
                            write_json(self.status_path, self.status)
                            print(
                                f"REVIEW {key}: cannot verify required default-branch contexts for post-merge CI",
                                flush=True,
                            )
                            waiting = True
                            continue
                    checked_command(
                        self.gh
                        + [
                            "pr",
                            "merge",
                            url,
                            "--repo",
                            repo,
                            "--squash",
                            "--delete-branch",
                            "--match-head-commit",
                            head,
                        ],
                        f"squash merge {url}",
                    )
                    view = pr_head(config, repo, url)
                    if view["state"] != "MERGED" or view["headRefOid"] != head:
                        raise SafetyStop(
                            f"GitHub did not confirm the squash merge of {url}"
                        )
                if view.get("state") == "MERGED":
                    sha = (view.get("mergeCommit") or {}).get("oid")
                    review = entry.get("review") or {}
                    planned = review.get("post_merge_ci")
                    if planned and review.get("head") == view["headRefOid"]:
                        if not re.fullmatch(r"[a-f0-9]{40}", sha or ""):
                            raise SafetyStop(f"missing merge commit for {url}")
                        records = self.status.setdefault("post_merge_ci", {})
                        if records.get(key, {}).get("merge_commit") != sha:
                            records[key] = {
                                **planned,
                                "merge_commit": sha,
                                "pr": url,
                                "issue": entry["issue"],
                            }
                            write_json(self.status_path, self.status)
                    if worktree:
                        try:
                            remove_merged_worktree(
                                config["repo_paths"][repo], worktree, view
                            )
                        except SafetyStop as error:
                            self.status.setdefault("cleanup_failures", {})[key] = {
                                "pr": url,
                                "head": view["headRefOid"],
                                "worktree": worktree,
                                "reason": str(error),
                            }
                            write_json(self.status_path, self.status)
                            print(f"CLEANUP BLOCKED {key}: {error}", flush=True)
                    self.post(
                        f"merged {sha[:7] if sha else 'unknown'} {url}"
                        + ("; post-merge default-branch CI pending" if planned else ""),
                        "Later" if planned else "Done",
                        entry["issue"],
                    )
                    print(f"MERGED {key} {(sha or '')[:7]} {url}", flush=True)
                if view.get("state") in ("MERGED", "CLOSED"):
                    self.status["ledger_open_prs"].pop(key)
                    write_json(self.status_path, self.status)
        return waiting

    def reconcile_post_merge_ci(self, config, only):
        for key, record in self.status.get("post_merge_ci", {}).items():
            if (Path(config["state_dir"]) / "STOP").exists():
                return
            if record.get("outcome") or key in self.status.get("ledger_open_prs", {}):
                continue
            if only is not None and key not in only:
                continue
            with issue_safety(self.status, self.status_path, key, park=False):
                repo, number = key.rsplit("#", 1)
                try:
                    results = first_merge_checks(self.gh, repo, record)
                except (SafetyStop, ValueError, KeyError, TypeError) as error:
                    detail = ci_fetch_error(error)
                    if record.get("fetch_error") != detail:
                        record["fetch_error"] = detail
                        write_json(self.status_path, self.status)
                        print(
                            f"POST-MERGE CI {key}: fetch failed: {detail}", flush=True
                        )
                    continue
                if (
                    record.pop("fetch_error", None) is not None
                    or record.get("results") != results
                ):
                    record["results"] = results
                    write_json(self.status_path, self.status)
                failed = [
                    row
                    for row in results
                    if row["status"] == "COMPLETED"
                    and row["conclusion"] not in (None, "SUCCESS")
                ]
                if not failed and not all(
                    row["conclusion"] == "SUCCESS" for row in results
                ):
                    continue
                if failed:
                    body = "\n".join(
                        [
                            f"Post-merge default-branch CI did not pass on `{record['branch']}` "
                            f"at [`{record['merge_commit'][:7]}`](https://github.com/{repo}/commit/{record['merge_commit']}) "
                            f"after {record['pr']}. First observed run of each failing required context:",
                            "",
                            *(
                                f"- {row['context']}: {row['conclusion']}"
                                + (f" ([check]({row['url']}))" if row["url"] else "")
                                for row in failed
                            ),
                        ]
                    )
                    if not any(
                        row["body"] == body
                        for row in issue_comment_rows(config, repo, number)
                    ):
                        checked_command(
                            self.gh
                            + ["issue", "comment", record["issue"], "--body", body],
                            f"post failed post-merge checks for {key}",
                        )
                    if issue_view(config, key)["state"] == "CLOSED":
                        checked_command(
                            self.gh + ["issue", "reopen", record["issue"]],
                            f"reopen {key} after post-merge CI failure",
                        )
                    if issue_view(config, key)["state"] != "OPEN":
                        raise SafetyStop(f"GitHub did not confirm reopening {key}")
                    outcome, ledger_state = "failed; issue open", "Later"
                else:
                    outcome, ledger_state = "passed", "Done"
                record["outcome"] = outcome
                write_json(self.status_path, self.status)
                self.post(
                    f"post-merge CI {outcome}: {record['pr']}",
                    ledger_state,
                    record["issue"],
                )
                print(f"POST-MERGE CI {key}: {outcome}", flush=True)

    def claim(self, key):
        link = self.url(key)
        try:
            ledger_module("ledger_post").post_claim_row(link, self.run_id)
        except Exception as error:
            self.defer({"claim": link, "run_id": self.run_id}, error)

    def track_pr(self, key, summary):
        result = summary.get("result") or {}
        if summary.get("exit_code") != 0 or result.get("status") != "APPROVED":
            return ""
        repo, number = key.rsplit("#", 1)
        pr, worktree = result.get("submit_url"), result.get("worktree")
        if (
            not isinstance(pr, str)
            or not pr
            or not isinstance(worktree, str)
            or not worktree
        ):
            raise SafetyStop(
                f"approved issue {key} did not record its PR URL and worktree"
            )
        entry = {
            "issue": self.url(key),
            "pr": pr,
            "worktree": worktree,
            "attempt_id": summary["attempt_id"],
        }
        entries = self.status.setdefault("ledger_open_prs", {})
        if any(
            entries.get(key, {}).get(field) != value for field, value in entry.items()
        ):
            view = pr_head({"gh_command": self.gh}, repo, pr)
            if (
                not re.search(
                    rf"(?im)^Closes[ \t]+#{number}[ \t]*$", view.get("body") or ""
                )
                or view["headRefName"] != f"agent/issue-{number}"
            ):
                raise SafetyStop(f"PR does not match approved issue {key}: {pr}")
            previous = entries.get(key, {})
            if previous.get("pr") == pr:
                for field in ("ci_repair", "failed_head"):
                    if field in previous:
                        entry[field] = previous[field]
            entries[key] = entry
            write_json(self.status_path, self.status)
        return pr

    def complete_issue(self, config, root, key, summary):
        try:
            self._complete_issue(key, summary)
        except IssueClosed:
            drop_closed_issue(config, root, self.status, key)
            return False
        except ClarificationLabelError as error:
            self.status.setdefault("skipped", {})[key] = str(error)
            self.status.get("deferred", {}).pop(key, None)
            if key in self.status.get("resume", []):
                self.status["resume"].remove(key)
            if entry := self.status.get("ledger_open_prs", {}).get(key):
                entry["needs_clarification"] = True
            print(f"BLOCKED {key}: {error}", flush=True)
            return False
        except SafetyStop:
            if issue_view(config, key)["state"] != "CLOSED":
                raise
            drop_closed_issue(config, root, self.status, key)
            return False
        return True

    def _complete_issue(self, key, summary):
        from backend.shared import runs

        result = summary["result"]
        evidence = result.get("already_resolved")
        clarification = result.get("needs_clarification")
        infeasible = result.get("infeasible")
        if result.get("status") != "NO_CHANGES_NEEDED" or not (
            evidence or clarification or infeasible
        ):
            return self.track_pr(key, summary)
        if not self.session_base_url:
            raise SafetyStop(
                "no-change completion requires a configured session_base_url"
            )
        session = next(
            (
                run["id"]
                for run in runs.list_runs(100, ledger_path=canonical_ledger_path())
                if run["thread"] == summary["attempt_id"]
            ),
            None,
        )
        if not session:
            raise SafetyStop(f"no canonical run for no-change completion of {key}")
        session_url = f"{self.session_base_url.rstrip('/')}/api/agents/runs/{session}"
        if clarification or infeasible:
            lines = clarification_lines(result)
        else:
            lines = [
                "Already satisfied on the default branch; no changes required.",
                "",
                evidence["summary"],
                "",
                "Evidence (executed in this attempt):",
                *(
                    f"- {call['name']} {json.dumps(call['args'], sort_keys=True)} ({call['status']})"
                    for call in evidence["calls"]
                ),
            ]
        body = "\n".join([*lines, "", f"[Session]({session_url})"])
        url = self.url(key)
        view = json.loads(
            checked_command(
                self.gh
                + ["issue", "view", url, "--json", "state,stateReason,comments,labels"],
                f"inspect resolution for {key}",
            )
        )
        posted = any(comment["body"] == body for comment in view["comments"])
        if view["state"] == "OPEN":
            if not posted:
                checked_command(
                    self.gh + ["issue", "comment", url, "--body", body],
                    f"comment evidence for {key}",
                )
        if clarification or infeasible:
            if view["state"] != "OPEN":
                raise IssueClosed(f"{key} closed before clarification")
            labels = {label["name"] for label in view["labels"]}
            if "needs-info" not in labels:
                repo = key.rsplit("#", 1)[0]
                if not needs_info_label_exists(self.gh, repo):
                    checked_command(
                        self.gh
                        + [
                            "label",
                            "create",
                            "needs-info",
                            "--repo",
                            repo,
                            "--color",
                            "d4c5f9",
                        ],
                        f"create needs-info label for {key}",
                    )
                checked_command(
                    self.gh + ["issue", "edit", url, "--add-label", "needs-info"],
                    f"relabel clarification for {key}",
                )
            return
        if view["state"] == "OPEN":
            checked_command(
                self.gh + ["issue", "close", url, "--reason", "not planned"],
                f"close already resolved issue {key}",
            )
        elif view["stateReason"] != "NOT_PLANNED" or not posted:
            raise IssueClosed(f"{key} closed outside the already_resolved path")
        print(f"RESOLVED {key}: already satisfied", flush=True)

    def result(self, key, summary):
        link = self.url(key)
        run = f"queue run {self.run_id}"
        if summary is None:
            return self.post(f"Later: queue_halted, {run}", "Later", link)
        result = summary.get("result") or {}
        code = str(result.get("status") or "UNKNOWN")
        code = code if STATUS_CODE.fullmatch(code) else "UNKNOWN"
        recon = summary.get("reconciliation") or {}
        if summary["exit_code"] == 0 and result.get("already_resolved"):
            return self.post(f"Already satisfied, {run}", "Done", link)
        if summary["exit_code"] == 0 and awaits_human(result):
            return self.post(f"Needs information, {run}", "Later", link)
        if pr := self.track_pr(key, summary):
            cost = recon.get("cost_usd")
            spend = f"${cost:.4f}" if type(cost) in (int, float) else "unknown"
            basis = recon.get("cost_basis") or "unknown"
            basis = basis if basis in ("upper_bound", "reported") else "unknown"
            return self.post(
                f"PR {pr} opened, {run}, cost {spend} ({basis}), tests pass",
                "Act",
                link,
            )
        if is_spend_cap(result):
            return self.post(
                f"Needs Okay: spend cap reached, {run}", "Needs Okay", link
            )
        if code in ("BUDGET_EXHAUSTED", "BUDGET_UNSPLITTABLE"):
            return self.post(f"Needs Okay: {code}, {run}", "Needs Okay", link)
        self.post(f"Later: {code}, {run}", "Later", link)


def coverage(state):
    from backend.shared import ledger
    from backend.shared import openai_direct
    from backend.shared import runs
    from backend.shared import twt_receipts

    expected, local, receipts, trace_runs = set(), set(), {}, {}
    records, refresh = [], set()
    settled = twt_receipts._settled_trace_ids()
    sources = collections.defaultdict(set)
    for journal in (state / "receipts").glob("*.jsonl"):
        entries = [
            json.loads(line) for line in journal.read_text().splitlines() if line
        ]
        journal_ids = {row["trace_id"] for row in entries}
        if len(journal_ids) != len(entries) or expected.intersection(journal_ids):
            raise ReceiptOwnershipStop("duplicate receipt journal IDs")
        expected.update(journal_ids)
        for row in entries:
            sources[(row["base_url"], row.get("uds"))].add(row["trace_id"])
            trace_runs[row["trace_id"]] = row["run_id"]
        local.update(
            row["trace_id"] for row in entries if row.get("local_only") is True
        )
        settlement = journal.with_suffix(".settlement.json")
        if not settlement.exists():
            raise IssueReceiptStop("receipt journal has no automatic settlement")
        record = read_json(settlement)
        if record.get("error") == "TimeoutError":
            raise ReceiptReconciliationTimeout("automatic TwT reconciliation timed out")
        if record.get("error") or record.get("missing"):
            raise IssueReceiptStop(
                "automatic reconciliation failed: "
                + str(record.get("error") or record["missing"])
            )
        saved = {}
        for row in record.get("receipts", []):
            if row["trace_id"] not in journal_ids:
                raise ReceiptOwnershipStop("settlement contains a foreign receipt")
            if row["trace_id"] in saved:
                raise ReceiptOwnershipStop("duplicate settlement receipt")
            saved[row["trace_id"]] = row
        promoted = twt_receipts.ledger_receipts(journal_ids, saved)
        receipts.update(promoted)
        refresh.update(
            trace
            for trace in journal_ids & settled
            if promoted.get(trace, {}).get("cost_complete") is not True
            or twt_receipts.receipt_cost(promoted.get(trace)) is None
        )
        records.append((settlement, record, journal_ids))
    missing_snapshots = (expected - local - receipts.keys()) | refresh
    for (base_url, uds), ids in sources.items():
        missing = ids & missing_snapshots
        if missing:
            try:
                fresh = twt_receipts.fetch(base_url, sorted(missing), uds=uds)
            except TimeoutError as error:
                raise ReceiptReconciliationTimeout(str(error)) from error
            try:
                receipt_total(missing, (), fresh)
            except LedgerError as error:
                raise IssueReceiptStop(str(error)) from error
            receipts.update((row["trace_id"], row) for row in fresh)
    all_rows = ledger_rows_at(Path(ledger.current_path()))
    direct = openai_direct.receipt_rows(state.parent)
    for row in all_rows:
        if ledger.owns_row(row):
            continue
        if (
            twt_receipts._owns_receipts(row)
            and expected.intersection(row["usage"]["twt_trace_ids"])
        ) or (row.get("source") == "openai-direct" and row.get("thread_id") in direct):
            raise ReceiptOwnershipStop("receipt belongs to another ledger owner")
    rows = [row for row in all_rows if ledger.owns_row(row)]
    owners = collections.Counter(
        trace
        for row in rows
        if twt_receipts._owns_receipts(row)
        for trace in row.get("usage", {}).get("twt_trace_ids", [])
    )
    if any(owners[trace] != 1 for trace in expected) or set(owners) - expected:
        raise ReceiptOwnershipStop(
            "receipt ownership does not match the issue ledger exactly"
        )
    direct_ledger = [row for row in rows if row.get("source") == "openai-direct"]
    if len(direct_ledger) != len(direct) or any(
        row.get("thread_id") not in direct
        or ledger.owned_row(direct[row["thread_id"]]) != row
        for row in direct_ledger
    ):
        raise ReceiptOwnershipStop(
            "direct receipt ownership does not match the issue ledger"
        )
    totals = runs.total_metered_spend()
    if totals["unknown"]:
        raise IssueReceiptStop("issue ledger has unknown metered costs")
    try:
        exact = receipt_total(expected, local, list(receipts.values())) + sum(
            row["cost_usd"] for row in direct.values()
        )
    except LedgerError as error:
        raise IssueReceiptStop(str(error)) from error
    if abs(totals["spent"] - exact) > 0.000002:
        raise ReceiptOwnershipStop("verified receipts and issue ledger costs differ")
    for settlement, record, ids in records:
        snapshots = [receipts[trace] for trace in sorted(ids) if trace in receipts]
        if snapshots != record.get("receipts", []):
            record["receipts"] = snapshots
            write_json(settlement, record)
    proven = {
        trace
        for trace, row in receipts.items()
        if row.get("cost_complete") is True and proven_amount(row.get("cost_usd"))
    }
    return {
        "reconciled": True,
        "trace_ids": sorted(expected),
        **({"direct_response_ids": sorted(direct)} if direct else {}),
        "missing": [],
        "request_ceiling_trace_ids": sorted(
            trace
            for trace, row in receipts.items()
            if row.get("cost_source") == "request_ceiling"
        ),
        "proven_run_ids": sorted({trace_runs[trace] for trace in proven}),
        "unproven_trace_ids": sorted(expected - proven),
        "proven_direct_response_ids": sorted(
            response_id
            for response_id, row in direct.items()
            if proven_amount(row.get("cost_usd"))
        ),
        "unproven_direct_response_ids": sorted(
            response_id
            for response_id, row in direct.items()
            if not proven_amount(row.get("cost_usd"))
        ),
        "unknown_costs": 0,
        "cost_usd": exact,
        "ledger_cost_usd": totals["spent"],
        "cost_basis": "upper_bound"
        if any(
            row.get("cost_complete") is not True
            and row.get("cost_basis") == "upper_bound"
            for row in receipts.values()
        )
        else "reported",
    }


def read_json_ledger_lines(path, *, preserve_blank=False):
    with path.open("rb") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                if preserve_blank:
                    yield line, None
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("expected a JSON object")
            except (ValueError, UnicodeError) as error:
                raise ValueError(f"{path}:{number}: {error}") from error
            yield line, row


def ledger_rows_at(path):
    try:
        return [row for _, row in read_json_ledger_lines(path)]
    except FileNotFoundError:
        return []


def canonical_ledger_path():
    return Path(
        os.environ.get("CANONICAL_LEDGER_PATH")
        or "/var/lib/buttons/deep-agent/ledger.jsonl"
    )


def sync_to_canonical_ledger(directory, summary):
    """Import old job-local rows and retain the Buttons queue-settlement audit."""
    canonical = canonical_ledger_path()
    directory = Path(directory)
    legacy_ledger = directory / "ledger.jsonl"
    recon = summary.get("reconciliation") or {}
    if not legacy_ledger.exists() and not recon.get("reconciled"):
        return
    try:
        from backend.shared import ledger
        from backend.shared import twt_receipts

        with ledger.locked(canonical):
            source = ledger_rows_at(legacy_ledger)
            existing = (
                list(read_json_ledger_lines(canonical, preserve_blank=True))
                if canonical.exists()
                else []
            )

            def identity(row):
                if row.get("thread_id") is not None and row.get("ts") is not None:
                    return (row["thread_id"], row["ts"])
                return ledger.encode_row(
                    {k: v for k, v in row.items() if k != "queue_owner"}
                )

            positions = {}
            for index, (_, row) in enumerate(existing):
                if row is None or row.get("kind") == "queue-settlement":
                    continue
                positions.setdefault(identity(row), []).append(index)
            replacements = {}
            to_append = []
            seen = set()
            for row in source:
                key = identity(row)
                matches = positions.get(key, [])
                if len(matches) > 1 or key in seen:
                    raise ValueError("duplicate job ledger row identity")
                seen.add(key)
                if not matches:
                    to_append.append(ledger.owned_row(row, directory.name))
                    continue
                index = matches[0]
                saved = existing[index][1]
                saved_owner = saved.get("queue_owner")
                if saved_owner == directory.name:
                    continue
                if saved_owner is not None:
                    raise ValueError("job ledger row belongs to another queue issue")
                if (
                    twt_receipts._owns_receipts(row)
                    and (row.get("extra") or {}).get("twt_receipt_reconciled") is True
                    and (saved.get("extra") or {}).get("twt_receipt_reconciled")
                    is not True
                ):
                    saved = {
                        **row,
                        **({"deleted": True} if saved.get("deleted") else {}),
                    }
                replacements[index] = ledger.owned_row(saved, directory.name)

            if recon.get("reconciled") and (
                source
                or any(
                    row and row.get("queue_owner") == directory.name
                    for _, row in existing
                )
            ):
                settlement_row = {
                    "kind": "queue-settlement",
                    "ts": time.time(),
                    "repo": summary.get("repo"),
                    "issue": summary.get("issue"),
                    "tier": summary.get("tier"),
                    "cost_usd": recon.get("cost_usd", 0.0),
                    "trace_ids": recon.get("trace_ids", []),
                    "unproven_trace_ids": recon.get("unproven_trace_ids", []),
                    "unproven_direct_response_ids": recon.get(
                        "unproven_direct_response_ids", []
                    ),
                    "submit_url": (summary.get("result") or {}).get("submit_url", ""),
                    "status": (summary.get("result") or {}).get("status", "DONE"),
                }
                to_append.append(settlement_row)

            if replacements:
                ledger.replace_lines_locked(
                    canonical,
                    [
                        ledger.encode_row(replacements[index])
                        if index in replacements
                        else line
                        if line.endswith(b"\n")
                        else line + b"\n"
                        for index, (line, _) in enumerate(existing)
                    ]
                    + [ledger.encode_row(row) for row in to_append],
                )
            else:
                ledger.append_rows_locked(canonical, to_append)
    except Exception as error:
        raise SafetyStop(
            f"failed to sync canonical ledger {canonical}: {error}"
        ) from error


def configure_receipt_state(directory, environment):
    state = directory / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    os.environ.update(environment)
    canonical = canonical_ledger_path().resolve()
    os.environ.update(
        CANONICAL_LEDGER_PATH=str(canonical),
        DEEP_AGENT_STATE_DIR=str(canonical.parent),
        DEEP_AGENT_JOB_STATE_DIR=str(state),
        DEEP_AGENT_QUEUE_OWNER=directory.name,
    )
    sync_to_canonical_ledger(directory, {})
    return state


def configure_worker(directory, job):
    state = configure_receipt_state(directory, job.get("environment", {}))
    os.environ.update(
        S5_CHECKOUT=str(Path(job["checkout"]).resolve()),
        S5_ISSUE_PROVIDER="twt",
        S5_LOCAL_ONLY="0",
        OLLAMA_STRICT="0",
    )
    return state


def worker(job_dir):
    directory = Path(job_dir).resolve()
    job = read_json(directory / "job.json")
    maximum = MAX_ISSUE_CAP_USD
    if job.get("harness"):
        issue = job["issue"]
        key = f"{issue['repo']}#{issue['number']}"
        maximum = issue_cap({"issue_harnesses": {key: job["harness"]}}, key)
    cap = checked_cap(job["cap_usd"], maximum=maximum)
    owner = (directory.stat().st_uid, directory.stat().st_gid)
    repo = Path(job["checkout"]).resolve()
    state = configure_worker(directory, job)
    tier = "strong"
    os.chdir(repo)
    result = {}
    stages = []
    fatal = []
    stops = []
    deferred_until = None
    resume_provider = False
    receipt_stops = []
    audit = None
    started = time.time()

    def save(name, value):
        write_json(directory / name, value, owner)

    try:
        from backend.shared import cli, twt_receipts
        import pipeline
        from openai import APIConnectionError
        from backend.shared import queue_audit, runs, s5tools

        s5tools.INTEGRATION_COMMANDS.set(
            (
                job["issue"]["repo"],
                s5tools.load_integration_commands(job.get("integration_commands", [])),
            )
        )
        s5tools.SETUP_COMMANDS.set(
            s5tools.load_integration_commands(job.get("setup_commands", []))
        )
        s5tools.SETUP_TIMEOUT.set(job.get("setup_timeout_s"))
        s5tools.SUBMIT_CONFIG.set(job.get("submit_config", {}))
        audit = queue_audit.QueueAudit(
            directory,
            job["attempt_id"],
            os.environ.get("TWT_AUDIT_CONTAINER", "remote-twt-1"),
        )
        queue_audit.current.set(audit)
        issue = job["issue"]
        key = f"{issue['repo']}#{issue['number']}"

        def require_claim():
            current = read_json(directory / "job.json")
            status = read_json(directory.parent / "status.json")
            if (
                current.get("attempt_id") != job["attempt_id"]
                or active_claims(status).get(key) != job.get("claimed_at")
                or job.get("claimed_at") is None
            ):
                raise IssueReceiptStop(
                    "submission requires this job's active queue claim"
                )

        def verify_receipts():
            audit.require_valid()
            if receipt_stops:
                raise IssueReceiptStop(receipt_stops[0])
            try:
                scope = twt_receipts.current.get()
                check_budget(scope, cap)
                if scope is not None:
                    scope.reconcile()
                proof = coverage(state)
                require_run_receipt(
                    job["attempt_id"], proof, direct=bool(job.get("harness"))
                )
            except IssueReceiptStop as error:
                receipt_stops.append(str(error))
                raise

        if models := job.get("stalled_models"):
            twt_receipts.routing_decision.set(
                {
                    "issue": job["issue"]["repo"] + "#" + str(job["issue"]["number"]),
                    "stalled_models": models,
                }
            )
        install_budget_guard(cap, directory, fatal, stops, audit, receipt_stops)
        print(
            f"tier={tier} reason={job.get('tier_reason', 'default')}",
            file=sys.stderr,
            flush=True,
        )
        for stage in ("init", "code", "verify", "submit", "cleanup"):
            original = getattr(pipeline.Pipeline, "stage_" + stage)

            def timed(original=original, stage=stage):
                @functools.wraps(original)
                def call(instance, *args, **kwargs):
                    nonlocal deferred_until, resume_provider
                    mark = time.time()
                    entry = {"stage": stage, "started_at": mark}
                    try:
                        output = original(instance, *args, **kwargs)
                        entry["outcome"] = output[0]
                        if stage == "submit":
                            entry["submit_url"] = output[1]
                        return output
                    except BaseException as error:
                        entry["error"] = f"{type(error).__name__}: {error}"
                        if provider_error := twt_receipts.gateway_error(error):
                            resume_provider = (
                                provider_error.get("healthy_candidate") is True
                            )
                            if not resume_provider:
                                deferred_until = review_retry_at(
                                    provider_error.get("retry_at")
                                )
                        if isinstance(error, APIConnectionError):
                            fatal.append(f"TwT gateway unreachable: {error}")
                        raise
                    finally:
                        entry["elapsed_s"] = round(time.time() - mark, 3)
                        entry["recorded_spend"] = runs.total_metered_spend()
                        stages.append(entry)
                        save("stages.json", stages)

                return call

            setattr(pipeline.Pipeline, "stage_" + stage, timed())

        original_run = pipeline.Pipeline.run

        @functools.wraps(original_run)
        def capture_result(instance):
            instance.claim_check = require_claim
            instance.receipt_check = verify_receipts
            instance.stall_reason = job.get("stall_reason")
            instance.review_feedback = job.get("review_feedback")
            instance.ci_feedback = job.get("ci_feedback")
            instance.default_branch_ci = job.get("default_branch_ci")
            instance.saved_pr_ci = job.get("saved_pr_ci")
            instance.resume_review = job.get("resume_review", False)
            instance.reviewed_head = job.get("reviewed_head")
            instance.prior_coder_models = prior_coder_models(directory)
            if job.get("harness"):
                from backend.shared import openai_direct

                def run_direct(worktree, prompt):
                    if saved := openai_direct.saved_run(directory):
                        return saved
                    if (directory.parent / "STOP").exists():
                        stops.append("stop")
                        raise BudgetStop("queue stop requested before pilot dispatch")
                    return openai_direct.run(
                        worktree,
                        directory,
                        job["attempt_id"],
                        prompt,
                        job["harness"],
                        job["pipeline_checkout"],
                        spent=check_budget(twt_receipts.current.get(), cap),
                    )

                def reconcile_direct():
                    try:
                        openai_direct.materialize(directory)
                    except openai_direct.ReceiptOwnershipError as error:
                        receipt_stops.append(str(error))
                        raise ReceiptOwnershipStop(str(error)) from error
                    reconciliation = coverage(state)
                    return reconciliation

                instance.external_coder = run_direct, reconcile_direct
            value = original_run(instance)
            if "stop" in stops and not fatal:
                resume_review = saved_review_pending(
                    directory, {"result": value, "attempt_id": job["attempt_id"]}, job
                )
                value.update(status="INTERRUPTED", resume_review=resume_review)
            result.update(value)
            save("pipeline-result.json", value)
            return value

        pipeline.Pipeline.run = capture_result
        issue = job["issue"]
        intent = f"Fix {issue['repo']}#{issue['number']}: {issue['title']}\n\n{issue['body']}"
        code = cli.main(
            [
                "run-pipeline",
                "--intent",
                intent,
                "--repo",
                str(repo),
                "--issue",
                str(issue["number"]),
                "--submit-pr",
                "--keep-worktree",
            ],
            task_id=f"{issue['repo']}#{issue['number']}",
            attempt_id=job["attempt_id"],
            issue_comments=issue.get("comments", []),
        )
    except IssueReceiptStop as error:
        code = 1
        receipt_stops.append(str(error))
        result.update(status="RUNNER_ERROR", detail=str(error))
    except BaseException as error:
        code = 1
        fatal.append(f"{type(error).__name__}: {error}")
        result.update(status="RUNNER_ERROR", detail=fatal[-1])
    try:
        reconciliation = coverage(state)
        if code == 0 and not stops:
            try:
                require_run_receipt(
                    job["attempt_id"], reconciliation, direct=bool(job.get("harness"))
                )
            except IssueReceiptStop as error:
                receipt_stops.append(str(error))
                result.update(status="INTERRUPTED", detail=str(error))
                code = 1
    except (IssueReceiptStop, ValueError, KeyError, TypeError) as error:
        reconciliation = {
            "reconciled": False,
            "issue_receipt_stop": True,
            "error": str(error),
        }
    except BaseException as error:
        fatal.append(f"{type(error).__name__}: {error}")
        reconciliation = {"reconciled": False, "error": fatal[-1]}
    if audit is not None and audit.audit_error:
        receipt_stops.append(audit.audit_error)
        result.update(status="INTERRUPTED", detail=audit.audit_error)
        code = 1
    if (
        "cap" in stops
        or is_spend_cap(result)
        or reconciliation.get("cost_usd", 0) >= cap
    ):
        result.update(
            status="HELD_ISSUE",
            hold_reason=f"issue budget cap reached ({cap:.2f} USD): {result.get('detail', '')}",
        )
        code = 1
    if not fatal and not stops and not (audit and audit.audit_error):
        if audit is not None and audit.hold_reason:
            result.update(status="HELD_ISSUE", hold_reason=audit.hold_reason)
        elif result.get("status") == "REVIEW_UNAVAILABLE":
            deadline = next(
                event.get("retry_at")
                for event in reversed(result["events"])
                if event["stage"] == "review"
            )
            result.update(
                status="DEFERRED_PROVIDER",
                retry_at=review_retry_at(deadline),
                resume_review=True,
            )
        elif deferred_until is not None:
            result.update(status="DEFERRED_PROVIDER", retry_at=deferred_until)
        elif resume_provider:
            result.update(status="RESUME_PROVIDER")
    code = 2 if fatal else code
    summary = {
        "attempt_id": job["attempt_id"],
        "coding_trace_ids": sorted(audit.trace_ids) if audit else [],
        "issue": job["issue"]["number"],
        "repo": job["issue"]["repo"],
        "exit_code": code,
        "tier": tier,
        "tier_reason": job.get("tier_reason", "default"),
        "budget_stop": bool(stops),
        "result": result,
        "stages": stages,
        "reconciliation": reconciliation,
        "receipt_stop": next(iter(receipt_stops), None),
        "halt_queue": bool(fatal),
        "halt_reasons": fatal,
        "elapsed_s": round(time.time() - started, 3),
    }
    if job.get("pipeline_revision") and factory_clarification(directory, summary):
        summary["factory_clarification_revision"] = job["pipeline_revision"]
    sync_to_canonical_ledger(directory, summary)
    save("summary.json", summary)
    print(json.dumps(summary, default=str), flush=True)
    return code


def recover(job_dir):
    directory = Path(job_dir).resolve()
    job = read_json(directory / "job.json")
    owner = (directory.stat().st_uid, directory.stat().st_gid)
    try:
        from backend.shared import openai_direct, twt_receipts

        state = configure_receipt_state(directory, job.get("environment", {}))
        accepted_ledgers = {
            canonical_ledger_path().resolve(),
            (directory / "ledger.jsonl").resolve(),
        }
        if any(directory.glob("direct-*-pricing.json")):
            try:
                openai_direct.materialize(directory)
            except openai_direct.ReceiptOwnershipError as error:
                raise ReceiptOwnershipStop(str(error)) from error
        for journal in (state / "receipts").glob("*.jsonl"):
            entries = [
                json.loads(line) for line in journal.read_text().splitlines() if line
            ]
            paths = {Path(entry["ledger_path"]).resolve() for entry in entries}
            if len(paths) != 1 or not paths.issubset(accepted_ledgers):
                raise ReceiptOwnershipStop(
                    "receipt journal has no entries or names a foreign ledger"
                )
            if any(
                entry.get("queue_owner", directory.name) != directory.name
                for entry in entries
            ):
                raise ReceiptOwnershipStop("receipt journal names another queue owner")
            first = entries[0]
            if any(
                (entry["run_id"], entry["base_url"], entry.get("uds"))
                != (first["run_id"], first["base_url"], first.get("uds"))
                for entry in entries
            ):
                raise ReceiptOwnershipStop("receipt journal mixes runs or endpoints")
            scope = twt_receipts.ReceiptRun(first["run_id"], first["base_url"])
            scope.path, scope.started, scope.uds = (
                journal,
                first["started"],
                first.get("uds"),
            )
            scope.ids = {entry["trace_id"] for entry in entries}
            scope.local_ids = {
                entry["trace_id"]
                for entry in entries
                if entry.get("local_only") is True
            }
            ceilings = {}
            for entry in entries:
                bound = entry.get("cost_ceiling")
                if bound is None:
                    continue
                bound = float(bound)
                if not math.isfinite(bound) or bound < 0:
                    raise ReceiptOwnershipStop("invalid saved TwT request ceiling")
                ceilings[entry["trace_id"]] = bound
            scope.reconcile(missing_ceiling=ceilings)
            if scope.error == "TimeoutError":
                raise ReceiptReconciliationTimeout("TwT receipt recovery timed out")
            if scope.error:
                raise IssueReceiptStop(scope.error)
        result = coverage(state)
    except (IssueReceiptStop, OSError, ValueError, KeyError, TypeError) as error:
        result = {"reconciled": False, "issue_receipt_stop": True, "error": str(error)}
    except Exception as error:
        result = {"reconciled": False, "error": f"{type(error).__name__}: {error}"}
    write_json(directory / "recovery.json", result, owner)
    return 0 if result["reconciled"] else 2


def worker_command(config, mode, directory):
    source = Path(config["pipeline_checkout"])
    return config.get("runtime_command", []) + [
        "env",
        "PYTHONPATH=" + os.pathsep.join((str(source / "deep-agent"), str(source))),
        config["worker_python"],
        "-P",
        "-",
        mode,
        str(directory),
    ]


def repo_environment(config, repo):
    return config.get("environment", {}) | config.get("repo_environment", {}).get(
        repo, {}
    )


def canary_worker(request_path):
    from backend.shared import queue_audit, s5tools

    request = read_json(request_path)
    repo, checkout = request["repo"], request["checkout"]
    os.environ.update(request.get("environment", {}))
    commands = s5tools.load_integration_commands(request["integration_commands"])
    s5tools.INTEGRATION_COMMANDS.set((repo, commands))
    s5tools.SETUP_COMMANDS.set(
        s5tools.load_integration_commands(request["setup_commands"])
    )
    s5tools.SETUP_TIMEOUT.set(request.get("setup_timeout_s"))
    checks = {}
    sha = None
    try:
        with tempfile.TemporaryDirectory(prefix="verify-canary-") as directory:
            worktree = str(Path(directory) / "checkout")
            clone = str(Path(directory) / "origin")
            origin = checked_command(
                ["git", "-C", checkout, "remote", "get-url", "origin"],
                "resolve canary origin",
            ).strip()
            checked_command(
                [
                    "git",
                    "-C",
                    checkout,
                    "clone",
                    "--quiet",
                    "--depth=1",
                    "--no-checkout",
                    "--",
                    origin,
                    clone,
                ],
                "clone default branch for canary",
            )
            checked_command(
                ["git", "-C", clone, "worktree", "add", "--detach", worktree, "HEAD"],
                "create fresh default-branch worktree",
            )
            sha = checked_command(
                ["git", "-C", worktree, "rev-parse", "HEAD"], "read canary HEAD"
            ).strip()
            for _, argv in s5tools.worktree_setup_commands(repo):
                command = shlex.join(argv)
                checks[command] = s5tools.run_verification(
                    worktree, argv, repo, setup=True
                )
            for argv in dict.fromkeys(commands):
                command = shlex.join(argv)
                if command not in checks:
                    checks[command] = s5tools.run_repo_command(worktree, command, repo)
    except (OSError, SafetyStop) as error:
        checks["default-branch worktree"] = str(error)
    findings = {
        cmd: queue_audit.QueueAudit.redact(result)[-1200:]
        for cmd, result in checks.items()
        if result.partition("\n")[0] != "exit=0"
    }
    print(json.dumps({"head": sha, "checked": list(checks), "broken": findings}))
    return 0


def run_verify_canaries(config, root, status, status_path, revision, source):
    from backend.shared import s5tools

    repos = config.get("repo_integration_commands", {})
    if not repos:
        return
    status["verify_canary"] = {"revision": revision, "running": True, "repos": {}}
    write_json(status_path, status)
    with tempfile.TemporaryDirectory(prefix="verify-canaries-", dir=root) as directory:
        path = Path(directory)
        runtime = Path(config["runtime_state_dir"]) / path.name

        def check_repo(repo):
            try:
                request = {
                    "repo": repo,
                    "checkout": config["repo_paths"][repo],
                    "integration_commands": repos[repo],
                    "setup_commands": config.get("repo_setup_commands", {}).get(
                        repo, []
                    ),
                    "setup_timeout_s": config.get("repo_setup_timeout_s", {}).get(repo),
                    "environment": repo_environment(config, repo),
                }
                request_name = repo.replace("/", "_") + ".json"
                write_json(path / request_name, request)
                result = subprocess.run(
                    worker_command(config, "--canary", runtime / request_name),
                    input=source,
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=120
                    + s5tools.CHECK_TIMEOUT * len(repos[repo])
                    + s5tools.setup_timeout(request["setup_timeout_s"])
                    * (
                        len(request["setup_commands"])
                        + int(
                            s5tools.PNPM_FROZEN_INSTALL
                            in s5tools.load_integration_commands(repos[repo])
                        )
                    ),
                )
                return json.loads(result.stdout)
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                detail = str(error)
                if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                    detail += "\n" + error.stderr[-1200:]
                return {
                    "head": None,
                    "checked": [],
                    "broken": {"canary worker": detail},
                }

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(check_repo, repo): repo for repo in repos}
            for future in as_completed(futures):
                repo = futures[future]
                result = future.result()
                status["verify_canary"]["repos"][repo] = result
                if result["broken"]:
                    for command, evidence in result["broken"].items():
                        print(
                            f"VERIFY CANARY BROKEN {repo} {command}: {evidence}",
                            flush=True,
                        )
                else:
                    print(
                        f"VERIFY CANARY PASS {repo} {result['head']}: {len(result['checked'])} commands",
                        flush=True,
                    )
                write_json(status_path, status)
    status["verify_canary"]["running"] = False
    write_json(status_path, status)


def factory_worktree_failure(reason):
    return reason.startswith(
        (
            "RuntimeError: python3 -m venv --system-site-packages .venv: ",
            'RuntimeError: {"status": "error", "message": "Failed to push ',
        )
    )


def factory_verify_block(status, key, revision):
    repo = key.rsplit("#", 1)[0]
    checks = (
        status.get("verify_canary", {}).get("repos", {}).get(repo, {}).get("broken", {})
    )
    blocked = status.setdefault("factory_verify_blocked", {})
    if checks:
        entry = {"revision": revision, "commands": list(checks)}
        if blocked.get(key) != entry:
            blocked[key] = entry
            print(
                f"FACTORY BLOCKED {key}: failing default-branch checks: {', '.join(checks)}",
                flush=True,
            )
        return True
    if previous := blocked.get(key):
        if previous["revision"] == revision:
            return True
        blocked.pop(key)
        if key not in status.setdefault("resume", []):
            status["resume"].append(key)
        print(
            f"RESUME {key}: default-branch verify canary passed on the new revision",
            flush=True,
        )
    return False


def unprepared_review_verify(review):
    verify = (review or {}).get("verify") or {}
    return bool(verify.get("exit_code")) and not verify.get("setup_completed")


def verify_review_head(checkout, head, key, body, saved_pr_ci=None):
    from backend.shared import done_review, queue_audit, s5tools

    commands = {
        match.strip()
        for match in re.findall(
            r"^[ \t]*Verify:[ \t]*(.*)$", body, re.IGNORECASE | re.MULTILINE
        )
    }
    if not commands:
        return None
    if len(commands) != 1 or not all(commands):
        raise done_review.ReviewUnavailable(
            "issue has empty or conflicting Verify criteria"
        )
    criterion = commands.pop()
    quoted = criterion.startswith("`") and criterion.endswith("`")
    command = criterion[1:-1].strip() if quoted else criterion
    repo = key.rsplit("#", 1)[0]
    try:
        argv = s5tools.parse_check_command(command, repo)
    except ValueError:
        evidence = saved_pr_ci or {}
        exact = (
            evidence.get("head") == head
            and not evidence.get("fetch_error")
            and isinstance(evidence.get("required_contexts"), list)
            and isinstance(evidence.get("check_results"), list)
            and all(
                (row.get("latest_observed") or {}).get("commit") == head
                for row in evidence["required_contexts"]
            )
        )
        return {
            "head": head,
            "criterion": criterion,
            "required_checks_passed": required_checks_passed(evidence)
            if exact
            else None,
            "has_required_checks": bool(exact and evidence["required_contexts"]),
        }
    try:
        with tempfile.TemporaryDirectory(prefix="current-head-review-") as directory:
            worktree = str(Path(directory) / "checkout")
            checked_command(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--shared",
                    "--no-checkout",
                    "--",
                    checkout,
                    worktree,
                ],
                "create isolated review checkout",
            )
            git = ["git", "-C", worktree]
            checked_command(
                [*git, "switch", "--quiet", "--detach", head], "check out exact PR head"
            )
            if (
                checked_command(
                    [*git, "rev-parse", "HEAD"], "verify review checkout SHA"
                ).strip()
                != head
            ):
                raise SafetyStop(
                    "review checkout HEAD does not match requested PR head"
                )
            setup_results = {}
            for _, setup_argv in s5tools.worktree_setup_commands(repo):
                setup_result = s5tools.run_verification(
                    worktree, setup_argv, repo, setup=True
                )
                if setup_result.partition("\n")[0] != "exit=0":
                    raise done_review.ReviewUnavailable(
                        f"review setup failed: {shlex.join(setup_argv)}: {ci_fetch_error(setup_result)}"
                    )
                setup_results[setup_argv] = setup_result
            result = setup_results.get(tuple(argv))
            if result is None:
                result = s5tools.run_repo_command(worktree, command, repo)
    except (OSError, ValueError, SafetyStop, subprocess.SubprocessError) as error:
        raise done_review.ReviewUnavailable(
            f"issue Verify could not run: {ci_fetch_error(error)}"
        ) from error
    first, _, output = result.partition("\n")
    if not re.fullmatch(r"exit=\d+", first):
        raise done_review.ReviewUnavailable(
            f"issue Verify could not run: {ci_fetch_error(first)}"
        )
    exit_code = int(first.removeprefix("exit="))
    if (
        argv[0] == "pytest" or argv[:3] == ["python3", "-m", "pytest"]
    ) and exit_code in (2, 3, 4, 5):
        raise done_review.ReviewUnavailable(
            f"issue Verify did not complete (pytest exit={exit_code}): {ci_fetch_error(output)}"
        )
    return {
        "head": head,
        "command": command,
        "exit_code": exit_code,
        "setup_completed": True,
        "output_tail": queue_audit.QueueAudit.redact(ANSI_ESCAPE.sub("", output)),
    }


def review_worker(directory):
    request = read_json(directory / "review-request.json")
    state = configure_worker(directory, request)
    from backend.shared import done_review, queue_audit, s5tools, twt_receipts

    s5tools.INTEGRATION_COMMANDS.set(
        (
            request["key"].rsplit("#", 1)[0],
            s5tools.load_integration_commands(request["integration_commands"]),
        )
    )
    s5tools.SETUP_COMMANDS.set(
        s5tools.load_integration_commands(request["setup_commands"])
    )
    s5tools.SETUP_TIMEOUT.set(request.get("setup_timeout_s"))

    audit = queue_audit.QueueAudit(
        directory,
        request["attempt_id"],
        os.environ.get("TWT_AUDIT_CONTAINER", "remote-twt-1"),
    )
    dispatch_stops = []
    install_budget_guard(
        request["cap_usd"], directory, [], stops=dispatch_stops, audit=audit
    )
    git = ["git", "-C", request["checkout"]]
    head, base = request["head"], request["base"]
    checked_command(
        [*git, "fetch", "--no-tags", "origin", head, base], "fetch PR review revisions"
    )
    merge_base = checked_command(
        [*git, "merge-base", base, head], "find PR merge base"
    ).strip()
    patch = done_review.diff(request["checkout"], merge_base, head)
    scope_findings = [
        {
            "item": "Remove this path: no successful coder mutation authorized it.",
            "file": path,
            "line": 1,
        }
        for path in sorted(
            audit.unaudited_commit_paths(
                request["checkout"], merge_base, head, audit.coder_paths(directory)
            )
        )
    ]
    unavailable = invalid = None
    stopped = False
    verify = None
    with twt_receipts.run(request["attempt_id"]):
        try:
            verify = verify_review_head(
                request["checkout"],
                head,
                request["key"],
                request["issue_body"],
                request.get("saved_pr_ci"),
            )
            if verify is not None:
                audit.emit("current_head_verify", **verify)
            verdict = done_review.review(
                request["key"],
                request["body"],
                request["comments"],
                patch,
                prior_coder_models(directory),
                audit,
                saved_pr_ci=request.get("saved_pr_ci"),
                verify=verify,
                verify_checkout=request["checkout"],
            )
        except done_review.ReviewUnavailable as error:
            unavailable = error
        except done_review.InvalidReviewVerdict as error:
            invalid = error
        except IssueReceiptStop as error:
            unavailable = error
        except queue_audit.AuditUnavailable as error:
            unavailable = IssueReceiptStop(str(error))
        except queue_audit.IssueHold as error:
            raise SafetyStop(str(error)) from error
        except BudgetStop:
            if not dispatch_stops or dispatch_stops[-1] != "stop":
                raise
            stopped = True
    try:
        proof = coverage(state)
        repo, issue = request["key"].rsplit("#", 1)
        sync_to_canonical_ledger(
            directory, {"repo": repo, "issue": int(issue), "reconciliation": proof}
        )
        if unavailable is None and invalid is None and not stopped:
            require_run_receipt(request["attempt_id"], proof)
    except (IssueReceiptStop, OSError, ValueError, KeyError, TypeError) as error:
        unavailable = IssueReceiptStop(str(error))
    if isinstance(unavailable, IssueReceiptStop):
        write_json(
            directory / "review-result.json", {"issue_receipt_stop": str(unavailable)}
        )
        return 0
    if stopped:
        write_json(
            directory / "review-result.json",
            {
                "stopped": True,
                "line": f"REVIEW {request['key']}: stopped before dispatch; pending on restart",
            },
        )
        return 0
    if unavailable is not None:
        write_json(
            directory / "review-result.json",
            {
                "retry_at": review_retry_at(unavailable.retry_at),
                "line": f"REVIEW {request['key']}: infrastructure failure: {unavailable}",
            },
        )
        return 0
    if invalid is not None:
        write_json(
            directory / "review-result.json",
            {
                "invalid": True,
                "line": f"REVIEW {request['key']}: invalid verdict after correction: {invalid}",
            },
        )
        return 0
    for finding in scope_findings + done_review.mock_findings(patch):
        if not any(
            (item["file"], item["line"]) == (finding["file"], finding["line"])
            for item in verdict["unmet"]
        ):
            verdict["unmet"].append(finding)
    if verify and verify.get("exit_code", 0) != 0:
        path = re.search(r"^\+\+\+ b/(.+)$", patch, re.MULTILINE)
        verdict["unmet"].append(
            {
                "item": f"Verify command failed on {head}: {verify['command']} (exit={verify['exit_code']}).",
                "file": path[1] if path else ".",
                "line": 1,
            }
        )
    audit.emit("merge_review", head=head, base=base, verdict=verdict)
    write_json(
        directory / "review-result.json",
        {
            "head": head,
            "base": base,
            "verdict": verdict,
            "verify": verify,
            "post_merge_ci": request.get("post_merge_ci")
            if verdict["post_merge_default_branch_ci"] and not verdict["unmet"]
            else None,
            "line": done_review.log_line(request["key"], verdict),
        },
    )
    return 0


def review_pr(config, key, entry, view):
    repo, number = key.rsplit("#", 1)
    name = repo.replace("/", "_") + "-" + number
    directory = Path(config["state_dir"]) / name
    issue = issue_view(config, key, "title,body,comments")
    branch_ci = default_branch_ci(config.get("gh_command", ["gh"]), repo, history=False)
    head_evidence = saved_pr_ci(
        config, repo, entry["pr"], branch_ci, view=view, include_all=True
    )
    write_json(
        directory / "review-request.json",
        {
            "attempt_id": "review-" + uuid.uuid4().hex,
            "key": key,
            "checkout": config["repo_paths"][repo],
            "cap_usd": issue_cap(config, key),
            "environment": repo_environment(config, repo),
            "head": view["headRefOid"],
            "base": view["baseRefOid"],
            "body": issue["title"] + "\n\n" + (issue.get("body") or ""),
            "issue_body": issue.get("body") or "",
            "comments": issue_comments(config, key, issue),
            "saved_pr_ci": head_evidence,
            "integration_commands": config.get("repo_integration_commands", {}).get(
                repo, []
            ),
            "setup_commands": config.get("repo_setup_commands", {}).get(repo, []),
            "setup_timeout_s": config.get("repo_setup_timeout_s", {}).get(repo),
            "post_merge_ci": {
                "branch": branch_ci.get("branch"),
                "required_contexts": branch_ci.get("required_contexts"),
            }
            if head_evidence.get("required_contexts")
            and required_checks_passed(head_evidence)
            else None,
        },
    )
    output = directory / "review-result.json"
    output.unlink(missing_ok=True)
    with (directory / "review.log").open("a") as log:
        process = subprocess.run(
            worker_command(
                config, "--review", Path(config["runtime_state_dir"]) / name
            ),
            input=Path(__file__).read_text(),
            text=True,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if process.returncode:
        reconcile_job(
            config,
            Path(__file__).read_text(),
            directory,
            Path(config["runtime_state_dir"]) / name,
        )
        raise SafetyStop(f"PR review failed for {key}; see {directory / 'review.log'}")
    result = read_json(output)
    if result.get("issue_receipt_stop"):
        raise IssueReceiptStop(result["issue_receipt_stop"])
    return result


def reconcile_job(config, source, directory, runtime_directory):
    recovery = directory / "recovery.json"
    recovery.unlink(missing_ok=True)
    with (directory / "recovery.log").open("a") as log:
        process = subprocess.Popen(
            worker_command(config, "--reconcile", runtime_directory),
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        process.communicate(source)
    try:
        result = read_json(recovery) if recovery.exists() else {}
        if process.returncode != 0 or result.get("reconciled") is not True:
            raise IssueReceiptStop(
                result.get("error")
                or f"receipt reconciliation exited {process.returncode} without verified evidence"
            )
        summary_path = directory / "summary.json"
        if summary_path.exists():
            summary = read_json(summary_path)
            if summary.get("attempt_id") == read_json(directory / "job.json").get(
                "attempt_id"
            ):
                discard_saved_audit_failure(directory, summary)
                summary["reconciliation"] = result
                sync_to_canonical_ledger(directory, summary)
                write_json(summary_path, summary)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise IssueReceiptStop(
            f"invalid saved receipt reconciliation: {error}"
        ) from error
    return result


def discard_saved_audit_failure(directory, summary):
    if not summary.get("halt_queue") or summary.get("result", {}).get("submit_url"):
        return
    path = directory / f"audit-{summary['attempt_id']}.jsonl"
    if not path.is_file():
        return
    reasons = summary["halt_reasons"]
    with path.open() as handle:
        errors = [
            row["error"]
            for line in handle
            if (row := json.loads(line))["type"] == "audit_error"
            and row["error"] in reasons
        ]
    if not errors or any(
        reason not in errors
        and reason
        != "SafetyStop: automatic reconciliation failed: unsettled TwT receipts"
        for reason in reasons
    ):
        return
    summary.update(
        halt_queue=False,
        acknowledged_halt_reasons=reasons,
        halt_reasons=[],
        result={
            "status": "INTERRUPTED",
            "detail": "discarded unaudited model turn after receipt reconciliation",
        },
    )


def defer_receipts(status, status_path, key, reason, *, resume):
    retries = status.setdefault("receipt_retries", {})
    retries[key] = {
        "retry_at": review_retry_at(None),
        "resume": resume or retries.get(key, {}).get("resume", False),
        "reason": reason,
    }
    update_claim(status, key)
    write_json(status_path, status)
    print(f"DEFERRED {key}: {reason}", flush=True)


def retry_receipts(
    config, root, runtime_root, status, status_path, ledger, source, only
):
    retries = status.get("receipt_retries", {})
    for key, retry in list(retries.items()):
        if (only is not None and key not in only) or retry["retry_at"] > time.time():
            continue
        repo, number = key.rsplit("#", 1)
        name = repo.replace("/", "_") + "-" + number
        directory = root / name
        try:
            recovery = reconcile_job(config, source, directory, runtime_root / name)
        except IssueReceiptStop as error:
            defer_receipts(status, status_path, key, str(error), resume=retry["resume"])
            continue
        if retry["resume"]:
            job = read_json(directory / "job.json")
            path = directory / "summary.json"
            summary = read_json(path) if path.exists() else {}
            if summary.get("attempt_id") != job["attempt_id"]:
                summary = record_interruption(directory, job, recovery)
            with issue_safety(status, status_path, key):
                if not drop_if_closed(config, root, status, key):
                    if summary["halt_queue"]:
                        raise SafetyStop("; ".join(summary["halt_reasons"]))
                    if record_issue_hold(status, key, job, summary):
                        status["last"] = summary
                    elif summary["exit_code"] == 0:
                        if ledger.complete_issue(config, root, key, summary):
                            if key not in status["completed"]:
                                status["completed"].append(key)
                            if awaits_human(summary["result"]):
                                finish_clarification(status, key, summary)
                    elif key not in status.setdefault("resume", []):
                        status["resume"].append(key)
                    ledger.result(key, summary)
        retries.pop(key, None)
        write_json(status_path, status)
        print(f"RECONCILED {key}: receipt timeout recovered", flush=True)


def issue_view(config, key, fields="state"):
    repo, number = key.rsplit("#", 1)
    return json.loads(
        checked_command(
            config.get("gh_command", ["gh"])
            + ["issue", "view", number, "--repo", repo, "--json", fields],
            f"inspect {key}",
        )
    )


def issue_comments(config, key, issue):
    if not issue.get("comments"):
        return []
    repo, number = key.rsplit("#", 1)
    return [
        comment["body"]
        for comment in issue_comment_rows(config, repo, number)
        if not factory_clarification_comment(config, comment["body"])
    ]


def factory_clarification_comment(config, body):
    if not (base := config.get("session_base_url")):
        return None
    marker = re.escape(f"[Session]({base.rstrip('/')}/api/agents/runs/")
    return re.fullmatch(
        rf"({re.escape(INFEASIBLE_HEADING)}|{re.escape(CLARIFICATION_HEADING)})"
        rf"\n\n(.+)\n\nEvidence(?: from this attempt)?: .*\n\n{marker}[\w-]+\)",
        body,
        re.S,
    )


def issue_comment_rows(config, repo, number):
    pages = json.loads(
        checked_command(
            config.get("gh_command", ["gh"])
            + [
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/issues/{number}/comments",
            ],
            f"fetch comments for {repo}#{number}",
        )
    )
    return [comment for page in pages for comment in page]


FINDINGS_HEADING = re.compile(
    r"^(?:#{1,6}[ \t]+)?(?:#\d+[ \t]+)?"
    r"(?:(?:operator(?:[ \t]+review)?|review)[ \t]+findings?|remaining[ \t]+findings?)\b",
    re.IGNORECASE,
)


def comment_review(config, key, view):
    repo, issue = key.rsplit("#", 1)
    pr = view["url"].rsplit("/", 1)[-1]
    comments = issue_comment_rows(config, repo, issue) + issue_comment_rows(
        config, repo, pr
    )
    findings = [
        row
        for row in comments
        if row["author_association"] in ("OWNER", "MEMBER", "COLLABORATOR")
        and FINDINGS_HEADING.match(row["body"].lstrip())
    ]
    if not findings:
        return None
    head = view["headRefOid"]
    committed_at = datetime.datetime.fromisoformat(
        checked_command(
            config.get("gh_command", ["gh"])
            + ["api", f"repos/{repo}/commits/{head}", "--jq", ".commit.committer.date"],
            f"fetch PR head commit time for {key}",
        ).strip()
    )
    unmet = [
        {"item": row["body"], "comment": row["html_url"]}
        for row in sorted(findings, key=lambda row: row["id"])
        if datetime.datetime.fromisoformat(row["updated_at"]) > committed_at
    ]
    if not unmet:
        return None
    from backend.shared.done_review import log_line

    verdict = {"unmet": unmet}
    return {
        "head": head,
        "base": view["baseRefOid"],
        "verdict": verdict,
        "line": log_line(key, verdict),
    }


def drop_closed_issue(config, root, status, key):
    update_claim(status, key)
    pending = status.setdefault("closed_cleanup_pending", {})
    try:
        drop_issue_job(config, root, status, key)
        cleanup_closed_issue(config, key)
    except (SafetyStop, OSError, ValueError, KeyError, TypeError) as error:
        reason = ci_fetch_error(error)
        if pending.get(key) != reason:
            pending[key] = reason
            print(f"CLEANUP BLOCKED {key}: {reason}", flush=True)
    else:
        pending.pop(key, None)
        print(f"CLOSED {key}: skipped", flush=True)
    if key not in status["completed"]:
        status["completed"].append(key)


def drop_if_closed(config, root, status, key):
    if issue_view(config, key)["state"] != "CLOSED":
        return False
    drop_closed_issue(config, root, status, key)
    return True


def cleanup_closed_issue(config, key):
    repo, number = key.rsplit("#", 1)
    branch = f"agent/issue-{number}"
    gh = config.get("gh_command", ["gh"])
    open_prs = json.loads(
        checked_command(
            gh
            + [
                "pr",
                "list",
                "--repo",
                repo,
                "--head",
                branch,
                "--state",
                "open",
                "--limit",
                "1",
                "--json",
                "number",
            ],
            f"check for open PRs for {key}",
        )
    )
    git = ["git", "-C", config["repo_paths"][repo]]
    ref = f"refs/heads/{branch}"
    listing = checked_command(
        git + ["worktree", "list", "--porcelain", "-z"],
        f"inspect worktrees for {key}",
    ).split("\0\0")
    for item in listing[1:]:
        fields = item.split("\0")
        if f"branch {ref}" in fields:
            checked_command(
                git
                + [
                    "worktree",
                    "remove",
                    "--force",
                    fields[0].removeprefix("worktree "),
                ],
                f"remove closed issue worktree for {key}",
            )
    if (
        checked_command(
            git + ["for-each-ref", "--format=%(refname)", ref],
            f"inspect branch for {key}",
        ).strip()
        == ref
    ):
        checked_command(
            git + ["branch", "-D", "--", branch], f"delete branch for {key}"
        )
    if (
        not open_prs
        and checked_command(
            git + ["ls-remote", "--heads", "origin", ref],
            f"inspect remote branch for {key}",
        ).strip()
    ):
        checked_command(
            git + ["push", "origin", "--delete", branch],
            f"delete remote branch for {key}",
        )


def drop_issue_job(config, root, status, key):
    repo, number = key.rsplit("#", 1)
    name = repo.replace("/", "_") + "-" + number
    for state_dir in {root, Path(config["runtime_state_dir"])}:
        (state_dir / name / "job.json").unlink(missing_ok=True)
    for field in (
        "skipped",
        "deferred",
        "receipt_retries",
        "stall_retries",
        "factory_clarifications",
        "factory_verify_blocked",
    ):
        status.get(field, {}).pop(key, None)
    if key in status.get("resume", []):
        status["resume"].remove(key)
    if status.get("retry") == key:
        status.pop("retry")


def awaits_human(result):
    return bool(result.get("needs_clarification") or result.get("infeasible"))


def finish_clarification(status, key, summary):
    result = summary["result"]
    status.get("stall_retries", {}).pop(key, None)
    if entry := status.get("ledger_open_prs", {}).get(key):
        entry["needs_clarification"] = True
    status["completed"].remove(key)
    if revision := summary.get("factory_clarification_revision"):
        status.setdefault("factory_clarifications", {})[key] = revision
    if infeasible := result.get("infeasible"):
        print(f"INFEASIBLE {key}: {infeasible['blocker']}", flush=True)
    else:
        print(f"CLARIFY {key}: {result['needs_clarification']['question']}", flush=True)


def reconcile_completed(config, root, status):
    """Drop completed entries whose issue is open without a success.

    A failed (or missing) run must never complete an issue: the bulk-close
    wave and BLOCKED/LIMITED dispatches both left open issues in
    ``completed``, hiding them from discovery ("IDLE" with work
    open). Exit-0 runs stay completed, and closed issues stay completed.
    Returns the dropped keys.
    """
    dropped = []
    for key in list(status.get("completed", [])):
        if key in active_claims(status) or key in status.get("receipt_retries", {}):
            continue
        try:
            repo, number = key.rsplit("#", 1)
            number = str(int(number))
        except ValueError:
            continue
        name = repo.replace("/", "_") + "-" + number
        try:
            fresh = issue_view(config, key)
        except (SafetyStop, ValueError) as error:
            print(f"SKIP {key} refresh failed: {error}", flush=True)
            continue
        if fresh["state"] == "CLOSED":
            if (root / name / "job.json").exists() or key in status.get(
                "closed_cleanup_pending", {}
            ):
                drop_closed_issue(config, root, status, key)
            continue
        try:
            summary = read_json(root / name / "summary.json")
        except (OSError, ValueError):
            summary = {}
        ok = summary.get("exit_code") == 0
        if ok and awaits_human(summary.get("result", {})):
            finish_clarification(status, key, summary)
            continue
        if not ok:
            status["completed"] = [i for i in status["completed"] if i != key]
            status.get("skipped", {}).pop(key, None)
            dropped.append(key)
    if dropped:
        print(
            "RECONCILE dropped unverified completions: " + ", ".join(sorted(dropped)),
            flush=True,
        )
    return dropped


def factory_clarification(directory, summary):
    result = summary.get("result") or {}
    report = result.get("infeasible") or result.get("needs_clarification") or {}
    reason = report.get("blocker") or report.get("question") or ""
    if (
        not reason
        or summary.get("halt_queue") is not False
        or not summary.get("reconciliation", {}).get("reconciled")
    ):
        return False
    if result.get("needs_clarification") and re.search(
        r"\b(?:may|can) I\s+(?:expand\b.*\bscope\b|"
        r"(?:edit|modify|update|change)\b.*\b(?:in addition to|outside)\b)",
        reason,
        re.I | re.S,
    ):
        return True
    return factory_tool_blocker(
        directory / f"audit-{summary['attempt_id']}.jsonl", reason
    )


def factory_tool_blocker(log, *reasons):
    if not log.is_file():
        return False
    with log.open() as handle:
        for line in handle:
            row = json.loads(line)
            if row["type"] == "tool" and all(
                matches_factory_tool_blocker(row, reason) for reason in reasons
            ):
                return True
    return False


def matches_factory_tool_blocker(row, reason):
    output = str(row.get("result", ""))
    command = (row.get("args") or {}).get("command")
    return (
        (
            row.get("status") == "not_found"
            and row.get("path")
            and row["path"] in reason
            and re.search(
                r"\b(absent|missing|generat\w*|does not exist)\b", reason, re.I
            )
        )
        or (
            row.get("status") == "rejected"
            and re.search(
                r"\b(scope|explicitly named|target paths?|target files?|restor\w*)\b",
                reason,
                re.I,
            )
            and output.startswith(
                (
                    "REJECTED: write outside brief scope:",
                    "REJECTED: unit or mock test must be named explicitly",
                    "REJECTED: protected or untracked path not named in issue:",
                )
            )
        )
        or row.get("name") == "run_check"
        and (
            row.get("status") == "rejected"
            and re.search(r"\b(command|verify|verification|allowlist)\b", reason, re.I)
            or row.get("status") in {"check_failed", "error"}
            and (
                "FileNotFoundError" in output
                or "No such file or directory" in output
                or "ModuleNotFoundError:" in output
                or "npx canceled due to missing packages" in output
            )
            and (
                (command and command in reason)
                or re.search(
                    r"\b(file|absent|missing|generat\w*|command|check|dependenc\w*|setup|environment)\b",
                    reason,
                    re.I,
                )
            )
            or row.get("status") in {"blocked", "replayed"}
            and re.search(r"\b(re-run\w*|refus\w*|cach\w*|repeat\w*)\b", reason, re.I)
        )
    )


def inherited_factory_blocker(config, directory, job, summary):
    result = summary.get("result") or {}
    reason = (result.get("infeasible") or {}).get("blocker")
    if (
        not reason
        or summary.get("halt_queue") is not False
        or not summary.get("reconciliation", {}).get("reconciled")
    ):
        return False
    earlier_reasons = [
        marker[2]
        for body in job["issue"].get("comments", [])
        if (marker := factory_clarification_comment(config, body))
        and marker[1] == INFEASIBLE_HEADING
    ]
    if not earlier_reasons:
        return False
    return any(
        factory_tool_blocker(log, reason, earlier)
        for log in directory.glob("audit-*.jsonl")
        if log.name != f"audit-{summary['attempt_id']}.jsonl"
        for earlier in earlier_reasons
    )


def factory_label_provenance(config, repo, number, summary):
    if not (base := config.get("session_base_url")):
        return False
    lines = clarification_lines(summary["result"])
    prefix = "\n".join([*lines, "", f"[Session]({base.rstrip('/')}/api/agents/runs/"])
    marker = re.compile(re.escape(prefix) + r"[\w-]+\)")
    comments = [
        row
        for row in issue_comment_rows(config, repo, number)
        if marker.fullmatch(row["body"])
    ]
    if not comments:
        return False
    gh = config.get("gh_command", ["gh"])
    try:
        pages = json.loads(
            checked_command(
                gh
                + [
                    "api",
                    "--paginate",
                    "--slurp",
                    f"repos/{repo}/issues/{number}/events",
                ],
                f"verify needs-info provenance for {repo}#{number}",
            )
        )
    except SafetyStop as error:
        print(f"{error}; checking the saved factory clarification comment", flush=True)
        pages = []
    events = [
        event
        for page in pages
        for event in page
        if event["event"] == "labeled"
        and event.get("label", {}).get("name") == "needs-info"
    ]
    if not events:
        actor = json.loads(
            checked_command(gh + ["api", "user"], "identify factory account")
        )
        return any(row["user"]["id"] == actor["id"] for row in comments)
    label = max(events, key=lambda event: (event["created_at"], event["id"]))
    labeled_at = datetime.datetime.fromisoformat(label["created_at"])
    return any(
        row["user"]["id"] == label["actor"]["id"]
        and datetime.timedelta()
        <= labeled_at - datetime.datetime.fromisoformat(row["created_at"])
        <= datetime.timedelta(seconds=120)
        for row in comments
    )


def reconcile_factory_clarifications(config, root, status, status_path, only, revision):
    saved = status.setdefault("factory_clarifications", {})
    for directory in root.iterdir():
        if (
            not (directory / "job.json").is_file()
            or not (directory / "summary.json").is_file()
        ):
            continue
        try:
            job = read_json(directory / "job.json")
            issue = job["issue"]
            repo, number = issue["repo"], issue["number"]
            summary = read_json(directory / "summary.json")
        except (OSError, ValueError, TypeError, KeyError) as error:
            print(
                f"SKIP factory clarification recovery for {directory.name}: {error}",
                flush=True,
            )
            continue
        key = f"{repo}#{number}"
        at = job.get("pipeline_revision")
        if (
            not at
            or at == revision
            or key in active_claims(status)
            or (only is not None and key not in only)
            or configured_hold(config, repo, number)
        ):
            continue
        if summary.get("attempt_id") != job.get("attempt_id") or not (
            saved.get(key) == at
            or summary.get("factory_clarification_revision") == at
            or factory_clarification(directory, summary)
            or inherited_factory_blocker(config, directory, job, summary)
        ):
            continue
        saved[key] = at
        with issue_safety(status, status_path, key, park=False):
            fresh = issue_view(config, key, "state,labels")
            labels = {label["name"] for label in fresh["labels"]}
            if fresh["state"] != "OPEN" or not eligible_ledger_issue(
                config, repo, number, labels - {"needs-info"}
            ):
                continue
            if "needs-info" in labels:
                if not factory_label_provenance(config, repo, number, summary):
                    print(f"KEEP {key}: needs-info provenance not verified", flush=True)
                    continue
                gh = config.get("gh_command", ["gh"])
                checked_command(
                    gh
                    + [
                        "issue",
                        "edit",
                        str(number),
                        "--repo",
                        repo,
                        "--remove-label",
                        "needs-info",
                    ],
                    f"clear factory needs-info for {key}",
                )
            saved.pop(key, None)
            status.get("skipped", {}).pop(key, None)
            status.get("stall_retries", {}).pop(key, None)
            if key not in status.setdefault("resume", []):
                status["resume"].append(key)
            write_json(status_path, status)
            print(f"RESUME {key}: factory clarification from {at[:8]}", flush=True)


def clarified_park(config, root, key, park):
    if not park or (isinstance(park, dict) and park.get("stop_class") != "blocked"):
        return False
    repo, number = key.rsplit("#", 1)
    directory = root / (repo.replace("/", "_") + "-" + number)
    job_path, summary_path = directory / "job.json", directory / "summary.json"
    if not job_path.is_file() or not summary_path.is_file():
        return False
    job, summary = read_json(job_path), read_json(summary_path)
    saved = job["issue"]
    if (
        (saved["repo"], saved["number"]) != (repo, int(number))
        or summary.get("attempt_id") != job.get("attempt_id")
        or summary.get("halt_queue") is not False
        or summary.get("reconciliation", {}).get("reconciled") is not True
        or type(summary.get("exit_code")) is not int
        or summary["exit_code"] == 0
        or (summary.get("result") or {}).get("status")
        not in {"BLOCKED", "BLOCKED_DETERMINISTIC", "HELD_ISSUE"}
        or is_spend_cap(summary["result"])
    ):
        return False
    fresh = issue_view(config, key, "state,labels,title,body,comments")
    labels = {label["name"] for label in fresh["labels"]}
    if fresh["state"] != "OPEN" or not eligible_ledger_issue(
        config, repo, int(number), labels
    ):
        return False
    if any(fresh.get(field) != saved.get(field) for field in ("title", "body")):
        return True
    if not fresh.get("comments"):
        return False
    seen = set(saved.get("comments") or [])
    return any(
        row["author_association"] in {"OWNER", "MEMBER", "COLLABORATOR"}
        and row["body"] not in seen
        and re.match(r"^\s*(?:#{1,6}\s+)?clarification\b", row["body"], re.I)
        for row in issue_comment_rows(config, repo, number)
    )


def invalid_saved_coder_completion(root, key, park):
    directory = root / key.replace("/", "_").replace("#", "-")
    path = directory / "summary.json"
    if not path.is_file():
        return False
    summary = read_json(path)
    result = summary.get("result") or {}
    stages = summary.get("stages") or []
    reply = result.get("detail") or ""
    issue_number = re.escape(key.rsplit("#", 1)[1])
    return (
        summary.get("halt_queue") is False
        and summary.get("reconciliation", {}).get("reconciled") is True
        and result.get("status") == "BLOCKED"
        and reply == park["reason"]
        and bool(stages)
        and stages[-1]["stage"] == "code"
        and stages[-1].get("outcome") is True
        and not re.search(rf"(?:^|\n)\s*BLOCKED\s+#{issue_number}\s*$", reply)
    )


def saved_repeat_guard_failure(root, key, park):
    prefix = "RuntimeError: exact repeated tool call: "
    reason = park["reason"]
    if not reason.startswith(prefix):
        return False
    directory = root / key.replace("/", "_").replace("#", "-")
    try:
        summary = read_json(directory / "summary.json")
        job = read_json(directory / "job.json")
    except FileNotFoundError:
        return False
    result = summary.get("result", {})
    return (
        bool(job.get("attempt_id"))
        and summary.get("attempt_id") == job["attempt_id"]
        and summary.get("halt_queue") is False
        and summary.get("reconciliation", {}).get("reconciled") is True
        and result.get("status") == "BLOCKED"
        and result.get("detail") == reason
    )


def saved_receipt_timeout(directory, summary, job, revision, park):
    reasons = summary.get("halt_reasons")
    if (
        not job.get("pipeline_revision")
        or job["pipeline_revision"] == revision
        or summary.get("attempt_id") != job.get("attempt_id")
        or summary.get("halt_queue") is not True
        or summary.get("budget_stop") is not False
        or summary.get("reconciliation", {}).get("reconciled") is not True
        or reasons != [park_reason(park)]
    ):
        return False
    result = summary.get("result", {})
    if (
        result.get("status") != "BLOCKED"
        or result.get("detail") != f"SafetyStop: {reasons[0]}"
    ):
        return False
    journals = directory / "state" / "receipts"
    return any(journals.glob("*.jsonl")) and (
        reasons[0] == "timed out"
        or re.fullmatch(
            r"refresh TwT spend for \d+ trace receipts: TwT receipt request timed out after [\d.]+s",
            reasons[0],
        )
    )


def reconcile_parked(config, root, status, status_path, discovered, only, revision):
    parked = dict.fromkeys(
        [
            *status.get("skipped", {}),
            *status.get("resume", []),
            *status.get("deferred", {}),
            *status.get("factory_verify_blocked", {}),
            *status.get("closed_cleanup_pending", {}),
            status.get("retry"),
        ]
    )
    for key in parked:
        if not key or (only is not None and key not in only):
            continue
        if key in active_claims(status) or key in status.get("receipt_retries", {}):
            continue
        if key in discovered:
            repo = key.rsplit("#", 1)[0]
            park = status.get("skipped", {}).get(key)
            if park and (
                park_reason(park) == "timed out"
                or park_reason(park).startswith("refresh TwT spend for ")
            ):
                directory = root / key.replace("/", "_").replace("#", "-")
                summary_path, job_path = (
                    directory / "summary.json",
                    directory / "job.json",
                )
                if summary_path.is_file() and job_path.is_file():
                    summary, job = read_json(summary_path), read_json(job_path)
                    if saved_receipt_timeout(directory, summary, job, revision, park):
                        runtime_directory = (
                            Path(config["runtime_state_dir"]) / directory.name
                        )
                        with issue_safety(status, status_path, key, park=False):
                            recovery = reconcile_job(
                                config,
                                Path(__file__).read_text(),
                                directory,
                                runtime_directory,
                            )
                            summary.update(
                                reconciliation=recovery,
                                halt_queue=False,
                                acknowledged_halt_reasons=summary["halt_reasons"],
                                halt_reasons=[],
                                halt_acknowledged_at=time.time(),
                            )
                            write_json(summary_path, summary)
                            status["skipped"].pop(key)
                            if key not in status.setdefault("resume", []):
                                status["resume"].append(key)
                            write_json(status_path, status)
                            print(
                                f"RESUME {key}: saved receipt timeout reconciled",
                                flush=True,
                            )
                        continue
            repeat_recovery = (
                isinstance(park, dict)
                and park.get("revision") != revision
                and saved_repeat_guard_failure(root, key, park)
            )
            updated_revision = (
                isinstance(park, dict)
                and park.get("revision")
                and park["revision"] != revision
                and (
                    park.get("stop_class") in {"factory_failure", "model_failure"}
                    or factory_worktree_failure(park["reason"])
                    or (
                        park.get("stop_class") == "blocked"
                        and invalid_saved_coder_completion(root, key, park)
                    )
                    or any(
                        f"agent submit-pr: Missing required configuration: {name}."
                        in park["reason"]
                        for name in config.get("repo_submit_config", {}).get(repo, {})
                    )
                )
            )
            with issue_safety(status, status_path, key, park=False):
                if not (updated_revision or repeat_recovery):
                    try:
                        if not clarified_park(config, root, key, park):
                            continue
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        raise SafetyStop(
                            f"cannot verify clarification for {key}: {error}"
                        ) from error
                status["skipped"].pop(key)
                if updated_revision or repeat_recovery:
                    status.get("stall_retries", {}).pop(key, None)
                if key not in status.setdefault("resume", []):
                    status["resume"].append(key)
                write_json(status_path, status)
                print(
                    f"RESUME {key}: "
                    + (
                        "saved repeat-guard failure"
                        if repeat_recovery
                        else f"factory/model blocker parked at {park['revision'][:8]}"
                        if updated_revision
                        else "issue clarification changed the saved input"
                    ),
                    flush=True,
                )
            continue
        try:
            fresh = issue_view(config, key)
        except (SafetyStop, ValueError) as error:
            print(f"SKIP {key} refresh failed: {error}", flush=True)
            continue
        if fresh["state"] == "CLOSED":
            drop_closed_issue(config, root, status, key)
            write_json(status_path, status)


def retry_issues(config_path, keys):
    for key in keys:
        only_issue_keys([key])
    config = read_json(config_path)
    root = Path(config["state_dir"]).resolve()
    with (root / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status_path = root / "status.json"
        status = read_json(status_path)
        if active_claims(status) or status.get("retry"):
            raise SafetyStop("resolve the current or pending retry before retrying")
        runtime = Path(config["runtime_state_dir"])
        if not runtime.is_absolute():
            raise ValueError("runtime_state_dir must be absolute")
        source = Path(__file__).read_text()
        for key in dict.fromkeys(keys):
            repo, number = key.rsplit("#", 1)
            fresh = issue_view(config, key, "state,labels")
            if fresh["state"] == "CLOSED":
                drop_closed_issue(config, root, status, key)
                write_json(status_path, status)
                continue
            labels = {label["name"] for label in fresh["labels"]}
            if fresh["state"] != "OPEN" or not eligible_ledger_issue(
                config, repo, int(number), labels
            ):
                raise SafetyStop(f"retry requires an eligible open ledger issue: {key}")
            name = repo.replace("/", "_") + "-" + number
            directory = root / name
            job = read_json(directory / "job.json")
            saved = job["issue"]
            if (saved["repo"], saved["number"]) != (repo, int(number)):
                raise SafetyStop("retry issue differs from saved job")
            summary = read_json(directory / "summary.json")
            require_retryable(config, summary, job)
            recovery = reconcile_job(config, source, directory, runtime / name)
            queue_retry(
                status_path,
                status,
                key,
                recovery,
                issue_cap(config, key),
                resume=len(keys) > 1,
            )
    return 0


def checked_command(argv, operation):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise SafetyStop(f"{operation}: {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SafetyStop(f"{operation} exited {result.returncode}: {detail}")
    return result.stdout


def needs_info_label_exists(gh, repo):
    operation = f"fetch needs-info label for {repo}"
    try:
        result = subprocess.run(
            gh + ["api", "--include", f"repos/{repo}/labels/needs-info"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ClarificationLabelError(f"{operation}: {error}") from error
    headers, _, body = result.stdout.partition("\n\n")
    status = re.match(r"HTTP/\S+ (\d{3})(?:\s|$)", headers)
    if status and status[1] == "404":
        return False
    if result.returncode or not status or status[1] != "200":
        detail = result.stderr.strip() or headers.partition("\n")[0] or "empty output"
        raise ClarificationLabelError(f"{operation}: {detail}")
    try:
        label = json.loads(body)
    except ValueError as error:
        raise ClarificationLabelError(
            f"{operation}: invalid label JSON: {error}"
        ) from error
    if not isinstance(label, dict) or label.get("name") != "needs-info":
        raise ClarificationLabelError(f"{operation}: unexpected label response")
    return True


CHECK_CONTEXT_FIELDS = """
... on CheckRun {
name status conclusion detailsUrl startedAt
checkSuite {
app { databaseId }
branch { name }
createdAt
workflowRun { workflow { name } }
}
}
... on StatusContext { context state targetUrl createdAt }
"""

DEFAULT_BRANCH_CHECKS = (
    """
query($owner:String!, $repo:String!) {
  repository(owner:$owner, name:$repo) {
    defaultBranchRef {
      name
      target {
        ... on Commit {
          history(first:30) {
            nodes {
              oid
              statusCheckRollup {
                contexts(first:50) {
                  pageInfo { hasNextPage }
                  nodes {
                    %s
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""
    % CHECK_CONTEXT_FIELDS
)

PR_HEAD_CHECKS = (
    """
query($owner:String!, $repo:String!, $head:GitObjectID!, $cursor:String) {
  repository(owner:$owner, name:$repo) {
    object(oid:$head) {
      ... on Commit {
        oid
        statusCheckRollup {
          contexts(first:50, after:$cursor) {
            pageInfo { hasNextPage endCursor }
            nodes { %s }
          }
        }
      }
    }
  }
}
"""
    % CHECK_CONTEXT_FIELDS
)


def collect_check_observations(observations, head, checks, branch=None):
    for check in checks:
        if "context" in check:
            observations[(check["context"], None)].append(
                {
                    "status": check["state"],
                    "url": check["targetUrl"],
                    "observed_at": check["createdAt"],
                    "commit": head,
                }
            )
            continue
        suite = check["checkSuite"]
        if branch is not None and (suite.get("branch") or {}).get("name") != branch:
            continue
        workflow = ((suite.get("workflowRun") or {}).get("workflow") or {}).get("name")
        app = (suite.get("app") or {}).get("databaseId")
        names = [check["name"]]
        if workflow:
            names.append(f"{workflow} / {check['name']}")
        observation = {
            "status": check["status"],
            "conclusion": check["conclusion"],
            "url": check["detailsUrl"],
            "observed_at": check["startedAt"] or suite["createdAt"],
            "commit": head,
        }
        for context in names:
            observations[(context, app)].append(observation)
            if app is not None:
                observations[(context, None)].append(observation)


def ci_fetch_error(error):
    from backend.shared.queue_audit import QueueAudit

    return QueueAudit.redact(ANSI_ESCAPE.sub("", str(error)))[:350]


def default_branch_ci(gh, repo, *, history=True):
    from urllib.parse import quote

    def query(args, operation):
        return json.loads(checked_command(gh + ["api", *args], operation))

    try:
        branch = query([f"repos/{repo}"], "fetch default branch")["default_branch"]
        if not isinstance(branch, str) or not branch:
            raise ValueError("GitHub returned no default branch")
    except (SafetyStop, ValueError, KeyError, TypeError) as error:
        return {"fetch_error": ci_fetch_error(error)}

    evidence = {"branch": branch}
    try:
        rules = query(
            [f"repos/{repo}/rules/branches/{quote(branch, safe='')}"],
            "fetch effective default-branch rules",
        )
        if not isinstance(rules, list):
            raise ValueError("GitHub returned no effective rules list")
        required = [
            {
                "context": check["context"],
                "ruleset_id": rule["ruleset_id"],
                "integration_id": check.get("integration_id"),
            }
            for rule in rules
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
        ]
    except (SafetyStop, ValueError, KeyError, TypeError) as error:
        return {**evidence, "fetch_error": ci_fetch_error(error)}

    evidence["required_contexts"] = required
    if not required or not history:
        return evidence
    owner, name = repo.split("/", 1)
    try:
        ref = query(
            [
                "graphql",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={name}",
                "-f",
                f"query={DEFAULT_BRANCH_CHECKS}",
            ],
            "fetch default-branch check history",
        )["data"]["repository"]["defaultBranchRef"]
        if ref["name"] != branch:
            raise ValueError("GitHub default branch changed during evidence fetch")
        commits = ref["target"]["history"]["nodes"]
        observations = collections.defaultdict(list)
        truncated = False
        for commit in commits:
            rollup = commit["statusCheckRollup"]
            if not rollup:
                continue
            contexts = rollup["contexts"]
            truncated |= contexts["pageInfo"]["hasNextPage"]
            collect_check_observations(
                observations, commit["oid"], contexts["nodes"], branch
            )
        evidence["commits_examined"] = len(commits)
        if truncated:
            evidence["coverage_note"] = (
                "Some commits have more than 50 check results; history evidence is incomplete."
            )
        for row in required:
            history = observations[(row["context"], row["integration_id"])]
            if history:
                row["latest_observed"] = max(
                    history, key=lambda item: item["observed_at"]
                )
            else:
                row["history_note"] = (
                    "No matching result found in the fetched default-branch history."
                )
    except (SafetyStop, ValueError, KeyError, TypeError) as error:
        evidence["history_fetch_error"] = ci_fetch_error(error)
    return evidence


def required_checks_passed(evidence):
    return all(
        check.get("status") == "SUCCESS"
        or (check.get("status") == "COMPLETED" and check.get("conclusion") == "SUCCESS")
        for check in (
            row.get("latest_observed") or {} for row in evidence["required_contexts"]
        )
    )


def saved_pr_ci(config, repo, url, branch_ci, *, view=None, include_all=False):
    evidence = {"url": url}
    try:
        view = view or pr_head(config, repo, url)
        if view["state"] != "OPEN":
            raise ValueError(f"Saved PR is {view['state']}, not open")
        head = evidence["head"] = view["headRefOid"]
        if "fetch_error" in branch_ci:
            raise ValueError(
                "Required contexts unavailable; see default-branch fetch error"
            )
        required = branch_ci["required_contexts"]
        observations = collections.defaultdict(list)
        if required or include_all:
            owner, name = repo.split("/", 1)
            args = config.get("gh_command", ["gh"]) + [
                "api",
                "graphql",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={name}",
                "-f",
                f"head={head}",
                "-f",
                f"query={PR_HEAD_CHECKS}",
            ]
            cursors = set()
            cursor = []
            while True:
                commit = json.loads(
                    checked_command(args + cursor, "fetch saved PR head checks")
                )["data"]["repository"]["object"]
                if commit["oid"] != head:
                    raise ValueError("GitHub returned checks for a different PR commit")
                rollup = commit["statusCheckRollup"]
                if not rollup:
                    break
                contexts = rollup["contexts"]
                collect_check_observations(observations, head, contexts["nodes"])
                page = contexts["pageInfo"]
                if not page["hasNextPage"]:
                    break
                next_cursor = page["endCursor"]
                if not next_cursor or next_cursor in cursors:
                    raise ValueError(
                        "GitHub returned an invalid next check-results page"
                    )
                cursors.add(next_cursor)
                cursor = ["-f", f"cursor={next_cursor}"]
        results = []
        for row in required:
            result = {
                key: row[key] for key in ("context", "ruleset_id", "integration_id")
            }
            matches = observations[(row["context"], row["integration_id"])]
            if matches:
                result["latest_observed"] = max(
                    matches, key=lambda item: item["observed_at"]
                )
            else:
                result["result_note"] = "No matching result on this PR head."
            results.append(result)
        evidence["required_contexts"] = results
        if include_all:
            evidence["check_results"] = [
                {
                    "context": context,
                    **max(matches, key=lambda item: item["observed_at"]),
                }
                for (context, integration_id), matches in sorted(
                    observations.items(), key=lambda row: row[0][0]
                )
                if integration_id is None
            ]
    except (SafetyStop, ValueError, KeyError, TypeError) as error:
        evidence["fetch_error"] = ci_fetch_error(error)
    return evidence


MERGE_CHECK_SUITES = """
query($owner:String!,$repo:String!,$head:GitObjectID!,$cursor:String) {
  repository(owner:$owner,name:$repo) {
    object(oid:$head) {
      ... on Commit {
        oid
        checkSuites(first:30,after:$cursor) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id createdAt branch { name } app { databaseId }
            workflowRun { workflow { name } }
            checkRuns(first:100,filterBy:{checkType:ALL}) {
              pageInfo { hasNextPage endCursor }
              nodes { databaseId name status conclusion detailsUrl }
            }
          }
        }
      }
    }
  }
}
"""

MERGE_SUITE_CHECKS = """
query($suite:ID!,$cursor:String) {
  node(id:$suite) {
    ... on CheckSuite {
      checkRuns(first:100,after:$cursor,filterBy:{checkType:ALL}) {
        pageInfo { hasNextPage endCursor }
        nodes { databaseId name status conclusion detailsUrl }
      }
    }
  }
}
"""


def graphql_pages(gh, query, fields, connection, *, cursor=None):
    args = gh + ["api", "graphql", "-f", f"query={query}"]
    for key, value in fields.items():
        args.extend(["-f", f"{key}={value}"])
    seen = set()
    while True:
        if cursor in seen:
            raise ValueError("repeated GitHub pagination cursor")
        seen.add(cursor)
        page = connection(
            json.loads(
                checked_command(
                    args + (["-f", f"cursor={cursor}"] if cursor else []),
                    "fetch first default-branch checks",
                )
            )["data"]
        )
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]
        if not cursor:
            raise ValueError("GitHub omitted the next check-results cursor")


def first_merge_checks(gh, repo, record):
    owner, name = repo.split("/", 1)
    head = record["merge_commit"]
    required = record["required_contexts"]
    if not required:
        raise ValueError("no required contexts recorded for post-merge CI")
    observed = collections.defaultdict(list)

    def suites(data):
        commit = data["repository"]["object"]
        if commit["oid"] != head:
            raise ValueError("GitHub returned check suites for a different commit")
        return commit["checkSuites"]

    for suite in graphql_pages(
        gh, MERGE_CHECK_SUITES, {"owner": owner, "repo": name, "head": head}, suites
    ):
        if (suite.get("branch") or {}).get("name") != record["branch"]:
            continue
        workflow = ((suite.get("workflowRun") or {}).get("workflow") or {}).get("name")
        app = (suite.get("app") or {}).get("databaseId")
        runs = suite["checkRuns"]
        checks = runs["nodes"]
        if runs["pageInfo"]["hasNextPage"]:
            cursor = runs["pageInfo"]["endCursor"]
            if not cursor:
                raise ValueError("GitHub omitted the next suite-check cursor")
            checks.extend(
                graphql_pages(
                    gh,
                    MERGE_SUITE_CHECKS,
                    {"suite": suite["id"]},
                    lambda data: data["node"]["checkRuns"],
                    cursor=cursor,
                )
            )
        for check in checks:
            row = {
                "status": check["status"],
                "conclusion": check["conclusion"],
                "url": check["detailsUrl"],
            }
            order = (suite["createdAt"], check["databaseId"])
            names = [check["name"]]
            if workflow:
                names.append(f"{workflow} / {check['name']}")
            for context in names:
                for integration in {app, None}:
                    observed[(context, integration)].append((order, row))

    if any(row["integration_id"] is None for row in required):
        statuses = json.loads(
            checked_command(
                gh
                + [
                    "api",
                    "--paginate",
                    "--slurp",
                    f"repos/{repo}/commits/{head}/statuses?per_page=100",
                ],
                "fetch legacy statuses on the merge commit",
            )
        )
        for page in statuses:
            for status in page:
                state = status["state"].upper()
                if state == "PENDING":
                    continue
                observed[(status["context"], None)].append(
                    (
                        (status["created_at"], status["id"]),
                        {
                            "status": "COMPLETED",
                            "conclusion": state,
                            "url": status["target_url"],
                        },
                    )
                )

    return [
        {
            "context": row["context"],
            **min(
                observed[(row["context"], row["integration_id"])],
                key=lambda observation: observation[0],
                default=(None, {"status": "PENDING", "conclusion": None, "url": None}),
            )[1],
        }
        for row in required
    ]


def pr_head(config, repo, url):
    match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/([1-9]\d*)", url)
    if not match:
        raise SafetyStop("queue requires a saved PR in the issue repository")
    try:
        pr = json.loads(
            subprocess.check_output(
                config.get("gh_command", ["gh"])
                + [
                    "pr",
                    "view",
                    match[1],
                    "--repo",
                    repo,
                    "--json",
                    "url,state,headRefOid,isCrossRepository,statusCheckRollup,"
                    "headRefName,isDraft,mergeStateStatus,mergeCommit,body,baseRefOid,baseRefName,labels",
                ],
                text=True,
                timeout=30,
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SafetyStop(f"could not verify PR head CI for {url}: {error}") from error
    if (
        not isinstance(pr, dict)
        or pr.get("url") != url
        or pr.get("state") not in ("OPEN", "MERGED", "CLOSED")
        or pr.get("isCrossRepository") is not False
        or not isinstance(pr.get("headRefOid"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", pr["headRefOid"])
        or not re.fullmatch(r"[a-f0-9]{40}", str(pr.get("baseRefOid")))
        or not isinstance(pr.get("statusCheckRollup"), list)
        or not all(isinstance(check, dict) for check in pr["statusCheckRollup"])
        or not isinstance(pr.get("labels"), list)
        or not all(
            isinstance(label, dict) and isinstance(label.get("name"), str)
            for label in pr["labels"]
        )
        or not isinstance(pr.get("headRefName"), str)
        or type(pr.get("isDraft")) is not bool
        or not isinstance(pr.get("mergeStateStatus"), str)
    ):
        raise SafetyStop(f"queue requires verifiable current-head CI on PR {url}")
    return pr


def failed_ci_checks(pr):
    return [
        check
        for check in pr["statusCheckRollup"]
        if (
            check.get("status") == "COMPLETED"
            and check.get("conclusion")
            in (
                "FAILURE",
                "TIMED_OUT",
                "STARTUP_FAILURE",
                "CANCELLED",
                "ACTION_REQUIRED",
            )
        )
        or check.get("state") in ("FAILURE", "ERROR")
    ]


def ci_evidence(gh, endpoint, *, paginated=False):
    flags = ["--paginate", "--slurp"] if paginated else []
    return json.loads(checked_command(gh + ["api", *flags, endpoint], endpoint))


def live_branch_tip(gh, repo, branch):
    from urllib.parse import quote

    ref = f"refs/heads/{branch}"
    evidence = ci_evidence(gh, f"repos/{repo}/git/ref/{quote(ref[5:], safe='/')}")
    sha = evidence["object"]["sha"]
    if evidence["ref"] != ref or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError(f"unexpected tip evidence for {ref}")
    return sha


def upstream_workflow_fixes(gh, repo, pr, git, merge_base, base):
    head = pr["headRefOid"]
    branch = pr["baseRefName"]
    runs = {}

    def check_workflow(url):
        link = re.fullmatch(
            rf"https://github\.com/{re.escape(repo)}/actions/runs/(\d+)/job/(\d+)",
            str(url),
        )
        if not link:
            return {}
        if link[1] not in runs:
            runs[link[1]] = ci_evidence(gh, f"repos/{repo}/actions/runs/{link[1]}")
        return runs[link[1]]

    checks = None
    fixes = set()
    for check in failed_ci_checks(pr):
        if not check.get("name"):
            return set()
        run = check_workflow(check.get("detailsUrl"))
        workflow = run.get("path", "").partition("@")[0]
        if (
            run.get("head_sha") != head
            or not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", workflow)
            or not isinstance(run.get("workflow_id"), int)
        ):
            return set()

        def changed(tip):
            return checked_command(
                git + ["diff", "--name-only", merge_base, tip, "--", workflow],
                f"compare {workflow} with PR merge base",
            )

        if changed(head) or not changed(base):
            return set()
        if checks is None:
            checks = [
                candidate
                for page in ci_evidence(
                    gh,
                    f"repos/{repo}/commits/{base}/check-runs?per_page=100",
                    paginated=True,
                )
                for candidate in page["check_runs"]
            ]
        for candidate in checks:
            if (
                candidate.get("name") != check["name"]
                or candidate.get("head_sha") != base
                or candidate.get("status") != "completed"
                or candidate.get("conclusion") != "success"
            ):
                continue
            passed_run = check_workflow(candidate.get("details_url"))
            if (
                passed_run.get("head_sha") == base
                and passed_run.get("head_branch") == branch
                and passed_run.get("workflow_id") == run["workflow_id"]
                and passed_run.get("path", "").partition("@")[0] == workflow
            ):
                break
        else:
            return set()
        fixes.add(workflow)
    return fixes


def approved_pr_review(review, pr):
    from backend.shared.done_review import verdict_schema_errors

    verdict = review.get("verdict", {})
    return (
        review.get("head") == pr["headRefOid"]
        and review.get("base") == pr["baseRefOid"]
        and "verify" in review
        and not unprepared_review_verify(review)
        and not verdict.get("unmet")
        and not verdict_schema_errors(verdict)
    )


def update_pr_from_default(config, key, entry, pr, *, failed_ci=False):
    from backend.merge_gated import merge_hold_labels
    from backend.shared import github_app_push

    repo, number = key.rsplit("#", 1)
    branch, head = pr["baseRefName"], pr["headRefOid"]
    if merge_hold_labels(pr["labels"]) or configured_hold(config, repo, number):
        return False
    checkout = config["repo_paths"][repo]
    git = ["git", "-C", checkout, "--literal-pathspecs"]
    gh = config.get("gh_command", ["gh"])
    try:
        if ci_evidence(gh, f"repos/{repo}")["default_branch"] != branch:
            return False
        base = live_branch_tip(gh, repo, branch)
        if base == head:
            return False
        checked_command(
            git + ["fetch", "--no-write-fetch-head", "origin", head, base],
            f"fetch exact CI repair commits for {key}",
        )
        ancestor = checked_command(
            git + ["merge-base", head, base], "find PR merge base"
        ).strip()
        if ancestor == base:
            return False
        fixes = (
            upstream_workflow_fixes(gh, repo, pr, git, ancestor, base)
            if failed_ci
            else set()
        )
    except (KeyError, TypeError, ValueError) as error:
        raise SafetyStop(
            f"invalid GitHub workflow evidence for {key}: {error}"
        ) from error
    if failed_ci and not fixes:
        return False
    issue = issue_view(config, key, "state,labels")
    if issue["state"] != "OPEN" or any(
        label["name"] in {"hold", "needs-info"} for label in issue["labels"]
    ):
        return False
    tree = checked_command(
        git + ["merge-tree", "--write-tree", head, base],
        f"merge default branch into {key}",
    ).strip()
    updated = checked_command(
        git
        + [
            "commit-tree",
            tree,
            "-p",
            head,
            "-p",
            base,
            "-m",
            f"Merge {branch} into {pr['headRefName']}",
        ],
        f"record upstream CI merge for {key}",
    ).strip()
    fresh = pr_head(config, repo, entry["pr"])
    if (
        Path(config["state_dir"], "STOP").exists()
        or fresh["state"] != "OPEN"
        or fresh["isDraft"]
        or fresh["headRefOid"] != head
        or fresh["baseRefName"] != pr["baseRefName"]
        or fresh["headRefName"] != pr["headRefName"]
        or merge_hold_labels(fresh["labels"])
        or (
            not failed_ci
            and (fresh["mergeStateStatus"] != "BEHIND" or head_ci(fresh) == "failed")
        )
    ):
        return False
    try:
        if live_branch_tip(gh, repo, branch) != base:
            return False
    except (KeyError, TypeError, ValueError) as error:
        raise SafetyStop(f"invalid GitHub branch tip for {key}: {error}") from error
    try:
        result = subprocess.run(
            git + ["push", "origin", f"{updated}:refs/heads/{pr['headRefName']}"],
            env=github_app_push.push_environment(checkout, repo),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        raise SafetyStop(f"App push of upstream CI merge for {key}: {error}") from error
    if result.returncode:
        raise SafetyStop(
            f"App push of upstream CI merge for {key}: {result.stderr.strip()}"
        )
    entry["upstream_ci_refresh"] = {
        "previous_head": head,
        "head": updated,
        "base": base,
        "workflows": sorted(fixes),
    }
    detail = (
        f"{', '.join(sorted(fixes))} passed on {base}"
        if fixes
        else f"merged {branch} at {base}"
    )
    print(f"CI REFRESH {key} {head} -> {updated}: {detail}", flush=True)
    return True


def failed_ci_feedback(gh, repo, pr):
    from backend.shared.queue_audit import QueueAudit

    checks = []
    for check in failed_ci_checks(pr)[:5]:
        name = str(check.get("name") or check.get("context") or "Unnamed check")
        report = {
            "name": name[:160],
            "result": check.get("conclusion") or check.get("state"),
        }
        link = check.get("detailsUrl")
        match = re.fullmatch(
            rf"https://github\.com/{re.escape(repo)}/actions/runs/\d+/job/(\d+)",
            str(link),
        )
        if match:
            report["job_url"] = link
            try:
                logs = checked_command(
                    gh
                    + [
                        "api",
                        "--allow-escape-sequences",
                        f"repos/{repo}/actions/jobs/{match[1]}/logs",
                    ],
                    f"fetch GitHub Actions job {match[1]} log",
                )
            except SafetyStop as error:
                report["log_fetch_error"] = QueueAudit.redact(
                    ANSI_ESCAPE.sub("", str(error))
                )[:500]
            else:
                failures = re.findall(
                    r"\bFAILED ([\w./-]+::[\w:.-]+)(?: - (\w+(?:Error|Exception)))?",
                    ANSI_ESCAPE.sub("", logs),
                )
                report["failed_tests"] = [
                    ": ".join(filter(None, pair))[:240]
                    for pair in list(dict.fromkeys(failures))[:5]
                ]
        checks.append(report)
    return checks


def head_ci(pr):
    if failed_ci_checks(pr):
        return "failed"
    results = [
        check.get("conclusion")
        if check.get("status") == "COMPLETED"
        else check.get("state")
        for check in pr["statusCheckRollup"]
    ]
    if "SUCCESS" in results and all(
        result in ("SUCCESS", "SKIPPED", "NEUTRAL") for result in results
    ):
        return "green"
    return "pending"


def remove_merged_worktree(checkout, worktree, pr):
    checkout, worktree = Path(checkout).resolve(), Path(worktree).resolve()
    branch = pr["headRefName"]
    git = ["git", "-C", str(checkout)]
    refs = checked_command(
        git + ["for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}"],
        f"inspect local branch {branch}",
    ).splitlines()
    if len(refs) > 1:
        raise SafetyStop(f"refusing to delete {branch}: ambiguous local branch tip")
    tip = refs[0] if refs else None
    head = pr["headRefOid"]
    if tip and tip != head:
        operation = f"check ancestry of {branch} against merged PR head"
        try:
            ancestry = subprocess.run(
                git + ["merge-base", "--is-ancestor", tip, head],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise SafetyStop(f"{operation}: {error}") from error
        if ancestry.returncode == 1:
            raise SafetyStop(
                f"refusing to delete {branch}: local tip is not an ancestor of merged PR head"
            )
        if ancestry.returncode:
            raise SafetyStop(
                f"{operation} exited {ancestry.returncode}: {ancestry.stderr.strip()}"
            )
    listing = checked_command(
        git + ["worktree", "list", "--porcelain", "-z"],
        f"inspect registration for {worktree}",
    )
    if worktree == checkout or listing.startswith(f"worktree {worktree}\0"):
        raise SafetyStop(f"refusing to remove the main checkout {worktree}")
    if worktree.exists():
        matching = f"branch refs/heads/{branch}"
        fields = next(
            (
                item.split("\0")
                for item in listing.split("\0\0")
                if item.startswith(f"worktree {worktree}\0")
            ),
            (),
        )
        if not tip or matching not in fields or f"HEAD {tip}" not in fields:
            raise SafetyStop(
                f"refusing to remove {worktree}: not the merged issue worktree"
            )
        status = checked_command(
            [
                "git",
                "-C",
                str(worktree),
                "status",
                "--porcelain",
                "--untracked-files=all",
            ],
            f"inspect {worktree}",
        )
        if status:
            raise SafetyStop(f"refusing to remove dirty worktree {worktree}")
        checked_command(
            git + ["worktree", "remove", "--force", str(worktree)],
            f"remove merged worktree {worktree}",
        )
    if refs:
        checked_command(
            git + ["branch", "-D", "--", branch], f"delete merged branch {branch}"
        )


def require_failed_pr_head(config, job, url):
    pr = pr_head(config, job["issue"]["repo"], url)
    if pr["state"] != "OPEN":
        raise SafetyStop(f"retry requires an open PR {url}")
    if head_ci(pr) != "failed":
        raise SafetyStop(f"no failed CI on current PR head {pr['headRefOid']}: {url}")


def require_retryable(config, summary, job, *, automatic=False):
    if (
        type(summary.get("exit_code")) is not int
        or summary.get("halt_queue") is not False
        or summary.get("attempt_id") != job.get("attempt_id")
    ):
        raise SafetyStop(
            "retry requires a failed or interrupted run without a saved halt"
        )
    result = summary.get("result") or {}
    if (
        summary["exit_code"] == 0
        and result.get("status") == "NO_CHANGES_NEEDED"
        and awaits_human(result)
        and summary.get("reconciliation", {}).get("reconciled") is True
    ):
        return
    if automatic:
        if not summary["exit_code"] or not (
            result.get("status")
            in ("INTERRUPTED", "DEFERRED_PROVIDER", "RESUME_PROVIDER", "RUNNER_ERROR")
            or result.get("detail")
            == "BudgetStop: queue stop requested before dispatch"
            or summary.get("acknowledged_halt_reasons")
        ):
            raise SafetyStop("saved attempt requires an explicit retry")
    if summary["exit_code"] == 0:
        result = summary.get("result")
        url = result.get("submit_url") if isinstance(result, dict) else None
        if not isinstance(url, str) or not url:
            raise SafetyStop(
                "successful run has no submitted PR to check for failed CI"
            )
        require_failed_pr_head(config, job, url)


def saved_review_pending(directory, summary, job):
    result = summary.get("result") or {}
    if result.get("resume_review") is True:
        return True
    if result.get("status") == "INTERRUPTED":
        return job.get("resume_review") is True
    if not (
        result.get("status") == "BLOCKED"
        and summary.get("attempt_id") == job["attempt_id"]
    ):
        return False
    log = directory / f"audit-{job['attempt_id']}.jsonl"
    if not log.exists():
        return False
    with log.open() as handle:
        last = None
        for line in handle:
            last = json.loads(line)
    return (
        last is not None and last["type"] == "model" and last.get("phase") == "review"
    )


def coder_models(log):
    models = set()
    with log.open() as handle:
        for line in handle:
            row = json.loads(line)
            if row["type"] == "external_coder" and "model" in row:
                provider, model = row["model"]
                models.add((provider, model))
            if (
                row["type"] == "model"
                and row["model"] == "route:strong"
                and row.get("phase") != "review"
            ):
                models.update(
                    (attempt["provider"], attempt["model"])
                    for attempt in row["attempts"]
                    if attempt["http_status"] == 200 and attempt["reason"] == "success"
                )
    return models


def prior_coder_models(directory):
    return set().union(*(coder_models(log) for log in directory.glob("audit-*.jsonl")))


def stalled_models(directory, attempt_id):
    return sorted(coder_models(directory / f"audit-{attempt_id}.jsonl"))


def stall_reason(summary):
    result = summary.get("result", {})
    if result.get("status") not in {"HELD_ISSUE", "BLOCKED", "BLOCKED_DETERMINISTIC"}:
        return None
    reason = result.get("hold_reason") or result.get("detail") or ""
    if reason.startswith(
        (
            "10 consecutive turns without an edit, write, delete or run_check",
            "second exact repeated tool call:",
            "pipeline error: coder model-call budget exhausted",
            "RuntimeError: coder model-call budget exhausted",
            "Invalid coder completion: ",
        )
    ):
        return reason
    return None


def record_park(status, key, job, summary, reason):
    result = summary.get("result") or {}
    stop_class = "blocked"
    if summary.get("halt_queue") is False and summary.get("reconciliation", {}).get(
        "reconciled"
    ):
        if (
            stall_reason(summary)
            or result.get("status") in {"RUNNER_ERROR", "REVIEW_INVALID"}
            or factory_worktree_failure(reason)
            or reason.startswith(("FileNotFoundError:", "ModuleNotFoundError:"))
        ):
            stop_class = "factory_failure"
        elif reason.startswith(("OpenAIAPIError:", "pipeline error: OpenAIAPIError:")):
            stop_class = "model_failure"
    status.setdefault("skipped", {})[key] = {
        "reason": reason,
        "stop_class": stop_class,
        "revision": job.get("pipeline_revision"),
    }


def park_reason(park):
    return park["reason"] if isinstance(park, dict) else park


def record_issue_hold(status, key, job, summary):
    result = summary.get("result", {})
    stall = stall_reason(summary)
    if result.get("status") != "HELD_ISSUE" and not stall:
        return False
    reason = stall or result["hold_reason"]
    if (
        not summary["exit_code"]
        or not summary["reconciliation"]["reconciled"]
        or not reason
    ):
        raise SafetyStop(f"invalid issue hold: {key}")
    status.get("deferred", {}).pop(key, None)
    skipped = status.setdefault("skipped", {})
    if stall:
        retries = status.setdefault("stall_retries", {})
        first = retries.get(key)
        if not first or first["attempt_id"] == summary["attempt_id"]:
            if not first:
                retries[key] = {"attempt_id": summary["attempt_id"], "reason": reason}
            skipped.pop(key, None)
            if key not in status.setdefault("resume", []):
                status["resume"].append(key)
            if not first:
                print(f"ESCALATE {key}: {reason}", flush=True)
            return True
    record_park(status, key, job, summary, reason)
    return True


def record_provider_deferral(status, key, summary):
    result = summary.get("result", {})
    if result.get("status") != "DEFERRED_PROVIDER":
        return False
    deadline = result["retry_at"]
    if (
        not summary["exit_code"]
        or not summary["reconciliation"]["reconciled"]
        or type(deadline) not in (int, float)
        or not math.isfinite(deadline)
        or deadline <= 0
    ):
        raise SafetyStop(f"invalid provider deferral: {key}")
    status.setdefault("deferred", {})[key] = deadline
    return True


def queue_retry(status_path, status, key, recovery, cap, *, resume=False):
    spent = recovery.get("cost_usd")
    if type(spent) not in (int, float) or not math.isfinite(spent) or spent < 0:
        raise SafetyStop("retry requires known nonnegative prior spend")
    if spent >= cap:
        raise BudgetStop(
            f"issue budget exhausted; retry refused: ${spent:.8f} / ${cap:.2f}"
        )
    status["completed"] = [item for item in status["completed"] if item != key]
    status.get("skipped", {}).pop(key, None)
    if resume:
        if key not in status.setdefault("resume", []):
            status["resume"].append(key)
    else:
        status["retry"] = key
    status["done"] = False
    write_json(status_path, status)
    print(f"REQUEUED {key} prior_spend_usd={spent:.8f}")


def record_interruption(directory, job, recovery):
    summary = {
        "attempt_id": job["attempt_id"],
        "repo": job["issue"]["repo"],
        "issue": job["issue"]["number"],
        "tier": job.get("model_tier"),
        "exit_code": -signal.SIGTERM,
        "halt_queue": False,
        "halt_reasons": [],
        "reconciliation": recovery,
        "result": {"status": "INTERRUPTED", "detail": "worker stopped with SIGTERM"},
    }
    write_json(directory / "summary.json", summary)
    sync_to_canonical_ledger(directory, summary)
    return summary


def supervise(config_path, *, clear_halt=False, only_issue=None, retry=False):
    """Run standing discovery, or a bounded pass for one issue."""
    config = read_json(config_path)
    if only_issue is not None:
        only = only_issue_keys([only_issue])
    else:
        only = (
            only_issue_keys(config["only_issues"]) if "only_issues" in config else None
        )
    return _supervise(config_path, clear_halt=clear_halt, only=only, retry=retry)


@contextmanager
def supervisor_lock(root, status_path):
    with (root / "queue.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("supervisor already running") from None
        try:
            yield
        except Exception as error:
            halt_queue(root, status_path, None, f"{type(error).__name__}: {error}")
            raise


def halt_queue(root, status_path, status, reason):
    (root / "STOP").touch(mode=0o600)
    if status is None:
        status = read_json(status_path) if status_path.exists() else {}
    status.update(halted=True, reason=reason)
    write_json(status_path, status)


PR_RECONCILE_INTERVAL_SECONDS = 30


def review_retry_at(deadline):
    minimum = time.time() + PR_RECONCILE_INTERVAL_SECONDS
    if type(deadline) in (int, float) and math.isfinite(deadline):
        return max(minimum, deadline)
    return minimum


@contextmanager
def draining_workers():
    workers = set()
    try:
        yield workers
    finally:
        for process in workers:
            process.wait()


def completed_workers(batch, reconcile):
    pending = list(batch)
    reconcile_at = time.monotonic() + PR_RECONCILE_INTERVAL_SECONDS
    while pending:
        for worker in pending[:]:
            if worker[-1].poll() is not None:
                pending.remove(worker)
                yield worker
        if not pending:
            break
        if time.monotonic() >= reconcile_at:
            reconcile()
            reconcile_at = time.monotonic() + PR_RECONCILE_INTERVAL_SECONDS
        time.sleep(min(1, max(0, reconcile_at - time.monotonic())))


def factory_revision(checkout):
    return checked_command(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        "identify deployed pipeline revision",
    ).strip()


def check_openai_tripwire(config, root, status_path, status):
    if not config.get("openai_daily_tripwire"):
        return False
    import httpx
    from backend.shared import twt_transport

    env = config["environment"]
    url = env["TWT_BASE_URL"].rstrip("/") + "/spend/openai"
    with httpx.Client(
        **twt_transport.client_kwargs(uds=env.get("TWT_UDS")), timeout=10
    ) as client:
        response = client.get(url)
        response.raise_for_status()
        report = response.json()
    expected = config["openai_daily_cap_usd"]
    if report.get("cap_usd") != expected:
        reason = (
            f"OpenAI daily cap mismatch: queue expects ${expected:.2f}, "
            f"gateway reported {report.get('cap_usd')!r}"
        )
        status["openai_daily_blocker"] = report
        halt_queue(root, status_path, status, reason)
        print(f"BLOCKED: {reason}", flush=True)
        return True
    if report["blocked"] is False:
        return False
    traces = {row["trace_id"]: row for row in report["traces"]}
    runs = {}
    for journal in root.glob("*/state/receipts/*.jsonl"):
        try:
            for line in journal.read_text().splitlines():
                if not line:
                    continue
                row = json.loads(line)
                if trace := traces.get(row["trace_id"]):
                    trace.update(
                        issue_directory=journal.parents[2].name, run_id=row["run_id"]
                    )
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Tripwire attribution failed for {journal}: {error}", flush=True)
    for trace in traces.values():
        key = (trace.get("issue_directory"), trace.get("run_id"))
        total = runs.setdefault(
            key,
            dict(issue_directory=key[0], run_id=key[1], cost_usd=0.0, trace_count=0),
        )
        total["trace_count"] += 1
        if trace["cost_usd"] is None or total["cost_usd"] is None:
            total["cost_usd"] = None
        else:
            total["cost_usd"] += trace["cost_usd"]
    report["runs"] = list(runs.values())
    status["openai_daily_blocker"] = report
    reason = (
        f"OpenAI daily spend tripwire: ${expected:.2f} cap for "
        f"{report['day']} America/Los_Angeles; "
        "see openai_daily_blocker for the per-run split"
    )
    halt_queue(
        root,
        status_path,
        status,
        reason,
    )
    print(f"BLOCKED: {reason}", flush=True)
    return True


def _supervise(config_path, *, clear_halt=False, only=None, retry=False):
    config = read_json(config_path)
    checked_cap(config["cap_usd"])
    for key in config.get("issue_harnesses", {}):
        issue_cap(config, key)
    max_workers = config.get("max_issue_workers", 1)
    if type(max_workers) is not int or not 1 <= max_workers <= 3:
        raise ValueError("max_issue_workers must be 1, 2, or 3")
    root = Path(config["state_dir"]).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_root = Path(config["runtime_state_dir"])
    if not runtime_root.is_absolute():
        raise ValueError("runtime_state_dir must be absolute")
    pipeline_checkout = Path(config["pipeline_checkout"])
    if not pipeline_checkout.is_absolute():
        raise ValueError("pipeline_checkout must be absolute")
    revision = factory_revision(pipeline_checkout)
    source = Path(__file__).read_text()
    status_path = root / "status.json"
    with (
        supervisor_lock(root, status_path),
        draining_workers() as workers,
        ExitStack() as stack,
    ):
        # queue_status reads this to tell a live supervisor from a --retry
        # holding the same lock while the service is stopped.
        (root / "supervisor.pid").write_text(str(os.getpid()))
        status = read_json(status_path) if status_path.exists() else {"completed": []}
        claims = tuple(active_claims(status))
        if only is not None and (outside := set(claims) - only):
            print(
                f"only_issues excludes claimed issues: {', '.join(sorted(outside))}",
                file=sys.stderr,
            )
            return 2
        reconcile_completed(config, root, status)
        write_json(status_path, status)
        ledger = QueueLedger(config, status, status_path)
        stack.enter_context(ledger.dispatch_reviews())
        ledger.boundary()
        retry_key = next(iter(only)) if retry else None
        if retry_key and status.get("retry"):
            raise SafetyStop("resolve the pending retry before retrying")
        if retry_key:
            repo, number = retry_key.rsplit("#", 1)
            fresh = issue_view(config, retry_key, "state,labels")
            if fresh["state"] == "CLOSED" and retry_key not in claims:
                drop_closed_issue(config, root, status, retry_key)
                write_json(status_path, status)
                return 0
            labels = {label["name"] for label in fresh["labels"]}
            if fresh["state"] != "OPEN" or not eligible_ledger_issue(
                config, repo, int(number), labels
            ):
                raise SafetyStop(
                    f"retry requires an eligible open ledger issue: {retry_key}"
                )
        for current in claims or ((retry_key,) if retry_key else ()):
            claimed = current in claims
            try:
                only_issue_keys([current])
                repo, number = current.rsplit("#", 1)
                issue = {"repo": repo, "number": int(number)}
                name = repo.replace("/", "_") + "-" + str(issue["number"])
                directory = root / name
                job = read_json(directory / "job.json")
                saved = job["issue"]
                try:
                    recovery = reconcile_job(
                        config, source, directory, runtime_root / name
                    )
                finally:
                    audit_failures(config)
                summary_path = directory / "summary.json"
                summary = read_json(summary_path) if summary_path.exists() else {}
                if summary.get("attempt_id") != job.get("attempt_id"):
                    summary = {}
                if (
                    claimed
                    and not summary
                    and clear_halt
                    and (root / "STOP").exists()
                    and status.get("reason")
                    in (
                        "worker exit disagrees with its summary",
                        "worker exited without verifiable cost/reconciliation",
                    )
                ):
                    summary = record_interruption(directory, job, recovery)
                resume_saved_direct = (
                    claimed
                    and job.get("harness")
                    and recovery.get("direct_response_ids")
                    and not summary.get("result", {}).get("submit_url")
                    and summary.get("halt_reasons")
                    in (
                        [
                            "SafetyStop: receipt ownership does not match the issue ledger exactly"
                        ],
                        ["'twt_trace_ids'"],
                    )
                    and recovery["cost_usd"] < issue_cap(config, current)
                )
                if (
                    summary.get("halt_queue")
                    and clear_halt
                    and (retry or resume_saved_direct)
                ):
                    summary.update(
                        halt_queue=False,
                        acknowledged_halt_reasons=summary.get("halt_reasons", []),
                        halt_reasons=[],
                        halt_acknowledged_at=time.time(),
                    )
                    write_json(summary_path, summary)
                    if resume_saved_direct and current not in status.setdefault(
                        "resume", []
                    ):
                        status["resume"].append(current)
                update_claim(status, current)
                status["last_recovery"] = recovery
                with issue_safety(status, status_path, current):
                    if (saved["repo"], saved["number"]) != (repo, issue["number"]):
                        raise SafetyStop("current issue differs from saved job")
                    if drop_if_closed(config, root, status, current):
                        write_json(status_path, status)
                        continue
                    if summary.get("halt_queue"):
                        raise SafetyStop(
                            "; ".join(summary.get("halt_reasons") or [])
                            or "saved worker stopped"
                        )
                    if (
                        summary.get("attempt_id") == job.get("attempt_id")
                        and summary.get("exit_code") == 0
                        and current not in status["completed"]
                    ):
                        if ledger.complete_issue(config, root, current, summary):
                            status["completed"].append(current)
                    if not (directory / "job.json").exists():
                        write_json(status_path, status)
                        continue
                    if retry:
                        require_retryable(config, summary, job)
                    if (
                        record_issue_hold(status, current, job, summary)
                        or record_provider_deferral(status, current, summary)
                        or summary.get("result", {}).get("status") == "INTERRUPTED"
                    ):
                        status["last"] = summary
                    write_json(status_path, status)
                    if current in status["completed"] and awaits_human(
                        summary["result"]
                    ):
                        finish_clarification(status, current, summary)
                        write_json(status_path, status)
            except IssueReceiptStop as error:
                if retry:
                    raise
                defer_receipts(status, status_path, current, str(error), resume=True)
            except Exception as error:
                halt_queue(
                    root, status_path, status, f"startup reconciliation: {error}"
                )
                return 2
        if status.get("halted") and not clear_halt:
            raise SafetyStop(
                "queue is halted; inspect status before an explicit recovery"
            )
        if clear_halt:
            status.update(halted=False, reason=None, halt_acknowledged_at=time.time())
            if retry:
                try:
                    queue_retry(
                        status_path,
                        status,
                        current,
                        recovery,
                        issue_cap(config, current),
                    )
                except BudgetStop as error:
                    write_json(status_path, status)
                    print(str(error), file=sys.stderr)
                    return 2
            (root / "STOP").unlink(missing_ok=True)
            write_json(status_path, status)
        stopping = []

        def stop(_number, _frame):
            stopping.append(True)
            (root / "STOP").touch(mode=0o600)

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        if not (root / "STOP").exists() and check_openai_tripwire(
            config, root, status_path, status
        ):
            return 2
        run_verify_canaries(config, root, status, status_path, revision, source)
        if not stopping and not (root / "STOP").exists():
            reconcile_factory_clarifications(
                config, root, status, status_path, only, revision
            )
        is_standing = (
            bool(
                config.get("standing", False)
                or (
                    "idle_poll_seconds" in config
                    and config.get("idle_poll_seconds", 0) > 0
                )
            )
            and only is None
        )
        idle_delay = config.get("idle_poll_seconds", 60)
        merge_deadline = None

        while True:
            if stopping or (root / "STOP").exists():
                status.update(stopped=True, current=None)
                write_json(status_path, status)
                return 0
            if check_openai_tripwire(config, root, status_path, status):
                return 2
            if factory_revision(pipeline_checkout) != revision:
                print(
                    "FACTORY REVISION changed; restarting at a drained boundary",
                    flush=True,
                )
                return RELOAD_FACTORY_REVISION
            try:
                retry_receipts(
                    config,
                    root,
                    runtime_root,
                    status,
                    status_path,
                    ledger,
                    source,
                    only,
                )
                waiting = ledger.reconcile_prs(config, only)
                if stopping or (root / "STOP").exists():
                    continue
                if only is not None and waiting:
                    if ledger.pending_review:
                        merge_deadline = None
                        time.sleep(1)
                        continue
                    if merge_deadline is None:
                        merge_deadline = time.monotonic() + 300
                        print(
                            "Waiting for current-head CI and a clean merge state",
                            flush=True,
                        )
                    if time.monotonic() >= merge_deadline:
                        print(
                            "Timed out waiting for authoritative current-head CI and a clean merge state",
                            file=sys.stderr,
                        )
                        return 2
                    time.sleep(
                        max(1, min(idle_delay, merge_deadline - time.monotonic()))
                    )
                    continue
            except SafetyStop as error:
                status.update(halted=True, reason=str(error))
                write_json(status_path, status)
                raise
            ci_repairs = {
                key: repair
                for key, entry in status.get("ledger_open_prs", {}).items()
                if (repair := entry.get("ci_repair"))
                and repair["head"] == entry.get("failed_head")
                and not entry.get("needs_clarification")
            }
            pending_ci = {
                key
                for key, repair in ci_repairs.items()
                if not repair.get("dispatched")
            }
            awaiting_clarification = {
                key
                for key, entry in status.get("ledger_open_prs", {}).items()
                if entry.get("needs_clarification")
            }
            issues = discover_ledger_issues(
                config, (set(status["completed"]) - pending_ci) | awaiting_clarification
            )
            reconcile_parked(
                config,
                root,
                status,
                status_path,
                {f"{issue['repo']}#{issue['number']}" for issue in issues},
                only,
                revision,
            )
            issues.sort(
                key=lambda issue: (
                    (key := f"{issue['repo']}#{issue['number']}")
                    != status.get("retry"),
                    key not in config.get("issue_harnesses", {}),
                ),
            )
            if only is not None:
                issues = [i for i in issues if f"{i['repo']}#{i['number']}" in only]
                print("ONLY " + ", ".join(sorted(only)), flush=True)
                found = {f"{i['repo']}#{i['number']}" for i in issues}
                for key in sorted(only - found):
                    print(
                        f"ONLY {key} not eligible in ledger discovery: nothing to run",
                        flush=True,
                    )
            deferred = status.setdefault("deferred", {})
            eligible_at = time.time()
            pending = []
            for issue in issues:
                key = f"{issue['repo']}#{issue['number']}"
                if key in status.get("receipt_retries", {}):
                    continue
                if key == status.get("reviewing_pr"):
                    continue
                entry = status.get("ledger_open_prs", {}).get(key, {})
                if (
                    entry.get("review_retry_at", 0) > eligible_at
                    and key not in pending_ci
                    and key != status.get("retry")
                ):
                    continue
                if (
                    key in status["completed"] and key not in pending_ci
                ) or deferred.get(key, 0) > eligible_at:
                    continue
                if (
                    key not in status.get("skipped", {})
                    or key == status.get("retry")
                    or key in status.get("resume", [])
                    or key in deferred
                    or key in pending_ci
                ):
                    pending.append(issue)
            if not pending and only is not None:
                key = next(iter(only))
                if key in status.get("skipped", {}):
                    print(
                        f"HOLD {key}: {park_reason(status['skipped'][key])}", flush=True
                    )
            batch = []
            batch_repos = set()
            remaining_pending = False
            for issue in pending:
                if stopping or (root / "STOP").exists():
                    break
                if len(batch) >= max_workers or issue["repo"] in batch_repos:
                    remaining_pending = True
                    continue
                key = f"{issue['repo']}#{issue['number']}"
                with issue_safety(status, status_path, key):
                    resume = key in status.get("resume", []) or key in deferred
                    if status.get("retry") == key and key in status.get("skipped", {}):
                        # --retry unparks a saved failure, not an operator hold.
                        status["skipped"].pop(key, None)
                        write_json(status_path, status)
                    if issue["repo"] not in config["repo_paths"]:
                        raise ValueError("no configured checkout for " + issue["repo"])
                    try:
                        fresh = issue_view(
                            config, key, "state,labels,title,body,comments"
                        )
                        state = fresh["state"]
                        labels = {
                            label.get("name") if isinstance(label, dict) else label
                            for label in fresh.get("labels") or []
                        }
                    except (
                        SafetyStop,
                        ValueError,
                        KeyError,
                    ) as e:
                        print(f"SKIP {key} refresh failed: {e}", flush=True)
                        continue
                    if state == "CLOSED":
                        drop_closed_issue(config, root, status, key)
                        write_json(status_path, status)
                        continue
                    if state != "OPEN":
                        raise SafetyStop(
                            f"unknown GitHub issue state for {key}: {state}"
                        )
                    if "ledger-intake" not in labels:
                        print(f"SKIP {key} not a ledger-intake issue", flush=True)
                        continue
                    if "needs-info" in labels:
                        print(f"SKIP {key} awaiting clarification", flush=True)
                        continue
                    if "hold" in labels or configured_hold(
                        config, issue["repo"], issue["number"]
                    ):
                        print(f"SKIP {key} operator hold", flush=True)
                        continue
                    if factory_verify_block(status, key, revision):
                        write_json(status_path, status)
                        continue
                    resume = key in status.get("resume", []) or key in deferred
                    try:
                        comments = issue_comments(config, key, fresh)
                    except (SafetyStop, OSError, ValueError, KeyError) as e:
                        print(f"SKIP {key} comments refresh failed: {e}", flush=True)
                        continue
                    pr_review = (
                        status.get("ledger_open_prs", {}).get(key, {}).get("review", {})
                    )
                    review_feedback = pr_review.get("verdict", {}).get("unmet")
                    ci_repair = ci_repairs.get(key)
                    ci_feedback = None
                    retry_ci = status.get("retry") == key and ci_repair is not None
                    name = issue["repo"].replace("/", "_") + "-" + str(issue["number"])
                    directory = root / name
                    resume_review = False
                    if (directory / "job.json").exists():
                        previous_job = read_json(directory / "job.json")
                        summary_path = directory / "summary.json"
                        summary = (
                            read_json(summary_path) if summary_path.exists() else {}
                        )
                        if ci_repair and (
                            key in pending_ci
                            or retry_ci
                            or (previous_job.get("ci_feedback") or {}).get("head")
                            == ci_repair["head"]
                        ):
                            url = status["ledger_open_prs"][key]["pr"]
                            view = pr_head(config, issue["repo"], url)
                            if (
                                view["state"] != "OPEN"
                                or view["headRefOid"] != ci_repair["head"]
                                or head_ci(view) != "failed"
                            ):
                                continue
                            if retry_ci:
                                ci_repair["checks"] = failed_ci_feedback(
                                    ledger.gh, issue["repo"], view
                                )
                            ci_feedback = {
                                "pr": url,
                                "head": ci_repair["head"],
                                "checks": ci_repair["checks"],
                            }
                            if refreshed_head := ci_repair.get("upstream_refresh_head"):
                                ci_feedback["upstream_refresh_head"] = refreshed_head
                        resume_review = (
                            not ci_feedback
                            and (
                                not review_feedback
                                or review_feedback
                                == previous_job.get("review_feedback")
                            )
                            and saved_review_pending(directory, summary, previous_job)
                        )
                        saved = previous_job["issue"]
                        if (saved["repo"], saved["number"]) != (
                            issue["repo"],
                            issue["number"],
                        ):
                            raise SafetyStop("issue differs from saved job")
                        if status.get("retry") != key:
                            try:
                                if not (
                                    resume
                                    and review_feedback
                                    and not ci_feedback
                                    and summary.get("exit_code") == 0
                                ):
                                    require_retryable(
                                        config,
                                        summary,
                                        previous_job,
                                        automatic=not (resume or key in pending_ci),
                                    )
                            except SafetyStop as error:
                                if resume:
                                    raise
                                result = summary.get("result") or {}
                                reason = (
                                    result.get("hold_reason")
                                    or result.get("detail")
                                    or "; ".join(summary.get("halt_reasons") or [])
                                    or str(error)
                                )
                                record_park(status, key, previous_job, summary, reason)
                                write_json(status_path, status)
                                print(f"HOLD {key}: {reason}", flush=True)
                                continue
                            if not resume and record_provider_deferral(
                                status, key, summary
                            ):
                                if deferred[key] > time.time():
                                    write_json(status_path, status)
                                    print(
                                        f"DEFERRED {key} retry_at={deferred[key]}",
                                        flush=True,
                                    )
                                    continue
                            reconcile_job(
                                config, source, directory, runtime_root / name
                            )
                            resume = True
                            print(f"RESUME {key}: saved job reconciled", flush=True)
                    if stopping or (root / "STOP").exists():
                        break
                    directory.mkdir(mode=0o700, exist_ok=True)
                    runtime_directory = runtime_root / name
                    tier = "strong"
                    tier_reason = (
                        "current-head CI repair" if ci_feedback else "coding route"
                    )
                    stall = status.get("stall_retries", {}).get(key, {})
                    previous = status.get("attempts", {}).get(key, [])
                    retry_stall = bool(
                        stall
                        and not stall.get("retry_attempt_id")
                        and (
                            not previous
                            or previous[-1]["attempt_id"] == stall["attempt_id"]
                        )
                    )
                    branch_ci = default_branch_ci(ledger.gh, issue["repo"])
                    saved_pr = status.get("ledger_open_prs", {}).get(key)
                    pr_ci = (
                        saved_pr_ci(config, issue["repo"], saved_pr["pr"], branch_ci)
                        if saved_pr
                        else None
                    )
                    if stopping or (root / "STOP").exists():
                        break
                    if check_openai_tripwire(config, root, status_path, status):
                        break
                    claimed_at = time.time()
                    job = {
                        "attempt_id": uuid.uuid4().hex,
                        "claimed_at": claimed_at,
                        "issue": {
                            "repo": issue["repo"],
                            "number": issue["number"],
                            "title": fresh["title"],
                            "body": fresh.get("body") or "",
                            "comments": comments,
                        },
                        "cap_usd": issue_cap(config, key),
                        "harness": config.get("issue_harnesses", {}).get(key),
                        "checkout": config["repo_paths"][issue["repo"]],
                        "pipeline_checkout": config["pipeline_checkout"],
                        "pipeline_revision": revision,
                        "integration_commands": config.get(
                            "repo_integration_commands", {}
                        ).get(issue["repo"], []),
                        "setup_commands": config.get("repo_setup_commands", {}).get(
                            issue["repo"], []
                        ),
                        "setup_timeout_s": config.get("repo_setup_timeout_s", {}).get(
                            issue["repo"]
                        ),
                        "submit_config": config.get("repo_submit_config", {}).get(
                            issue["repo"], {}
                        ),
                        "environment": repo_environment(config, issue["repo"]),
                        "model_tier": tier,
                        "tier_reason": tier_reason,
                        "stall_reason": stall.get("reason") if retry_stall else None,
                        "review_feedback": review_feedback,
                        "ci_feedback": ci_feedback,
                        "default_branch_ci": branch_ci,
                        "saved_pr_ci": pr_ci,
                        "resume_review": resume_review,
                        "reviewed_head": pr_review.get("head")
                        if review_feedback
                        else None,
                        "stalled_models": stalled_models(directory, stall["attempt_id"])
                        if retry_stall
                        else [],
                    }
                    write_json(directory / "job.json", job)
                    if ci_feedback and (key in pending_ci or retry_ci):
                        ci_repair["dispatched"] = job["attempt_id"]
                        if key in status["completed"]:
                            status["completed"].remove(key)
                    if retry_stall:
                        stall["retry_attempt_id"] = job["attempt_id"]
                    update_claim(status, key, claimed_at)
                    if status.get("retry") == key:
                        status.pop("retry")
                    if key in status.get("resume", []):
                        status["resume"].remove(key)
                    if resume:
                        status.get("skipped", {}).pop(key, None)
                    write_json(status_path, status)
                    ledger.claim(key)
                    print(f"START {key} tier={tier} reason={tier_reason}", flush=True)
                    with (directory / "run.log").open("a") as log:
                        process = subprocess.Popen(
                            worker_command(config, "--worker", runtime_directory),
                            stdin=subprocess.PIPE,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            text=True,
                        )
                        workers.add(process)
                        with process.stdin:
                            process.stdin.write(source)
                    batch_repos.add(issue["repo"])
                    batch.append((key, directory, runtime_directory, job, process))
            pause_after_batch = False

            def reconcile_during_batch():
                if not (root / "STOP").exists() and not check_openai_tripwire(
                    config, root, status_path, status
                ):
                    ledger.reconcile_prs(config, only)

            for key, directory, runtime_directory, job, process in completed_workers(
                batch, reconcile_during_batch
            ):
                workers.remove(process)
                audit_failures(config)
                if process.returncode == -signal.SIGTERM:
                    try:
                        recovery = reconcile_job(
                            config, source, directory, runtime_directory
                        )
                    except IssueReceiptStop as error:
                        defer_receipts(
                            status, status_path, key, str(error), resume=True
                        )
                        continue
                    summary = record_interruption(directory, job, recovery)
                    update_claim(status, key)
                    status.update(last=summary, stopped=True)
                    write_json(status_path, status)
                    with issue_safety(status, status_path, key):
                        if drop_if_closed(config, root, status, key):
                            write_json(status_path, status)
                            continue
                    ledger.result(key, summary)
                    continue
                summary_path = directory / "summary.json"
                if not summary_path.exists():
                    halt_queue(
                        root,
                        status_path,
                        status,
                        "worker exited without verifiable cost/reconciliation",
                    )
                    ledger.result(key, None)
                    return 2
                summary = read_json(summary_path)
                if (
                    process.returncode != summary.get("exit_code")
                    or summary.get("attempt_id") != job["attempt_id"]
                ):
                    halt_queue(
                        root,
                        status_path,
                        status,
                        "worker exit disagrees with its summary",
                    )
                    ledger.result(key, None)
                    return 2
                reconciliation = summary["reconciliation"]
                receipt_stop = summary.get("receipt_stop") or (
                    reconciliation.get("error")
                    if reconciliation.get("issue_receipt_stop") is True
                    else None
                )
                if receipt_stop and not summary["halt_queue"]:
                    defer_receipts(status, status_path, key, receipt_stop, resume=True)
                    continue
                if summary["halt_queue"] or not reconciliation["reconciled"]:
                    halt_queue(
                        root,
                        status_path,
                        status,
                        summary.get("halt_reasons")
                        or summary["reconciliation"].get("error")
                        or "worker reconciliation failed",
                    )
                    ledger.result(
                        key, summary if is_spend_cap(summary["result"]) else None
                    )
                    return 2
                update_claim(status, key)
                with issue_safety(status, status_path, key):
                    if drop_if_closed(config, root, status, key):
                        write_json(status_path, status)
                        continue
                    completion_failed = summary[
                        "exit_code"
                    ] == 0 and not ledger.complete_issue(config, root, key, summary)
                    status["last"] = summary
                    if summary["exit_code"] == 0 and not completion_failed:
                        status["completed"].append(key)
                    status.setdefault("attempts", {}).setdefault(key, []).append(
                        {
                            "attempt_id": job["attempt_id"],
                            "tier": job["model_tier"],
                            "reason": job["tier_reason"],
                            "status": summary["result"].get("status"),
                            "exit_code": summary["exit_code"],
                        }
                    )
                    was_held = record_issue_hold(status, key, job, summary)
                    was_deferred = record_provider_deferral(status, key, summary)
                    if not was_deferred:
                        deferred.pop(key, None)
                    write_json(status_path, status)
                    if completion_failed:
                        continue
                    if summary["exit_code"] == 0 and awaits_human(summary["result"]):
                        finish_clarification(status, key, summary)
                        write_json(status_path, status)
                    if was_held and key in status.get("skipped", {}):
                        print(
                            f"HOLD {key}: {park_reason(status['skipped'][key])}",
                            flush=True,
                        )
                    elif was_deferred:
                        retry_at = datetime.datetime.fromtimestamp(
                            deferred[key], datetime.UTC
                        ).isoformat()
                        print(f"DEFERRED {key} retry_at={retry_at}", flush=True)
                    elif summary["result"].get("status") == "RESUME_PROVIDER":
                        print(
                            f"RESUME_PENDING {key}: healthy candidate remains",
                            flush=True,
                        )
                    elif summary["result"].get("status") == "INTERRUPTED":
                        print(f"STOPPED {key}: pending on restart", flush=True)
                    elif not was_held:
                        print(
                            "FINISH "
                            + key
                            + " "
                            + summary["result"].get("status", "UNKNOWN"),
                            flush=True,
                        )
                    summary["run_id"] = ledger.run_id
                    write_json(summary_path, summary)
                    ledger.result(key, summary)
                    if (
                        only is None
                        and not (was_deferred or was_held)
                        and summary["result"].get("status") != "RESUME_PROVIDER"
                    ):
                        pause_after_batch = True
            if stopping or (root / "STOP").exists():
                continue
            if pause_after_batch:
                time.sleep(config.get("inter_issue_delay_seconds", 60))
            if not is_standing:
                if remaining_pending:
                    continue
                if ledger.pending_review:
                    time.sleep(1)
                    continue
                if only is not None and any(
                    key in status.get("ledger_open_prs", {}) for key in only
                ):
                    continue
                status.update(done=True, current=None)
                write_json(status_path, status)
                return 0
            if not batch:
                print(
                    f"IDLE: nothing dispatched; sleeping {idle_delay}s...", flush=True
                )
                wake_at = time.monotonic() + idle_delay
                while (remaining := wake_at - time.monotonic()) > 0:
                    if (
                        stopping
                        or (root / "STOP").exists()
                        or (ledger.pending_review and ledger.pending_review[1].done())
                    ):
                        break
                    time.sleep(min(1, remaining))
    return 0


STALL_SECONDS = 1800


def supervisor_alive(root):
    """True when supervisor.pid names a live supervisor process."""
    try:
        os.kill(int((root / "supervisor.pid").read_text().strip()), 0)
    except (OSError, ValueError):
        return False
    return True


LEDGER_STAMP_STALE_SECONDS = 20 * 60


def ledger_stamp_warning(config, now=None):
    """Return a " | LEDGER-STAMP ..." suffix when the stamp daemon's heartbeat is missing or old
    (config key `ledger_stamp_heartbeat`), else "". Without fresh stamps the
    ledger gate may reject otherwise eligible issues (#1705)."""
    path = config.get("ledger_stamp_heartbeat")
    if not path:
        return ""
    try:
        age = (now or time.time()) - Path(path).stat().st_mtime
    except OSError:
        return " | LEDGER-STAMP DOWN no heartbeat. Next action: docker compose logs ledger-stamp"
    limit = config.get("ledger_stamp_stale_seconds", LEDGER_STAMP_STALE_SECONDS)
    if age > limit:
        return f" | LEDGER-STAMP STALE last good pass {int(age)}s ago. Next action: docker compose logs ledger-stamp"
    return ""


def queue_status(config, now=None):
    """Name the runner state and the operator's next action, plus a stamp-daemon warning."""
    path = Path(config["state_dir"]) / "status.json"
    status = read_json(path) if path.exists() else {}
    canary = status.get("verify_canary", {})
    output = _queue_state(config, now) + ledger_stamp_warning(config, now)
    if canary.get("running"):
        output += " | VERIFY CANARY running"
    for repo, result in canary.get("repos", {}).items():
        if result["broken"]:
            output += f"\nVERIFY CANARY BROKEN {repo}: {', '.join(result['broken'])}"
    if blocked := status.get("factory_verify_blocked"):
        output += f"\nFACTORY BLOCKED: {', '.join(sorted(blocked))}"
    return output


def _queue_state(config, now=None):
    root = Path(config["state_dir"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    status_path = root / "status.json"
    status = read_json(status_path) if status_path.exists() else {}
    if status.get("halted"):
        return (
            f"HALTED {status.get('reason') or 'operator clearance required'}. "
            "Next action: inspect and reconcile first, then restart with --clear-halt"
        )
    if (root / "STOP").exists():
        return (
            "STOPPED STOP marker present. "
            "Next action: Inspect before explicit recovery; restart alone stays stopped"
        )
    # The supervisor holds queue.lock for its whole run, so a free lock means
    # the heartbeat is missing. --retry takes the same lock while the service
    # is stopped, so a held lock only means busy unless supervisor.pid names
    # a live supervisor.
    with (root / "queue.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not supervisor_alive(root):
                return "BUSY queue.lock held by a non-supervisor process (e.g. --retry). Next action: wait for it to finish"
        else:
            return "DOWN runner heartbeat missing. Next action: Restart Service"
    active = active_claims(status)
    reviewing = status.get("reviewing_pr")
    if not active:
        if reviewing:
            return f"REVIEWING {reviewing}. Next action: Await exact-head review"
        return "IDLE nothing claimed. Next action: Ready"
    for key, started_at in active.items():
        repo, number = key.rsplit("#", 1)
        log = root / (repo.replace("/", "_") + "-" + number) / "run.log"
        activity = max(started_at, log.stat().st_mtime) if log.exists() else started_at
        quiet = (now or time.time()) - activity
        if quiet > config.get("stall_seconds", STALL_SECONDS):
            return f"STALLED {key} no activity for {int(quiet)}s. Next action: Investigate/Restart"
    output = f"RUNNING {', '.join(active)} active"
    return f"{output} | REVIEWING {reviewing}" if reviewing else output


def print_queue_proof(config, issue_key=None, reader=None):
    """Print recorded spend and ledger evidence for a completed run."""
    root = Path(config["state_dir"]).resolve()
    status_path = root / "status.json"
    status = read_json(status_path) if status_path.exists() else {}
    if not issue_key or issue_key == "LAST":
        last = status.get("last") or {}
        if last.get("repo") and last.get("issue"):
            issue_key = f"{last['repo']}#{last['issue']}"
        elif status.get("completed"):
            issue_key = status["completed"][-1]
        else:
            print("PROOF FAILED: no completed run found to prove", file=sys.stderr)
            return 1

    try:
        repo, number_str = issue_key.rsplit("#", 1)
        number = int(number_str)
    except ValueError:
        print(f"PROOF FAILED: malformed issue key '{issue_key}'", file=sys.stderr)
        return 1

    dir_name = repo.replace("/", "_") + "-" + str(number)
    issue_dir = root / dir_name
    summary_path = issue_dir / "summary.json"
    if not summary_path.exists():
        print(f"PROOF FAILED: no summary.json found for {issue_key}", file=sys.stderr)
        return 1

    summary = read_json(summary_path)
    job_path = issue_dir / "job.json"
    job = read_json(job_path) if job_path.exists() else {}

    current_cap = issue_cap(config, issue_key)
    cap_usd = checked_cap(job.get("cap_usd", current_cap), maximum=current_cap)
    recon = summary.get("reconciliation") or {}
    cost_usd = recon.get("cost_usd")
    if (
        cost_usd is None
        or type(cost_usd) not in (int, float)
        or not math.isfinite(cost_usd)
    ):
        print(
            f"PROOF FAILED: unreconciled or invalid cost in {summary_path}",
            file=sys.stderr,
        )
        return 1
    if cost_usd > cap_usd:
        print(
            f"PROOF FAILED: spend ${cost_usd:.4f} exceeded cap ${cap_usd:.2f}",
            file=sys.stderr,
        )
        return 1

    issue_url = f"https://github.com/{repo}/issues/{number}"
    if reader is None:
        reader = ledger_module("ledger_read")
    sheet_id = os.environ.get(
        "AGENT_LEDGER_SHEET_ID", getattr(reader, "DEFAULT_SHEET_ID", None)
    )
    token_file = os.environ.get(
        "GOOGLE_TOKEN_FILE", getattr(reader, "DEFAULT_TOKEN_PATH", None)
    )
    try:
        raw_rows = reader.read_bookkeeping(sheet_id, token_file)
    except Exception as error:
        print(f"PROOF FAILED: could not read Agent Ledger: {error}", file=sys.stderr)
        return 1

    matching = [
        (i + 2, r)
        for i, r in enumerate(raw_rows)
        if (r.get("Link") or "").strip() == issue_url
    ]
    if not matching:
        print(f"PROOF FAILED: no ledger rows found for {issue_url}", file=sys.stderr)
        return 1

    claim_row = None
    result_row = None
    run_id = summary.get("run_id")

    for row_num, r in matching:
        note = r.get("Item / Note") or ""
        m = re.search(r"queue run ([0-9a-fA-F]+)", note)
        row_run_id = m.group(1) if m else None
        if "claimed by queue run" in note:
            claim_row = (row_num, r, row_run_id)
            if not run_id and row_run_id:
                run_id = row_run_id
        elif claim_row and (row_run_id == run_id or not row_run_id):
            result_row = (row_num, r, row_run_id)

    if not run_id and claim_row:
        run_id = claim_row[2]

    trace_ids = recon.get("trace_ids") or []
    status_str = (summary.get("result") or {}).get("status") or "UNKNOWN"

    print(f"=== Queue Run Proof: {issue_key} ===")
    print(f"Run ID: {run_id or 'unknown'}")
    print(f"Cumulative Spend: ${cost_usd:.4f} / ${cap_usd:.2f} (within cap: True)")
    print(f"Reconciled Receipts: {len(trace_ids)} traces")
    if claim_row:
        print(
            f"Claim Row: Sheet Row {claim_row[0]} | Timestamp: {claim_row[1].get('Timestamp')} | "
            f"Agent: {claim_row[1].get('Agent / Source')} | Status: {claim_row[1].get('Status')} | Note: {claim_row[1].get('Item / Note')}"
        )
    else:
        print("Claim Row: (none found)")
    if result_row:
        print(
            f"Result Row: Sheet Row {result_row[0]} | Timestamp: {result_row[1].get('Timestamp')} | "
            f"Agent: {result_row[1].get('Agent / Source')} | Status: {result_row[1].get('Status')} | Note: {result_row[1].get('Item / Note')}"
        )
    else:
        print("Result Row: (none found)")
    print(f"Issue Status: {status_str}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_config = os.environ.get("QUEUE_CONFIG")
    group = parser.add_mutually_exclusive_group(required=not default_config)
    group.add_argument(
        "--config", type=Path, default=Path(default_config) if default_config else None
    )
    group.add_argument("--worker", type=Path)
    group.add_argument("--reconcile", type=Path)
    group.add_argument("--review", type=Path)
    group.add_argument("--canary", type=Path)
    parser.add_argument(
        "--retry",
        action="append",
        metavar="REPO#ISSUE",
        help="resume a failed run or a submitted PR with failed head CI; queue must be idle",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="print runner state (idle, stalled or down) with the next action and exit",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="create STOP marker in queue state directory and exit",
    )
    parser.add_argument(
        "--only-issue",
        metavar="REPO#ISSUE",
        help="run exactly one bounded issue pass without editing configuration file",
    )
    parser.add_argument(
        "--proof",
        nargs="?",
        const="LAST",
        metavar="REPO#ISSUE",
        help="verify gateway cost ceiling, check spend vs cap, and print ledger proof",
    )
    parser.add_argument(
        "--clear-halt",
        action="store_true",
        help="acknowledge saved halts after successful reconciliation and resume",
    )
    args = parser.parse_args()
    if args.canary:
        return canary_worker(args.canary)
    if args.review:
        return review_worker(args.review)
    if args.stop:
        if (
            args.worker
            or args.reconcile
            or args.retry
            or args.status
            or args.proof
            or args.only_issue
        ):
            parser.error("--stop requires supervisor configuration only")
        root = Path(read_json(args.config)["state_dir"]).resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        stop_path = root / "STOP"
        stop_path.touch(mode=0o600)
        print(f"STOP marker created at {stop_path}")
        return 0
    if args.status:
        if args.worker or args.reconcile or args.retry or args.proof or args.only_issue:
            parser.error("--status requires supervisor configuration only")
        print(queue_status(read_json(args.config)))
        return 0
    if args.proof is not None:
        if (
            args.worker
            or args.reconcile
            or args.retry
            or args.clear_halt
            or args.only_issue
        ):
            parser.error("--proof requires supervisor configuration only")
        target_issue = None if args.proof == "LAST" else args.proof
        return print_queue_proof(read_json(args.config), target_issue)
    if args.only_issue:
        if (
            args.worker
            or args.reconcile
            or args.retry
            or args.stop
            or args.status
            or args.proof
        ):
            parser.error("--only-issue requires supervisor configuration only")
        only_issue_keys([args.only_issue])
        cfg = read_json(args.config)
        root = Path(cfg["state_dir"]).resolve()
        (root / "STOP").unlink(missing_ok=True)
        return supervise(
            args.config, clear_halt=args.clear_halt, only_issue=args.only_issue
        )
    if args.retry:
        if args.worker or args.reconcile or args.only_issue:
            parser.error("--retry requires supervisor configuration")
        if args.clear_halt:
            if len(args.retry) != 1:
                parser.error("--clear-halt requires a single --retry issue")
            return supervise(
                args.config, clear_halt=True, only_issue=args.retry[0], retry=True
            )
        return retry_issues(args.config, args.retry)
    directory = args.worker or args.reconcile
    if directory:
        if args.clear_halt or args.only_issue:
            parser.error(
                "--worker/--reconcile cannot be combined with supervisor options"
            )
        with (directory / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return worker(directory) if args.worker else recover(directory)
    return supervise(args.config, clear_halt=args.clear_halt)


if __name__ == "__main__":
    result = main()
    if result is RELOAD_FACTORY_REVISION:
        os.execv(
            sys.executable,
            [arg for arg in sys.orig_argv if arg != "--clear-halt"],
        )
    sys.exit(result)
