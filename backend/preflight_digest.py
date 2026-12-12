#!/usr/bin/env python3
"""Compact digest of `python3 -m dev_tools.maintenance --json preflight` output.

`python3 -m dev_tools.maintenance preflight` returns 30KB+ of nested JSON (doctor, typecheck, lint
reports from oxlint/pylint/semgrep, overlap detection, merge
simulation). Nobody reads that on a phone. This prints one line per
check — OK / FAIL — plus a one-line detail on failures, then a
summary line.

The schema is not pinned: checks are found heuristically (a dict
with a name-ish key and a status-ish key, at any nesting depth, the
parent key serving as the name when the dict has none). Anything
unrecognized is skipped; if nothing classifies, the raw input is
printed behind an unrecognized-schema banner and the digest exits
nonzero, so a drifted schema never reads as green.

Exit 0 when every found check passes, 1 when any check fails, 2
when stdin is not JSON or no checks classify (raw output is still
printed for diagnosis). Pair with `set -o pipefail` so td's own
non-zero exit still fails the step.
"""

import json
import sys

MAX_LINES = 40

NAME_KEYS = ("name", "title", "check", "step", "id")
STATUS_KEYS = ("status", "state", "result")
BOOL_KEYS = ("ok", "passed", "pass", "success", "clean")
DETAIL_KEYS = ("message", "error", "detail", "summary")
COUNT_KEYS = ("errors", "errorCount", "warnings", "warningCount", "issues", "failures")

OK_WORDS = {
    "ok",
    "pass",
    "passed",
    "success",
    "successful",
    "clean",
    "healthy",
    "up-to-date",
}
FAIL_WORDS = {"fail", "failed", "failure", "error", "errored", "dirty", "conflicted"}
SKIP_WORDS = {"skip", "skipped", "ignore", "ignored", "disabled"}
WARN_WORDS = {"warn", "warning", "warnings"}

STATUS_CONFIG = {
    "ok": {"mark": "✓", "label": "OK"},
    "skipped": {"mark": "⊘", "label": "Skipped"},
    "warn": {"mark": "⚠", "label": "Warnings"},
    "fail": {"mark": "✗", "label": "FAIL"},
}

UNRECOGNIZED_EXIT = 2
UNRECOGNIZED_BANNER = "✗ Preflight: FAIL — schema unrecognized, showing raw output"


def _classify(value):
    """'ok', 'fail', 'skipped', 'warn', or None from a status-ish value.
    Numbers are never statuses (a count of 0 is not a verdict)."""
    if isinstance(value, bool):
        return "ok" if value else "fail"
    if isinstance(value, (int, float)):
        return None
    s = str(value).strip().lower()
    if s in OK_WORDS:
        return "ok"
    if s in FAIL_WORDS:
        return "fail"
    if s in SKIP_WORDS:
        return "skipped"
    if s in WARN_WORDS:
        return "warn"
    return None


def _detail(node):
    for k in DETAIL_KEYS:
        v = node.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:160]
    # td error envelopes put the actionable text in stderr/stdout
    # rather than message. First stderr line is usually the cause;
    # stdout's last line is the fallback summary.
    for k, pick in (("stderr", 0), ("stdout", -1)):
        v = node.get(k)
        if isinstance(v, str) and v.strip():
            lines = [ln.strip() for ln in v.strip().splitlines() if ln.strip()]
            if lines:
                return lines[pick][:160]
    counts = []
    for k in COUNT_KEYS:
        v = node.get(k)
        if isinstance(v, int) and v > 0:
            counts.append(f"{v} {k}")
        elif isinstance(v, list) and v:
            counts.append(f"{len(v)} {k}")
    return ", ".join(counts)


def _collect(node, checks, depth=0, key_name=None):
    if depth > 5 or len(checks) > 200:
        return
    if isinstance(node, dict):
        name = key_name
        for k in NAME_KEYS:
            v = node.get(k)
            if isinstance(v, (str, int)):
                name = str(v)
                break
        status = None
        for k in STATUS_KEYS:
            if k in node:
                status = _classify(node[k])
                if status is not None:
                    break
        if status is None:
            for k in BOOL_KEYS:
                if k in node:
                    status = _classify(node[k])
                    if status is not None:
                        break
        if status is not None:
            checks.append((name or "check", status, _detail(node)))
        else:
            for k, v in node.items():
                _collect(
                    v, checks, depth + 1, key_name=k if isinstance(k, str) else None
                )
    elif isinstance(node, list):
        for v in node:
            _collect(v, checks, depth + 1)


def _passthrough_raw(raw):
    """Banner + raw passthrough for unrecognized input. Fails closed:
    exit 2 (distinct from 1 = a classified check failed) so unknown
    output never reads as green. The banner carries the ✗/FAIL marks
    the buttons error-line extraction looks for."""
    sys.stdout.write(UNRECOGNIZED_BANNER + "\n")
    sys.stdout.write(raw if raw.endswith("\n") else raw + "\n")
    return UNRECOGNIZED_EXIT


def main(argv=None):
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except Exception:
        return _passthrough_raw(raw)
    checks = []
    _collect(data, checks)
    # Dedupe identical (name, status) pairs; keep first detail.
    seen, uniq = set(), []
    for name, status, detail in checks:
        if (name, status) not in seen:
            seen.add((name, status))
            uniq.append((name, status, detail))
    if not uniq:
        return _passthrough_raw(raw)
    lines = []
    passed = 0
    failed = 0
    skipped = 0
    warnings = 0
    for name, status, detail in uniq[:MAX_LINES]:
        cfg = STATUS_CONFIG.get(status, {"mark": "?", "label": status})
        mark = cfg["mark"]
        label = cfg["label"]
        if status == "ok":
            passed += 1
        elif status == "fail":
            failed += 1
        elif status == "skipped":
            skipped += 1
        elif status == "warn":
            warnings += 1

        # Format name nicely (e.g. capitalize or preserve acronyms)
        disp_name = name[0].upper() + name[1:] if name else "Check"
        line = f"{mark} {disp_name}: {label}"
        if detail:
            line += f" — {detail}"
        lines.append(line)
    if len(uniq) > MAX_LINES:
        lines.append(f"… {len(uniq) - MAX_LINES} more")

    summary_parts = [f"{passed} passed"]
    if warnings:
        summary_parts.append(f"{warnings} warnings")
    if skipped:
        summary_parts.append(f"{skipped} skipped")
    summary_parts.append(f"{failed} failed")
    lines.append(f"preflight: {', '.join(summary_parts)}")
    sys.stdout.write("\n".join(lines) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
