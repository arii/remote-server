"""Regression coverage for review dispatch and scoped coder writes."""

from contextlib import redirect_stdout
from concurrent.futures import Future
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from backend.pr_gates import evaluate_merge_gates
from backend.shared import (
    done_review,
    github_app_push,
    ledger,
    queue_audit,
    s5tools,
    twt_receipts,
)
from backend.shared.queue_audit import IssueHold, QueueAudit
from scripts import queue_runner


class OpenAIDailyTripwire(unittest.TestCase):
    def test_blocked_day_is_recorded_once_without_stopping_dispatch(self):
        with tempfile.TemporaryDirectory() as temp, patch("httpx.Client") as client:
            root = Path(temp)
            status_path = root / "status.json"
            journal = root / "owner_repo-1/state/receipts/run.jsonl"
            journal.parent.mkdir(parents=True)
            journal.write_text('{"trace_id":"trace","run_id":"run"}\n')
            config = {
                "openai_daily_tripwire": True,
                "openai_daily_cap_usd": 4.0,
                "environment": {"TWT_BASE_URL": "http://twt/v1"},
            }
            status = {}
            response = client.return_value.__enter__.return_value.get.return_value
            response.json.return_value = {
                "day": "2026-12-02",
                "cap_usd": 4.0,
                "blocked": True,
                "traces": [{"trace_id": "trace", "cost_usd": 4.0}],
            }
            with redirect_stdout(io.StringIO()) as output:
                self.assertFalse(
                    queue_runner.check_openai_tripwire(
                        config, root, status_path, status
                    )
                )
                saved = json.loads(status_path.read_text())
                self.assertFalse(
                    queue_runner.check_openai_tripwire(config, root, status_path, saved)
                )
            self.assertFalse((root / "STOP").exists())
            self.assertEqual(output.getvalue().count("OPENAI BLOCKED:"), 1)
            self.assertEqual(
                saved["openai_daily_blocker"]["runs"],
                [
                    {
                        "issue_directory": "owner_repo-1",
                        "run_id": "run",
                        "cost_usd": 4.0,
                        "trace_count": 1,
                    }
                ],
            )
            response.json.return_value["cap_usd"] = 5.0
            self.assertTrue(
                queue_runner.check_openai_tripwire(config, root, status_path, saved)
            )
            self.assertTrue((root / "STOP").exists())


class CanonicalLedgerIntegrity(unittest.TestCase):
    def test_recovery_requires_gateway_bound_instead_of_issue_headroom(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {"DEEP_AGENT_STATE_DIR": tmp, "EVAL_LEDGER": f"{tmp}/ledger.jsonl"},
            ),
        ):
            scope = twt_receipts.ReceiptRun("run")
            trace = scope.request(cost_ceiling="19.461950400")
            settlement = scope.path.with_suffix(".settlement.json")
            legacy = {
                "trace_id": trace,
                "cost_complete": False,
                "cost_basis": "upper_bound",
                "cost_source": "request_ceiling",
                "cost_upper_bound_usd": 19.4619504,
            }
            settlement.write_text(json.dumps({"receipts": [legacy]}))
            path = Path(ledger.current_path())
            path.write_text(
                json.dumps(
                    {
                        "usage": {"twt_trace_ids": [trace]},
                        "extra": {"llm_call": True, "twt_receipt_reconciled": True},
                        "cost_usd": 19.4619504,
                        "cost_basis": "upper_bound",
                    }
                )
                + "\n"
            )

            scope.reconcile(lambda *_: [], timeout=0)
            self.assertEqual(scope.error, "unsettled TwT receipts")
            self.assertEqual(json.loads(settlement.read_text())["missing"], [trace])
            self.assertIsNone(json.loads(path.read_text())["cost_usd"])

            bound = {
                "trace_id": trace,
                "cost_complete": False,
                "cost_basis": "upper_bound",
                "cost_upper_bound_usd": 0.05,
            }
            scope.reconcile(lambda *_: [bound])
            self.assertIsNone(scope.error)
            self.assertEqual(json.loads(settlement.read_text())["receipts"], [bound])
            row = json.loads(path.read_text())
            self.assertEqual(row["cost_usd"], 0.05)
            self.assertEqual(row["cost_basis"], "upper_bound")

    def test_repair_preserves_valid_rows_and_quarantines_raw_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            first = b'{"cost_usd":0.01}\n'
            second = b'{"deleted":true}\n'
            bad = b"original ledger evidence\n"
            original = first + bad + second
            path.write_bytes(original)
            path.chmod(0o640)

            count, quarantined, backup, sidecar = ledger.repair(path)

            self.assertEqual((count, quarantined), (2, 1))
            self.assertEqual(path.read_bytes(), first + second)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(Path(backup).read_bytes(), original)
            self.assertEqual(Path(sidecar).read_bytes(), bad)
            self.assertEqual(ledger.repair(path), (2, 0, None, None))

    def test_failed_short_append_leaves_no_fragment_or_partial_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            original = b'{"old":true}\n'
            path.write_bytes(original)
            write = os.write

            def write_short(fd, data):
                if b"second" in data:
                    return write(fd, data[:3])
                return write(fd, data)

            with ledger.locked(path):
                with patch.object(os, "write", side_effect=write_short):
                    with self.assertRaisesRegex(OSError, "short write"):
                        ledger.append_rows_locked(
                            path, [{"first": True}, {"second": True}]
                        )
                self.assertEqual(path.read_bytes(), original)
                ledger.append_rows_locked(path, [{"payload": "one\ntwo"}])
            self.assertEqual(
                [json.loads(line) for line in path.read_bytes().splitlines()],
                [{"old": True}, {"payload": "one\ntwo"}],
            )

    def test_sync_refuses_non_json_and_refreshes_reconciled_cost_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "issue"
            source.mkdir()
            issue_ledger = source / "ledger.jsonl"
            canonical = Path(tmp) / "canonical.jsonl"
            old = {"thread_id": "run", "ts": 1, "cost_usd": None}
            new = {
                **old,
                "cost_usd": 0.01,
                "extra": {"llm_call": True, "twt_receipt_reconciled": True},
                "usage": {"twt_trace_ids": ["actual-trace"]},
            }
            original = ledger.encode_row(old)
            canonical.write_bytes(original)
            with patch.dict(os.environ, {"CANONICAL_LEDGER_PATH": str(canonical)}):
                issue_ledger.write_bytes(
                    ledger.encode_row(new) + b"original ledger evidence\n"
                )
                with self.assertRaisesRegex(queue_runner.SafetyStop, "ledger.jsonl:2"):
                    queue_runner.sync_to_canonical_ledger(source, {})
                self.assertEqual(canonical.read_bytes(), original)

                extra = {"thread_id": "another-run", "ts": 1, "cost_usd": 0.02}
                expected = ledger.encode_row(new) + ledger.encode_row(extra)
                issue_ledger.write_bytes(expected)
                queue_runner.sync_to_canonical_ledger(source, {})
                queue_runner.sync_to_canonical_ledger(source, {})
                self.assertEqual(canonical.read_bytes(), expected)


