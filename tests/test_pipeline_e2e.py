"""Tests for deep-agent/pipeline.py + eval_pipeline.py.

Fast routing tests are stdlib-only (stubbed stages, no langgraph).
Full-graph evals need the deep-agent venv (langgraph) and run real
git fixtures + real pytest; they skip otherwise. The real-td smoke
test skips when no td binary is on PATH.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend import ledger as history_ledger
from backend.shared import ledger
import pipeline as pipeline_mod
from backend.shared import twt_receipts
from backend.tests.agent_control_case import AgentControlTestCase

try:
    import langgraph  # noqa: F401

    HAS_AGENT_DEPS = True
except ImportError:
    HAS_AGENT_DEPS = False


class ScriptedPipeline(pipeline_mod.Pipeline):
    """Pipeline with scripted stage outcomes (no graphs, no td)."""

    def __init__(self, script, **kwargs):
        kwargs.setdefault("repo", "/tmp")
        kwargs.setdefault("intent", "test intent")
        # Scripted runs opt into individual production gates under test.
        kwargs.setdefault("require_claim", False)
        kwargs.setdefault("require_receipts", False)
        # The scripted worktree path does not exist, so the real git-based
        # pre-audit check cannot run here (it fails closed by design).
        kwargs.setdefault("pre_audit_fn", lambda worktree_root: (True, None, ""))
        super().__init__(**kwargs)
        self.script = list(script)
        self.calls = []

    def stage_init(self):
        return True, {"status": "ready"}

    def stage_spec(self):
        return True, {}, "scripted spec"

    def stage_code(
        self, brief, worktree_root=None, repair_notes="", *, parent_files=None
    ):
        self.calls.append((worktree_root, bool(repair_notes)))
        if getattr(self, "scripted_checks", None) is not None:
            self.verification_evidence = list(self.scripted_checks)
        return True, {}, worktree_root or "/tmp/wt-1"

    def stage_audit(self, worktree_root):
        return self.script.pop(0), {}, "scripted verdict"

    def stage_submit(self, worktree_root, title, body=""):
        return True, {"url": "https://example.invalid/pr/1"}

    def stage_cleanup(self, worktree_root):
        return True, ""


class TestHelpers(unittest.TestCase):
    def test_verification_does_not_inherit_parent_pipeline_state(self):
        from backend.shared.s5tools import verification_env

        parent = {
            "S5_BUDGET_STATE": "/parent/budget.json",
            "PIPELINE_REQUIRE_CLAIM": "1",
            "PIPELINE_REQUIRE_RECEIPTS": "1",
        }
        with mock.patch.dict(os.environ, parent), verification_env("/checkout") as env:
            self.assertFalse(set(parent) & env.keys())
            self.assertEqual(
                env["EVAL_LEDGER"],
                str(Path(env["DEEP_AGENT_STATE_DIR"], "ledger.jsonl")),
            )
            self.assertEqual({key: os.environ[key] for key in parent}, parent)

    def test_split_briefs_keep_non_goals_without_widening_edit_scope(self):
        from issue_generator import allowed_file_entries

        parts = pipeline_mod.split_brief(
            "# task\n## Acceptance\n- Update `queue.py`\n- Update `pipeline.py`\n"
            "### Allowed Files\n- `queue.py`\n- `pipeline.py`\n"
            "### Forbidden Files\n- `ledger.py`\n"
            "## Out of Scope\n- Keep console history behavior unchanged.\n"
            "## Investigation\n- Unrelated investigation.\n"
        )
        for part, path in zip(parts, ("queue.py", "pipeline.py"), strict=True):
            brief = part["brief"]
            self.assertEqual(set(allowed_file_entries(brief)), {path})
            self.assertIn("Keep console history behavior unchanged.", brief)
            self.assertIn("`ledger.py`", brief)
            self.assertNotIn("Unrelated investigation", brief)

    def test_long_brief_with_three_implementation_files_stays_whole(self):
        spec_path = "docs/specs/issue-1.md"
        brief = (
            "# Task\n## Non-goals\n- Preserve console history.\n"
            "## Context\n"
            + "Extra context.\n" * 70
            + f"## Allowed Files\n- `{spec_path}`\n- a.py\n- b.py\n- tests/test_a.py\n"
        )
        self.assertFalse(pipeline_mod.over_budget(brief, spec_path))
        self.assertTrue(pipeline_mod.over_budget(brief + "- d.py\n", spec_path))

    def test_count_run_rows_matches_stage_threads_and_receipt_ids(self):
        thread = 'run-"例'
        trace = "receipt-1"
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.object(ledger, "LEDGER", str(Path(root, "ledger.jsonl"))),
        ):
            ledger.record("pipeline.py", "", thread, [], 0)
            ledger.record("coder.py", "", f"{thread}-edit", [], 0)
            ledger.record(
                "auditor.py",
                "",
                "slop-1576",
                [],
                0,
                usage={"twt_trace_ids": [trace]},
            )
            ledger.record("coder.py", "", f"{thread}other", [], 0)
            ledger.record(
                "coder.py",
                "",
                "another-run",
                [],
                0,
                usage={"twt_trace_ids": ["receipt-10"]},
            )
            self.assertEqual(pipeline_mod._count_run_rows(thread, {trace}), 3)
            self.assertEqual(pipeline_mod._count_run_rows(thread, set()), 2)

    def test_parse_json_output_ok(self):
        payload, error = pipeline_mod.parse_json_output('{"a": 1}')
        self.assertEqual(payload, {"a": 1})
        self.assertIsNone(error)

    def test_parse_json_output_bad(self):
        payload, error = pipeline_mod.parse_json_output("nope")
        self.assertIsNone(payload)
        self.assertTrue(error)

    def test_run_td_missing_binary(self):
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = ""
        try:
            code, out = pipeline_mod.run_td(["--version"], cwd="/tmp")
        finally:
            os.environ["PATH"] = old_path
        self.assertEqual(code, 127)
        self.assertIn("not found", out)

    def test_drive_to_settled_no_interrupt(self):
        state = pipeline_mod.drive_to_settled(
            lambda: {"valid": True}, lambda r: {}, lambda i, s: {}
        )
        self.assertTrue(state["valid"])

    def test_drive_to_settled_policy(self):
        seen = []

        def first():
            return {"__interrupt__": [{"value": {"q": 1}}]}

        def resume_fn(resume):
            seen.append(resume)
            return {"valid": True}

        state = pipeline_mod.drive_to_settled(first, resume_fn, lambda i, s: {"a": 2})
        self.assertTrue(state["valid"])
        self.assertEqual(seen, [{"a": 2}])

    def test_final_interrupt_newest(self):
        interrupts = [{"value": {"n": 1}}, {"value": {"n": 2}}]
        self.assertEqual(pipeline_mod.final_interrupt(interrupts), {"n": 2})
        self.assertEqual(pipeline_mod.final_interrupt([]), {})


class TestPreviewUrlThreading(unittest.TestCase):
    """Pipeline preview_url reaches AuditorGraph (#1103)."""

    def _run_stage_audit(self, **kwargs):
        import auditor

        seen = {}

        class RecordingGraph:
            def __init__(self, worktree_root, **kw):
                seen.update(kw)
                seen["worktree_root"] = worktree_root

            def run(self, resume=None):  # pragma: no cover - never driven
                raise AssertionError("drive is stubbed in this test")

        real_graph = auditor.AuditorGraph
        real_drive = pipeline_mod.drive_to_settled
        auditor.AuditorGraph = RecordingGraph
        pipeline_mod.drive_to_settled = lambda first, resume_fn, policy, limit=None: {
            "valid": True,
            "verdict": {"status": "APPROVED"},
        }
        try:
            pipe = pipeline_mod.Pipeline(
                repo="/tmp",
                intent="preview test",
                preview_url=kwargs.get("preview_url"),
            )
            return pipe, pipe.stage_audit("/tmp/wt"), seen
        finally:
            auditor.AuditorGraph = real_graph
            pipeline_mod.drive_to_settled = real_drive

    def test_preview_url_reaches_auditor(self):
        _pipe, (status, _state, _detail), seen = self._run_stage_audit(
            preview_url="https://preview/x"
        )
        self.assertEqual(status, "APPROVED")
        self.assertEqual(seen.get("preview_url"), "https://preview/x")

    def test_preview_url_defaults_to_none(self):
        _pipe, (_status, _state, _detail), seen = self._run_stage_audit()
        self.assertIn("preview_url", seen)
        self.assertIsNone(seen["preview_url"])


class TestRouting(AgentControlTestCase):
    @unittest.skipUnless(HAS_AGENT_DEPS, "agent deps not installed")
    def test_already_satisfied_coder_runs_targeted_check_without_writing(self):
        import coder
        import deep_chat
        import observe
        from langchain_core.messages import AIMessage, ToolMessage

        for outcome in ("pass", "fail", "no evidence"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root:
                target = Path(root, "target.py")
                target.write_text("from dependency import READY\n")
                dependency = Path(root, "dependency.py")
                dependency.write_text("READY = True\n")
                tests = Path(root, "tests")
                tests.mkdir()
                (tests / "__init__.py").touch()
                (tests / "test_target.py").write_text(
                    "from unittest import TestCase\n"
                    "from target import READY\n"
                    "class TargetTest(TestCase):\n"
                    f"    def test_ready(self): self.assertIs(READY, {outcome != 'fail'})\n"
                )
                trace = str(Path(root, "coder.jsonl"))

                def agent(_root, _system, *, written_files, **_kwargs):
                    def invoke(*_args, **_kw):
                        if outcome != "no evidence":
                            middleware = coder.worktree_file_middleware(
                                root, written_files
                            )
                            ground = coder.implementation_tool_middleware(
                                written_files, {"target.py": True}
                            )
                            request = mock.Mock(
                                tool_call={
                                    "id": "read",
                                    "name": "read_file",
                                    "args": {"file_path": "dependency.py"},
                                }
                            )
                            read = ground.wrap_tool_call(
                                request,
                                lambda request: middleware.wrap_tool_call(
                                    request,
                                    lambda request: ToolMessage(
                                        content=dependency.read_text(),
                                        tool_call_id="read",
                                    ),
                                ),
                            )
                            self.assertEqual(read.status, "success")
                            request.tool_call["name"] = "write_file"
                            rejected = ground.wrap_tool_call(request, mock.Mock())
                            self.assertEqual(rejected.status, "error")
                        return {
                            "messages": [
                                AIMessage(
                                    content="The dependency.py module defines READY.\nDONE #1"
                                )
                            ]
                        }

                    return mock.Mock(invoke=invoke)

                with (
                    mock.patch.object(
                        coder,
                        "build_model",
                        return_value=(None, {"provider": "twt", "model": "test"}),
                    ),
                    mock.patch.object(coder, "build_agent", side_effect=agent),
                    mock.patch.object(
                        deep_chat, "open_checkpointer", return_value=(None, False, None)
                    ),
                    mock.patch.object(
                        observe, "default_trace_path", return_value=trace
                    ),
                    mock.patch.object(ledger, "record"),
                ):
                    args = (root, "Verify readiness", "", "test", 15)
                    kwargs = {
                        "repo": "arii/remote-server",
                        "first_edit": {"target.py": True},
                        "issue": "arii/remote-server#1",
                    }
                    if outcome == "pass":
                        self.assertTrue(coder.run_coder(*args, **kwargs)[6])
                    else:
                        with self.assertRaisesRegex(
                            coder.StalledVerificationFailed,
                            "requires grep or read_file evidence"
                            if outcome == "no evidence"
                            else "targeted verification failed",
                        ):
                            coder.run_coder(*args, **kwargs)
                checks = coder.trace_verification_evidence(trace, "arii/remote-server")
                self.assertEqual(
                    [(check["command"], check["passed"]) for check in checks],
                    []
                    if outcome == "no evidence"
                    else [("python3 -m unittest tests.test_target", outcome == "pass")],
                )
                self.assertEqual(target.read_text(), "from dependency import READY\n")
                self.assertEqual(dependency.read_text(), "READY = True\n")

    def test_retry_skips_init_and_spec_after_subbrief_materialization(self):
        with tempfile.TemporaryDirectory() as root:
            repo, worktree, state = (
                Path(root) / name for name in ("repo", "wt", "state")
            )

            def git(cwd, *args):
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.invalid",
                        "-C",
                        str(cwd),
                        *args,
                    ],
                    check=True,
                    capture_output=True,
                )

            repo.mkdir()
            git(repo, "init")
            git(repo, "branch", "-M", "main")
            git(repo, "remote", "add", "origin", str(repo))
            (repo / "target.py").write_text("OLD = True\n")
            git(repo, "add", "target.py")
            git(
                repo,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "initial",
            )
            git(repo, "worktree", "add", "-b", "agent/issue-1814", str(worktree))
            (worktree / "target.py").write_text("ISSUE = True\n")
            git(worktree, "add", "target.py")
            git(worktree, "commit", "-m", "issue implementation")
            git(worktree, "branch", "published-issue")
            kwargs = dict(
                repo=str(repo),
                issue_id=1814,
                task_id="arii/remote-server#1814",
                keep_worktree=True,
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DEEP_AGENT_STATE_DIR": str(state),
                        "GIT_AUTHOR_NAME": "Test",
                        "GIT_AUTHOR_EMAIL": "test@example.invalid",
                        "GIT_COMMITTER_NAME": "Test",
                        "GIT_COMMITTER_EMAIL": "test@example.invalid",
                    },
                ),
                mock.patch.object(ScriptedPipeline, "_save_budget"),
            ):
                original = ScriptedPipeline([], **kwargs)
                original.budget = pipeline_mod.new_budget(
                    [{"id": 1, "title": "first", "acceptance": []}]
                )
                original.budget["parent"]["calls_used"] = 19
                original._save_checkpoint(stage="spec", spec="validated spec")
                (repo / "upstream.py").write_text("UPSTREAM = True\n")
                git(repo, "add", "upstream.py")
                git(repo, "commit", "-m", "upstream")
                git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                artifact = worktree / original.spec_path
                artifact.parent.mkdir(parents=True)
                artifact.write_text("first sub-brief")

                retry = ScriptedPipeline([pipeline_mod.APPROVED], **kwargs)
                result = retry._run(0)
                self.assertEqual(result["status"], pipeline_mod.APPROVED)
                self.assertEqual(retry.budget["parent"]["calls_used"], 19)
                self.assertEqual(retry.calls, [(str(worktree), False)])
                git(worktree, "merge-base", "--is-ancestor", "origin/main", "HEAD")
                git(worktree, "merge-base", "--is-ancestor", "published-issue", "HEAD")
                self.assertTrue((worktree / "upstream.py").is_file())
                self.assertEqual(artifact.read_text(), "first sub-brief")
                baseline = subprocess.check_output(
                    ["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True
                ).strip()
                later_file = worktree / "later.py"
                later_file.write_text("LATER = True\n")
                parent = {"target.py", "later.py"}
                args = (
                    str(worktree),
                    baseline,
                    parent,
                    ["later.py"],
                    original.spec_path,
                )
                self.assertEqual(
                    pipeline_mod.subbrief_scope(*args),
                    {"passed": True, "modified_files": ["later.py"], "violations": []},
                )
                self.assertEqual(
                    pipeline_mod.subbrief_scope(*args[:2], {"later.py"}, *args[3:])[
                        "violations"
                    ],
                    ["target.py"],
                )
                (worktree / "target.py").write_text("ISSUE = False\n")
                git(worktree, "add", "target.py")
                (worktree / "target.py").write_text("ISSUE = True\n")
                self.assertEqual(
                    pipeline_mod.subbrief_scope(*args)["violations"], ["target.py"]
                )
                git(worktree, "add", "target.py")
                later_file.unlink()
                self.assertEqual(
                    result["events"][:2],
                    [
                        {"stage": "init", "message": "resumed"},
                        {"stage": "spec", "message": "resumed"},
                    ],
                )

                unchanged = ScriptedPipeline([], **kwargs)
                unchanged._load_checkpoint()
                self.assertEqual(unchanged.checkpoint["spec"], "validated spec")
                (worktree / "target.py").write_text("OLD = False\n")
                changed = ScriptedPipeline([], **kwargs)
                changed._load_checkpoint()
                self.assertFalse(changed.checkpoint)

                import coder

                git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                git(worktree, "add", "target.py")
                git(
                    worktree,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-m",
                    "implementation",
                )
                (worktree / "uncommitted.py").write_text("PASS = True\n")
                original._save_checkpoint(stage="spec", spec="validated spec")
                resumed = pipeline_mod.Pipeline(
                    **kwargs,
                    intent="test intent",
                    plan_fn=lambda *_: {
                        "plan": "1. Verify implementation [files: target.py, uncommitted.py]"
                    },
                )
                resumed._load_checkpoint()
                brief = "## Allowed Files\n- `target.py`\n- `uncommitted.py`"
                graph = resumed.make_coder(brief, str(worktree))
                plan = graph.plan_fn(brief, str(worktree), {})["plan"]
                with (
                    mock.patch.object(
                        coder,
                        "run_coder",
                        return_value=(
                            "DONE #1814",
                            {},
                            [],
                            0,
                            "twt:route:strong",
                            None,
                            True,
                            0,
                        ),
                    ) as run,
                    mock.patch.object(ledger, "record"),
                ):
                    graph.implement_fn(brief, plan, str(worktree), [])
                self.assertEqual(run.call_args.kwargs["prior_files"], {"target.py"})

    def test_history_records_final_outcomes_and_verification_for_each_run(self):
        for status, submit_url, test_status in (
            (
                pipeline_mod.APPROVED,
                "https://github.com/arii/remote-server/pull/42",
                "passed",
            ),
            (pipeline_mod.CHANGES_REQUESTED, "", "failed"),
            (pipeline_mod.BLOCKED, "", "not run"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as root:
                pipe = ScriptedPipeline(
                    [pipeline_mod.APPROVED],
                    repo="/srv/remote-server",
                    intent="Fix arii/remote-server#1576",
                    submit_pr=True,
                    max_repair_cycles=1,
                )

                def code(*args, **kwargs):
                    ledger.record("coder.py", "", f"{pipe.thread_id}-edit", [], 0)
                    ledger.record("coder.py", "", "another-run", [], 0)
                    if test_status != "not run":
                        pipe.verification_evidence = [
                            {"command": "pnpm test", "passed": test_status == "passed"},
                            {"command": "pnpm run lint", "passed": False},
                        ]
                    return test_status != "not run", {}, "/tmp/wt-1"

                with (
                    mock.patch.dict(
                        os.environ,
                        {"BUTTONS_LEDGER_PATH": str(Path(root, "history.jsonl"))},
                    ),
                    mock.patch.object(
                        ledger, "LEDGER", str(Path(root, "job-ledger.jsonl"))
                    ),
                    mock.patch.object(pipe, "_save_budget"),
                    mock.patch.object(pipe, "stage_code", side_effect=code),
                    mock.patch.object(
                        pipe,
                        "stage_submit",
                        return_value=(bool(submit_url), submit_url or "submit failed"),
                    ),
                ):
                    self.assertEqual(pipe.run()["status"], status)
                    rows = history_ledger.read(kind="pipeline-run")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["repo"], "remote-server")
                self.assertEqual(rows[0]["prompt"], "Fix arii/remote-server#1576")
                self.assertEqual(rows[0]["status"], status)
                self.assertEqual(rows[0]["test_status"], test_status)
                self.assertEqual(rows[0]["submit_url"], submit_url)
                self.assertEqual(rows[0]["ledger_rows"], 1)

    def test_receipts_settle_before_publication_and_cleanup(self):
        original = twt_receipts.ReceiptRun.reconcile
        for mode in ("complete", "missing", "error"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                events = []
                pipe = ScriptedPipeline([pipeline_mod.APPROVED], submit_pr=True)

                def audit(_worktree):
                    twt_receipts.current.get().request()
                    return pipeline_mod.APPROVED, {}, "approved"

                def fetch(_base, ids):
                    events.append("receipts")
                    if mode == "error":
                        raise OSError("gateway unavailable")
                    return (
                        []
                        if mode == "missing"
                        else [
                            {
                                "trace_id": ids[0],
                                "cost_complete": True,
                                "cost_usd": 0.01,
                            }
                        ]
                    )

                def reconcile(scope):
                    return original(scope, fetch, timeout=0)

                def submit(*args):
                    events.append("submit")
                    return True, "https://example.invalid/pr/1"

                def cleanup(*args):
                    events.append("cleanup")
                    return True, ""

                with (
                    mock.patch.object(
                        ledger, "LEDGER", str(Path(root, "ledger.jsonl"))
                    ),
                    mock.patch.dict(os.environ, {"DEEP_AGENT_STATE_DIR": root}),
                    mock.patch.object(twt_receipts.ReceiptRun, "reconcile", reconcile),
                    mock.patch.object(pipe, "stage_audit", side_effect=audit),
                    mock.patch.object(
                        pipe, "stage_submit", side_effect=submit
                    ) as publish,
                    mock.patch.object(
                        pipe, "stage_cleanup", side_effect=cleanup
                    ) as remove,
                ):
                    result = pipe.run()
                self.assertEqual(events[0], "receipts")
                if mode == "complete":
                    self.assertEqual(result["status"], pipeline_mod.APPROVED)
                    self.assertEqual(events, ["receipts", "submit", "cleanup"])
                else:
                    self.assertEqual(result["status"], pipeline_mod.BLOCKED)
                    publish.assert_not_called()
                    remove.assert_not_called()
                    self.assertFalse(result["cleaned"])
                    self.assertEqual(result["submit_url"], "")
                    self.assertEqual(result["worktree"], "/tmp/wt-1")

    def test_keep_worktree_skips_cleanup(self):
        pipe = ScriptedPipeline([pipeline_mod.APPROVED], keep_worktree=True)
        with mock.patch.object(pipe, "stage_cleanup") as cleanup:
            result = pipe.run()
        cleanup.assert_not_called()
        self.assertEqual(result["status"], pipeline_mod.APPROVED)
        self.assertFalse(result["cleaned"])
        self.assertEqual(result["worktree"], "/tmp/wt-1")

    def test_approved_submits_and_cleans(self):
        pipe = ScriptedPipeline([pipeline_mod.APPROVED], submit_pr=True)
        result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.APPROVED)
        stages = [e["stage"] for e in pipe.events]
        self.assertIn("submit", stages)
        self.assertIn("cleanup", stages)

    def test_reject_stops_and_retains_worktree(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.CHANGES_REQUESTED, pipeline_mod.APPROVED], submit_pr=False
        )
        result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.CHANGES_REQUESTED)
        self.assertEqual(result["audit_cycles"], 1)
        self.assertEqual(result["worktree"], "/tmp/wt-1")
        self.assertEqual(pipe.calls, [(None, False)])

    def test_reject_does_not_use_prior_repair_limit(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.CHANGES_REQUESTED] * 4, max_audit_cycles=2
        )
        result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.CHANGES_REQUESTED)
        self.assertEqual(result["audit_cycles"], 1)


