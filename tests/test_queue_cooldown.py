"""Queue budget guard: ceiling without phases, fail fast on gateway errors.

The gateway price-ranks every eligible model under the per-call headroom
ceiling; the queue sends no phase and performs no replays. Retries,
cooldowns and provider failover live in the gateway, which already fans
each request out. These tests pin the client side of that contract:
one dispatch per model call, ceiling header set, no phase header,
BudgetStop on cap/ceiling/STOP, fail-fast on gateway exhaustion.
"""

import asyncio
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

from backend.shared import ledger, model_router, twt_provenance, twt_receipts
from scripts import queue_runner

URL = "http://twt/v1"
GEMMA = "gemma-4-26b-a4b-it"
CATALOG = [
    {"id": f"google/{GEMMA}", "free": False, "input_price": 0, "output_price": 0},
    {"id": "groq/qwen", "free": True, "input_price": 0, "output_price": 0},
    {"id": "nebius/nano", "free": False, "input_price": 0.01, "output_price": 0.02},
]
ATTEMPTS = [
    {"provider": "google", "model": GEMMA, "reason": "Retry-After cooldown"},
]


class GatewayModel:
    openai_api_base = URL
    model_name = "route:strong"

    @staticmethod
    def unwrap(response):
        if response.is_error:
            error = RuntimeError(response.json()["error"]["message"])
            error.status_code = response.status_code
            error.body = response.json()["error"]
            raise error
        return SimpleNamespace(generations=[])

    def _generate(self, messages):
        return self.unwrap(
            self.client.post(URL + "/chat/completions", json={"model": self.model_name})
        )

    async def _agenerate(self, messages):
        return self.unwrap(
            await self.client.post(
                URL + "/chat/completions", json={"model": self.model_name}
            )
        )


class DefaultGatewayModel(GatewayModel):
    model_name = "route:default"


class QueueModel(model_router._BoundedHistory, GatewayModel):
    pass


class DefaultQueueModel(model_router._BoundedHistory, DefaultGatewayModel):
    pass