class ReceiptTimeoutRecovery(unittest.TestCase):
    def test_zero_rounded_receipt_does_not_prove_current_run(self):
        self.assertFalse(queue_runner.proven_amount(0.00001))
        self.assertTrue(queue_runner.proven_amount(0.0001))
        proof = {"proven_run_ids": ["previous-run"], "proven_direct_response_ids": []}
        with self.assertRaisesRegex(queue_runner.IssueReceiptStop, "unproven run"):
            queue_runner.require_run_receipt("current-run", proof, direct=True)
        queue_runner.require_run_receipt("previous-run", proof)
        proof["proven_direct_response_ids"] = ["direct-response"]
        queue_runner.require_run_receipt("current-run", proof, direct=True)

    def test_failed_reconciliation_process_blocks_only_its_issue(self):
        key, unrelated = "owner/repo#1", "owner/other#2"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "owner_repo-1"
            directory.mkdir()
            status = {"active": {key: 1, unrelated: 2}}
            recovery = {"reconciled": False, "error": "OSError: receipt is unreadable"}
            with (
                patch.object(queue_runner, "worker_command", return_value=["worker"]),
                patch.object(queue_runner.subprocess, "Popen") as popen,
            ):
                process = popen.return_value
                process.returncode = 2
                process.communicate.side_effect = lambda _: queue_runner.write_json(
                    directory / "recovery.json", recovery
                )
                with queue_runner.supervisor_lock(root, root / "status.json"):
                    with queue_runner.issue_safety(status, root / "status.json", key):
                        queue_runner.reconcile_job({}, "", directory, directory)
            self.assertFalse((root / "STOP").exists())
            self.assertEqual(queue_runner.active_claims(status), {unrelated: 2})
            self.assertEqual(
                status["receipt_retries"][key]["reason"], recovery["error"]
            )

    def test_missing_trace_discards_result_without_stopping_other_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "owner_repo-1"
            directory.mkdir()
            journal = directory / "receipts.jsonl"
            journal.write_text(json.dumps({"trace_id": "missing", "cost_ceiling": 0.1}))
            scope = SimpleNamespace(ids={"missing"}, path=journal)
            with patch.object(
                queue_audit.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0),
                    subprocess.CalledProcessError(
                        1, [], stderr="Missing TwT audit trace: missing\n"
                    ),
                ],
            ):
                audit = QueueAudit(directory, "current", "unused")
                with self.assertRaisesRegex(
                    queue_audit.AuditUnavailable, "trace: missing"
                ):
                    audit.model(scope, set(), completed=True)
            with self.assertRaises(queue_audit.AuditUnavailable):
                audit.require_valid()
            self.assertFalse((root / "STOP").exists())
            self.assertFalse(audit.trace_ids)

            reason = audit.audit_error
            summary = {
                "attempt_id": "current",
                "exit_code": 2,
                "halt_queue": True,
                "halt_reasons": [
                    "SafetyStop: automatic reconciliation failed: unsettled TwT receipts",
                    reason,
                ],
                "result": {"status": "BLOCKED"},
            }
            queue_runner.discard_saved_audit_failure(directory, summary)
            self.assertFalse(summary["halt_queue"])
            self.assertEqual(summary["exit_code"], 2)
            self.assertEqual(summary["result"]["status"], "INTERRUPTED")

    def test_only_blocked_issue_is_released_and_resumes_after_reconciliation(self):
        key, unrelated = "owner/repo#1", "owner/other#2"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "status.json"
            directory = root / "owner_repo-1"
            directory.mkdir()
            queue_runner.write_json(directory / "job.json", {"attempt_id": "saved"})
            summary = {"attempt_id": "saved", "halt_queue": False, "exit_code": 1}
            queue_runner.write_json(directory / "summary.json", summary)
            status = {"active": {key: 1, unrelated: 2}, "completed": []}
            with (
                patch.object(queue_runner.time, "time", return_value=100) as clock,
                patch.object(
                    queue_runner,
                    "reconcile_job",
                    side_effect=[
                        queue_runner.ReceiptReconciliationTimeout("TwT timeout"),
                        {"reconciled": True},
                    ],
                ) as recover,
                patch.object(queue_runner, "drop_if_closed", return_value=False),
            ):
                with queue_runner.issue_safety(status, path, key):
                    raise queue_runner.ReceiptOwnershipStop(
                        "conflicting receipt ownership"
                    )
                self.assertEqual(queue_runner.active_claims(status), {unrelated: 2})
                ledger = Mock()
                args = ({}, root, root, status, path, ledger, "", None)
                queue_runner.retry_receipts(*args)
                recover.assert_not_called()
                clock.return_value = 131
                queue_runner.retry_receipts(*args)
                self.assertNotIn(key, status.get("resume", []))
                clock.return_value = 162
                queue_runner.retry_receipts(*args)
                self.assertEqual(status["resume"], [key])
                self.assertNotIn(key, status["receipt_retries"])
                self.assertNotIn("halted", status)
                self.assertFalse((root / "STOP").exists())
                ledger.complete_issue.assert_not_called()


