"""Verification gate regression tests."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.shared.cli import repo_root
from scripts import queue_runner

_SCRIPT = os.path.join(repo_root(), "deep-agent", "coder.py")
_spec = importlib.util.spec_from_file_location("coder_under_test", _SCRIPT)
coder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coder)


def make_worktree(tmp, files):
    root = Path(tmp) / "wt"
    root.mkdir()
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(root)


class RecordCheck(unittest.TestCase):
    def test_records_static_check_pass(self):
        tracker = coder.WriteTracker()
        tracker.add("AGENTS.md")
        argv = ("git", "diff", "--check", "--", "AGENTS.md")
        self.assertTrue(tracker.record_check(argv, True, tracker.mutations))
        self.assertEqual(tracker.checks[tuple(argv)], True)

    def test_ignores_stale_generation(self):
        tracker = coder.WriteTracker()
        tracker.add("AGENTS.md")
        tracker.mutations += 1  # edit after the check ran
        argv = ("git", "diff", "--check", "--", "AGENTS.md")
        self.assertFalse(tracker.record_check(argv, True, 0))
        self.assertEqual(tracker.checks, {})


class VerifiedStaticOnly(unittest.TestCase):
    def test_uncovered_py_file_still_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = make_worktree(
                tmp,
                {
                    "AGENTS.md": "# hi\n",
                    "backend/shared/foo.py": "X = 1\n",
                    "backend/tests/test_foo.py": "def test_x(): pass\n",
                },
            )
            tracker = coder.WriteTracker()
            tracker.add("AGENTS.md")
            tracker.add("backend/shared/foo.py")
            static_argv = ("git", "diff", "--check", "--", "AGENTS.md")
            tracker.record_check(static_argv, True, tracker.mutations)
            # The .py file has a mapped test that never ran: still blocked.
            self.assertFalse(tracker.verified(worktree, "arii/remote-server"))


class CurrentHeadReview(unittest.TestCase):
    def test_only_the_same_issue_claim_blocks_review(self):
        key = "arii/boomtick#1484"
        for claim in ("arii/tech-dancer#4950", key):
            with self.subTest(claim=claim), tempfile.TemporaryDirectory() as tmp:
                config = {"state_dir": tmp}
                entry = {"pr": "pr-url", "worktree": "issue-worktree"}
                status = {"active": {claim: 1}, "ledger_open_prs": {key: entry}}
                ledger = queue_runner.QueueLedger(
                    config, status, Path(tmp) / "status.json"
                )
                pr = {
                    "headRefName": "agent/issue-1484",
                    "state": "OPEN",
                    "isDraft": False,
                    "statusCheckRollup": [
                        {"status": "COMPLETED", "conclusion": "SUCCESS"}
                    ],
                    "mergeStateStatus": "CLEAN",
                    "headRefOid": "new-head",
                    "baseRefOid": "base",
                }
                with (
                    patch.object(queue_runner, "pr_head", return_value=pr),
                    patch.object(queue_runner, "comment_review", return_value=None),
                    patch.object(
                        queue_runner,
                        "review_pr",
                        return_value={"stopped": True, "line": "review stopped"},
                    ) as review,
                ):
                    ledger.reconcile_prs(config, None)
                if claim == key:
                    review.assert_not_called()
                else:
                    review.assert_called_once_with(config, key, entry, pr)


if __name__ == "__main__":
    unittest.main()
