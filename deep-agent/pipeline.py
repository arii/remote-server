"""Pipeline: 4-stage autonomous loop (init -> spec -> code -> audit).

Stage 1 runs ``td init``; Stage 2 drives ``IssueGeneratorGraph`` to a
validated spec; Stage 3 drives ``InitCoderGraph`` in an isolated
worktree; Stage 4 drives ``AuditorGraph``. Rejections stop the run
with the recorded cause; ``APPROVED`` optionally submits via
``td submit-pr`` and then removes the worktree.

Stdlib-only at import; langgraph loads lazily inside the graph
modules. All model/tool seams are injectable for deterministic evals.
"""

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from backend import ledger as history_ledger
from backend.shared import ledger
from backend.shared import runs
from backend.shared import s5tools
from backend.shared import twt_receipts

UNVERIFIED_CODER = "pipeline coder did not pass verification"
MAX_AUDIT_CYCLES_DEFAULT = 2
MAX_REPAIR_CYCLES_DEFAULT = 2
MAX_ESCALATIONS_DEFAULT = 1
DRIVE_LIMIT_DEFAULT = 25

APPROVED = "APPROVED"
CHANGES_REQUESTED = "CHANGES_REQUESTED"
BLOCKED = "BLOCKED_DETERMINISTIC"
LIMITED = "LIMITED"
BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
# failure_class for coder call-cap exhaustion (#1638). A capped run ends
# BUDGET_EXHAUSTED and MAX_CALLS_PER_PARENT stays absolute, so the escalation
# applies to the next queue attempt (via COUNTED_STATUSES), not in-run.
CALL_CAP = "call_cap"
BUDGET_UNSPLITTABLE = "BUDGET_UNSPLITTABLE"

# Coder budget (planner owns fitting work to the model-call cap). A brief
# over either size budget is split into sequential sub-briefs; a cap hit
# resumes a bounded number of times; the parent total is a hard stop.
# BRIEF_LINE_BUDGET: briefs under ~60 lines succeeded fast in operator runs.
# BRIEF_FILE_BUDGET: an unvalidated guess; tune from the budget report.
BRIEF_LINE_BUDGET = 60
BRIEF_FILE_BUDGET = 4
SPLIT_MAX_PARTS = 3
MAX_CONTINUATIONS_PER_SUBBRIEF = 1
# SPLIT_MAX_PARTS x INITIAL_MODEL_LIMIT (coder.py); reported as the >40 bucket.
MAX_CALLS_PER_PARENT = 60

AGENT_PAUSED = "PAUSED_BY_USER"
PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


class InvalidPlan(RuntimeError):
    pass


def planned_scope(root, plan, allowed, spec_path):
    edits = {}
    verify_only = set()
    for role, raw_paths in re.findall(
        r"\[(files|verify_only):\s*([^\]]+)\]", plan, re.I
    ):
        for raw in raw_paths.split(","):
            path = os.path.normpath(raw.strip().strip("`"))
            if os.path.isabs(path) or path in (".", ".."):
                raise InvalidPlan(f"invalid planned path {raw.strip()!r}")
            try:
                target = Path(s5tools.active_checkout_path(root, path))
            except ValueError as exc:
                raise InvalidPlan(f"invalid planned path {path}: {exc}") from exc
            if role.lower() == "verify_only":
                if not target.is_file():
                    raise InvalidPlan(f"missing planned verification file: {path}")
                verify_only.add(path)
            else:
                if (
                    path == spec_path
                    or path.startswith("docs/specs/")
                    or (allowed and path not in allowed)
                ):
                    raise InvalidPlan(f"planned edit outside Allowed Files: {path}")
                exists = target.is_file()
                if not exists and not (
                    allowed.get(path)
                    and not os.path.lexists(target)
                    and target.parent.is_dir()
                ):
                    raise InvalidPlan(f"missing planned edit file: {path}")
                edits[path] = exists
    if not edits:
        raise InvalidPlan("plan has no edit files")
    if verify_only.intersection(edits):
        raise InvalidPlan(
            "files cannot be both edit and verify_only: "
            + ", ".join(sorted(verify_only.intersection(edits)))
        )
    return edits, verify_only


def subbrief_scope(root, baseline, parent_files, planned_files, spec_path):
    def paths(*args):
        output = subprocess.check_output(["git", "-C", root, *args])
        return {os.fsdecode(path) for path in output.split(b"\0") if path}

    diff = ("diff", "--name-only", "--no-renames", "-z")
    committed = paths(*diff, f"origin/main...{baseline}", "--")
    edits = (
        paths(*diff, baseline, "--")
        | paths(*diff, "--cached", baseline, "--")
        | paths("ls-files", "--others", "--exclude-standard", "-z")
    )
    edits.discard(spec_path)
    violations = (committed - parent_files) | (
        edits - (set(planned_files) & parent_files)
    )
    return {
        "passed": not violations,
        "modified_files": sorted(edits),
        "violations": sorted(violations),
    }


def _count_run_rows(thread_id: str, trace_ids: set[str]):
    thread_prefix = json.dumps(thread_id)[:-1]
    exact_ids = [json.dumps(trace) for trace in trace_ids]
    candidates = re.compile("|".join(map(re.escape, [thread_prefix, *exact_ids])))
    count = 0
    try:
        with open(ledger.LEDGER, encoding="utf-8") as handle:
            for line in handle:
                if not candidates.search(line):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("kind") != "deep-agent-run":
                    continue
                thread = row.get("thread_id")
                usage = row.get("usage")
                traces = usage.get("twt_trace_ids") if isinstance(usage, dict) else None
                if (
                    isinstance(thread, str)
                    and (thread == thread_id or thread.startswith(f"{thread_id}-"))
                    or isinstance(traces, list)
                    and any(
                        isinstance(trace, str) and trace in trace_ids
                        for trace in traces
                    )
                ):
                    count += 1
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return None
    return count


def get_active_claim(
    issue_id=None, thread_id=None, repo="", ledger_path=None
) -> dict | None:
    """Retrieve an active claim entry from the canonical or history ledger."""
    canonical = ledger_path or os.environ.get(
        "CANONICAL_LEDGER_PATH",
        "/var/lib/buttons/deep-agent/ledger.jsonl",
    )
    for target in (canonical, getattr(ledger, "LEDGER", None)):
        if not target:
            continue
        try:
            with open(target, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    tid = row.get("thread_id")
                    iss = row.get("issue")
                    if (
                        thread_id
                        and isinstance(tid, str)
                        and (tid == thread_id or tid.startswith(f"{thread_id}-"))
                    ):
                        return row
                    if issue_id and (iss == issue_id or str(iss) == str(issue_id)):
                        return row
                    if row.get("kind") in ("claim", "active-claim", "queue-claim"):
                        return row
        except (FileNotFoundError, OSError, UnicodeError):
            pass

    try:
        for row in history_ledger.read(kind="all", limit=50):
            if not isinstance(row, dict):
                continue
            if row.get("kind") in ("claim", "pipeline-run") and row.get("status") in (
                "Act",
                "RUNNING",
                "ready",
            ):
                return row
    except Exception:
        pass

    state_dir = os.environ.get("DEEP_AGENT_STATE_DIR")
    if state_dir:
        job_file = os.path.join(os.path.dirname(state_dir), "job.json")
        try:
            with open(job_file, encoding="utf-8") as handle:
                job_data = json.load(handle)
                if isinstance(job_data, dict):
                    j_iss = (job_data.get("issue") or {}).get("number")
                    if issue_id and (j_iss == issue_id or str(j_iss) == str(issue_id)):
                        return job_data
        except Exception:
            pass

    return None


_ACCEPTANCE_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?\**\s*(?:acceptance|done[ -]when)\b[^\n]*$", re.I
)
_HEADING = re.compile(r"^\s*#{1,6}\s+\S")
_ITEM = re.compile(r"^\s*[-*+]\s+(?:\[[ xX]\]\s*)?(\S.*)$")


def brief_title(brief):
    for line in brief.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:120]
    return ""


def acceptance_items(brief):
    """Bullet or checkbox items under an Acceptance / Done when heading. Pure."""
    items, active = [], False
    for line in brief.splitlines():
        if _ACCEPTANCE_HEADING.match(line):
            active = True
        elif _HEADING.match(line):
            active = False
        elif active and (match := _ITEM.match(line)):
            items.append(match[1].strip())
    return items


def brief_files(brief, exclude=None):
    """Distinct files a brief names or allows, minus the spec file. Pure."""
    import coder
    import issue_generator

    names = [*coder.files_named(brief), *issue_generator.explicit_allowed_paths(brief)]
    skip = os.path.normpath(exclude) if exclude else None
    return sorted({n for n in names if os.path.normpath(n) != skip})


def brief_size(brief, exclude=None):
    """(non-blank lines, distinct files) of a brief. Pure."""
    lines = sum(1 for line in brief.splitlines() if line.strip())
    return lines, len(brief_files(brief, exclude))


def over_budget(brief, exclude=None):
    from issue_generator import allowed_file_entries

    allowed = {os.path.normpath(path) for path in allowed_file_entries(brief)}
    if exclude:
        allowed.discard(os.path.normpath(exclude))
    if allowed and len(allowed) <= 3:
        return False
    lines, files = brief_size(brief, exclude)
    return lines > BRIEF_LINE_BUDGET or files > BRIEF_FILE_BUDGET