class QueueRetryPolicyTest(unittest.TestCase):
    def test_supervisor_applies_retry_guard_to_records_without_attempt_id(self):
        issue = {"repo": "owner/repo", "number": 7}
        key = "owner/repo#7"
        job = {"issue": issue}
        summary = {"exit_code": 1, "result": {"status": "BLOCKED_DETERMINISTIC"}}
        inputs = {"body_hash": "current", "head": "abc", "environment": {}}
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            directory = root / "owner_repo-7"
            directory.mkdir()
            config_path = root / "config.json"
            for file, payload in (
                (directory / "job.json", job),
                (directory / "summary.json", summary),
                (root / "issues.json", [issue]),
                (root / "status.json", {"completed": [], "retry": key}),
                (
                    config_path,
                    {
                        "state_dir": path,
                        "runtime_state_dir": path,
                        "pipeline_checkout": path,
                        "issues_file": str(root / "issues.json"),
                        "repo_paths": {"owner/repo": path},
                    },
                ),
            ):
                file.write_text(json.dumps(payload))
            with (
                mock.patch.object(queue_runner, "QueueLedger") as queue_ledger,
                mock.patch.object(queue_runner, "prune_landed_worktrees"),
                mock.patch.object(queue_runner.signal, "signal"),
                mock.patch.object(
                    queue_runner.subprocess,
                    "check_output",
                    return_value=json.dumps({"state": "open", "labels": ["ready"]}),
                ),
                mock.patch.object(queue_runner, "retry_input", return_value=inputs),
                mock.patch.object(
                    queue_runner,
                    "queue_retry_count",
                    wraps=queue_runner.queue_retry_count,
                ) as guard,
            ):
                queue_ledger.return_value.claimed_elsewhere.return_value = (
                    "held elsewhere"
                )
                self.assertEqual(queue_runner.supervise(config_path, only_issue=key), 0)
                guard.assert_called_once_with(job, summary, inputs)
                queue_ledger.return_value.claimed_elsewhere.assert_called_once_with(key)

    def test_retry_environment_probes_worker_pipeline_and_running_images(self):
        config = {
            "runtime_command": ["docker", "exec", "-i", "worker"],
            "worker_python": "/venv/bin/python",
            "pipeline_checkout": "/srv/remote-server",
            "worker_container": "worker",
            "twt_container": "gateway",
        }
        with mock.patch.object(
            queue_runner.subprocess,
            "check_output",
            side_effect=[
                '{"td_pin":"td-sha","rg_version":"ripgrep 13.0.0"}',
                "pipeline-sha\n",
                '["sha256:worker", ""]',
                '["sha256:gateway", "twt-sha"]',
            ],
        ) as command:
            self.assertEqual(
                queue_runner.retry_environment(config),
                {
                    "td_pin": "td-sha",
                    "rg_version": "ripgrep 13.0.0",
                    "pipeline_revision": "pipeline-sha",
                    "worker_image": "sha256:worker",
                    "twt_image": "sha256:gateway",
                    "twt_revision": "twt-sha",
                },
            )
        worker, pipeline, image, gateway = [
            call.args[0] for call in command.call_args_list
        ]
        self.assertEqual(worker[:5], [*config["runtime_command"], "/venv/bin/python"])
        self.assertEqual(
            pipeline,
            [
                *config["runtime_command"],
                "git",
                "-C",
                "/srv/remote-server",
                "rev-parse",
                "HEAD",
            ],
        )
        self.assertEqual((image[-1], gateway[-1]), ("worker", "gateway"))

    def test_environment_change_allows_one_fresh_attempt(self):
        environment = {
            "worker_image": "old-worker",
            "td_pin": "old-td",
            "twt_image": "old-gateway",
            "twt_revision": "old-twt",
            "rg_version": None,
            "pipeline_revision": "old-pipeline",
        }
        inputs = {"body_hash": "original", "head": "abc", "environment": environment}
        job = {"retry_input": inputs}
        cause = "No such file or directory: 'rg'"
        summary = {"result": {"status": "BLOCKED_DETERMINISTIC", "detail": cause}}
        for key in environment:
            with self.subTest(key=key):
                changed = {
                    **inputs,
                    "environment": {**environment, key: "new"},
                }
                self.assertEqual(
                    queue_runner.queue_retry_count(job, summary, changed), 0
                )
                with self.assertRaisesRegex(queue_runner.SafetyStop, cause):
                    queue_runner.queue_retry_count(
                        {"retry_input": changed}, summary, changed
                    )

    def test_missing_environment_allows_one_fresh_attempt(self):
        previous = {"body_hash": "original", "head": "abc"}
        inputs = {**previous, "environment": {"rg_version": "ripgrep 13.0.0"}}
        cause = "No such file or directory: 'rg'"
        summary = {"result": {"status": "BLOCKED_DETERMINISTIC", "detail": cause}}
        for job in ({}, {"retry_input": previous}):
            with self.subTest(job=job):
                self.assertEqual(
                    queue_runner.queue_retry_count(job, summary, inputs), 0
                )
        with self.assertRaisesRegex(queue_runner.SafetyStop, cause):
            queue_runner.queue_retry_count({"retry_input": inputs}, summary, inputs)

    def test_unchanged_terminal_failure_is_parked(self):
        inputs = {"body_hash": "original", "head": "abc", "environment": {}}
        job = {"retry_input": inputs}
        for detail in (
            "missing planned verification file: tests/test_old.py",
            "coder model-call budget exhausted after 40 calls",
            "gateway tier exhausted: upstream HTTP 403 payment required",
        ):
            with self.subTest(detail=detail):
                summary = {"result": {"status": "LIMITED", "detail": detail}}
                with self.assertRaisesRegex(queue_runner.SafetyStop, detail):
                    queue_runner.queue_retry_count(job, summary, inputs)
                self.assertEqual(
                    queue_runner.queue_retry_count(
                        job, summary, {**inputs, "head": "def"}
                    ),
                    0,
                )

    def test_transient_failure_can_be_retried_exactly_once(self):
        inputs = {"body_hash": "original", "head": "abc", "environment": {}}
        job = {"retry_input": inputs}
        summary = {"result": {"status": "LIMITED", "detail": "upstream HTTP 429"}}
        count = queue_runner.queue_retry_count(job, summary, inputs)
        self.assertEqual(count, 1)
        job["transient_retries"] = count
        with self.assertRaisesRegex(queue_runner.SafetyStop, "HTTP 429"):
            queue_runner.queue_retry_count(job, summary, inputs)
        summary["result"]["detail"] = (
            "pipeline error: queue stop requested before dispatch"
        )
        self.assertEqual(queue_runner.queue_retry_count(job, summary, inputs), 1)