@unittest.skipUnless(HAS_AGENT_DEPS, "needs deep-agent venv (langgraph)")
class TestEvals(AgentControlTestCase):
    def test_planner_reads_the_generated_spec_without_offering_it_as_an_edit(self):
        import coder

        with tempfile.TemporaryDirectory() as root:
            pipe = pipeline_mod.Pipeline(repo=root, intent="update target", issue_id=1)
            Path(root, "target.py").touch()
            brief = f"## Allowed Files\n- `{pipe.spec_path}` (CREATE)\n- target.py\n"
            model = mock.Mock()
            model.invoke.return_value.content = "1. Update target [files: target.py]"
            with (
                mock.patch.object(coder, "build_model", return_value=(model, {})),
                mock.patch.object(
                    coder, "plan_path_hints", return_value="target.py"
                ) as hints,
            ):
                graph = pipe.make_coder(brief, root)
                plan = graph.plan_fn(graph.brief, root, {})
            self.assertEqual(plan["allowed_files"], ["target.py"])
            self.assertEqual(hints.call_args.kwargs["scope"], {"target.py": False})
            prompt = model.invoke.call_args.args[0]
            self.assertIn(f"The pipeline already writes {pipe.spec_path}", prompt)
            self.assertIn("Editable Allowed Files: target.py\n", prompt)
            self.assertIn(brief, prompt)

    def test_pipeline_twt_requests_use_the_strong_catalog_route(self):
        from backend.shared import model_router
        from backend.shared import twt_provenance

        spec = {
            "provider": "twt",
            "model": "default",
            "base_url": "http://localhost:8000/v1",
            "provider_models": {"google": "old-model-pin"},
        }
        with (
            mock.patch.dict(os.environ, {"TWT_CODER_GOOGLE_MODEL": "old-model-pin"}),
            mock.patch.object(twt_provenance, "verify_gateway_capabilities") as verify,
        ):
            for stage in ("spec", "coder", "audit", None):
                with self.subTest(stage=stage):
                    model, resolved = model_router.build_chat_model(
                        spec, stage=stage, preflight=True
                    )
                    payload = model._get_request_payload(
                        "plan" if stage == "coder" else "task",
                        **({"reasoning_effort": "low"} if stage == "coder" else {}),
                    )
                    route = "route:strong" if stage else "default"
                    self.assertEqual(
                        (resolved["model"], payload["model"]), (route, route)
                    )
                    self.assertNotIn("provider_models", payload)
                    self.assertEqual(
                        payload.get("reasoning_effort"),
                        "low" if stage == "coder" else None,
                    )
                    if stage:
                        self.assertIsNone(verify.call_args.kwargs["provider_models"])

    def test_large_file_edit_requires_grep_and_local_read(self):
        import coder
        from langchain_core.messages import ToolMessage
        from langgraph.prebuilt.tool_node import ToolCallRequest

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "large.txt")
            path.write_text("\n".join(f"line {i + 1}" for i in range(2215)))
            tracker = set()
            middleware = coder.worktree_file_middleware(directory, tracker)
            grep = coder.build_grep_tool(directory)

            def invoke(name, **args):
                request = ToolCallRequest(
                    tool_call={"name": name, "args": args, "id": name},
                    tool=None,
                    state={},
                    runtime=None,
                )

                def execute(request):
                    call = request.tool_call
                    args = call["args"]
                    if name == "read_file":
                        self.assertEqual(args["limit"], 200)
                        content = "@@ lines 971-1170 of 2215 @@\n" + "\n".join(
                            path.read_text().splitlines()[970:1170]
                        )
                    elif name == "grep":
                        content = grep.invoke(args)
                    else:
                        content = "Replaced lines 1001–1001 in large.txt."
                    return ToolMessage(content=content, name=name, tool_call_id=name)

                return middleware.wrap_tool_call(request, execute)

            edit = {"file_path": path.name, "start_line": 1001, "end_line": 1001}
            self.assertEqual(invoke("replace_lines", **edit).status, "error")
            self.assertIn(
                "1001:line 1001",
                invoke("grep", path=path.name, query="line 1001").content,
            )
            self.assertEqual(invoke("replace_lines", **edit).status, "error")
            invoke("read_file", file_path=path.name, offset=970, limit=500)
            self.assertEqual(invoke("replace_lines", **edit).status, "success")
            self.assertIn(
                "No matches", grep.invoke({"query": "EVAL_LEDGER", "path": path.name})
            )

    def test_coder_resolves_package_import_without_retrying_missing_file(self):
        import coder
        from langgraph.prebuilt.tool_node import ToolCallRequest

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "backend/ledger"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("RECEIPT = True\n")
            files = coder.worktree_file_middleware(directory, set())
            budget = coder.coder_tool_middleware()
            grep = coder.build_grep_tool(directory)
            never_read = mock.Mock()

            def read(path, call_id):
                request = ToolCallRequest(
                    tool_call={
                        "id": call_id,
                        "name": "read_file",
                        "args": {"file_path": path},
                    },
                    tool=None,
                    state={},
                    runtime=None,
                )
                return budget.wrap_tool_call(
                    request, lambda request: files.wrap_tool_call(request, never_read)
                )

            miss = read("backend/ledger.py", "first")
            self.assertEqual(miss.status, "error")
            self.assertEqual(
                miss.content,
                "File not found. Package exists at: backend/ledger/__init__.py",
            )
            retry = read("backend/ledger.py", "second")
            self.assertEqual(retry.status, "error")
            self.assertIn("Do not retry this exact path", retry.content)
            self.assertNotIn("make the planned edit", retry.content)
            self.assertEqual(
                read("backend/other.py", "third").content,
                "File not found. backend/other.py",
            )
            never_read.assert_not_called()
            self.assertEqual(
                grep.invoke({"query": "RECEIPT", "path": "backend"}),
                "backend/ledger/__init__.py:1:RECEIPT = True",
            )
            with mock.patch("deepagents.create_deep_agent") as create:
                coder.build_agent(directory, "", model=mock.Mock())
            read_tool = next(
                tool
                for middleware in create.call_args.kwargs["middleware"]
                for tool in getattr(middleware, "tools", ())
                if tool.name == "read_file"
            )
            self.assertIn("up to 200 lines", read_tool.description)

    def test_pipeline_history_preserves_current_read_contents(self):
        from backend.shared import model_router
        from langchain_core.messages import AIMessage, ToolMessage

        ai = AIMessage(
            content="", tool_calls=[{"name": "read_file", "args": {}, "id": "read"}]
        )
        read = ToolMessage(
            name="read_file",
            tool_call_id="read",
            content="@@ lines 1-100 of 100 @@\n" + "x" * 7000,
        )
        with mock.patch.object(model_router, "PIPELINE_HISTORY_CHARS", 9000):
            self.assertEqual(
                model_router.bounded_history([ai, read, ai, read]), [ai, read]
            )

    def test_all_evals_pass(self):
        import eval_pipeline

        results, ok = eval_pipeline.run_all()
        for item in results:
            self.assertTrue(item["passed"], item)
        self.assertTrue(ok)


