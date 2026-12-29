"""Read-only PR facts for Console PR actions."""

from backend.merge_gated import merge_hold_labels

# CI states that do not hold a merge back.
CI_OK = ("passing", "no checks")

FAILING_CONCLUSIONS = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"}


def ci_label(rollup) -> str:
    """Port of backend/briefing_summary.py::ci_summary label."""
    if rollup is None:
        return "unknown"
    if not rollup:
        return "no checks"
    if any(
        isinstance(c, dict) and c.get("conclusion") in FAILING_CONCLUSIONS
        for c in rollup
    ):
        return "failing"
    if any(isinstance(c, dict) and c.get("status") != "COMPLETED" for c in rollup):
        return "pending"
    return "passing"


def merge_argv(gh: str, pr_number: int) -> list:
    """The one merge command (squash + delete-branch)."""
    return ["pr", "merge", str(pr_number), "--repo", gh, "--squash", "--delete-branch"]


def evaluate_merge_gates(view: dict) -> tuple:
    """(ok, fails, facts) for a pr-view dict.

    fails = [(gate, actual, want)].
    """
    view = view if isinstance(view, dict) else {}
    ci = ci_label(view.get("statusCheckRollup"))
    merge = str(view.get("mergeStateStatus") or "?").lower()
    review = str(view.get("reviewDecision") or "")
    fails = []
    if held := merge_hold_labels(view.get("labels") or ()):
        fails.append(("hold", ", ".join(sorted(held)), "no merge hold labels"))
    # A repo with no CI has nothing to wait for. GitHub's own merge
    # state still has to be clean, and that covers required checks.
    if ci not in CI_OK:
        fails.append(("ci", ci, "passing"))
    if merge != "clean":
        fails.append(("merge", merge, "clean"))
    if review == "REVIEW_REQUIRED":
        fails.append(("review", review, "approved-or-unrequired"))
    elif review == "CHANGES_REQUESTED":
        fails.append(("review", review, "no requested changes"))
    facts = {"ci": ci, "merge": merge, "review": review}
    return (not fails), fails, facts