class LedgerDiscovery(unittest.TestCase):
    def test_discovers_locally_labeled_open_issues_across_api_pages(self):
        labels = [{"name": "ledger-intake"}]
        expected = {"number": 3, "labels": labels}
        with patch.object(
            queue_runner.subprocess,
            "check_output",
            return_value=json.dumps(
                [
                    [
                        {"number": 1},
                        {"number": 2, "labels": labels, "pull_request": {}},
                    ],
                    [expected],
                ]
            ),
        ) as gh:
            self.assertEqual(queue_runner.open_ledger_issues("owner/repo"), [expected])
        self.assertEqual(
            gh.call_args.args[0][-1], "repos/owner/repo/issues?state=open&per_page=100"
        )


class UpstreamCIRefresh(unittest.TestCase):
    def test_green_behind_pr_updates_then_waits_for_new_head(self):
        repo, key = "owner/repo", "owner/repo#1"
        url = f"https://github.com/{repo}/pull/2"
        base = "b" * 40
        pr = {
            "state": "OPEN",
            "headRefName": "agent/issue-1",
            "headRefOid": "head",
            "baseRefName": "main",
            "baseRefOid": "old",
            "isDraft": False,
            "mergeStateStatus": "BEHIND",
            "labels": [],
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        entry = {"pr": url, "worktree": "/saved"}
        status = {"completed": [key], "ledger_open_prs": {key: entry}}
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory, "repo_paths": {repo: "/checkout"}}
            runner = queue_runner.QueueLedger(
                config, status, Path(directory) / "status.json"
            )
            with (
                patch.object(queue_runner, "pr_head", return_value=pr),
                patch.object(
                    queue_runner,
                    "issue_view",
                    return_value={"state": "OPEN", "labels": []},
                ),
                patch.object(queue_runner, "comment_review", return_value=None),
                patch.object(
                    queue_runner, "ci_evidence", return_value={"default_branch": "main"}
                ),
                patch.object(queue_runner, "live_branch_tip", return_value=base),
                patch.object(
                    queue_runner,
                    "checked_command",
                    side_effect=["", "old", "tree", "updated"],
                ),
                patch.object(
                    github_app_push, "push_environment", return_value={"app": "env"}
                ),
                patch.object(
                    queue_runner.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as push,
                patch.object(runner, "review_result") as review,
            ):
                self.assertTrue(runner.reconcile_prs(config, None))
                self.assertTrue(runner.reconcile_prs(config, None))
            push.assert_called_once()
            self.assertEqual(
                push.call_args.args[0][-3:],
                ["push", "origin", "updated:refs/heads/agent/issue-1"],
            )
            self.assertEqual(entry["upstream_ci_refresh"]["base"], base)
            review.assert_not_called()

    def test_refresh_pushes_a_merge_with_app_credentials_without_code_repair(self):
        repo, key = "owner/repo", "owner/repo#1"
        url = f"https://github.com/{repo}/pull/2"
        workflow = ".github/workflows/ci.yml"
        pr = {
            "state": "OPEN",
            "headRefName": "agent/issue-1",
            "headRefOid": "head",
            "baseRefName": "main",
            "baseRefOid": "ancestor",
            "isDraft": False,
            "labels": [],
            "statusCheckRollup": [
                {
                    "name": "build",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": f"https://github.com/{repo}/actions/runs/1/job/1",
                },
            ],
        }
        base = "b" * 40
        responses = {
            f"repos/{repo}": {"default_branch": "main"},
            f"repos/{repo}/git/ref/heads/main": {
                "ref": "refs/heads/main",
                "object": {"sha": base},
            },
            f"repos/{repo}/actions/runs/1": {
                "path": workflow,
                "head_sha": "head",
                "workflow_id": 7,
            },
            f"repos/{repo}/commits/{base}/check-runs?per_page=100": [
                {"check_runs": []},
                {
                    "check_runs": [
                        {
                            "name": "build",
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": base,
                            "details_url": f"https://github.com/{repo}/actions/runs/2/job/2",
                        },
                    ],
                },
            ],
            f"repos/{repo}/actions/runs/2": {
                "path": workflow,
                "head_sha": base,
                "head_branch": "main",
                "workflow_id": 7,
            },
        }

        for touched, workflow_id in ((True, 7), (False, 8), (False, 7)):
            expected = not touched and workflow_id == 7
            responses[f"repos/{repo}/actions/runs/2"]["workflow_id"] = workflow_id
            with (
                self.subTest(pr_touched_workflow=touched, workflow_id=workflow_id),
                tempfile.TemporaryDirectory() as directory,
            ):
                entry = {
                    "pr": url,
                    "issue": {},
                    "worktree": "/saved",
                    "ci_repair": {"head": "head"},
                }
                status = {"completed": [], "ledger_open_prs": {key: entry}}
                config = {"state_dir": directory, "repo_paths": {repo: "/checkout"}}
                ledger = queue_runner.QueueLedger(
                    config, status, Path(directory) / "status.json"
                )

                def command(argv, operation):
                    if argv[:2] == ["gh", "api"]:
                        return json.dumps(responses[argv[-1]])
                    if "diff" in argv:
                        return workflow if touched or base in argv else ""
                    if "fetch" in argv:
                        return ""
                    if "merge-base" in argv:
                        return "ancestor"
                    if "merge-tree" in argv:
                        return "tree"
                    self.assertIn("commit-tree", argv)
                    self.assertEqual(argv[-6:-2], ["-p", "head", "-p", base])
                    return "updated"

                with (
                    patch.object(queue_runner, "pr_head", return_value=pr),
                    patch.object(
                        queue_runner,
                        "issue_view",
                        return_value={"state": "OPEN", "labels": []},
                    ),
                    patch.object(queue_runner, "comment_review", return_value=None),
                    patch.object(queue_runner, "checked_command", side_effect=command),
                    patch.object(ledger, "post"),
                    patch.object(
                        github_app_push, "push_environment", return_value={"app": "env"}
                    ) as app,
                    patch.object(
                        queue_runner.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess([], 0),
                    ) as push,
                ):
                    ledger.reconcile_prs(config, None)
                    if expected:
                        self.assertTrue(ledger.reconcile_prs(config, None))
                if expected:
                    app.assert_called_once_with("/checkout", repo)
                    push.assert_called_once()
                    self.assertEqual(
                        push.call_args.args[0][-3:],
                        ["push", "origin", "updated:refs/heads/agent/issue-1"],
                    )
                    self.assertEqual(push.call_args.kwargs["env"], {"app": "env"})
                    self.assertNotIn("ci_repair", entry)
                    self.assertEqual(
                        entry["upstream_ci_refresh"]["workflows"], [workflow]
                    )
                else:
                    push.assert_not_called()
                    self.assertEqual(entry["ci_repair"]["head"], "head")


class FactoryWorktreeSetup(unittest.TestCase):
    def test_reconciled_saved_timeout_requeues_only_after_revision_changes(self):
        key = "owner/repo#42"
        reason = "timed out"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            saved = root / "owner_repo-42"
            journals = saved / "state" / "receipts"
            journals.mkdir(parents=True)
            (journals / "turn.jsonl").touch()
            queue_runner.write_json(
                saved / "job.json", {"attempt_id": "one", "pipeline_revision": "old"}
            )
            summary_path = saved / "summary.json"
            queue_runner.write_json(
                summary_path,
                {
                    "attempt_id": "one",
                    "halt_queue": True,
                    "budget_stop": False,
                    "halt_reasons": [reason],
                    "reconciliation": {"reconciled": True},
                    "result": {"status": "BLOCKED", "detail": "SafetyStop: timed out"},
                },
            )
            status = {"skipped": {key: reason}}
            args = (
                {"runtime_state_dir": directory},
                root,
                status,
                root / "status.json",
                {key},
                None,
            )
            with patch.object(queue_runner, "reconcile_job") as reconcile:
                queue_runner.reconcile_parked(*args, "old")
                reconcile.assert_not_called()
                self.assertEqual(status["skipped"], {key: reason})
                queue_runner.reconcile_parked(*args, "new")
                reconcile.assert_called_once()
            self.assertEqual(status["resume"], [key])
            self.assertEqual(
                queue_runner.read_json(summary_path)["acknowledged_halt_reasons"],
                [reason],
            )

    def test_setup_timeout_does_not_extend_verify_commands(self):
        timeout = s5tools.SETUP_TIMEOUT.set(900)
        try:
            with patch.object(
                s5tools.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("pnpm", 900),
            ) as run:
                self.assertIn(
                    "TIMEOUT after 900s",
                    s5tools.run_verification(
                        "/checkout", ("pnpm", "test"), None, setup=True
                    ),
                )
                self.assertEqual(run.call_args.kwargs["timeout"], 900)
                self.assertIn(
                    "TIMEOUT after 300s",
                    s5tools.run_verification("/checkout", ("pnpm", "test"), None),
                )
                self.assertEqual(run.call_args.kwargs["timeout"], 300)
        finally:
            s5tools.SETUP_TIMEOUT.reset(timeout)

    def test_spend_check_allows_larger_receipt_queries_time_to_complete(self):
        ids = {f"trace-{i}" for i in range(114)}
        scope = SimpleNamespace(
            ids=ids, local_ids=set(), base_url="http://twt/v1", uds=None
        )
        with patch.object(
            twt_receipts, "fetch", side_effect=TimeoutError("timed out")
        ) as fetch:
            with self.assertRaisesRegex(
                queue_runner.LedgerError, "refresh TwT spend for 114 trace receipts"
            ):
                queue_runner.refresh_spend(scope)
        fetch.assert_called_once_with(
            scope.base_url, sorted(ids), uds=None, timeout=21.4
        )

    def test_reconciled_repeat_guard_park_without_revision_resumes(self):
        key = "owner/repo#42"
        reason = "RuntimeError: exact repeated tool call: grep docs"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            saved = root / "owner_repo-42"
            saved.mkdir()
            queue_runner.write_json(saved / "job.json", {"attempt_id": "one"})
            summary = {
                "attempt_id": "one",
                "halt_queue": False,
                "reconciliation": {"reconciled": True},
                "result": {"status": "BLOCKED", "detail": reason},
            }
            park = {"reason": reason, "stop_class": "blocked", "revision": None}
            status = {"skipped": {key: park}, "stall_retries": {key: {}}}
            args = ({}, root, status, root / "status.json", {key}, None, "new")
            queue_runner.write_json(
                saved / "summary.json", {**summary, "attempt_id": "stale"}
            )
            with patch.object(queue_runner, "clarified_park", return_value=False):
                queue_runner.reconcile_parked(*args)
            self.assertIn(key, status["skipped"])
            queue_runner.write_json(saved / "summary.json", summary)
            queue_runner.reconcile_parked(*args)
            self.assertEqual(status["resume"], [key])
            self.assertNotIn(key, status["skipped"])
            self.assertNotIn(key, status["stall_retries"])

    def test_factory_setup_and_push_parks_resume_only_on_new_revision(self):
        setup = "owner/one#1"
        push = "owner/two#2"
        parks = {
            setup: "RuntimeError: python3 -m venv --system-site-packages .venv: exit=1",
            push: 'RuntimeError: {"status": "error", "message": "Failed to push branch"}',
        }
        status = {
            "skipped": {
                key: {"stop_class": "blocked", "revision": "old", "reason": reason}
                for key, reason in parks.items()
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = ({}, root, status, root / "status.json", parks.keys(), None)
            queue_runner.reconcile_parked(*args, "old")
            self.assertEqual(status["skipped"].keys(), parks.keys())
            queue_runner.reconcile_parked(*args, "new")
        self.assertFalse(status["skipped"])
        self.assertCountEqual(status["resume"], parks)

    def test_venv_setup_replaces_warm_link_not_shared_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root / "shared"
            shared.mkdir()
            (shared / "sentinel").touch()
            checkout = root / "worktree"
            checkout.mkdir()
            venv = checkout / ".venv"
            venv.symlink_to(shared, target_is_directory=True)
            with patch.object(s5tools.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, "", "")
                self.assertEqual(
                    s5tools.run_verification(
                        checkout, s5tools.WORKTREE_VENV_SETUP, "arii/boomtick"
                    ),
                    "exit=0\n",
                )
            self.assertFalse(venv.exists())
            self.assertFalse(venv.is_symlink())
            self.assertTrue((shared / "sentinel").is_file())


class GitHubAppPush(unittest.TestCase):
    def test_accepts_opaque_token_format_and_rejects_protocol_newlines(self):
        installation = {
            "id": 1,
            "permissions": {"contents": "write", "workflows": "write"},
        }
        with (
            patch.object(github_app_push, "app_jwt"),
            patch.object(
                github_app_push,
                "github_api",
                side_effect=[
                    installation,
                    {"token": "opaque.test-token"},
                    installation,
                    {"token": "opaque\nprotocol-injection"},
                ],
            ),
        ):
            self.assertEqual(
                github_app_push.installation_token("owner/repo"), "opaque.test-token"
            )
            with self.assertRaisesRegex(RuntimeError, "no usable"):
                github_app_push.installation_token("owner/repo")

    def test_does_not_inherit_trace_environment(self):
        with patch.dict(os.environ, {"GIT_CURL_VERBOSE": "1", "GIT_TRACE_CURL": "1"}):
            with patch.object(
                github_app_push.subprocess,
                "check_output",
                return_value="git@github.com:owner/repo.git\n",
            ):
                env = github_app_push.push_environment("/checkout", "owner/repo")
        self.assertNotIn("GIT_CURL_VERBOSE", env)
        self.assertNotIn("GIT_TRACE_CURL", env)


class CoderScope(unittest.TestCase):
    def test_saved_protected_restore_refusal_is_a_factory_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "audit-old.jsonl").write_text(
                json.dumps(
                    {
                        "type": "tool",
                        "status": "rejected",
                        "result": "REJECTED: protected or untracked path not named in issue: .github/workflows/ci.yml",
                    }
                )
            )
            self.assertTrue(
                queue_runner.factory_clarification(
                    root,
                    {
                        "attempt_id": "old",
                        "halt_queue": False,
                        "reconciliation": {"reconciled": True},
                        "result": {
                            "infeasible": {
                                "blocker": "Repository tooling prevents restoring files outside the issue's named paths."
                            }
                        },
                    },
                )
            )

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

    def test_restore_reinstates_default_bytes_and_clears_superseded_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            root.mkdir()
            self.repo(root)
            git = ["git", "-C", root]
            subprocess.run(
                [*git, "update-ref", "refs/remotes/origin/leader", "HEAD"], check=True
            )
            (root / "pnpm-lock.yaml").unlink()
            (root / ".github/workflows/ci.yml").write_text("superseded")
            (root / "superseded.ts").write_text("untracked")
            (root / "link").symlink_to(root.parent)
            subprocess.run([*git, "add", "-u"], check=True)
            with patch("backend.shared.queue_audit.subprocess.run"):
                audit = QueueAudit(root.parent, "restore", "unused")
            audit.bind(root, "")
            for path in ("pnpm-lock.yaml", ".github/workflows/ci.yml", "superseded.ts"):
                args = {"file_path": path}
                signature, feedback = audit.before_tool(queue_audit.RESTORE_TOOL, args)
                self.assertIsNone(feedback)
                result = audit.restore_default_file(path, "leader")
                self.assertIn("against origin/leader", result)
                audit.after_tool(
                    queue_audit.RESTORE_TOOL,
                    args,
                    result,
                    "success",
                    mutation_applied=True,
                    signature=signature,
                )
            self.assertEqual((root / "pnpm-lock.yaml").read_bytes(), b"")
            self.assertEqual((root / ".github/workflows/ci.yml").read_bytes(), b"")
            self.assertFalse((root / "superseded.ts").exists())
            self.assertEqual(subprocess.check_output([*git, "diff", "HEAD"]), b"")
            self.assertEqual(
                audit.coder_paths(root.parent),
                {"pnpm-lock.yaml", ".github/workflows/ci.yml", "superseded.ts"},
            )
            self.assertTrue(
                audit.restore_default_file("link/escape", "leader").startswith(
                    "REJECTED:"
                )
            )
            self.assertTrue(
                audit.restore_default_file(".git/config", "leader").startswith(
                    "REJECTED:"
                )
            )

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

    def test_repeat_replays_until_stall_and_resets_on_worktree_change_or_resume(self):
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
            for turn in range(1, 11):
                audit.no_progress_turns = turn
                status, feedback = audit.before_tool("run_check", args)[1]
                self.assertEqual(status, "replayed")
                self.assertIn("Act on the earlier result", feedback)
                self.assertIn("exit=0", feedback)
                self.assertEqual(audit.no_progress_turns, turn)
                if turn < 10:
                    audit.require_progress()
            audit.bind(root, "")
            self.assertEqual(audit.no_progress_turns, 0)
            self.assertIsNone(audit.before_tool("run_check", args)[1])
            audit.no_progress_turns = 10
            with self.assertRaisesRegex(IssueHold, "10 consecutive turns"):
                audit.require_progress()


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
    def test_resumes_malformed_completion_but_not_explicit_block(self):
        reasons = {
            "owner/repo#1": "I should inspect the rest of the patch.",
            "owner/repo#2": "Owner approval is required.\nBLOCKED #2",
        }
        status = {
            "skipped": {
                key: {"reason": reason, "stop_class": "blocked", "revision": "old"}
                for key, reason in reasons.items()
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for key, reason in reasons.items():
                job_dir = root / key.replace("/", "_").replace("#", "-")
                job_dir.mkdir()
                queue_runner.write_json(
                    job_dir / "summary.json",
                    {
                        "halt_queue": False,
                        "reconciliation": {"reconciled": True},
                        "result": {"status": "BLOCKED", "detail": reason},
                        "stages": [{"stage": "code", "outcome": True}],
                    },
                )
            queue_runner.reconcile_parked(
                {}, root, status, root / "status.json", reasons.keys(), None, "new"
            )
        self.assertEqual(status["resume"], ["owner/repo#1"])
        self.assertEqual(list(status["skipped"]), ["owner/repo#2"])

    def test_stale_factory_blocker_is_not_redispatched_as_issue_context(self):
        config = {"session_base_url": "https://factory.example"}
        result = {
            "infeasible": {
                "blocker": "A human must expand the scope to include tests/test_app.py.",
                "evidence": "The write tool refused the test.",
            }
        }
        comment = "\n".join(
            [
                *queue_runner.clarification_lines(result),
                "",
                "[Session](https://factory.example/api/agents/runs/run-1)",
            ]
        )
        human = "Clarification: the existing tests may be updated."
        job = {"issue": {"comments": [comment, human]}}
        summary = {
            "attempt_id": "current",
            "result": result,
            "halt_queue": False,
            "reconciliation": {"reconciled": True},
        }
        with patch.object(
            queue_runner,
            "issue_comment_rows",
            return_value=[{"body": comment}, {"body": human}],
        ):
            self.assertEqual(
                queue_runner.issue_comments(config, "owner/repo#1", {"comments": 2}),
                [human],
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertFalse(queue_runner.factory_clarification(root, summary))
            self.assertFalse(
                queue_runner.inherited_factory_blocker(config, root, job, summary)
            )
            (root / "audit-previous.jsonl").write_text(
                queue_runner.json.dumps(
                    {
                        "type": "tool",
                        "status": "rejected",
                        "result": "REJECTED: unit or mock test must be named explicitly",
                    }
                )
            )
            self.assertTrue(
                queue_runner.inherited_factory_blocker(config, root, job, summary)
            )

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
    def test_reviewer_corrects_textual_tool_call_within_turn(self):
        invalid = SimpleNamespace(
            content='[tool call call_example: read_patch({"offset": 44000})]',
            tool_calls=[],
            invalid_tool_calls=[],
        )
        verdict = {
            "unmet": [{"item": "Not done", "file": "test.py", "line": 1}],
            "post_merge_default_branch_ci": False,
            "preservation_checks": [
                {
                    "requirement": done_review.TEST_ASSERTION_PRESERVATION,
                    "finding": "Preserved",
                    "evidence": "No assertions changed",
                }
            ],
        }
        corrected = SimpleNamespace(
            content=json.dumps(verdict), tool_calls=[], invalid_tool_calls=[]
        )
        model, audit = Mock(), Mock()
        bound = model.bind_tools.return_value
        bound.invoke.side_effect = [invalid, corrected]
        messages = []
        with patch.object(
            done_review.twt_receipts,
            "retry_provider_turn",
            side_effect=lambda call, **_: call(),
        ):
            self.assertEqual(
                done_review.review_reply(
                    model,
                    messages,
                    "x" * (done_review.INLINE_DIFF_CHARS + 1),
                    audit,
                    "repo#1",
                ),
                verdict,
            )
            self.assertEqual(bound.invoke.call_count, 2)
            self.assertIn("use the read_patch tool", messages[-1][1])
            model.invoke.side_effect = [invalid, invalid]
            with self.assertRaises(done_review.InvalidReviewVerdict):
                done_review.review_reply(model, [], "", audit, "repo#1")
            self.assertEqual(model.invoke.call_count, 2)

    def test_worktree_review_reads_exact_candidate_without_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git = ["git", "-C", directory]
            subprocess.run([*git, "init", "--quiet"], check=True)
            tracked = root / "tracked.md"
            tracked.write_text("original text\n")
            (root / ".gitignore").write_text("ignored.md\n")
            subprocess.run([*git, "add", "--all"], check=True)
            subprocess.run(
                [
                    *git,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.org",
                    "commit",
                    "--quiet",
                    "-m",
                    "initial",
                ],
                check=True,
            )
            tracked.write_text("candidate text\n")
            (root / "new.md").write_text("candidate text\n")
            (root / "ignored.md").write_text("candidate text\n")
            (root / "session.json").write_text("candidate text\n")
            tree = done_review.worktree_review_tree(root)
            tracked.write_text("different text\n")
            matches = done_review.verify_evidence(
                root, tree, "grep", {"pattern": "Candidate Text", "ignore_case": True}
            )
            self.assertEqual(
                {line.split(":")[1] for line in matches["matches"].splitlines()},
                {"tracked.md", "new.md"},
            )
            evidence = done_review.verify_evidence(
                root, tree, "read_file", {"path": "tracked.md"}
            )
            self.assertEqual(evidence["excerpt"], "candidate text\n")
            self.assertEqual(subprocess.check_output([*git, "diff", "--cached"]), b"")

    def test_unreviewed_pr_is_held_even_with_green_ci_and_passing_review(self):
        key = "owner/repo#1"
        entry = {"pr": "https://github.com/owner/repo/pull/2", "worktree": "/work"}
        review = {
            "head": "head",
            "base": "base",
            "verify": {},
            "verdict": {"unmet": [], "post_merge_default_branch_ci": False},
        }
        entry["review"] = review
        status = {"completed": [key], "ledger_open_prs": {key: entry}}
        view = {
            "headRefName": "agent/issue-1",
            "state": "OPEN",
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
            "headRefOid": "head",
            "baseRefOid": "base",
            "labels": [{"name": "unreviewed"}],
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            config = {"state_dir": directory}
            ledger = queue_runner.QueueLedger(
                config, status, Path(directory) / "status.json"
            )
            with (
                patch.object(
                    queue_runner, "pr_head", side_effect=[{**view, "labels": []}, view]
                ) as pr_head,
                patch.object(
                    queue_runner,
                    "issue_view",
                    return_value={"state": "OPEN", "labels": []},
                ),
                patch.object(queue_runner, "comment_review", return_value=None),
                patch.object(queue_runner, "head_ci", return_value="green"),
                patch(
                    "backend.shared.done_review.verdict_schema_errors", return_value=[]
                ),
                patch.object(queue_runner, "checked_command") as command,
            ):
                ledger.reconcile_prs(config, None)
            command.assert_not_called()
            self.assertEqual(pr_head.call_count, 2)
        self.assertIs(status["ledger_open_prs"][key]["review"], review)
        self.assertEqual(
            evaluate_merge_gates(view)[1],
            [("hold", "unreviewed", "no merge hold labels")],
        )
        self.assertTrue(evaluate_merge_gates({**view, "labels": []})[0])

    def test_exact_head_verify_runs_configured_setup_in_isolated_checkout(self):
        repo, command = "owner/repo", "python3 verify.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "verify.py").write_text(
                "from pathlib import Path\nassert Path('generated').read_text() == 'ready'\n"
            )
            (root / "setup.py").write_text(
                "from pathlib import Path\nPath('generated').write_text('ready')\n"
            )
            git = [
                "git",
                "-C",
                directory,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
            ]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "setup.py", "verify.py"], check=True)
            subprocess.run([*git, "commit", "-qm", "Base"], check=True)
            head = subprocess.check_output(
                [*git, "rev-parse", "HEAD"], text=True
            ).strip()
            integration = s5tools.INTEGRATION_COMMANDS.set(
                (repo, (("python3", "verify.py"),))
            )
            setup = s5tools.SETUP_COMMANDS.set((("python3", "setup.py"),))
            try:
                evidence = queue_runner.verify_review_head(
                    directory, head, f"{repo}#1", f"Verify: {command}"
                )
            finally:
                s5tools.INTEGRATION_COMMANDS.reset(integration)
                s5tools.SETUP_COMMANDS.reset(setup)
            self.assertEqual(evidence["exit_code"], 0)
            self.assertEqual(evidence["head"], head)
            self.assertTrue(evidence["setup_completed"])
            self.assertFalse((root / "generated").exists())

    def test_passing_recheck_cancels_repair_for_unprepared_verify(self):
        key = "owner/repo#1"
        stale = {"verify": {"exit_code": 1}, "verdict": {"unmet": ["build"]}}
        entry = {"review": stale}
        status = {"completed": [], "resume": [key]}
        fresh = {
            "verify": {"exit_code": 0, "setup_completed": True},
            "verdict": {"unmet": []},
            "line": "passed review",
        }
        with tempfile.TemporaryDirectory() as directory:
            ledger = queue_runner.QueueLedger(
                {}, status, Path(directory) / "status.json"
            )
            self.assertTrue(queue_runner.unprepared_review_verify(stale))
            ledger.record_pr_review(key, entry, fresh)
        self.assertEqual(entry["review"], fresh)
        self.assertFalse(queue_runner.unprepared_review_verify(fresh))
        self.assertEqual(status["resume"], [])
        self.assertEqual(status["completed"], [key])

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
            with (
                patch.multiple(
                    queue_runner,
                    pr_head=lambda *_: view,
                    issue_view=lambda *_: {"state": "OPEN"},
                    comment_review=lambda *_: None,
                    head_ci=lambda _: "green",
                    review_pr=lambda *_: verdict,
                ),
                ledger.dispatch_reviews(),
            ):
                ledger.reconcile_prs(config, None)
                ledger.pending_review[1].result(timeout=5)
                ledger.reconcile_prs(config, None)
        self.assertEqual(entry["review"], verdict)
        self.assertNotIn(key, status["completed"])
        self.assertIn(key, status["resume"])

    def test_in_flight_review_does_not_block_reconciliation_or_authorize_stale_result(
        self,
    ):
        first, second = "owner/repo#1", "owner/other#2"
        entries = {
            first: {
                "pr": "https://github.com/owner/repo/pull/10",
                "worktree": "/first",
            },
            second: {
                "pr": "https://github.com/owner/other/pull/20",
                "worktree": "/second",
            },
        }
        status = {"completed": [first, second], "ledger_open_prs": entries}
        views = {
            entry["pr"]: {
                "state": "OPEN",
                "isDraft": False,
                "headRefName": f"agent/issue-{key.rsplit('#', 1)[1]}",
                "headRefOid": "head",
                "baseRefOid": "base",
            }
            for key, entry in entries.items()
        }
        first_review, next_review = Future(), Future()
        pool = Mock()
        pool.submit.side_effect = [first_review, next_review]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"state_dir": directory}
            ledger = queue_runner.QueueLedger(config, status, root / "status.json")
            ledger.review_pool = pool
            with (
                patch.object(
                    queue_runner, "pr_head", side_effect=lambda *args: views[args[-1]]
                ) as pr_head,
                patch.object(
                    queue_runner, "issue_view", return_value={"state": "OPEN"}
                ),
                patch.object(queue_runner, "comment_review", return_value=None),
                patch.object(
                    queue_runner,
                    "head_ci",
                    side_effect=["green", "pending", "pending", "green", "pending"],
                ),
            ):
                self.assertTrue(ledger.reconcile_prs(config, None))
                self.assertEqual(status["reviewing_pr"], first)
                self.assertTrue(ledger.reconcile_prs(config, None))
                self.assertEqual(pr_head.call_args.args[-1], entries[second]["pr"])
                pool.submit.assert_called_once()
                views[entries[first]["pr"]]["headRefOid"] = "new-head"
                first_review.set_result({"verdict": {"unmet": ["stale"]}})
                self.assertTrue(ledger.reconcile_prs(config, None))
                self.assertEqual(ledger.pending_review[0], (first, "new-head", "base"))
                self.assertNotIn("review", entries[first])