def split_brief(brief):
    """Deterministically split a brief by its acceptance items. Pure, no model.

    Returns up to SPLIT_MAX_PARTS sequential [{id, title, brief,
    acceptance}] (contiguous acceptance groups), or None when the brief has
    fewer than 2 acceptance items. Each sub-brief carries the title,
    its own acceptance list, and only the files
    its own items name (blanket-sharing the parent's files kept every part
    as big as the parent, so nothing ever completed; file-less groups merge
    into the previous group so every part stays actionable)."""
    import issue_generator

    items = acceptance_items(brief)
    if len(items) < 2:
        return None
    title = brief_title(brief)
    allowed = issue_generator.allowed_file_entries(brief)
    constraints = []
    for section in re.split(r"(?m)(?=^[ \t]*#{1,6}[ \t]+\S)", brief):
        heading, _, content = section.partition("\n")
        if (
            heading.strip().lstrip("# ").rstrip(":").lower()
            in {
                "forbidden files",
                "out of scope",
                "non-goals",
                "non goals",
            }
            and content.strip()
        ):
            constraints.append(content.strip())
    parts = min(SPLIT_MAX_PARTS, len(items))
    size = math.ceil(len(items) / parts)
    groups = [items[i : i + size] for i in range(0, len(items), size)]
    # Partition, don't blanket-share: each group gets only the files its
    # own acceptance items name (plus files named inline in the group
    # text). Handing every part the full allowed list kept sub-tasks as
    # big as the parent and nothing ever completed. Groups naming no
    # files merge into the previous group so every part stays actionable.
    grouped = []
    for group in groups:
        mentioned = "\n".join(group)
        files = [
            f for f in allowed if f in mentioned or os.path.basename(f) in mentioned
        ]
        if not allowed:
            files = brief_files(mentioned)
        if files or not grouped:
            grouped.append((group, files))
        else:
            prev_group, prev_files = grouped[-1]
            grouped[-1] = (prev_group + group, prev_files)
    while len(grouped) > 1 and not grouped[0][1]:
        first_group, _ = grouped.pop(0)
        nxt_group, nxt_files = grouped[0]
        grouped[0] = (first_group + nxt_group, nxt_files)
    subs = []
    for n, (group, files) in enumerate(grouped, 1):
        text = [f"# {title} (part {n} of {len(grouped)})"]
        text += ["", "## Acceptance", *[f"- {item}" for item in group]]
        if files:
            text += [
                "",
                "### Allowed Files",
                *[
                    f"- `{path}`" + (" (CREATE)" if allowed.get(path) else "")
                    for path in files
                ],
            ]
        if constraints:
            text += ["", "### Parent constraints (not edit targets)", *constraints]
        subs.append(
            {
                "id": n,
                "title": f"{title} (part {n} of {len(grouped)})",
                "brief": "\n".join(text) + "\n",
                "acceptance": group,
            }
        )
    return subs


def new_budget(sub_briefs):
    return {
        "parent": {
            "calls_used": 0,
            "max_calls": MAX_CALLS_PER_PARENT,
            "exhausted": False,
            "verified": False,
        },
        "sub_briefs": [
            {
                "id": sub["id"],
                "title": sub["title"],
                "acceptance": list(sub["acceptance"]),
                "status": "pending",
                "calls": 0,
                "continuations": 0,
                "verified": False,
                "verification": "",
            }
            for sub in sub_briefs
        ],
    }


SPEC_EVIDENCE = "spec-validated.md"


def budget_state_path(thread_id):
    """S5_BUDGET_STATE, else <state dir>/budget-<thread_id>.json."""
    configured = os.environ.get("S5_BUDGET_STATE")
    if configured:
        return configured
    from backend.shared import ledger

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", thread_id)[:64]
    return os.path.join(ledger.state_dir(), f"budget-{safe}.json")


class SpecEvidenceError(RuntimeError):
    """The validated spec could not be saved as immutable run evidence."""


def spec_evidence_path(thread_id, *, per_attempt=False):
    """Attempt-keyed spec evidence, or spec-validated.md in a single-run directory."""
    configured = os.environ.get("S5_BUDGET_STATE")
    if configured and not per_attempt:
        return os.path.join(os.path.dirname(os.path.abspath(configured)), SPEC_EVIDENCE)
    from backend.shared import ledger

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", thread_id)[:64]
    return os.path.join(ledger.state_dir(), f"spec-validated-{safe}.md")


def save_validated_spec(path, spec):
    """Write the exact validated spec once: atomic, read-only, never replaced.

    Re-capturing identical text is a no-op; different text for the same run
    raises, so audit, repair and resume cannot alter the evidence.
    """
    data = spec.encode("utf-8")
    try:
        if os.path.lexists(path):
            with open(path, "rb") as existing:
                if existing.read() == data:
                    return
            raise SpecEvidenceError(
                f"{path} already holds a different validated spec; refusing to overwrite"
            )
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(temporary, 0o444)
            # link() fails if the target exists, so a racing writer cannot
            # replace the artifact the way rename() would.
            os.link(temporary, path)
        finally:
            os.unlink(temporary)
    except FileExistsError:
        save_validated_spec(path, spec)
    except OSError as exc:
        raise SpecEvidenceError(
            f"cannot save validated spec evidence to {path}: {exc}"
        ) from exc