class QueueGuardTest(unittest.TestCase):
    model_class = QueueModel

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stop = root / "STOP"
        self.enterContext(mock.patch.object(ledger, "state_dir", return_value=root))
        self.enterContext(mock.patch.object(twt_receipts, "ceiling_required", False))
        self.enterContext(
            mock.patch.multiple(
                model_router._BoundedHistory,
                _generate=model_router._BoundedHistory._generate,
                _agenerate=model_router._BoundedHistory._agenerate,
            )
        )
        self.enterContext(
            mock.patch.object(model_router, "_remote_spec", model_router._remote_spec)
        )
        self.scope = twt_receipts.ReceiptRun("queue-guard", URL)
        token = twt_receipts.current.set(self.scope)
        self.addCleanup(twt_receipts.current.reset, token)
        self.dispatched = []
        self.responses = [(200, {"choices": []})]
        self.spend_checks = []
        self.features = ["request_cost_ceiling", "queue_routing_phases"]
        self.sleep = self.enterContext(mock.patch.object(queue_runner.time, "sleep"))
        self.client = self.enterContext(
            httpx.Client(
                transport=httpx.MockTransport(self.gateway),
                event_hooks={"request": [twt_receipts.capture]},
            )
        )
        require = twt_provenance.require_gateway_features
        self.enterContext(
            mock.patch.object(
                twt_provenance,
                "require_gateway_features",
                side_effect=lambda *args: require(*args, client=self.client),
            )
        )
        self.enterContext(
            mock.patch.object(queue_runner, "refresh_spend", side_effect=self.spend)
        )
        queue_runner.install_budget_guard(1.0, root / "issue", [])

    def spend(self, scope):
        self.spend_checks.append(set(scope.ids))
        return 0.2 if scope.ids else 0.0

    @staticmethod
    def exhausted(attempts, detail=""):
        return 502, {
            "error": {
                "type": "no_provider_available",
                "message": f"No provider available. {detail}",
                "attempts": attempts,
            }
        }

    @staticmethod
    def ceiling_refused():
        return 502, {
            "error": {
                "type": "no_provider_available",
                "message": "request cost ceiling: paid attempt cost cannot be bounded",
                "attempts": [],
            }
        }

    def gateway(self, request):
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"features": self.features, "data": CATALOG}
            )
        self.dispatched.append(
            (
                request.headers["x-trace-id"],
                request.headers["x-max-cost-usd"],
                json.loads(request.content)["model"],
                request.headers.get("x-twt-queue-phase"),
            )
        )
        status, payload = self.responses.pop(0)
        return httpx.Response(status, json=payload)

    def run_model(self):
        model = self.model_class()
        model.client = self.client
        return model._generate([])

    async def run_model_async(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(self.gateway),
            event_hooks={"request": [twt_receipts.acapture]},
        ) as client:
            model = self.model_class()
            model.client = client
            return await model._agenerate([])

    def assert_single_dispatch(self, phase=None, cap="1", model="route:strong"):
        self.assertEqual(len(self.dispatched), 1)
        trace, dispatched_cap, dispatched_model, dispatched_phase = self.dispatched[0]
        self.assertEqual(Decimal(dispatched_cap), Decimal(cap))
        self.assertEqual(dispatched_model, model)
        self.assertEqual(dispatched_phase, phase)
        self.assertEqual(
            [trace],
            [
                json.loads(line)["trace_id"]
                for line in self.scope.path.read_text().splitlines()
            ],
        )

    def test_dispatch_sends_ceiling_without_phase(self):
        self.run_model()
        self.assert_single_dispatch()
        self.sleep.assert_not_called()

    def test_default_route_also_sends_no_phase(self):
        self.model_class = DefaultQueueModel
        self.run_model()
        self.assert_single_dispatch(model="route:default")

    def test_gateway_exhaustion_fails_fast_without_replay(self):
        self.responses.insert(0, self.exhausted(ATTEMPTS))
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)
        self.sleep.assert_not_called()

    def test_async_gateway_exhaustion_fails_fast(self):
        self.responses.insert(0, self.exhausted(ATTEMPTS))
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            asyncio.run(self.run_model_async())
        self.assertEqual(len(self.dispatched), 1)

    def test_ceiling_refusal_becomes_budget_stop(self):
        self.responses.insert(0, self.ceiling_refused())
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)
        self.sleep.assert_not_called()

    def test_no_headroom_stops_before_dispatch(self):
        queue_runner.refresh_spend.side_effect = lambda scope: 1.0
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(self.dispatched, [])

    def test_stop_file_stops_before_dispatch(self):
        self.stop.touch()
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(self.dispatched, [])

    def test_missing_gateway_feature_fails_fast(self):
        self.features.remove("request_cost_ceiling")
        with self.assertRaisesRegex(queue_runner.SafetyStop, "request_cost_ceiling"):
            self.run_model()
        self.assertEqual(self.dispatched, [])

    def test_unstructured_error_does_not_authorize_paid(self):
        self.responses.insert(
            0, (502, {"error": {"message": "not a routing exhaustion"}})
        )
        with self.assertRaisesRegex(RuntimeError, "not a routing exhaustion"):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)


if __name__ == "__main__":
    unittest.main()