class TestCliCommands(unittest.TestCase):
    def test_no_args_usage(self):
        from backend.shared import cli

        self.assertEqual(cli.main([]), 2)

    def test_unknown_command(self):
        from backend.shared import cli

        self.assertEqual(cli.main(["bogus"]), 2)

    def test_run_pipeline_missing_args(self):
        from backend.shared import cli

        self.assertEqual(cli.main(["run-pipeline"]), 2)
        self.assertEqual(
            cli.main(["run-pipeline", "--intent", "x", "--repo", "/tmp", "--bogus"]), 2
        )

    def test_run_pipeline_bad_issue(self):
        from backend.shared import cli

        self.assertEqual(
            cli.main(
                ["run-pipeline", "--intent", "x", "--repo", "/tmp", "--issue", "abc"]
            ),
            2,
        )


class TestSubmitArgv(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            mock.patch.object(
                pipeline_mod,
                "prepare_worktree_for_submit",
                return_value=pipeline_mod.PrepareResult(True),
            )
        )

    def test_failed_json_submit_keeps_findings_and_process_diagnostics(self):
        import json

        result = mock.Mock(
            returncode=1,
            stdout='{"status":"error","violations":["a.py"]}',
            stderr="permission denied",
        )
        pipe = pipeline_mod.Pipeline("/tmp", "intent")
        with mock.patch.object(pipeline_mod.subprocess, "run", return_value=result):
            ok, error = pipe.stage_submit("/tmp/wt", "title")
        self.assertFalse(ok)
        payload = json.loads(error)
        self.assertEqual(payload["violations"], ["a.py"])
        self.assertEqual(
            payload["_td_diagnostics"],
            {"exit_code": 1, "stderr": "permission denied"},
        )

    def test_failed_gate_json_reaches_coder_repair_findings(self):
        import json

        import coder

        scope = {"passed": False, "violations": ["outside.py"]}
        audit = {
            "passed": False,
            "ast_violations": [
                {"file": "a.py", "line": 9, "rule": "unsafe", "message": "fix this"}
            ],
        }
        results = [
            mock.Mock(returncode=1, stdout=json.dumps(payload), stderr="gate failed")
            for payload in (scope, audit)
        ]
        graph = coder.InitCoderGraph(
            repo="/tmp", issue_id=7, brief="Fix a.py", td_runner=pipeline_mod.run_td
        )
        with mock.patch.object(pipeline_mod.subprocess, "run", side_effect=results):
            gate = graph.run_gate("/tmp", ["a.py"], [])
        self.assertFalse(gate["passed"])
        diagnostics = {"exit_code": 1, "stderr": "gate failed"}
        self.assertEqual(gate["scope"], {**scope, "_td_diagnostics": diagnostics})
        self.assertEqual(gate["audit"], {**audit, "_td_diagnostics": diagnostics})
        self.assertIn("scope violation: outside.py", gate["errors"])
        self.assertIn("audit: a.py:9: unsafe: fix this", gate["errors"])

    def test_submit_uses_agent_submit_pr(self):
        import json as _json

        seen = []

        def fake_td(argv, cwd=None):
            seen.append(list(argv))
            return 0, _json.dumps(
                {"status": "success", "url": "https://example.invalid/pr/9"}
            )

        import pipeline as pipeline_mod

        pipe = pipeline_mod.Pipeline("/tmp", "intent", issue_id=7, td_run=fake_td)
        ok, url = pipe.stage_submit("/tmp/wt", "title", "body")
        self.assertTrue(ok)
        self.assertEqual(url, "https://example.invalid/pr/9")
        self.assertEqual(seen[0][:4], ["--json", "agent", "submit-pr", "--worktree"])
        self.assertEqual(seen[0].count("--json"), 1)
        self.assertIn("--issue", seen[0])
        self.assertIn("7", seen[0])

    def test_submit_surfaces_stderr_and_exit_code(self):
        result = mock.Mock(returncode=2, stdout="", stderr="No such option '--json'.")
        pipe = pipeline_mod.Pipeline("/tmp", "intent")
        with mock.patch.object(pipeline_mod.subprocess, "run", return_value=result):
            ok, error = pipe.stage_submit("/tmp/wt", "title")
        self.assertFalse(ok)
        self.assertIn("exited with code 2", error)
        self.assertIn("stderr: No such option '--json'.", error)
        self.assertNotIn("non-object", error)

    def test_submit_keeps_success_json_separate_from_stderr(self):
        result = mock.Mock(
            returncode=0,
            stdout='{"url": "https://example.invalid/pr/9"}',
            stderr="warning on stderr",
        )
        pipe = pipeline_mod.Pipeline("/tmp", "intent")
        with mock.patch.object(pipeline_mod.subprocess, "run", return_value=result):
            self.assertEqual(
                pipe.stage_submit("/tmp/wt", "title"),
                (True, "https://example.invalid/pr/9"),
            )

    def test_submit_preserves_both_failed_output_streams(self):
        result = mock.Mock(returncode=1, stdout="command failed", stderr="denied")
        pipe = pipeline_mod.Pipeline("/tmp", "intent")
        with mock.patch.object(pipeline_mod.subprocess, "run", return_value=result):
            ok, error = pipe.stage_submit("/tmp/wt", "title")
        self.assertFalse(ok)
        self.assertIn("stdout: command failed", error)
        self.assertIn("stderr: denied", error)

    def test_submit_empty_success_is_not_a_pr(self):
        pipe = pipeline_mod.Pipeline("/tmp", "intent", td_run=lambda *args: (0, ""))
        self.assertEqual(
            pipe.stage_submit("/tmp/wt", "title"), (False, "non-object output: ")
        )

    def test_submit_nonzero_empty_output_reports_exit_code(self):
        pipe = pipeline_mod.Pipeline("/tmp", "intent", td_run=lambda *args: (1, ""))
        self.assertEqual(
            pipe.stage_submit("/tmp/wt", "title"),
            (False, "td agent submit-pr exited with code 1"),
        )


