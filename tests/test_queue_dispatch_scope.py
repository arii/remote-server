"""Regression coverage for review dispatch and scoped coder writes."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.shared.queue_audit import QueueAudit
from scripts import queue_runner


class CoderScope(unittest.TestCase):
    def test_discovery_authorizes_write_without_treating_prose_as_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "CI").mkdir()
            (root / "CI/CD").touch()
            (root / "src/main.ts").touch()
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root, "scope", "unused")
            audit.bind(root, "Keep CI/CD intact. See `missing.ts`.")
            self.assertFalse(audit.in_scope("CI/CD"))
            self.assertFalse(audit.in_scope("src/new.ts"))
            audit.after_tool("read_file", {"file_path": "src/main.ts"}, "x", "success")
            self.assertTrue(audit.in_scope("src/new.ts"))
            self.assertFalse(audit.in_scope("CI/CD"))

    def test_explicit_and_existing_backticked_paths_limit_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src/main.ts").touch()
            (root / "README.md").touch()
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root, "scope", "unused")
            audit.bind(
                root,
                "## Target Files\n- src/new.ts\n## Done when\nUpdate `README.md`, not `missing.ts`.",
            )
            self.assertEqual(audit.targets, {"src/new.ts", "README.md"})
            audit.after_tool("read_file", {"file_path": "src/main.ts"}, "x", "success")
            self.assertFalse(audit.in_scope("src/main.ts"))


class ReviewDispatch(unittest.TestCase):
    def test_blocked_pr_records_failure_and_enqueues_repair(self):
        key = "owner/repo#1"
        entry = {"pr": "https://github.com/owner/repo/pull/2", "worktree": "/work"}
        verdict = {
            "head": "head",
            "base": "base",
            "verdict": {"unmet": ["finding"]},
            "line": "failed review",
        }
        status = {"completed": [key], "ledger_open_prs": {key: entry}}
        view = {
            "headRefName": "agent/issue-1",
            "state": "OPEN",
            "isDraft": False,
            "mergeStateStatus": "BLOCKED",
            "headRefOid": "head",
            "baseRefOid": "base",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"state_dir": directory}
            ledger = queue_runner.QueueLedger(config, status, root / "status.json")
            with patch.multiple(
                queue_runner,
                pr_head=lambda *_: view,
                issue_view=lambda *_: {"state": "OPEN"},
                comment_review=lambda *_: None,
                head_ci=lambda _: "green",
                review_pr=lambda *_: verdict,
            ):
                ledger.reconcile_prs(config, None)
        self.assertEqual(entry["review"], verdict)
        self.assertNotIn(key, status["completed"])
        self.assertIn(key, status["resume"])
