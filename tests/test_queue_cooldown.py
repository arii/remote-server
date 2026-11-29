"""Exercise queue recovery through TwT HTTP requests and the receipt journal."""

import asyncio
import contextlib
import io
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
TRANSPORT_ATTEMPTS = [
    {"provider": "groq", "model": "qwen", "http_status": 429},
    {"provider": "google", "model": GEMMA, "called": True, "reason": "timeout"},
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

    @classmethod
    def free_replay_timeout(cls):
        return cls.exhausted(
            [
                {
                    "provider": "google",
                    "model": GEMMA,
                    "called": True,
                    "reason": "timeout",
                },
            ],
            f"google ({GEMMA}): timeout",
        )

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

    def assert_attempts(self, free=2, paid=False):
        traces = [trace for trace, *_ in self.dispatched]
        self.assertEqual(
            [(Decimal(cap), model, phase) for _, cap, model, phase in self.dispatched],
            [(0, "route:strong", "free")] * free
            + (
                [
                    (Decimal("0.8"), "route:strong", "google"),
                    (Decimal("0.8"), "route:strong", "nebius"),
                ]
                if paid
                else []
            ),
        )
        self.assertEqual(len(set(traces)), free + (2 if paid else 0))
        for n in range(1, len(traces)):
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
        self.assert_attempts()

    def test_timeout_replays_at_zero_cost_after_transport_cooldown(self):
        self.responses[0] = self.exhausted(TRANSPORT_ATTEMPTS)
        self.run_model()
        self.sleep.assert_called_once_with(300)
        self.assert_attempts()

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
        self.assert_attempts()

    def test_async_cooldown_uses_the_same_budget_and_fresh_trace(self):
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        sleep.assert_awaited_once_with(60)
        self.assert_attempts()

    def test_async_timeout_replay_uses_transport_cooldown(self):
        self.responses[0] = self.exhausted(TRANSPORT_ATTEMPTS)
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        sleep.assert_awaited_once_with(300)
        self.assert_attempts()

    def test_rate_limit_replay_can_recover_a_transport_timeout(self):
        self.responses.insert(1, self.free_replay_timeout())
        self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_attempts(free=3)

    def test_async_rate_limit_replay_can_recover_a_transport_timeout(self):
        self.responses.insert(1, self.free_replay_timeout())
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        self.assertEqual(sleep.await_args_list, [mock.call(60), mock.call(300)])
        self.assert_attempts(free=3)

    def test_transport_replay_exhaustion_enters_paid_phase_once(self):
        self.responses[1:1] = [
            self.free_replay_timeout(),
            self.free_replay_timeout(),
            self.exhausted([]),
        ]
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_attempts(free=3, paid=True)
        self.assertIn(
            f"TWT_PAID_FALLBACK google reason=free_replays_exhausted free_trace={self.dispatched[2][0]}",
            log.getvalue(),
        )
        self.assertIn(
            "TWT_PAID_FALLBACK nebius reason=google_paid_exhausted",
            log.getvalue(),
        )

    def test_async_transport_replay_exhaustion_enters_paid_phase_once(self):
        self.responses[1:1] = [
            self.free_replay_timeout(),
            self.free_replay_timeout(),
            self.exhausted([]),
        ]
        with mock.patch.object(
            queue_runner.asyncio, "sleep", new_callable=mock.AsyncMock
        ) as sleep:
            asyncio.run(self.run_model_async())
        self.assertEqual(sleep.await_args_list, [mock.call(60), mock.call(300)])
        self.assert_attempts(free=3, paid=True)

    def test_initial_transport_recovery_cannot_restart_at_rate_limit(self):
        self.responses[:1] = [
            self.exhausted(TRANSPORT_ATTEMPTS),
            self.exhausted(ATTEMPTS),
            self.exhausted([]),
        ]
        self.run_model()
        self.sleep.assert_called_once_with(300)
        self.assert_attempts(paid=True)

    def test_stop_during_second_recovery_refuses_dispatch(self):
        self.responses.insert(1, self.free_replay_timeout())
        self.sleep.side_effect = lambda seconds: (
            self.stop.touch() if seconds == 300 else None
        )
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assertEqual(self.sleep.call_args_list, [mock.call(60), mock.call(300)])
        self.assert_attempts()

    def test_no_replay_after_paid_phase_fails(self):
        self.responses[:] = [
            self.exhausted([]),
            self.exhausted(
                [{"provider": "google", "model": "flash", "http_status": 429}]
            ),
            self.exhausted(
                [{"provider": "nebius", "model": "nano", "http_status": 429}]
            ),
        ]
        with self.assertRaisesRegex(RuntimeError, "No provider available"):
            self.run_model()
        self.assert_attempts(free=1, paid=True)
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
        self.responses[1:] = [self.exhausted([]), (200, {"choices": []})]
        self.run_model()
        self.assert_attempts(free=1, paid=True)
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

    def test_second_rate_limit_advances_to_paid_without_repeating_wait(self):
        self.responses.insert(1, self.exhausted(ATTEMPTS))
        self.responses.insert(2, self.exhausted([]))
        self.run_model()
        self.sleep.assert_called_once_with(60)
        self.assert_attempts(paid=True)

    def test_unstructured_error_does_not_authorize_paid(self):
        self.responses[1] = (502, {"error": {"message": "not a routing exhaustion"}})
        with self.assertRaisesRegex(RuntimeError, "not a routing exhaustion"):
            self.run_model()
        self.assert_attempts()

    def test_feature_missing_stops_before_dispatch(self):
        self.features.remove("queue_routing_phases")
        with self.assertRaisesRegex(queue_runner.SafetyStop, "queue_routing_phases"):
            self.run_model()
        self.assertEqual(self.dispatched, [])

    def test_paid_phase_has_no_dispatch_after_reconciliation_hits_cap(self):
        self.responses[0] = self.exhausted([])
        queue_runner.refresh_spend.side_effect = lambda scope: 1.0 if scope.ids else 0.0
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assert_attempts(free=1)

    def test_stop_after_free_exhaustion_prevents_paid_phase(self):
        self.responses[0] = self.exhausted([])

        def stop_after_receipt(scope):
            if scope.ids:
                self.stop.touch()
            return self.spend(scope)

        queue_runner.refresh_spend.side_effect = stop_after_receipt
        with self.assertRaises(queue_runner.BudgetStop):
            self.run_model()
        self.assert_attempts(free=1)
