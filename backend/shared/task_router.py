"""Deterministic task-based tier routing.

Suggests a start tier (default vs strong) based on properties of the task
itself at dispatch time. Model selection belongs to the TwT gateway, which
routes on completion efficacy versus cost; this module carries no provider
order, no free-before-paid preference, no allowlist, and no billing
inference. Every decision is auditable: the returned record carries the
task features and the rule that fired.

No environment contract (stdlib only — system-python tests import this module).

CLI: python3 -m backend.shared.task_router --issue-file JOB_OR_ISSUE.json
     prints the routing decision as JSON.
"""

import json
import re
import sys
import time

# Rough dispatch-time estimate of the system + tool overhead the coder
# stack adds to the brief (attempt traces show ~4-7k tokens/call).
PROMPT_OVERHEAD_TOKENS = 6000
# Task-property rules that mean "start strong" — deterministic, no
# failure history needed. Tuned to the failures observed in the queue:
# multi-file edits and large specs are where free tiers churn.
STRONG_FILE_COUNT = 2
STRONG_INPUT_TOKENS = 12000

_FILE_RE = re.compile(r"[\w./-]+\.(?:py|ts|tsx|js|jsx|md|json|yaml|yml|toml|sh)")
_ARCHITECTURAL_KEYWORDS = re.compile(
    r"\b(refactor|refactoring|rewrite|architecture|architectural|redesign|migrate|migration|concurrency|deadlock|race\s+condition|distributed|breaking\s+change)\b",
    re.IGNORECASE,
)


def task_features(text="", files=None):
    """Deterministic task profile used by both the tier rule and the
    model pick. ``files`` is an explicit path list when a caller has one
    (a spec); otherwise paths are counted from the text."""
    files = list(files or []) or _FILE_RE.findall(text)
    is_architectural = bool(_ARCHITECTURAL_KEYWORDS.search(text))
    return {
        "est_input_tokens": len(text) // 4 + PROMPT_OVERHEAD_TOKENS,
        "file_count": len(set(files)),
        "needs_tools": True,  # every queue stage binds edit/read tools
        "is_architectural": is_architectural,
    }


def suggested_tier(features):
    """Task-based start tier: hard-looking work starts 'strong' instead
    of burning cheap attempts first. 'default' when nothing fires."""
    if features.get("is_architectural"):
        return "strong", "task:architectural"
    if features["file_count"] >= STRONG_FILE_COUNT:
        return "strong", "task:many_files"
    if features["est_input_tokens"] >= STRONG_INPUT_TOKENS:
        return "strong", "task:large_spec"
    return "default", "task:standard"


def route_issue(issue):
    """Start-tier suggestion for one issue based on task features.
    ``issue`` is the gh-shaped {title, body} dict.
    Candidate selection and cooldown failover are handled by the TwT gateway."""
    text = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    features = task_features(text)
    tier, tier_rule = suggested_tier(features)
    return {
        "version": 1,
        "ts": time.time(),
        "features": features,
        "tier": tier,
        "tier_rule": tier_rule,
    }


def log_decision(
    decision, issue_key="", ledger_record=None, requested_tier=None, served_tier=None
):
    """File the decision on the cost ledger (llm_call=False audit row)
    so routing choices join with spend and outcomes later."""
    if ledger_record is None:
        from backend.shared import ledger

        ledger_record = ledger.record
    tier = decision.get("tier")
    model = "route:strong" if tier == "strong" else "default"
    return ledger_record(
        script="task_router",
        model=model,
        thread_id=issue_key,
        messages=[],
        started=decision.get("ts") or time.time(),
        extra={
            "event": "routing-decision",
            "llm_call": False,
            "issue": issue_key,
            "features": decision.get("features"),
            "tier": tier,
            "tier_rule": decision.get("tier_rule"),
            "requested_tier": requested_tier,
            "served_tier": served_tier,
            "tier_substituted": bool(requested_tier and requested_tier != served_tier),
        },
        usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        calls=[],
    )


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--issue-file",
        required=True,
        help="JSON file with {title, body} (issue or job.json)",
    )
    args = parser.parse_args(argv)
    with open(args.issue_file, encoding="utf-8") as handle:
        issue = json.load(handle)
    if "issue" in issue:  # job.json wraps the issue
        issue = issue["issue"]
    decision = route_issue(issue)
    json.dump(decision, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