class TestClaimAndReceiptGates(unittest.TestCase):
    def test_pipeline_refuses_execution_without_active_claim(self):
        with tempfile.TemporaryDirectory() as root:
            empty_canonical = Path(root, "empty-ledger.jsonl")
            empty_canonical.write_text("")
            pipe = ScriptedPipeline(
                [pipeline_mod.APPROVED],
                require_claim=True,
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {"CANONICAL_LEDGER_PATH": str(empty_canonical)},
                ),
                mock.patch.object(ledger, "LEDGER", str(empty_canonical)),
                mock.patch.object(history_ledger, "read", return_value=[]),
            ):
                result = pipe.run()
            self.assertEqual(result["status"], pipeline_mod.BLOCKED)
            self.assertIn("no active ledger claim found", result["detail"])

    def test_pipeline_proceeds_with_active_claim(self):
        with tempfile.TemporaryDirectory() as root:
            claimed_canonical = Path(root, "claimed-ledger.jsonl")
            pipe = ScriptedPipeline(
                [pipeline_mod.APPROVED],
                require_claim=True,
                submit_pr=False,
            )
            claimed_canonical.write_text(
                json.dumps({"kind": "claim", "thread_id": pipe.thread_id}) + "\n"
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {"CANONICAL_LEDGER_PATH": str(claimed_canonical)},
                ),
                mock.patch.object(ledger, "LEDGER", str(claimed_canonical)),
            ):
                result = pipe.run()
            self.assertEqual(result["status"], pipeline_mod.APPROVED)

    def test_receipt_gate_blocks_when_verification_command_missing(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.APPROVED],
            require_receipts=True,
            submit_pr=True,
        )
        with (
            mock.patch.object(
                pipe,
                "stage_submit",
                return_value=(True, "https://github.com/arii/remote-server/pull/101"),
            ),
            mock.patch(
                "pipeline._count_run_rows",
                return_value=1,
            ),
        ):
            result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.BLOCKED)
        self.assertIn("exit-0 verification command", result["detail"])

    def test_receipt_gate_blocks_when_pr_url_missing(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.APPROVED],
            require_receipts=True,
            submit_pr=True,
        )
        pipe.scripted_checks = [{"command": "pytest", "passed": True}]
        with (
            mock.patch.object(
                pipe,
                "stage_submit",
                return_value=(True, ""),
            ),
            mock.patch(
                "pipeline._count_run_rows",
                return_value=1,
            ),
        ):
            result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.BLOCKED)
        self.assertIn("PR URL", result["detail"])

    def test_receipt_gate_blocks_when_twt_cost_exceeds_cap(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.APPROVED],
            require_receipts=True,
            submit_pr=True,
        )
        pipe.scripted_checks = [{"command": "pytest", "passed": True}]
        with (
            mock.patch.dict(os.environ, {"NEBIUS_SPEND_CAP_USD": "5.0"}),
            mock.patch.object(
                pipe,
                "stage_submit",
                return_value=(True, "https://github.com/arii/remote-server/pull/102"),
            ),
            mock.patch(
                "pipeline._count_run_rows",
                return_value=1,
            ),
            mock.patch(
                "backend.shared.runs.total_metered_spend",
                return_value={"spent": 5.01, "unknown": 0},
            ),
        ):
            result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.BLOCKED)
        self.assertIn("reconciled TwT cost receipt within $5.00 cap", result["detail"])

    def test_receipt_gate_blocks_when_canonical_ledger_entry_missing(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.APPROVED],
            require_receipts=True,
            submit_pr=True,
        )
        pipe.scripted_checks = [{"command": "pytest", "passed": True}]
        with (
            mock.patch.object(
                pipe,
                "stage_submit",
                return_value=(True, "https://github.com/arii/remote-server/pull/103"),
            ),
            mock.patch(
                "pipeline._count_run_rows",
                return_value=0,
            ),
        ):
            result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.BLOCKED)
        self.assertIn("canonical ledger entry", result["detail"])

    def test_receipt_gate_approves_when_all_four_receipts_present(self):
        pipe = ScriptedPipeline(
            [pipeline_mod.APPROVED],
            require_receipts=True,
            submit_pr=True,
        )
        pipe.scripted_checks = [{"command": "pytest", "passed": True}]
        with (
            mock.patch.dict(os.environ, {"NEBIUS_SPEND_CAP_USD": "5.0"}),
            mock.patch.object(
                pipe,
                "stage_submit",
                return_value=(True, "https://github.com/arii/remote-server/pull/104"),
            ),
            mock.patch(
                "pipeline._count_run_rows",
                return_value=1,
            ),
            mock.patch(
                "backend.shared.runs.total_metered_spend",
                return_value={"spent": 1.50, "unknown": 0},
            ),
        ):
            result = pipe.run()
        self.assertEqual(result["status"], pipeline_mod.APPROVED)


