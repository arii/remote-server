"""Regression coverage for review dispatch and scoped coder writes."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend.shared import s5tools
from backend.shared.queue_audit import IssueHold, QueueAudit
from scripts import queue_runner


class CoderScope(unittest.TestCase):
    def repo(self, root):
        subprocess.run(["git", "init", "-q", root], check=True)
        for name in (
            "CI/CD",
            "src/main.ts",
            ".github/workflows/ci.yml",
            "pnpm-lock.yaml",
            ".env",
        ):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        git = ["git", "-C", root]
        subprocess.run([*git, "add", "--all"], check=True)
        subprocess.run(
            [
                *git,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "Base",
            ],
            check=True,
        )

    def test_tracked_writes_need_no_hint_unless_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.repo(root)
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root, "scope", "unused")
            audit.bind(root, "Keep CI/CD intact. See `missing.ts`.")
            self.assertFalse(audit.targets)
            self.assertTrue(audit.can_write("src/main.ts"))
            self.assertFalse(audit.can_write("src/new.ts"))
            self.assertFalse(audit.can_write(".env"))
            self.assertFalse(audit.can_write(".github/workflows/ci.yml"))
            self.assertFalse(audit.can_write("pnpm-lock.yaml"))

    def test_explicit_and_existing_backticked_paths_authorize_protected_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.repo(root)
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root, "scope", "unused")
            audit.bind(
                root,
                "## Target Files\n- src/new.ts\n## Done when\nUpdate `pnpm-lock.yaml`, not `missing.ts`.",
            )
            self.assertEqual(audit.targets, {"src/new.ts", "pnpm-lock.yaml"})
            self.assertTrue(audit.can_write("src/main.ts"))
            self.assertTrue(audit.can_write("src/new.ts"))
            self.assertTrue(audit.can_write("pnpm-lock.yaml"))

    def test_repeat_stops_only_when_content_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            root.mkdir()
            self.repo(root)
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root.parent, "scope", "unused")
            audit.bind(root, "")
            args = {"command": "pnpm run build"}
            signature, result = audit.before_tool("run_check", args)
            self.assertIsNone(result)
            audit.after_tool(
                "run_check", args, "exit=0", "success", signature=signature
            )
            self.assertEqual(audit.before_tool("run_check", args)[1][0], "replayed")
            (root / "new.txt").write_text("one")
            changed, result = audit.before_tool("run_check", args)
            self.assertNotEqual(signature, changed)
            self.assertIsNone(result)
            audit.after_tool("run_check", args, "exit=0", "success", signature=changed)
            self.assertEqual(audit.before_tool("run_check", args)[1][0], "replayed")
            (root / "src/main.ts").write_text("two")
            changed, result = audit.before_tool("run_check", args)
            self.assertIsNone(result)
            audit.after_tool("run_check", args, "exit=0", "success", signature=changed)
            audit.before_tool("run_check", args)
            with self.assertRaises(IssueHold):
                audit.before_tool("run_check", args)


class VerifyCanaryDispatch(unittest.TestCase):
    def test_default_branch_failure_blocks_dispatch_until_new_revision_passes(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            redirect_stdout(io.StringIO()) as output,
        ):
            root = Path(directory)
            origin = root / "origin"
            origin.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", origin], check=True)
            verify = origin / "verify.py"
            git = [
                "git",
                "-C",
                origin,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
            ]
            verify.write_text("raise SystemExit(17)\n")
            subprocess.run([*git, "add", "verify.py"], check=True)
            subprocess.run([*git, "commit", "-qm", "Factory baseline"], check=True)
            local = root / "local"
            subprocess.run(["git", "clone", "-q", origin, local], check=True)
            (local / "verify.py").write_text("raise SystemExit(0)\n")
            repo, key = "arii/repo", "arii/repo#42"
            command = "python3 verify.py"
            request = root / "request.json"
            queue_runner.write_json(
                request,
                {
                    "repo": repo,
                    "checkout": str(local),
                    "integration_commands": [command],
                    "setup_commands": [],
                },
            )
            integration = s5tools.INTEGRATION_COMMANDS.set((None, ()))
            setup = s5tools.SETUP_COMMANDS.set(())
            try:
                queue_runner.canary_worker(request)
            finally:
                s5tools.INTEGRATION_COMMANDS.reset(integration)
                s5tools.SETUP_COMMANDS.reset(setup)
            result = json.loads(output.getvalue())
            self.assertIn("exit=17", result["broken"][command])
            status = {"verify_canary": {"repos": {repo: result}}}
            self.assertTrue(queue_runner.factory_verify_block(status, key, "old"))
            result["broken"].clear()
            self.assertTrue(queue_runner.factory_verify_block(status, key, "old"))
            self.assertFalse(queue_runner.factory_verify_block(status, key, "new"))
            self.assertEqual(status["resume"], [key])


class ClarificationDispatch(unittest.TestCase):
    def test_factory_label_recovery_leaves_human_label_alone(self):
        key = "owner/repo#1"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "owner_repo-1"
            job.mkdir()
            issue = {"repo": "owner/repo", "number": 1}
            queue_runner.write_json(
                job / "job.json",
                {"issue": issue, "attempt_id": "a", "pipeline_revision": "old"},
            )
            reason = "The verification command was rejected."
            queue_runner.write_json(
                job / "summary.json",
                {
                    "attempt_id": "a",
                    "result": {
                        "infeasible": {
                            "blocker": reason,
                            "evidence": "Tool rejected the command.",
                        }
                    },
                },
            )
            state = {"factory_clarifications": {key: "old"}}
            args = (
                {"session_base_url": "https://factory.example"},
                root,
                state,
                root / "status.json",
                None,
                "new",
            )
            label = {
                "event": "labeled",
                "label": {"name": "needs-info"},
                "actor": {"id": 1},
                "created_at": "2026-12-02T05:00:00Z",
                "id": 1,
            }
            comment = {
                "user": {"id": 2},
                "body": "Blocked on a prerequisite outside the coder's reach:\n\n"
                + reason
                + "\n\nEvidence: Tool rejected the command.\n\n"
                "[Session](https://factory.example/api/agents/runs/run-1)",
                "created_at": label["created_at"],
            }
            events = [label]
            with (
                patch.object(
                    queue_runner,
                    "issue_view",
                    return_value={
                        "state": "OPEN",
                        "labels": [
                            {"name": name} for name in ("ledger-intake", "needs-info")
                        ],
                    },
                ),
                patch.object(
                    queue_runner, "issue_comment_rows", return_value=[comment]
                ),
                patch.object(
                    queue_runner,
                    "checked_command",
                    side_effect=lambda argv, _: (
                        queue_runner.json.dumps({"id": 1})
                        if argv[-1] == "user"
                        else queue_runner.json.dumps([events])
                        if argv[1] == "api"
                        else ""
                    ),
                ) as gh,
            ):
                queue_runner.reconcile_factory_clarifications(*args)
                self.assertNotIn("resume", state)
                events.clear()
                comment["user"]["id"] = 1
                queue_runner.reconcile_factory_clarifications(*args)
                self.assertEqual(state["resume"], [key])
                self.assertIn("--remove-label", gh.call_args.args[0])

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
