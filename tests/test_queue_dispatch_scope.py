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


class ClarificationDispatch(unittest.TestCase):
    def test_requeues_saved_block_only_after_clarification(self):
        key = "owner/repo#1"
        saved = {"repo": "owner/repo", "number": 1, "title": "Fix", "body": "Old"}
        fresh = {
            **saved,
            "state": "OPEN",
            "labels": [{"name": "ledger-intake"}],
            "comments": [{}],
        }
        comments = [{"author_association": "CONTRIBUTOR", "body": "Clarification: new"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "owner_repo-1"
            job.mkdir()
            queue_runner.write_json(
                job / "job.json", {"issue": saved, "attempt_id": "a"}
            )
            queue_runner.write_json(
                job / "summary.json",
                {
                    "attempt_id": "a",
                    "exit_code": 1,
                    "halt_queue": False,
                    "reconciliation": {"reconciled": True},
                    "result": {"status": "BLOCKED_DETERMINISTIC"},
                },
            )
            status = {"skipped": {key: "saved scope blocker"}}
            args = ({}, root, status, root / "status.json", {key}, None, "deployed")
            with (
                patch.object(queue_runner, "issue_view", return_value=fresh),
                patch.object(queue_runner, "issue_comment_rows", return_value=comments),
            ):
                queue_runner.reconcile_parked(*args)
                self.assertIn(key, status["skipped"])
                comments[0]["author_association"] = "OWNER"
                queue_runner.reconcile_parked(*args)
            self.assertNotIn(key, status["skipped"])
            self.assertEqual(status["resume"], [key])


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
