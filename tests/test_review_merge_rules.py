"""Merge rules for a repo with no CI, and the order of Now's pull requests."""

import unittest

from backend import pr_gates
from backend.api.routers import inbox, pulls


def view(**over):
    base = {"statusCheckRollup": [], "mergeStateStatus": "CLEAN", "reviewDecision": ""}
    return {**base, **over}


def row(number, updated, blocked=None, draft=False):
    return {
        "number": number,
        "updatedAt": updated,
        "blocked": blocked,
        "isDraft": draft,
    }


class NoCiRepoCanMerge(unittest.TestCase):
    def test_no_checks_and_a_clean_merge_state_pass_the_gates(self):
        ok, fails, facts = pr_gates.evaluate_merge_gates(view())
        self.assertTrue(ok, fails)
        self.assertEqual(facts["ci"], "no checks")

    def test_no_checks_still_needs_a_clean_merge_state(self):
        ok, fails, _ = pr_gates.evaluate_merge_gates(view(mergeStateStatus="BLOCKED"))
        self.assertFalse(ok)
        self.assertEqual([f[0] for f in fails], ["merge"])

    def test_pending_checks_still_block(self):
        pending = [{"status": "IN_PROGRESS", "conclusion": None}]
        ok, fails, _ = pr_gates.evaluate_merge_gates(view(statusCheckRollup=pending))
        self.assertEqual((ok, [f[0] for f in fails]), (False, ["ci"]))

    def test_the_now_list_does_not_call_it_blocked(self):
        pr = {
            "reviewDecision": "APPROVED",
            "ciStatus": "no checks",
            "mergeable": "MERGEABLE",
        }
        self.assertIsNone(inbox.merge_block_reason(pr))
        self.assertEqual(
            inbox.merge_block_reason({**pr, "ciStatus": "pending"}), "CI is pending"
        )

    def test_the_summary_says_the_repo_has_no_ci(self):
        text, _ = pulls.build_risk_summary(ci_status="no checks", mergeable="MERGEABLE")
        self.assertIn("this repo has no CI", text)
        self.assertNotIn("wait for checks", text)


class NowPullRequestOrder(unittest.TestCase):
    def test_ready_then_blocked_then_drafts_newest_first(self):
        rows = [
            row(1, "2026-11-20T00:00:00Z", "is a draft", draft=True),
            row(2, "2026-12-29T00:00:00Z", "review is unapproved"),
            row(3, "2026-12-28T00:00:00Z"),
            row(4, "2026-12-29T00:00:00Z"),
            row(5, "2026-12-27T00:00:00Z", "is a draft", draft=True),
        ]
        self.assertEqual([r["number"] for r in inbox._pr_sorted(rows)], [4, 3, 2, 5, 1])

    def test_a_ready_release_comes_after_other_ready_work(self):
        release = {**row(6, "2026-12-29T00:00:00Z"), "release": True}
        rows = [
            release,
            row(3, "2026-12-01T00:00:00Z"),
            row(2, "2026-12-29T00:00:00Z", "x"),
        ]
        self.assertEqual([r["number"] for r in inbox._pr_sorted(rows)], [3, 6, 2])


if __name__ == "__main__":
    unittest.main()