def write_budget(path, budget):
    """Atomic JSON write (temp file + rename in the same directory)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(budget, out, indent=2)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def choose_model_tier(
    attempt: int,
    failure_class: str | None,
    escalations_used: int = 0,
    max_escalations: int = 1,
) -> tuple[str, int]:
    """Select model tier ('fast' vs 'strong') based on failure classification and retry attempt.

    Rules:
    - Attempt <= 1 or failure_class == 'mechanical' always stays on 'fast'.
    - Attempt >= 2 with 'test_failure', 'audit_semantic' or 'call_cap' escalates to 'strong' if
      escalations_used < max_escalations.
    - Strong-tier escalations are capped at max_escalations (default 1).
    Returns (tier, new_escalations_used).
    """
    if attempt <= 1 or failure_class == "mechanical" or not failure_class:
        return "fast", escalations_used
    if failure_class in ("test_failure", "audit_semantic", CALL_CAP):
        if escalations_used < max_escalations:
            return "strong", escalations_used + 1
    return "fast", escalations_used


def control_state_path():
    """Co-browsing state file shared with the backend agent_control
    router (AGENT_CONTROL_STATE_FILE overrides the default)."""
    return os.environ.get("AGENT_CONTROL_STATE_FILE", "/tmp/agent_control_state.json")


def read_pause_state(path=None):
    """Return (paused, requires_refresh); missing/corrupt files mean
    "not paused" so a deleted or half-written state never wedges a run."""
    try:
        with open(path or control_state_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return False, False
    if not isinstance(data, dict):
        return False, False
    return (data.get("state") == AGENT_PAUSED, bool(data.get("requires_dom_refresh")))


def clear_refresh_flag(path=None):
    """Best-effort reset of requires_dom_refresh after resumption."""
    target = path or control_state_path()
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not data.get("requires_dom_refresh"):
            return
        data["requires_dom_refresh"] = False
        tmp = f"{target}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmp, target)
    except Exception:
        pass


def run_td(argv, cwd=None, timeout=300):
    """Run the td CLI; returns (returncode, stdout). Never raises."""
    try:
        proc = subprocess.run(
            ["td", *argv], capture_output=True, text=True, timeout=timeout, cwd=cwd
        )
    except FileNotFoundError:
        return 127, "td CLI not found on PATH"
    except Exception as exc:
        return 1, f"td {' '.join(argv)} failed: {exc}"
    stdout = (proc.stdout or "").strip()
    if proc.returncode:
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            payload["_td_diagnostics"] = {
                "exit_code": proc.returncode,
                "stderr": (proc.stderr or "").strip(),
            }
            return proc.returncode, json.dumps(payload)
        stderr = (proc.stderr or "").strip()
        return proc.returncode, (
            f"td exited with code {proc.returncode}\nstdout: {stdout}\nstderr: {stderr}"
        )
    return proc.returncode, stdout


def parse_json_output(out):
    """Parse CLI stdout; returns (payload-or-None, error-or-None)."""
    try:
        payload = json.loads(out) if out else None
    except ValueError:
        return None, f"non-JSON output: {out[:200]}"
    if not isinstance(payload, dict):
        return None, f"non-object output: {out[:200]}"
    return payload, None


def drive_to_settled(first, resume_fn, policy, limit=DRIVE_LIMIT_DEFAULT):
    """Drive a graph through interrupts until settled or limit.

    first() starts the run; policy(interrupts, state) builds each
    resume payload; resume_fn(resume) continues. Returns the final
    state, or the last interrupt state when the limit is hit (with
    ``drive_exhausted=True`` set on a copy).
    """
    state = first()
    for _ in range(limit):
        if not isinstance(state, dict):
            return state
        interrupts = state.get("__interrupt__")
        if not interrupts:
            return state
        state = resume_fn(policy(interrupts, state))
    if isinstance(state, dict):
        state = dict(state)
        state["drive_exhausted"] = True
    return state


def final_interrupt(interrupts):
    """Newest interrupt payload from a settled-on-interrupt state."""
    if not interrupts:
        return {}
    last = interrupts[-1]
    return (
        last.get("value", {}) if isinstance(last, dict) else getattr(last, "value", {})
    )


class PrepareResult:
    def __init__(self, ok, detail="", evidence=None):
        self.ok = bool(ok)
        self.detail = detail
        self.evidence = evidence or {}

    def __bool__(self):
        return self.ok

    def __iter__(self):
        return iter((self.ok, self.detail))

    def __repr__(self):
        return f"PrepareResult(ok={self.ok}, detail={self.detail!r})"


def find_changed_python_files(worktree_root, base_ref="origin/main"):
    """Find changed Python files in worktree vs base_ref (committed, staged, untracked)."""
    base = base_ref
    try:
        mb = subprocess.run(
            ["git", "-C", worktree_root, "merge-base", "HEAD", base_ref],
            capture_output=True,
            text=True,
            check=False,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            base = mb.stdout.strip()
    except Exception:
        base = base_ref

    files = []
    try:
        diff_res = subprocess.run(
            [
                "git",
                "-C",
                worktree_root,
                "diff",
                "--name-only",
                "--diff-filter=ACMRTU",
                "-z",
                base,
                "--",
                "*.py",
            ],
            capture_output=True,
            text=False,
            check=False,
        )
        if diff_res.returncode == 0:
            files.extend(
                [
                    f.decode("utf-8", "replace")
                    for f in diff_res.stdout.split(b"\0")
                    if f
                ]
            )
    except Exception:
        pass

    try:
        untracked_res = subprocess.run(
            [
                "git",
                "-C",
                worktree_root,
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                "*.py",
            ],
            capture_output=True,
            text=False,
            check=False,
        )
        if untracked_res.returncode == 0:
            files.extend(
                [
                    f.decode("utf-8", "replace")
                    for f in untracked_res.stdout.split(b"\0")
                    if f
                ]
            )
    except Exception:
        pass

    seen = set()
    result = []
    for f in files:
        if f not in seen and os.path.isfile(os.path.join(worktree_root, f)):
            seen.add(f)
            result.append(f)
    return result


def run_format_gate(repo_root, worktree_root, base_ref="origin/main", log_fn=None):
    """Diff-aware format check and formatting step (#1744)."""

    def _log(msg):
        if log_fn:
            log_fn(msg)

    script_candidates = [
        os.path.join(worktree_root, "scripts", "check-format-diff.sh"),
        os.path.join(repo_root, "scripts", "check-format-diff.sh"),
    ]
    script_path = None
    for cand in script_candidates:
        if os.path.isfile(cand):
            script_path = cand
            break

    env = dict(os.environ)
    env["FORMAT_ROOT"] = worktree_root

    def _exec_check():
        if script_path:
            return subprocess.run(
                ["bash", script_path, base_ref],
                cwd=worktree_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        py_files = find_changed_python_files(worktree_root, base_ref)
        if not py_files:
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="no python files changed", stderr=""
            )
        import shutil

        ruff_bin = "ruff" if shutil.which("ruff") else sys.executable
        cmd = [ruff_bin] if ruff_bin == "ruff" else [sys.executable, "-m", "ruff"]
        return subprocess.run(
            cmd + ["format", "--check", "--"] + py_files,
            cwd=worktree_root,
            capture_output=True,
            text=True,
            check=False,
        )

    check_proc = _exec_check()
    if check_proc.returncode == 0:
        ev = {
            "command": f"bash scripts/check-format-diff.sh {base_ref}",
            "files": [],
            "exit_code": 0,
            "status": "passed",
        }
        _log("format gate: check passed (no formatting required)")
        return PrepareResult(True, "format check passed", evidence=ev)

    changed_files = find_changed_python_files(worktree_root, base_ref)
    if not changed_files:
        err_msg = check_proc.stderr.strip() or check_proc.stdout.strip()
        ev = {
            "command": f"bash scripts/check-format-diff.sh {base_ref}",
            "files": [],
            "exit_code": check_proc.returncode,
            "status": "failed",
            "output": err_msg,
        }
        _log(f"format gate: check failed with no changed files: {err_msg}")
        return PrepareResult(False, err_msg, evidence=ev)

    import shutil

    ruff_bin = "ruff" if shutil.which("ruff") else sys.executable
    format_base_cmd = (
        [ruff_bin] if ruff_bin == "ruff" else [sys.executable, "-m", "ruff"]
    )
    format_cmd = format_base_cmd + ["format", "--"] + changed_files
    format_proc = subprocess.run(
        format_cmd,
        cwd=worktree_root,
        capture_output=True,
        text=True,
        check=False,
    )
    _log(
        f"format gate: formatted {len(changed_files)} changed files ({', '.join(changed_files)})"
    )

    recheck_proc = _exec_check()
    if recheck_proc.returncode == 0:
        ev = {
            "command": "ruff format",
            "files": changed_files,
            "exit_code": 0,
            "status": "formatted_and_passed",
        }
        _log("format gate: check passed after formatting")
        return PrepareResult(True, "check passed after formatting", evidence=ev)

    err_output = (
        recheck_proc.stderr.strip()
        or recheck_proc.stdout.strip()
        or format_proc.stderr.strip()
    )
    ev = {
        "command": f"bash scripts/check-format-diff.sh {base_ref}",
        "files": changed_files,
        "exit_code": recheck_proc.returncode,
        "status": "failed",
        "output": err_output,
    }
    _log(f"format gate: format failure could not be resolved: {err_output}")
    return PrepareResult(False, f"ruff format check failed: {err_output}", evidence=ev)


def _lint_violated_files(output):
    """File paths from `ruff check` violation markers (--> path:line:col)."""
    found = set()
    for line in output.splitlines():
        match = re.match(r"\s*-->\s+([^:]+):\d+:\d+", line)
        if match:
            found.add(os.path.normpath(match.group(1)))
    return found


def run_lint_gate(repo_root, worktree_root, base_ref="origin/main", log_fn=None):
    """Full-tree `ruff check`, same as CI (#1872, #453).

    CI gates the whole tree while workers only verify their diff, so PRs
    went up red on unrelated lint. A failing check first tries mechanical
    fixes limited to changed Python files, then re-checks. Leftovers in
    files the run touched block submit with the exact CI output; leftovers
    confined to untouched files are pre-existing dirt, not this run's
    slop, so they warn (with file list for a hygiene pass) and pass.
    """
    import shutil

    def _log(msg):
        if log_fn:
            log_fn(msg)

    ruff_bin = "ruff" if shutil.which("ruff") else sys.executable
    base_cmd = [ruff_bin] if ruff_bin == "ruff" else [sys.executable, "-m", "ruff"]

    def _exec_check():
        return subprocess.run(
            base_cmd + ["check", "."],
            cwd=worktree_root,
            capture_output=True,
            text=True,
            check=False,
        )

    check_proc = _exec_check()
    if check_proc.returncode == 0:
        _log("lint gate: ruff check passed")
        return PrepareResult(
            True,
            "lint check passed",
            evidence={
                "command": "ruff check .",
                "exit_code": 0,
                "status": "passed",
            },
        )
    changed_files = find_changed_python_files(worktree_root, base_ref)
    fix_output = ""
    if changed_files:
        fix_proc = subprocess.run(
            base_cmd + ["check", "--fix", "--"] + changed_files,
            cwd=worktree_root,
            capture_output=True,
            text=True,
            check=False,
        )
        fix_output = fix_proc.stdout.strip()
        _log(
            f"lint gate: ruff check --fix on {len(changed_files)} changed "
            f"files ({', '.join(changed_files)})"
        )
        recheck_proc = _exec_check()
        if recheck_proc.returncode == 0:
            return PrepareResult(
                True,
                "lint check passed after mechanical fixes",
                evidence={
                    "command": "ruff check .",
                    "files": changed_files,
                    "exit_code": 0,
                    "status": "fixed_and_passed",
                },
            )
        err_output = recheck_proc.stdout.strip() or recheck_proc.stderr.strip()
    else:
        err_output = check_proc.stdout.strip() or check_proc.stderr.strip()
    violated = _lint_violated_files(err_output)
    own = violated & {os.path.normpath(path) for path in changed_files}
    if violated and not own:
        others = sorted(violated)
        _log(
            "lint gate: pre-existing violations confined to untouched files "
            f"({', '.join(others)}); passing"
        )
        return PrepareResult(
            True,
            "lint check passed on changed files; pre-existing violations elsewhere",
            evidence={
                "command": "ruff check .",
                "exit_code": 0,
                "status": "passed_with_preexisting",
                "preexisting_files": others,
            },
        )
    ev = {
        "command": "ruff check .",
        "exit_code": 1,
        "status": "failed",
        "output": err_output,
        "fix_output": fix_output,
    }
    _log(f"lint gate blocked: {err_output[:300]}")
    return PrepareResult(False, f"ruff check failed: {err_output}", evidence=ev)


def merge_worktree_base(worktree_root, base_ref):
    def git(*args):
        return subprocess.run(
            ["git", "-C", worktree_root, *args],
            capture_output=True,
            text=True,
            check=False,
        )

    if git("rev-parse", "--verify", "MERGE_HEAD").returncode == 0:
        return PrepareResult(
            False, "cannot update worktree: a merge is already in progress"
        )
    remote, branch = base_ref.split("/", 1)
    fetch = git("fetch", remote, branch)
    if fetch.returncode:
        return PrepareResult(
            False, f"git fetch {base_ref} failed: {fetch.stderr.strip()}"
        )
    merge = git("merge", "--no-edit", "--no-autostash", base_ref)
    if merge.returncode == 0:
        return PrepareResult(True)
    detail = f"git merge {base_ref} failed: {(merge.stderr or merge.stdout).strip()}"
    if git("rev-parse", "--verify", "MERGE_HEAD").returncode == 0:
        abort = git("merge", "--abort")
        if abort.returncode:
            detail += f"; git merge --abort failed: {abort.stderr.strip()}"
    return PrepareResult(False, detail)


def prepare_worktree_for_submit(
    repo_root, worktree_root, base_ref="origin/main", log_fn=None, evidence_fn=None
):
    """Prepare worktree for PR submission (#1394, #1744, #1872).

    1. Merges origin/main into the worktree without rewriting branch commits.
    2. Atomically mirrors .agent_tool_receipt.json from repo root into worktree
       root if present so td agent submit-pr finds it without failing
       mandatory tool receipts check.
    3. Runs the diff-aware format gate (#1744): runs scripts/check-format-diff.sh,
       formats changed Python files only if check fails, re-checks, and blocks
       submit if formatting cannot pass.
    4. Runs the full-tree lint gate (#1872): same `ruff check .` CI runs,
       with mechanical fixes limited to changed files. Blocks submit with
       the exact CI output instead of opening a red PR.
    """
    import shutil

    def _log(msg):
        if log_fn:
            log_fn(msg)

    merged = merge_worktree_base(worktree_root, base_ref)
    if not merged:
        return merged

    # 2. Mirror .agent_tool_receipt.json from repo root into worktree root
    try:
        repo_receipt = os.path.join(repo_root, ".agent_tool_receipt.json")
        worktree_receipt = os.path.join(worktree_root, ".agent_tool_receipt.json")
        if os.path.isfile(repo_receipt) and os.path.abspath(
            repo_receipt
        ) != os.path.abspath(worktree_receipt):
            tmp_receipt = worktree_receipt + ".tmp"
            shutil.copy2(repo_receipt, tmp_receipt)
            os.replace(tmp_receipt, worktree_receipt)
            _log("mirrored .agent_tool_receipt.json to worktree root")
    except Exception as exc:
        _log(f"warning: receipt mirror error: {exc}")

    # 3. Format gate (#1744)
    format_res = run_format_gate(
        repo_root, worktree_root, base_ref=base_ref, log_fn=_log
    )
    if evidence_fn and format_res.evidence:
        evidence_fn(format_res.evidence)
    if not format_res.ok:
        _log(f"format gate blocked: {format_res.detail}")
        return PrepareResult(False, format_res.detail, evidence=format_res.evidence)

    # 4. Lint gate (#1872): same full-tree `ruff check .` CI runs.
    lint_res = run_lint_gate(repo_root, worktree_root, base_ref=base_ref, log_fn=_log)
    evidence = dict(format_res.evidence or {})
    if lint_res.evidence:
        evidence["lint"] = lint_res.evidence
    if evidence_fn and lint_res.evidence:
        evidence_fn(lint_res.evidence)
    if not lint_res.ok:
        _log(f"lint gate blocked: {lint_res.detail}")
        return PrepareResult(False, lint_res.detail, evidence=evidence)

    return PrepareResult(True, "prepared worktree cleanly", evidence=evidence)


class Pipeline:
    """Autonomous 4-stage loop. Inject fakes for deterministic tests."""

    def __init__(
        self,
        repo,
        intent,
        issue_id=None,
        answers=None,
        td_run=None,
        investigate_fn=None,
        plan_fn=None,
        implement_fn=None,
        audit_fn=None,
        review_fn=None,
        spec_model_fn=None,
        auto_approve_plan=True,
        submit_pr=False,
        max_audit_cycles=MAX_AUDIT_CYCLES_DEFAULT,
        thread_id=None,
        verification_commands=None,
        drive_limit=DRIVE_LIMIT_DEFAULT,
        preview_url=None,
        keep_worktree=False,
        pre_audit_fn=None,
        max_repair_cycles=None,
        max_escalations=MAX_ESCALATIONS_DEFAULT,
        cli_fallback=None,
        require_claim=None,
        require_receipts=None,
        task_id=None,
        prior_trace_ids=(),
    ):
        self.repo = os.path.abspath(repo)
        self.intent = intent
        self.issue_id = issue_id
        self.answers = dict(answers or {})
        self.td_run = td_run or run_td
        self.investigate_fn = investigate_fn
        self.plan_fn = plan_fn
        self.implement_fn = implement_fn
        self.audit_fn = audit_fn
        self.review_fn = review_fn
        self.spec_model_fn = spec_model_fn
        self.auto_approve_plan = auto_approve_plan
        self.submit_pr = submit_pr
        self.keep_worktree = keep_worktree
        self.max_audit_cycles = max_audit_cycles
        self.pre_audit_fn = pre_audit_fn
        self.max_repair_cycles = (
            max_repair_cycles
            if max_repair_cycles is not None
            else int(os.environ.get("S5_MAX_REPAIR_CYCLES", MAX_REPAIR_CYCLES_DEFAULT))
        )
        self.max_escalations = max_escalations
        self.start_model_tier = os.environ.get("S5_START_MODEL_TIER") or "fast"
        if self.start_model_tier not in ("fast", "strong"):
            raise ValueError("S5_START_MODEL_TIER must be 'fast' or 'strong'")
        self.current_model_tier = self.start_model_tier
        self.escalations_used = 0
        self.thread_id = thread_id or f"pipeline-{uuid4().hex}"
        self.task_id = task_id
        self.prior_trace_ids = set(prior_trace_ids)
        self.checkpoint = {}
        if task_id:
            self.checkpoint_path = Path(ledger.state_dir()) / "pipeline-checkpoint.json"
            self.issue_hash = hashlib.sha256(intent.encode()).hexdigest()
        self.verification_commands = list(verification_commands or [])
        self.verification_evidence = []
        self._test_checks = {}
        self._opened_pr_url = ""
        self.format_evidence = None
        self.drive_limit = drive_limit
        self.preview_url = preview_url
        self.require_claim = (
            require_claim
            if require_claim is not None
            else bool(os.environ.get("PIPELINE_REQUIRE_CLAIM") == "1")
        )
        self.require_receipts = (
            require_receipts
            if require_receipts is not None
            else bool(os.environ.get("PIPELINE_REQUIRE_RECEIPTS") == "1")
        )
        self.events = []
        self.budget = None
        # Opt-in CLI fallback (issue #1610): off by default, enabled
        # only when the operator constructs an enabled config (or the
        # PIPELINE_CLI_FALLBACK env switch is set).
        if cli_fallback is None:
            import cli_fallback

            cli_fallback = cli_fallback.CliFallbackConfig()
        self.cli_fallback = cli_fallback
        self._current_sub = None
        self.budget_path = budget_state_path(self.thread_id)
        # Per stage_code run; implement (or a test double) fills these.
        self.stage_calls = 0
        self.stage_continuations = 0
        self.stage_exhausted = False

    def _repo_slug(self):
        """owner/name for the checkout, '' when unknown (default verify policy)."""
        return s5tools.repo_for_checkout(self.repo)

    def _issue_worktree(self):
        branch = f"branch refs/heads/agent/issue-{self.issue_id}".encode()
        listing = subprocess.check_output(
            ["git", "-C", self.repo, "worktree", "list", "--porcelain", "-z"]
        )
        return next(
            (
                os.fsdecode(record.split(b"\0", 1)[0].removeprefix(b"worktree "))
                for record in listing.split(b"\0\0")
                if branch in record.split(b"\0")
            ),
            "",
        )

    def _checkpoint_inputs(self, stage):
        def git(root, *args):
            return subprocess.check_output(["git", "-C", root, *args])

        worktree = self._issue_worktree()
        root = worktree or self.repo
        changes = hashlib.sha256()
        if worktree:
            # Provisioning rewrites the generated spec for each sub-brief.
            paths = (
                (".", f":(exclude,literal){self.spec_path}") if stage == "spec" else ()
            )
            changes.update(git(root, "diff", "--binary", "HEAD", "--", *paths))
            untracked = git(
                root, "ls-files", "--others", "--exclude-standard", "-z", "--", *paths
            )
            changes.update(untracked)
            for name in filter(None, untracked.split(b"\0")):
                path = Path(root) / os.fsdecode(name)
                if path.is_symlink():
                    changes.update(
                        hashlib.sha256(os.fsencode(os.readlink(path))).digest()
                    )
                else:
                    with path.open("rb") as handle:
                        changes.update(hashlib.file_digest(handle, "sha256").digest())
        return {
            "task_id": self.task_id,
            "issue_hash": self.issue_hash,
            "worktree": worktree,
            "head": git(root, "rev-parse", "HEAD").decode().strip(),
            "diff_hash": changes.hexdigest(),
        }

    def _load_checkpoint(self):
        if not self.task_id or not self.checkpoint_path.exists():
            return
        saved = json.loads(self.checkpoint_path.read_text())
        if saved["inputs"] == self._checkpoint_inputs(saved["stage"]):
            self.checkpoint = saved
            self.budget = saved["budget"]
            self.verification_evidence = saved["verification_evidence"]
            self._test_checks = {
                tuple(argv): passed for argv, passed in saved["test_checks"]
            }

    def _save_checkpoint(self, **progress):
        if not self.task_id:
            return
        stage = progress.get("stage") or self.checkpoint["stage"]
        self.checkpoint.update(
            **progress,
            inputs=self._checkpoint_inputs(stage),
            budget=self.budget,
            verification_evidence=self.verification_evidence,
            test_checks=list(self._test_checks.items()),
        )
        write_budget(self.checkpoint_path, self.checkpoint)

    def log(self, stage, message):
        self.events.append({"stage": stage, "message": message})

    def _record_format_evidence(self, ev):
        self.format_evidence = ev
        self.log(
            "format",
            f"cmd={ev.get('command')} files={ev.get('files')} exit={ev.get('exit_code')} status={ev.get('status')}",
        )

    # -- stage runners ------------------------------------------------

    def stage_init(self):
        if (
            os.environ.get("S5_ISSUE_PROVIDER") == "twt"
            and os.environ.get("TWT_PREFLIGHT_REQUIRED") == "1"
        ):
            try:
                from backend.shared import model_router

                if hasattr(model_router, "preflight_gateway"):
                    model_router.preflight_gateway(stage="coder")
            except Exception as exc:
                return False, f"twt gateway preflight failed: {exc}"
        code, out = self.td_run(["init", "--repo-root", self.repo, "--json"], self.repo)
        payload, error = parse_json_output(out)
        if (
            code != 0
            or error
            or (payload or {}).get("status") not in ("ready", "success")
        ):
            reason = error or (payload or {}).get("message") or out[:300]
            return False, f"td init failed: {reason}"
        return True, payload

    def _spec_policy(self, interrupts, _state):
        asked = final_interrupt(interrupts).get("questions", [])
        if isinstance(asked, list):
            return {q: self.answers.get(q, "") for q in asked if isinstance(q, str)}
        return dict(self.answers)

    def stage_spec(self):
        import issue_generator

        gen = issue_generator.IssueGeneratorGraph(
            repo_root=self.repo,
            spec_path=self.spec_path,
            investigate_fn=self.investigate_fn,
            model_fn=self.spec_model_fn,
            td_runner=lambda args: self.td_run(list(args), self.repo),
            thread_id=f"{self.thread_id}-spec",
            event_fn=lambda reason: self.log(
                "investigation", f"investigation was truncated: {reason}"
            ),
        )
        state = drive_to_settled(
            lambda: gen.run(self.intent, answers=dict(self.answers)),
            lambda reply: gen.run(self.intent, resume=reply),
            self._spec_policy,
            limit=self.drive_limit,
        )
        if not isinstance(state, dict) or state.get("drive_exhausted"):
            return False, {}, "spec drive exhausted"
        if not state.get("valid"):
            return False, state, (state.get("errors") or ["invalid spec"])
        return (
            True,
            state,
            issue_generator.completed_spec(state, allowed_path=self.spec_path),
        )

    @property
    def spec_path(self):
        return f"docs/specs/issue-{self.issue_id or 0}.md"

    def _plan_policy(self, interrupts, _state):
        if self.auto_approve_plan:
            return {"decision": "approve"}
        payload = final_interrupt(interrupts)
        return {"decision": "approve", "plan": payload.get("plan", "")}

    def make_coder(
        self, brief, worktree_root=None, repair_notes="", *, parent_files=None
    ):
        """Build an InitCoderGraph; repair cycles reuse worktree_root."""
        import coder
        import issue_generator

        spec_path = self.spec_path
        allowed = {
            os.path.normpath(path): create
            for path, create in issue_generator.allowed_file_entries(brief).items()
            if not os.path.normpath(path).startswith("docs/specs/")
        }
        scopes = {}
        baseline = None

        def implement(task, plan, root, errors):
            edit_files, verify_only = scopes[plan]
            prompt = (
                f"{task}\n\nPlan:\n{plan}\n\n"
                f"Repair notes:\n{repair_notes}\n\nErrors:\n{errors}"
            )
            kwargs = {}
            if getattr(self, "current_model_tier", None):
                kwargs["model_tier"] = self.current_model_tier
            kwargs["first_edit"] = edit_files
            kwargs["verify_only"] = verify_only
            if errors or repair_notes:
                kwargs["repair"] = True
                kwargs["repair_files"] = tuple(edit_files)
            elif baseline or root == self.checkpoint.get("inputs", {}).get("worktree"):
                kwargs["prior_files"] = coder.existing_implementation_files(
                    root, edit_files, committed=True
                )
            meter = {}
            try:
                result = coder.run_coder(
                    root,
                    prompt,
                    coder.build_system(root, ""),
                    f"{self.thread_id}-edit-{time.time_ns()}",
                    coder._timeout(),
                    repo=self._repo_slug(),
                    call_budget=self.calls_left(),
                    meter=meter,
                    cli_fallback=self.cli_fallback,
                    issue=(
                        f"{self._repo_slug()}#{self.issue_id}"
                        if self.issue_id and self._repo_slug()
                        else None
                    ),
                    run_id=self.thread_id,
                    stage="code",
                    cli_verify_fn=self.pre_audit_check,
                    verify_stalls=True,
                    **kwargs,
                )
            except Exception as exc:
                self.verification_evidence = coder.turn_verification_evidence(
                    meter, self._repo_slug()
                )
                if coder.is_call_cap(exc):
                    self.stage_exhausted = True
                    raise RuntimeError(
                        "coder model-call budget exhausted after "
                        f"{meter.get('calls', 0)} calls in this turn "
                        f"({meter.get('continuations', 0)} continuations)"
                    ) from exc
                raise
            finally:
                self.stage_calls += meter.get("calls", 0)
                self.stage_continuations += meter.get("continuations", 0)
            summary, usage, calls, started, label, trace, verified, _ = result
            self.verification_evidence = coder.turn_verification_evidence(
                meter, self._repo_slug(), trace
            )
            provider, _, model = label.partition(":")
            graph.last_model_spec = {"provider": provider, "model": model}
            ledger.record(
                "pipeline.py",
                label,
                f"{self.thread_id}-edit",
                [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": summary},
                ],
                started,
                extra={
                    "worktree": root,
                    "trace": trace,
                    "verified": verified,
                    **({} if verified else {"error": UNVERIFIED_CODER}),
                },
                usage=usage,
                calls=calls,
            )
            if not verified:
                raise RuntimeError(UNVERIFIED_CODER)
            return summary

        def plan(task, root, context):
            context = {
                **self.answers,
                **context,
                "first_edit_plan": not repair_notes,
                "allowed_files": allowed,
                "generated_spec_path": spec_path,
                "model_tier": getattr(self, "current_model_tier", "fast"),
            }
            if repair_notes:
                context["repair_notes"] = repair_notes
            if self._repo_slug():
                context.setdefault("repo", self._repo_slug())
            planner = self.plan_fn or coder._default_plan_fn
            result = dict(planner(task, root, context))
            if result.get("plan", "").startswith("BLOCKED:"):
                raise InvalidPlan(result["plan"])
            if not coder.marked_plan_files(result.get("plan", "")):
                raise InvalidPlan("coder plan has no [files: ...] markers")
            plan_text = result["plan"]
            edit_files, verify_only = scopes[plan_text] = planned_scope(
                root, plan_text, allowed, spec_path
            )
            commands = list(result.get("verification_commands", ()))
            commands.extend(
                coder.targeted_checks(root, verify_only, self._repo_slug(), brief=brief)
            )
            for argv in (
                *(
                    shlex.split(cmd)
                    for cmd in (*commands, *coder.extract_verification_commands(brief))
                ),
                *self.verification_commands,
            ):
                if not coder._spec_command_targets_exist(root, argv):
                    raise InvalidPlan(f"missing planned test path: {shlex.join(argv)}")
            result["verification_commands"] = list(dict.fromkeys(commands))
            result["allowed_files"] = list(edit_files)
            return result

        context = dict(self.answers)
        if repair_notes:
            context["repair_notes"] = repair_notes
        brief_with_rag = brief
        if not allowed and not issue_generator.evidence_cites_repo_file(
            brief, self.repo
        ):
            import retrieval

            rag_hits = retrieval.search_td(brief, self.repo, top_k=5)
            if (
                rag_hits
                and not rag_hits.startswith("no doc hits")
                and not rag_hits.startswith("doc search unavailable")
            ):
                brief_with_rag = (
                    f"{brief}\n\n### Grounded Code Context (RAG):\n{rag_hits}"
                )
        graph = coder.InitCoderGraph(
            self.repo,
            self.issue_id or 0,
            brief_with_rag,
            plan_fn=plan,
            implement_fn=self.implement_fn or implement,
            td_runner=lambda args, cwd: self.td_run(list(args), cwd or self.repo),
            thread_id=f"{self.thread_id}-coder-{int(time.time())}",
            max_fix_loops=0,
            max_replans=0,
            scope_check=(
                lambda root, planned: subbrief_scope(
                    root, baseline, parent_files, planned, spec_path
                )
            )
            if parent_files is not None
            else None,
        )
        if worktree_root:
            # Same-worktree repair: skip provisioning, reuse the root
            # (coder.py is frozen by Issue 7 scope; this rebind is the
            # documented repair seam, covered by tests).
            graph.provision_worktree = lambda _root=worktree_root: (_root, None)
        provision = graph.provision_worktree

        def provision_with_spec():
            nonlocal baseline
            root, error = provision()
            if not error and parent_files is not None:
                baseline = subprocess.check_output(
                    ["git", "-C", root, "rev-parse", "HEAD"], text=True
                ).strip()
            if not error and (not worktree_root or self.task_id):
                issue_generator.write_spec(os.path.join(root, spec_path), brief)
            return root, error

        graph.provision_worktree = provision_with_spec
        graph._pipeline_context = context
        return graph

    def stage_code(
        self, brief, worktree_root=None, repair_notes="", *, parent_files=None
    ):
        from coder import StalledVerificationFailed

        graph = self.make_coder(
            brief, worktree_root, repair_notes, parent_files=parent_files
        )
        try:
            state = drive_to_settled(
                graph.run, graph.run, self._plan_policy, limit=self.drive_limit
            )
        except (InvalidPlan, StalledVerificationFailed) as exc:
            return False, {"fatal": str(exc)}, worktree_root
        if not isinstance(state, dict) or state.get("drive_exhausted"):
            return False, state, "coder drive exhausted"
        if state.get("fatal"):
            return False, state, state["fatal"]
        if not state.get("valid"):
            return False, state, (state.get("errors") or ["coder invalid"])
        return True, state, state.get("worktree_root", "") or worktree_root

    # -- coder budget -------------------------------------------------

    def calls_left(self):
        used = self.budget["parent"]["calls_used"] if self.budget else 0
        return MAX_CALLS_PER_PARENT - used - self.stage_calls

    def _sub_continuations(self):
        return self._current_sub["continuations"] if self._current_sub else 0

    def _save_budget(self):
        if self.budget:
            write_budget(self.budget_path, self.budget)

    def _begin_stage(self, sub):
        self._current_sub = sub
        self.stage_calls = 0
        self.stage_continuations = 0
        self.stage_exhausted = False
        self.verification_evidence = []
        self._test_checks = {}

    def _end_stage(self, sub):
        """Fold this stage_code run's calls into the sub-brief and parent."""
        if sub is not None:
            sub["calls"] += self.stage_calls
            sub["continuations"] += self.stage_continuations
        parent = self.budget["parent"]
        parent["calls_used"] += self.stage_calls
        parent["exhausted"] = parent["exhausted"] or self.stage_exhausted
        self._save_budget()

    def _mark(self, sub, status, verification=""):
        sub["status"] = status
        sub["verified"] = status == "done"
        sub["verification"] = verification
        self._save_budget()

    def _partial(self):
        subs = self.budget["sub_briefs"]
        return {
            "done": [
                a for sub in subs if sub["status"] == "done" for a in sub["acceptance"]
            ],
            "not_done": [
                a for sub in subs if sub["status"] != "done" for a in sub["acceptance"]
            ],
        }

    def _classify_failure(self, reason):
        msg = str(reason).lower()
        if any(
            term in msg
            for term in (
                "429",
                "502",
                "no provider available",
                "cooldown",
                "rate limit",
                "ratelimit",
                "overloaded",
                "tier exhausted",
                "503",
                "upstream http 402",
                "upstream http 403",
                "upstream http 404",
                "upstream payment required",
                "key limit",
                "timeout",
                "timed out",
                "connection error",
                "connection refused",
                "connection reset",
                "no synced eligible",
                "run twt sync",
                "catalog",
                "provider mismatch",
                "not served",
            )
        ):
            return LIMITED
        return BLOCKED

    def _coder_stopped(self, sub, reason, worktree, audit_cycles, started, **extra):
        """Result for a failed or budget-stopped coder stage (no PR)."""
        if (
            self.stage_exhausted
            or self.budget["parent"]["calls_used"] >= MAX_CALLS_PER_PARENT
        ):
            self._mark(sub, "exhausted", reason)
            self.budget["parent"]["exhausted"] = True
            self._save_budget()
            status = BUDGET_EXHAUSTED
            reason = (
                f"{reason}; {self.budget['parent']['calls_used']}/"
                f"{MAX_CALLS_PER_PARENT} calls used; update the issue or branch before retrying"
            )
        else:
            self._mark(sub, "failed", str(reason)[:200])
            status = self._classify_failure(reason)
        split = len(self.budget["sub_briefs"]) > 1
        partial = self._partial() if split or status not in (BLOCKED, LIMITED) else None
        return self._result(
            status, worktree, reason, audit_cycles, started, partial=partial, **extra
        )

    def pre_audit_check(self, worktree_root):
        """Run fast, deterministic pre-audit checks before invoking AuditorGraph.

        Checks:
        1. Python AST/syntax on modified .py files -> 'mechanical' failure
        2. Verification commands (diff-scoped tests/linter) -> 'test_failure' or 'mechanical'

        Returns (passed: bool, failure_class: str | None, reason: str).
        """
        if self.pre_audit_fn is not None:
            return self.pre_audit_fn(worktree_root)
        import ast
        from coder import CONFIG_CHECK_SUFFIXES

        # 1. AST syntax validation on modified .py files
        try:
            diff_proc = subprocess.run(
                ["git", "diff", "--name-only", "origin/main", "--", "."],
                cwd=worktree_root,
                capture_output=True,
                text=True,
                check=False,
            )
        except Exception as exc:
            return False, "mechanical", f"could not list changed files: {exc}"
        if diff_proc.returncode != 0:
            detail = (diff_proc.stderr or "").strip()[:200]
            return (
                False,
                "mechanical",
                f"could not list changed files (git diff exit {diff_proc.returncode}): {detail}",
            )
        changed_files = [
            f.strip() for f in (diff_proc.stdout or "").splitlines() if f.strip()
        ]

        for rel_path in changed_files:
            if rel_path.endswith(".py"):
                full_path = os.path.join(worktree_root, rel_path)
                if os.path.isfile(full_path):
                    try:
                        with open(full_path, "r", encoding="utf-8") as handle:
                            ast.parse(handle.read(), filename=rel_path)
                    except SyntaxError as syn_err:
                        err_msg = (
                            f"SyntaxError in {rel_path}:{syn_err.lineno}: {syn_err.msg}"
                        )
                        return False, "mechanical", err_msg

        # 2. Deterministic verification commands
        config_checks = [
            ("parse_config", path)
            for path in changed_files
            if Path(path).suffix in CONFIG_CHECK_SUFFIXES
            and Path(worktree_root, path).is_file()
        ]
        for argv in [*config_checks, *self.verification_commands]:
            try:
                proc = subprocess.run(
                    s5tools.exec_argv(argv),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    cwd=worktree_root,
                    check=False,
                )
                if s5tools.is_test_command(argv):
                    self._test_checks[tuple(argv)] = proc.returncode == 0
                if proc.returncode != 0:
                    output = ((proc.stderr or "") + (proc.stdout or ""))[-2000:]
                    cmd_str = " ".join(argv)
                    f_class = (
                        "mechanical" if argv[0] == "parse_config" else "test_failure"
                    )
                    if "SyntaxError" in output or "IndentationError" in output:
                        f_class = "mechanical"
                    return (
                        False,
                        f_class,
                        f"Command '{cmd_str}' failed (exit {proc.returncode}):\n{output}",
                    )
            except Exception as exc:
                if s5tools.is_test_command(argv):
                    self._test_checks[tuple(argv)] = False
                return (
                    False,
                    "mechanical",
                    f"Verification command {argv} execution error: {exc}",
                )

        return True, None, ""

    def _audit_policy(self, interrupts, state):
        import auditor

        if not auditor.review_verified(state.get("findings")):
            return {
                "decision": "reject",
                "notes": "semantic review did not verify the changes",
            }
        if auditor.blocking_findings(state.get("findings", "")):
            return {"decision": "reject", "notes": "blocking semantic findings"}
        if self.review_fn is not None:
            return self.review_fn(final_interrupt(interrupts), state)
        if state.get("valid") and not state.get("errors"):
            return {"decision": "approve"}
        notes = "; ".join(state.get("errors", []) or ["audit failed"])
        return {"decision": "reject", "notes": notes}

    def stage_audit(self, worktree_root):
        import auditor

        gen = auditor.AuditorGraph(
            worktree_root,
            audit_fn=self.audit_fn,
            td_runner=lambda args: self.td_run(list(args), worktree_root),
            # A rejection ends the stage and the run.
            max_loops=1,
            preview_url=self.preview_url,
            spec_file=self.spec_path,
            verification_evidence=self.verification_evidence,
            thread_id=f"{self.thread_id}-audit-{int(time.time())}",
        )
        state = drive_to_settled(
            gen.run, gen.run, self._audit_policy, limit=self.drive_limit
        )
        if not isinstance(state, dict) or state.get("drive_exhausted"):
            return BLOCKED, state, "audit drive exhausted"
        if not state.get("valid"):
            return BLOCKED, state, (state.get("errors") or ["gate failed"])
        verdict = state.get("verdict", {}) or gen.build_verdict(dict(state))
        status = verdict.get("status", CHANGES_REQUESTED)
        detail = verdict.get("findings", "")
        try:
            semantic = json.loads(detail)
        except (ValueError, TypeError):
            semantic = {}
        if isinstance(semantic, dict) and semantic.get("truncated") is True:
            return BLOCKED, state, detail
        if status != APPROVED:
            detail = "; ".join(verdict.get("errors", [])) or detail or "audit rejected"
        return status, state, detail

    def stage_submit(self, worktree_root, title, body=""):
        """Submit via td agent submit-pr. Returns (ok, url-or-error)."""
        prep = prepare_worktree_for_submit(
            self.repo,
            worktree_root,
            log_fn=lambda msg: self.log("submit", msg),
            evidence_fn=self._record_format_evidence,
        )
        if not prep:
            return False, f"submit preparation failed: {prep.detail}"
        argv = [
            "--json",
            "agent",
            "submit-pr",
            "--worktree",
            worktree_root,
            "--title",
            title,
            "--body",
            body,
        ]
        if self.issue_id:
            argv += ["--issue", str(self.issue_id)]
        code, out = self.td_run(argv, self.repo)
        if code != 0:
            return False, out or f"td agent submit-pr exited with code {code}"
        payload, error = parse_json_output(out)
        if error:
            return False, error
        url = (payload or {}).get("url") or (payload or {}).get("pr_url")
        if isinstance(url, str) and PR_URL.fullmatch(url):
            self._opened_pr_url = url
        return True, url or json.dumps(payload)

    def stage_cleanup(self, worktree_root):
        """Remove the worktree. Returns (ok, error-or-empty)."""
        code, out = self.td_run(
            ["worktree", "remove", worktree_root, "--json"], self.repo
        )
        if code != 0:
            return False, out[:300]
        return True, ""

    def _await_if_paused(self, poll_s=0.5, timeout_s=30.0):
        """Block while a human has taken over the shared browser head.

        The pause signal comes from POST /api/agent/pause (first
        pointerdown/keydown on the co-browsing canvas). No browser
        mutations run until resume. On resume the refresh flag is
        cleared; no snapshot is captured here because this layer holds
        no element references -- stage_audit re-gathers impact fresh
        on the post-takeover DOM. Raises TimeoutError when timeout_s
        expires while still paused.
        """
        start = time.time()
        paused, _refresh = read_pause_state()
        was_paused = paused
        while paused:
            if timeout_s is not None and time.time() - start > timeout_s:
                raise TimeoutError("agent still paused by user")
            self.log("paused", "manual takeover active; standing by")
            time.sleep(poll_s)
            paused, _refresh = read_pause_state()
        _paused, refresh = read_pause_state()
        if refresh or was_paused:
            clear_refresh_flag()
            self.log("resumed", "post-takeover state accepted; continuing")

    def run(self):
        """Execute all stages; returns a result dict (never raises)."""
        started = time.time()
        if self.require_claim and not get_active_claim(
            issue_id=self.issue_id, thread_id=self.thread_id, repo=self._repo_slug()
        ):
            return self._result(
                BLOCKED,
                "",
                "refusing execution: no active ledger claim found in canonical ledger",
                0,
                started,
            )
        receipts = None
        try:
            with twt_receipts.run(self.thread_id) as receipts:
                result = self._run_guarded()
            if receipts.error:
                result.update(
                    status=BLOCKED,
                    detail=f"TwT receipt reconciliation failed: {receipts.error}",
                )
        except Exception as exc:
            result = self._result(
                BLOCKED,
                "",
                f"TwT receipt settlement failed: {exc}",
                0,
                started,
            )
        self._record_outcome(result, receipts.ids if receipts is not None else set())
        return result

    def _record_outcome(self, result, trace_ids):
        checks = {}
        repo = self._repo_slug()
        for check in self.verification_evidence:
            if check.get("stale"):
                continue
            argv = s5tools.parse_check_command(check["command"], repo)
            if s5tools.is_test_command(argv):
                checks[tuple(argv)] = check["passed"]
        checks.update(self._test_checks)
        url = self._opened_pr_url or result["submit_url"]
        history_ledger.append(
            {
                "kind": "pipeline-run",
                "repo": repo.removeprefix("arii/"),
                "prompt": brief_title(self.intent),
                "status": result["status"],
                "test_status": ("passed" if all(checks.values()) else "failed")
                if checks
                else "not run",
                "submit_url": url
                if isinstance(url, str) and PR_URL.fullmatch(url)
                else "",
                "ledger_rows": _count_run_rows(self.thread_id, trace_ids),
            }
        )

    def _run_guarded(self):
        started = time.time()
        try:
            return self._run(started)
        except Exception as exc:
            self.log("pipeline", f"EXC {type(exc).__name__}: {exc}")
            status = self._classify_failure(exc)
            prefix = (
                "gateway tier exhausted: " if status == LIMITED else "pipeline error: "
            )
            return self._result(status, "", f"{prefix}{exc}", 0, started)

    def _next_tier(self, attempt, failure_class):
        """choose_model_tier, except a strong start never drops back to fast."""
        tier, used = choose_model_tier(
            attempt=attempt,
            failure_class=failure_class,
            escalations_used=self.escalations_used,
            max_escalations=self.max_escalations,
        )
        return ("strong" if self.start_model_tier == "strong" else tier), used

    def _run(self, started):
        self._load_checkpoint()
        if not self.checkpoint:
            ok, reason = self.stage_init()
            if not ok:
                self.log("init", f"BLOCKED: {reason}")
                return self._result(BLOCKED, "", reason, 0, started)
            self.log("init", "td init ready")
            self._save_checkpoint(stage="init")
        else:
            self.log("init", "resumed")

        spec = self.checkpoint.get("spec")
        if spec:
            ok, _spec_state = True, {}
            self.log("spec", "resumed")
        else:
            ok, _spec_state, spec = self.stage_spec()
        if not ok:
            errors = (
                _spec_state.get("errors")
                if isinstance(_spec_state, dict)
                else _spec_state
            )
            reason = errors or spec or "spec failed"
            if isinstance(reason, (list, tuple)):
                reason = "; ".join(str(error) for error in reason) or "spec failed"
            status = self._classify_failure(reason)
            self.log("spec", f"{status}: {reason}")
            return self._result(status, "", reason, 0, started)
        if not isinstance(spec, str) or not spec.strip():
            self.log("spec", "BLOCKED: spec stage returned no text")
            return self._result(BLOCKED, "", "spec stage returned no text", 0, started)
        self.log("spec", f"validated ({len(spec)} chars)")
        try:
            path = spec_evidence_path(self.thread_id, per_attempt=bool(self.task_id))
            save_validated_spec(path, spec)
        except SpecEvidenceError as exc:
            reason = f"pipeline error: {exc}. Fix the run evidence directory and retry."
            self.log("spec", f"BLOCKED: {reason}")
            return self._result(BLOCKED, "", reason, 0, started)

        if not self.checkpoint.get("spec"):
            self._save_checkpoint(stage="spec", spec=spec)

        worktree = self._issue_worktree() if self.task_id else ""
        completed = self.checkpoint.get("stage")
        if worktree and completed != "submit":
            merged = merge_worktree_base(worktree, "origin/main")
            if not merged:
                self.log("code", f"BLOCKED: {merged.detail}")
                return self._result(BLOCKED, worktree, merged.detail, 0, started)
            if (
                completed == "audit"
                and self.checkpoint["inputs"]["head"]
                != subprocess.check_output(
                    ["git", "-C", worktree, "rev-parse", "HEAD"], text=True
                ).strip()
            ):
                completed = "code"
            self._save_checkpoint(stage=completed)
        audit_cycles = 0
        repair_cycles = 0
        detail = self.checkpoint.get("repair_notes", "")

        subs = None
        if over_budget(spec, self.spec_path):
            subs = split_brief(spec)
            if subs is None:
                lines, files = brief_size(spec, self.spec_path)
                self.budget = new_budget(
                    [{"id": 1, "title": brief_title(spec), "acceptance": []}]
                )
                self._mark(self.budget["sub_briefs"][0], "failed", "unsplittable")
                reason = (
                    f"brief is over budget ({lines} lines, {files} files; limits "
                    f"{BRIEF_LINE_BUDGET} lines, {BRIEF_FILE_BUDGET} files) and has "
                    "fewer than 2 acceptance items so it cannot be split. Add an "
                    "'Acceptance' list with at least 2 independent items, or split "
                    "the issue by hand."
                )
                self.log("split", f"BLOCKED: {reason}")
                return self._result(BUDGET_UNSPLITTABLE, "", reason, 0, started)
        if subs is None:
            subs = [
                {
                    "id": 1,
                    "title": brief_title(spec),
                    "brief": spec,
                    "acceptance": acceptance_items(spec) or [brief_title(spec)],
                }
            ]
        self.budget = self.checkpoint.get("budget") or new_budget(subs)
        if (
            len(subs) == 1
            and len(self.budget["sub_briefs"]) > 1
            and completed != "submit"
        ):
            parent = {**self.budget["parent"], "verified": False}
            self.budget = new_budget(subs)
            self.budget["parent"].update(parent)
            completed = "spec"
            detail = ""
            self._save_checkpoint(stage=completed, repair_notes="")
        self._save_budget()
        split = len(subs) > 1
        approved = completed in ("audit", "submit")
        precoded = completed == "code"
        if split and not (precoded or approved):
            import issue_generator

            parent_files = {
                os.path.normpath(path)
                for path in issue_generator.allowed_file_entries(spec)
            }
            self.log("split", f"{len(subs)} sub-briefs")
            for sub, record in zip(subs, self.budget["sub_briefs"]):
                if record["status"] == "done":
                    continue
                self._await_if_paused()
                if self.budget["parent"]["calls_used"] >= MAX_CALLS_PER_PARENT:
                    self.stage_exhausted = True
                    return self._coder_stopped(
                        record, "parent call cap reached", worktree, 0, started
                    )
                self._begin_stage(record)
                ok, _code_state, root = self.stage_code(
                    sub["brief"],
                    worktree_root=worktree or None,
                    parent_files=parent_files,
                )
                self._end_stage(record)
                if not ok:
                    reason = (
                        _code_state
                        if isinstance(_code_state, str)
                        else (
                            (
                                isinstance(_code_state, dict)
                                and (
                                    _code_state.get("fatal")
                                    or "; ".join(_code_state.get("errors") or [])
                                    or None
                                )
                            )
                            or "coder failed"
                        )
                    )
                    self.log("code", f"BLOCKED (part {record['id']}): {reason}")
                    return self._coder_stopped(
                        record,
                        reason,
                        (_code_state.get("worktree_root") or worktree)
                        if isinstance(_code_state, dict)
                        else worktree,
                        0,
                        started,
                    )
                worktree = root
                pre_ok, failure_class, reason = self.pre_audit_check(worktree)
                if not pre_ok:
                    self.log("pre_audit", f"FAILED ({failure_class}): {reason[:200]}")
                    self._mark(
                        record, "failed", f"pre-audit {failure_class}: {reason}"[:200]
                    )
                    return self._result(
                        BLOCKED,
                        worktree,
                        f"sub-brief {record['id']} failed pre-audit {failure_class}: {reason}",
                        0,
                        started,
                        partial=self._partial(),
                    )
                edits = _code_state["gate"]["scope"]["modified_files"]
                if edits:
                    for args in (
                        ["add", "-A", "--", *edits],
                        [
                            "commit",
                            "--only",
                            "-m",
                            f"Complete sub-brief {record['id']}",
                            "--",
                            *edits,
                        ],
                    ):
                        proc = subprocess.run(
                            ["git", "--literal-pathspecs", "-C", worktree, *args],
                            capture_output=True,
                            text=True,
                        )
                        if proc.returncode:
                            return self._coder_stopped(
                                record,
                                f"git {args[0]} failed: {proc.stderr or proc.stdout}",
                                worktree,
                                0,
                                started,
                            )
                self._mark(record, "done", "run_check passed; pre-audit passed")
                self.log("code", f"part {record['id']} done worktree={worktree}")
                self._save_checkpoint()
            # The auditor reads the spec file: restore the whole brief.
            issue_generator.write_spec(os.path.join(worktree, self.spec_path), spec)
            precoded = not detail
            if precoded:
                self._save_checkpoint(stage="code")
        while not approved:
            self._await_if_paused()
            if precoded:
                precoded = False
            else:
                record = self.budget["sub_briefs"][-1]
                if self.budget["parent"]["calls_used"] >= MAX_CALLS_PER_PARENT:
                    self.stage_exhausted = True
                    return self._coder_stopped(
                        record,
                        "parent call cap reached",
                        worktree,
                        audit_cycles,
                        started,
                        repair_cycles=repair_cycles,
                    )
                self._begin_stage(None if split else record)
                ok, _code_state, worktree = self.stage_code(
                    spec,
                    worktree_root=worktree or None,
                    repair_notes=detail,
                )
                self._end_stage(None if split else record)
                if not ok:
                    reason = (
                        _code_state
                        if isinstance(_code_state, str)
                        else (
                            (
                                isinstance(_code_state, dict)
                                and (
                                    _code_state.get("fatal")
                                    or "; ".join(_code_state.get("errors") or [])
                                    or None
                                )
                            )
                            or "coder failed"
                        )
                    )
                    self.log("code", f"BLOCKED: {reason}")
                    return self._coder_stopped(
                        record,
                        reason,
                        worktree,
                        audit_cycles,
                        started,
                        repair_cycles=repair_cycles,
                    )
                self.log("code", f"worktree={worktree}")
                self._await_if_paused()

                # Deterministic pre-audit gate (#1403)
                pre_ok, failure_class, reason = self.pre_audit_check(worktree)
                if not pre_ok:
                    self.log("pre_audit", f"FAILED ({failure_class}): {reason[:200]}")
                    return self._result(
                        BLOCKED,
                        worktree,
                        f"pre-audit {failure_class}: {reason}",
                        audit_cycles,
                        started,
                    )
                self._save_checkpoint(stage="code", repair_notes="")

            status, _audit_state, detail = self.stage_audit(worktree)
            if status == APPROVED:
                self.log("audit", "APPROVED")
                for record in self.budget["sub_briefs"]:
                    if record["status"] != "done":
                        self._mark(record, "done", "audit approved")
                self.budget["parent"]["verified"] = True
                self._save_budget()
                self._save_checkpoint(stage="audit", repair_notes="")
                break
            self.log("audit", f"{status}: {detail[:200]}")
            reason = "; ".join(map(str, detail)) if isinstance(detail, list) else detail
            return self._result(status, worktree, reason, audit_cycles + 1, started)

        receipts = twt_receipts.current.get()
        if receipts is not None:
            receipts.reconcile()
            if receipts.error:
                return self._result(
                    BLOCKED,
                    worktree,
                    f"TwT receipt reconciliation failed: {receipts.error}",
                    audit_cycles,
                    started,
                )

        submit_url = self.checkpoint.get("submit_url", "")
        if completed == "submit":
            self._opened_pr_url = submit_url
            self.log("submit", "resumed")
        elif self.submit_pr:
            title = (self.intent[:70] + "...") if len(self.intent) > 70 else self.intent
            ok, submit_url = self.stage_submit(worktree, title, spec[:500])
            self.log("submit", submit_url if ok else f"FAILED: {submit_url}")
            if not ok:
                if (
                    "No changes to submit" in submit_url
                    or "branch matches base" in submit_url
                ):
                    evidence = (
                        "No changes to submit (branch matches base): verified changes "
                        "already present on base branch after merging main"
                    )
                    self.log("submit", f"ALREADY_MERGED: {evidence}")
                    detail = (
                        f"{detail}; submit: {evidence}"
                        if detail
                        else f"submit: {evidence}"
                    )
                    submit_url = ""
                else:
                    return self._result(
                        CHANGES_REQUESTED,
                        worktree,
                        f"submit failed: {submit_url}",
                        audit_cycles,
                        started,
                        submit_url="",
                    )
            if ok:
                self._save_checkpoint(stage="submit", submit_url=submit_url)
        ok = False
        if self.keep_worktree:
            self.log("cleanup", "retained")
        else:
            ok, error = self.stage_cleanup(worktree)
            self.log("cleanup", "removed" if ok else f"FAILED: {error}")
        if self.require_receipts:
            missing_receipts = []
            checks = {}
            repo = self._repo_slug()
            for check in self.verification_evidence:
                if check.get("stale"):
                    continue
                argv = s5tools.parse_check_command(check["command"], repo)
                checks[tuple(argv)] = bool(check.get("passed"))
            checks.update(self._test_checks)
            if not checks or not any(checks.values()):
                missing_receipts.append("exit-0 verification command")

            url = self._opened_pr_url or submit_url
            if not url or not (
                PR_URL.fullmatch(url) or url.startswith("https://github.com/")
            ):
                missing_receipts.append("PR URL")

            receipts = twt_receipts.current.get()
            trace_ids = self.prior_trace_ids | (
                receipts.ids if receipts is not None else set()
            )
            if receipts is None or receipts.error:
                missing_receipts.append("reconciled TwT cost receipt")
            elif (ceiling := os.environ.get("NEBIUS_SPEND_CAP_USD")) is not None:
                cap = float(ceiling)
                if not math.isfinite(cap) or cap <= 0:
                    raise ValueError("NEBIUS_SPEND_CAP_USD must be finite and positive")
                if runs.total_metered_spend(ledger.LEDGER)["spent"] > cap:
                    missing_receipts.append(
                        f"reconciled TwT cost receipt within ${cap:.2f} cap"
                    )

            ledger_rows = _count_run_rows(self.thread_id, trace_ids)
            if ledger_rows is None or ledger_rows < 1:
                missing_receipts.append("canonical ledger entry")

            if missing_receipts:
                reason = f"missing required receipts: {', '.join(missing_receipts)}"
                self.log("pipeline", f"BLOCKED: {reason}")
                return self._result(
                    BLOCKED,
                    worktree,
                    reason,
                    audit_cycles,
                    started,
                    submit_url=submit_url,
                    cleaned=ok,
                )
        return self._result(
            APPROVED,
            worktree,
            detail,
            audit_cycles,
            started,
            submit_url=submit_url,
            cleaned=ok,
        )

    def _result(
        self,
        status,
        worktree,
        detail,
        audit_cycles,
        started,
        submit_url="",
        cleaned=False,
        repair_cycles=None,
        partial=None,
    ):
        result = {
            "status": status,
            "worktree": worktree,
            "detail": (detail if isinstance(detail, str) else json.dumps(detail))[:500],
            "audit_cycles": audit_cycles,
            "repair_cycles": repair_cycles
            if repair_cycles is not None
            else audit_cycles,
            "submit_url": submit_url,
            "cleaned": cleaned,
            "elapsed_s": round(time.time() - started, 2),
            "events": list(self.events),
            "budget": self.budget,
        }
        if partial is not None:
            result["partial"] = partial
        if getattr(self, "format_evidence", None):
            result["format_evidence"] = self.format_evidence
        return result
