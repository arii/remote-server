"""Exercise queue recovery through TwT HTTP requests and the receipt journal."""

import asyncio
from decimal import Decimal
import json
import tempfile
import unittest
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
    {"id": "groq/qwen", "free": True},
    {"id": "nebius/nano", "free": False, "input_price": 0.01, "output_price": 0.02},
]
ATTEMPTS = [
    {"provider": "google", "model": GEMMA, "reason": "Retry-After cooldown"},
    {"provider": "nebius", "model": "nano", "http_status": 200},
]
TRANSPORT_ATTEMPTS = [
    {"provider": "groq", "model": "qwen", "http_status": 429},
    {"provider": "google", "model": GEMMA, "called": True, "reason": "timeout"},
    {"provider": "nebius", "model": "nano", "http_status": 200},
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


class QueueModel(model_router._BoundedHistory, GatewayModel):
    pass


class QueueCooldownTest(unittest.TestCase):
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
        self.scope = twt_receipts.ReceiptRun("queue-cooldown", URL)
        token = twt_receipts.current.set(self.scope)
        self.addCleanup(twt_receipts.current.reset, token)
        self.dispatched = []
        self.responses = [self.exhausted(ATTEMPTS), (200, {"choices": []})]
        self.spend_checks = []
        self.sleep = self.enterContext(mock.patch.object(queue_runner.time, "sleep"))
        self.client = self.enterContext(
            httpx.Client(
                transport=httpx.MockTransport(self.gateway),
                event_hooks={"request": [twt_receipts.capture]},
            )
        )
        require = twt_provenance.require_gateway_feature
        self.enterContext(
            mock.patch.object(
                twt_provenance,
                "require_gateway_feature",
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

    @classmethod
    def free_replay_timeout(cls):
        ceiling = "request cost ceiling: worst case $0.01 exceeds $0.00"
        return cls.exhausted(
            [
                {
                    "provider": "google",
                    "model": GEMMA,
                    "called": True,
                    "reason": "timeout",
                },
                {
                    "provider": "nebius",
                    "model": "nano",
                    "called": False,
                    "reason": ceiling,
                },
            ],
            f"google ({GEMMA}): timeout; nebius (nano): {ceiling}",
        )

    def gateway(self, request):
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"features": ["request_cost_ceiling"], "data": CATALOG}
            )
        self.dispatched.append(
            (
                request.headers["x-trace-id"],
                request.headers["x-max-cost-usd"],
                json.loads(request.content)["model"],
            )
        )
        status, payload = self.responses.pop(0)
        return httpx.Response(status, json=payload)

    def run_model(self):
        model = QueueModel()
        model.client = self.client
        return model._generate([])

    async def run_model_async(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(self.gateway),
            event_hooks={"request": [twt_receipts.acapture]},
        ) as client:
            model = QueueModel()
            model.client = client
            return await model._agenerate([])

    def assert_free_replay(self, count=1):
        traces = [trace for trace, _, _ in self.dispatched]
        self.assertEqual(
            [(Decimal(cap), model) for _, cap, model in self.dispatched],
            [(1, "route:strong")] + [(0, "route:strong")] * count,
        )
        self.assertEqual(len(set(traces)), 1 + count)
        for n in range(1, count + 1):
            self.assertIn(set(traces[:n]), self.spend_checks)
        self.assertEqual(
            [
                json.loads(line)["trace_id"]
                for line in self.scope.path.read_text().splitlines()
            ],
            traces,
        )

    def test_cooldown_replays_only_the_failed_turn_at_zero_cost(self):
        self.run_model()
        self.sleep.assert_called_once_with(60)
        self.assert_free_replay()

    def test_timeout_replays_at_zero_cost_after_transport_cooldown(self):
        self.responses[0] = self.exhausted(TRANSPORT_ATTEMPTS)
        self.run_model()
        self.sleep.assert_called_once_with(300)
        self.assert_free_replay()

    def test_existing_transport_cooldown_is_retryable(self):
        self.responses[0] = self.exhausted(
            [
                {
                    "provider": "google",
                    "model": GEMMA,
                    "called": False,
                    "reason": "transport failure cooldown",
                },
            ]
        )
        self.run_model()
        self.sleep.assert_called_once_with(300)
        self.assert_free_replay()

    def test_async_cooldown_uses_the_same_budget_and_fresh_trace(self):
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        sleep.assert_awaited_once_with(60)
        self.assert_free_replay()

    def test_async_timeout_replay_uses_transport_cooldown(self):
        self.responses[0] = self.exhausted(TRANSPORT_ATTEMPTS)
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        sleep.assert_awaited_once_with(300)
        self.assert_free_replay()

    def test_rate_limit_replay_can_recover_a_transport_timeout(self):
        self.responses.insert(1, self.free_replay_timeout())
        self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_free_replay(count=2)

    def test_async_rate_limit_replay_can_recover_a_transport_timeout(self):
        self.responses.insert(1, self.free_replay_timeout())
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        self.assertEqual(sleep.await_args_list, [mock.call(60), mock.call(300)])
        self.assert_free_replay(count=2)

    def test_transport_replay_is_the_final_attempt(self):
        self.responses[1:] = [self.free_replay_timeout(), self.free_replay_timeout()]
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_free_replay(count=2)

    def test_initial_transport_recovery_cannot_restart_at_rate_limit(self):
        self.responses[:] = [
            self.exhausted(TRANSPORT_ATTEMPTS),
            self.exhausted(ATTEMPTS),
        ]
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.sleep.assert_called_once_with(300)
        self.assert_free_replay()

    def test_stop_during_second_recovery_refuses_dispatch(self):
        self.responses.insert(1, self.free_replay_timeout())
        self.sleep.side_effect = lambda seconds: (
            self.stop.touch() if seconds == 300 else None
        )
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_free_replay()

    def test_no_replay_if_only_paid_provider_is_cooling_down(self):
        self.responses[0] = self.exhausted(
            [{"provider": "nebius", "model": "nano", "http_status": 429}]
        )
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)
        self.sleep.assert_not_called()

    def test_no_replay_for_paid_timeout_or_unattempted_timeout(self):
        self.responses[0] = self.exhausted(
            [
                {
                    "provider": "nebius",
                    "model": "nano",
                    "called": True,
                    "reason": "timeout",
                },
                {
                    "provider": "google",
                    "model": GEMMA,
                    "called": False,
                    "reason": "timeout",
                },
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)
        self.sleep.assert_not_called()

    def test_stop_during_wait_refuses_dispatch(self):
        self.sleep.side_effect = lambda _: self.stop.touch()
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)

    def test_stop_during_transport_cooldown_refuses_dispatch(self):
        self.responses[0] = self.exhausted(TRANSPORT_ATTEMPTS)
        self.sleep.side_effect = lambda _: self.stop.touch()
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(len(self.dispatched), 1)

    def test_second_exhaustion_does_not_replay_again(self):
        self.responses[1] = self.exhausted(ATTEMPTS)
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.sleep.assert_called_once_with(60)
        self.assert_free_replay()

    def test_replay_ceiling_refusal_preserves_original_error(self):
        self.responses[1] = (402, {"error": {"message": "request cost ceiling"}})
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.assert_free_replay()
