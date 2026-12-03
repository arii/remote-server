"""Check execution and completion gates for the session coder."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time

from backend.shared import queue_audit
from backend.shared.s5tools import (
    CHECK_OUTPUT_LIMIT,
    CHECK_TIMEOUT,
    UNITTEST_PREFIX,
    check_invocation,
    configured_checks_text,
    integration_commands,
    is_test_command,
    parse_configured_check,
    verification_env,
)

from coder_tools import (
    CoderBudgetExceeded,
    MUTATING_TOOLS,
    _truncate_tool_output,
    assert_inside,
    worktree_file_key,
)

DEFAULT_VERIFY_ROUNDS = 2


# Dithering guard (#1160 gap 3, #1176): this many consecutive
# identical unproductive run_check calls means the agent is spinning,
# not progressing — the tool tells it to stop, and the verify loop
# refuses further re-prompts. Unproductive is failing (nonzero exit)
# or an empty success (exit 0 with no output: the command is not
# seeing what the agent expects). A success with output still resets.
DITHER_THRESHOLD = 3

# Re-prompt sent when a coder turn finishes with no passing run_check
# in the trace. Same thread, so the agent sees its own prior work.
VERIFIED_EDIT_NOTICE = (
    "Verification passed for your edits. Reply DONE now with a one-line summary."
)


def build_check_tool(worktree, written_files=None, repo=None, *, deadline=None):
    """run_check tool: configured verification commands in the worktree."""
    from langchain_core.tools import tool  # noqa: E402

    allowed = configured_checks_text(repo)
    # Per-tool dither streak: consecutive identical failing,
    # empty-success, or unchanged-output (#1374) commands. Any
    # different command or a success with new output resets it, and
    # so does an actual edit observed through written_files.
    spin = {"last": None, "streak": 0, "last_out": None, "state": None}
    results = getattr(written_files, "failed_checks", {})
    timeouts = getattr(written_files, "check_timeouts", set())

    @tool
    def run_check(command: str) -> str:
        """Run a configured verification command in the worktree.

        Args:
            command: Full command line; must exactly match one of:
                {allowed}.
        """
        try:
            argv = parse_configured_check(command, repo)
        except ValueError as exc:
            return f"REJECTED: bad command line: {exc}"
        tracker = written_files if isinstance(written_files, WriteTracker) else None
        generation = tracker.mutations if tracker is not None else None
        audit = queue_audit.current.get()
        state = audit.fingerprint() if audit and audit.worktree else generation
        key = (state, tuple(argv))
        if key in results:
            return results[key]
        timeout = (
            CHECK_TIMEOUT
            if deadline is None
            else min(CHECK_TIMEOUT, deadline - time.monotonic())
        )

        try:
            if timeout <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            with verification_env(worktree, repo) as env:
                executable, cwd = check_invocation(worktree, argv, repo)
                proc = subprocess.run(
                    executable,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=env,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            if tracker is not None:
                tracker.record_check(argv, False, generation)
            result = f"TIMEOUT after {max(0, timeout):g}s: {command[:200]}"
            if key in timeouts:
                results[key] = result
            timeouts.add(key)
            return result
        except FileNotFoundError as exc:
            if tracker is not None:
                tracker.record_check(argv, False, generation)
            results[key] = f"exec failed: {exc}"
            return results[key]
        except OSError as exc:
            if tracker is not None:
                tracker.record_check(argv, False, generation)
            results[key] = f"exec failed: {exc}"
            return results[key]
        output = (proc.stdout or "") + (proc.stderr or "")
        out = _truncate_tool_output(output, limit=CHECK_OUTPUT_LIMIT)
        result = f"exit={proc.returncode}\n{out}"
        if proc.returncode:
            results[key] = result
        empty_success = proc.returncode == 0 and not out.strip()
        if state != spin["state"]:
            spin["state"] = state
            spin["streak"] = 0
            spin["last_out"] = None
        cmd_key = shlex.join(argv)
        unchanged_success = (
            proc.returncode == 0
            and not empty_success
            and cmd_key == spin["last"]
            and spin["last_out"] is not None
            and out == spin["last_out"]
        )
        unproductive = proc.returncode != 0 or empty_success or unchanged_success
        if cmd_key == spin["last"] and unproductive:
            spin["streak"] += 1
        else:
            spin["streak"] = 0 if not unproductive else 1
        spin["last"] = cmd_key
        if proc.returncode == 0:
            spin["last_out"] = out
        if spin["streak"] >= DITHER_THRESHOLD:
            raise CoderBudgetExceeded(
                f"BLOCKED: run_check dithered on an identical unproductive command "
                f"{spin['streak']}x ({command[:200]}); fix the code or run a "
                f"different check, or report the blocker",
                recoverable_stall=True,
            )
        if tracker is not None:
            if is_test_command(argv):
                passed = (
                    proc.returncode == 0
                    and bool(output.strip())
                    and not re.search(r"(?m)^Ran 0 tests\b", output)
                )
            else:
                passed = proc.returncode == 0
            if (
                tracker.record_check(argv, passed, generation)
                and passed
                and tracker.verified(worktree, repo)
            ):
                result += "\n\n" + VERIFIED_EDIT_NOTICE
        return result

    run_check.description = run_check.description.format(allowed=allowed)
    return run_check


class WriteTracker(set):
    """written_files set with a mutation counter: re-edits to an
    already-tracked file still count, so the run_check dither guard
    resets after every actual edit, not just new files (#1374)."""

    def __init__(self):
        super().__init__()
        self.planned_files = set()
        self.verify_only = set()
        self.mutations = 0
        self.check_generation = 0
        self.checks = {}
        self.failed_checks = {}
        self.check_timeouts = set()
        self.verification_lock = threading.Lock()

    def record_check(self, argv, passed, generation):
        # Every executed check command counts, not just test suites:
        # static-only edits (docs, config, workflows) verify through
        # `git diff --check`, and ignoring those results made
        # config-only changes unverifiable by construction (#1489 class).
        # Per-file coverage is still enforced by verified(): a recorded
        # inspect command never stands in for a missing targeted check.
        if generation != self.mutations:
            return False
        if self.check_generation != generation:
            self.checks.clear()
            self.check_generation = generation
        command = tuple(argv)
        if command[:3] == UNITTEST_PREFIX:
            for module in command[3:]:
                self.checks[(*UNITTEST_PREFIX, module)] = passed
        else:
            self.checks[command] = passed
        return True

    def verified(self, worktree, repo):
        if (
            not self
            or self.check_generation != self.mutations
            or not self.checks
            or not all(self.checks.values())
        ):
            return False
        pending = self.planned_files - self
        if pending and pending - existing_implementation_files(worktree, pending):
            return False
        commands = integration_commands(repo)
        return bool(commands) and all(self.checks.get(argv) for argv in commands)


class StalledVerificationFailed(RuntimeError):
    def __init__(self, message, *, failures=()):
        super().__init__(message)
        self.failures = failures


def run_configured_verification(worktree, written_files, repo, recorder, deadline):
    run_check = build_check_tool(worktree, written_files, repo, deadline=deadline)
    with written_files.verification_lock:
        commands = integration_commands(repo)
        if not commands:
            raise StalledVerificationFailed(
                "BLOCKED: no configured verification commands"
            )
        failures = []
        for argv in dict.fromkeys(commands):
            command = shlex.join(argv)
            started = time.monotonic()
            args = {"command": command}
            invoke = getattr(run_check, "invoke", None)
            result = invoke(args) if callable(invoke) else run_check(command)
            recorder.tool_call(
                "run_check", args, time.monotonic() - started, True, result=result
            )
            check_passed = (
                written_files.checks.get(argv)
                if is_test_command(argv)
                else (result.startswith("exit=0\n") or result == "exit=0")
            )
            if not result.startswith("exit=0\n") or not check_passed:
                failures.append((argv, result))
        if failures:
            raise StalledVerificationFailed(
                "BLOCKED: configured verification failed:\n"
                + "\n\n".join(
                    f"{shlex.join(argv)}\n{output[-1600:]}" for argv, output in failures
                ),
                failures=failures,
            )


def verify_rounds():
    """Verify re-prompt bound from CODER_VERIFY_ROUNDS.

    Default 2; 0 disables re-prompts, not the completion gate.
    """
    try:
        return max(0, int(os.environ.get("CODER_VERIFY_ROUNDS", DEFAULT_VERIFY_ROUNDS)))
    except ValueError:
        return DEFAULT_VERIFY_ROUNDS


def trace_verification_evidence(trace_path, repo=None, *, earlier=()):
    evidence = [dict(check) for check in earlier]
    try:
        with open(trace_path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or event.get("type") != "tool_call":
                        continue
                    if event.get("name") in MUTATING_TOOLS:
                        for check in evidence:
                            check["stale"] = True
                        continue
                    if event.get("name") != "run_check":
                        continue
                    command = json.loads(event.get("args_preview", "{}"))["command"]
                    if not isinstance(command, str):
                        continue
                    parse_configured_check(command, repo)
                except (ValueError, TypeError, KeyError):
                    continue
                output = event.get("check_output", event.get("result_preview", ""))
                if not isinstance(output, str):
                    continue
                evidence.append(
                    {
                        "command": command,
                        "passed": event.get("ok") is True
                        and (output == "exit=0" or output.startswith("exit=0\n")),
                        "output": output[:CHECK_OUTPUT_LIMIT],
                        **(
                            {"output_truncated": True}
                            if event.get("check_output_truncated") is True
                            else {}
                        ),
                    }
                )
    except (OSError, TypeError):
        pass
    return evidence


def turn_verification_evidence(meter, repo, trace_path=None):
    evidence = []
    traces = (*meter.get("verification_traces", ()), trace_path or meter.get("trace"))
    for path in dict.fromkeys(traces):
        evidence = trace_verification_evidence(path, repo, earlier=evidence)
    return evidence


def trace_check_history(trace_path):
    """[(command, exit_code, output_empty, output_digest)] per run_check.

    Entries are in order, and only strictly consecutive tool_call
    events count toward a streak: any other tool call between two
    checks (an edit, a read) means the agent changed approach, not
    dithered. output_digest hashes the recorded result preview so
    unchanged repeated output is detectable; previews are bounded,
    so outputs differing only past the preview limit read as
    unchanged (conservative). Never raises: unreadable traces read
    as empty (no dither).
    """
    history = []
    try:
        with open(trace_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") != "tool_call":
                    continue
                if event.get("name") != "run_check":
                    history = []
                    continue
                preview = event.get("result_preview", "")
                text = preview if isinstance(preview, str) else ""
                match = re.match(r"exit=(\d+)", text)
                code = int(match.group(1)) if match else -1
                empty = code == 0 and (
                    text == "exit=0"
                    or (
                        text.startswith("exit=0\n")
                        and not text[len("exit=0\n") :].strip()
                    )
                )
                digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
                history.append((event.get("args_preview", ""), code, empty, digest))
    except (OSError, TypeError):
        return []
    return history


def _entry_unproductive(entry, previous=None):
    """True when a history entry shows no useful progress. Pure.

    Failing entries (nonzero exit) are always unproductive. Successful
    entries count when the trace records empty output, or when the
    output is identical to the previous entry for the same command:
    a repeated read-only inspection with no intervening progress
    (#1374). Legacy 2-tuples carry no output info, so a recorded
    pass still breaks the streak for them (the pre-#1176 contract);
    3-tuples carry no digest, so the unchanged-output rule applies
    only when both entries are 4-tuples. Never raises.
    """
    try:
        if len(entry) < 3:
            return entry[1] != 0
        if entry[1] != 0 or bool(entry[2]):
            return True
        return (
            previous is not None
            and len(entry) > 3
            and len(previous) > 3
            and entry[0] == previous[0]
            and entry[3] == previous[3]
        )
    except (TypeError, ValueError, IndexError):
        return False


def find_dithered_command(history, threshold=DITHER_THRESHOLD):
    """Dithering command in a check history, or None. Pure.

    Returns the command when the last `threshold` entries are the
    same command, all unproductive: failing, succeeding with empty
    output, or succeeding with output identical to the previous
    entry. The tail's first entry compares against the history entry
    right before it, so a repeated unchanged inspection is detected
    once its first observation falls out of the tail. A success
    with new output, a different command, or too few entries read
    as no dither. Never raises.
    """
    try:
        entries = list(history or [])
        tail = entries[-threshold:]
        if len(tail) < threshold:
            return None
        command = tail[0][0]
        start = len(entries) - threshold
        for offset, entry in enumerate(tail):
            if entry[0] != command:
                return None
            index = start + offset
            previous = entries[index - 1] if index > 0 else None
            if not _entry_unproductive(entry, previous):
                return None
        return command
    except (TypeError, ValueError, IndexError):
        return None


def trace_has_dither(trace_path, threshold=DITHER_THRESHOLD):
    """True when a trace ends in a dithering check streak. Never raises."""
    try:
        return (
            find_dithered_command(trace_check_history(trace_path), threshold)
            is not None
        )
    except Exception:  # noqa: BLE001 - dither check never breaks a turn
        return False


def run_with_verify(
    initial_invoke,
    reinvoke,
    has_passing_check,
    max_rounds,
    dithered=None,
    check_stagnant=None,
):
    """One invoke plus bounded verify re-invokes.

    initial_invoke() runs first; while has_passing_check() is false,
    reinvoke() runs up to max_rounds times. Returns
    (result, verify_rounds, verified). When dithered() reports a
    repeated-identical-unproductive streak (failing or empty-success
    repeats), re-invokes stop early (#1160 gap 3: fail fast instead
    of burning verify rounds on a spinning agent).
    When check_stagnant() reports no progress between rounds,
    re-invokes stop early (Issue #1393 circuit breaker).
    """
    result = initial_invoke()
    rounds = 0
    verified = has_passing_check()
    while not verified and rounds < max_rounds:
        if dithered is not None and dithered():
            break
        if check_stagnant is not None and check_stagnant():
            break
        rounds += 1
        result = reinvoke()
        verified = has_passing_check()
    return result, rounds, verified


def existing_implementation_files(worktree, allowed_files):
    allowed = set()
    for path in allowed_files:
        key = os.path.normpath(worktree_file_key(worktree, path))
        assert_inside(worktree, key)
        allowed.add(key)
    changed = set()
    commands = (
        ["diff", "--name-only", "--no-renames", "-z", "HEAD", "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    for args in commands:
        try:
            output = subprocess.run(
                ["git", "-C", worktree, *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("cannot inspect existing implementation diff") from exc
        changed.update(output.split("\0"))
    return changed & allowed


def terminal_contract(reply):
    lines = reply.strip().splitlines()
    return re.fullmatch(r"(DONE|BLOCKED) #\d+", lines[-1].strip()) if lines else None


def implementation_failure(reply, written_files, verified=False):
    """Why the coder's reply fails its contract, or "" when it holds.

    A reply missing the terminal DONE/BLOCKED line still counts as done
    when the run wrote files and passed the completion gate.
    """
    contract = terminal_contract(reply)
    reasons = []
    if contract is None:
        if not (verified and written_files):
            reasons.append("missing terminal DONE #<issue> or BLOCKED #<issue> line")
    elif contract.group(1) == "BLOCKED":
        return "coder reported " + reply.strip()
    if not verified:
        reasons.append("planned edits or targeted verification incomplete")
    return "; ".join(reasons)


def gate_spec_markdown(brief, allowed_files):
    """Minimal verify-scope spec from a brief + allowed file list."""
    lines = [
        "# Task",
        "",
        "## Problem Statement",
        brief.strip(),
        "",
        "## Goal",
        brief.strip(),
        "",
        "## Scope",
        "",
        "## Definition of Done",
        "done.",
        "",
        "## Scope & File Boundaries",
        "### Allowed Files",
    ]
    for path in allowed_files or []:
        lines.append(f"- `{path}`")
    lines += [
        "### Forbidden Files",
        "- (none declared)",
        "",
        "## Acceptance Criteria",
        "- [ ] Gates pass",
        "",
    ]
    return "\n".join(lines)