class QueueWorkerGateEnv(unittest.TestCase):
    """Dispatched queue runs must enable the pipeline claim and receipt gates."""

    def load_runner(self):
        import importlib.util

        from backend.shared.cli import repo_root

        path = Path(repo_root()) / "scripts" / "queue_runner.py"
        spec = importlib.util.spec_from_file_location("queue_runner_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_worker_exports_claim_and_receipt_gates(self):
        runner = self.load_runner()
        seen = {}
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "job"
            directory.mkdir()
            runner.write_json(
                directory / "job.json",
                {
                    "attempt_id": "attempt-7",
                    "issue": {
                        "repo": "owner/repo",
                        "number": 7,
                        "title": "t",
                        "body": "",
                    },
                    "cap_usd": 0.5,
                    "checkout": str(root),
                    "environment": {},
                    "model_tier": "default",
                    "tier_reason": "default",
                },
            )
            cli = mock.Mock()
            original = os.getcwd()

            def capture(argv, *, task_id, attempt_id, prior_trace_ids):
                seen.update(
                    {
                        "claim": os.environ.get("PIPELINE_REQUIRE_CLAIM"),
                        "receipts": os.environ.get("PIPELINE_REQUIRE_RECEIPTS"),
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "prior_trace_ids": prior_trace_ids,
                    }
                )
                return 0

            cli.main.side_effect = capture
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(runner, "install_budget_guard"),
                mock.patch.object(runner, "refresh_spend", return_value=0.0),
                mock.patch.object(
                    runner,
                    "coverage",
                    return_value={"reconciled": True, "trace_ids": []},
                ),
                mock.patch.dict(sys.modules, {"pipeline": mock.MagicMock()}),
                mock.patch.object(
                    sys.modules["backend.shared"], "cli", cli, create=True
                ),
                mock.patch.object(
                    sys.modules["backend.shared"],
                    "runs",
                    mock.MagicMock(),
                    create=True,
                ),
                mock.patch.object(
                    sys.modules["backend.shared"],
                    "task_router",
                    mock.MagicMock(),
                    create=True,
                ),
            ):
                try:
                    runner.worker(directory)
                finally:
                    os.chdir(original)
        self.assertEqual(
            seen,
            {
                "claim": "1",
                "receipts": "1",
                "task_id": "owner/repo#7",
                "attempt_id": "attempt-7",
                "prior_trace_ids": [],
            },
            f"worker env gates missing: {seen}",
        )


class TestRealTdSmoke(unittest.TestCase):
    @unittest.skipUnless(shutil.which("td"), "no td on PATH")
    def test_td_worktree_help(self):
        code, out = pipeline_mod.run_td(["worktree", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("worktree", out.lower())


if __name__ == "__main__":
    unittest.main()
