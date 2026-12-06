"""Sorry-sentinel zero rows quote $0; real-model zeros stay unknown.

#1159/#1870: harness routing labels ("unknown", "unknown:model",
"default", "route:default", "route:strong") with an explicit all-zero
token triple
prove no model call happened — they must not fail-close the spend
gate (#1870 halted the queue on a zero-token slop-review row).
#1121: bare real-model labels with zeros stay fail-closed, since
usage may have been lost in a crash.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

from backend.shared import ledger
from backend.shared.cli import repo_root

_SCRIPT = os.path.join(repo_root(), "backend", "shared", "runs.py")
_spec = importlib.util.spec_from_file_location("runs_under_test", _SCRIPT)
runs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runs)


def row(model="unknown", provider=None, usage=None):
    return {
        "model": model,
        "provider": provider,
        "usage": usage
        if usage is not None
        else {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }


class SorrySentinels(unittest.TestCase):
    def test_unknown_sentinel_explicit_zeros(self):
        self.assertEqual(runs._row_cost(row("unknown")), (0.0, False))

    def test_default_route_sentinel_explicit_zeros(self):
        # The exact #1870 tripper: slop-review turn, never dispatched.
        self.assertEqual(runs._row_cost(row("default", "twt")), (0.0, False))

    def test_route_default_sentinel_explicit_zeros(self):
        self.assertEqual(runs._row_cost(row("route:default", "twt")), (0.0, False))

    def test_route_strong_sentinel_explicit_zeros(self):
        # The #1814 tripper: gateway-refused verify-fix turn, never executed.
        self.assertEqual(runs._row_cost(row("route:strong", "twt")), (0.0, False))

    def test_route_strong_with_tokens_stays_unknown(self):
        cost, metered = runs._row_cost(
            row("route:strong", "twt", {"input_tokens": 10, "output_tokens": 0})
        )
        self.assertTrue(metered)
        self.assertIsNone(cost)

    def test_sentinel_partial_usage_stays_unknown(self):
        cost, metered = runs._row_cost(row("default", "twt", {"input_tokens": 5}))
        self.assertTrue(metered)
        self.assertIsNone(cost)


class RealModelsStayFailClosed(unittest.TestCase):
    def test_real_model_explicit_zeros_stays_unknown(self):
        # #1121: zero usage on a real model may mean lost usage.
        cost, metered = runs._row_cost(
            row(
                "google/gemini-3.1-flash-lite",
                "google",
                {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            )
        )
        self.assertTrue(metered)
        self.assertIsNone(cost)

    def test_real_model_missing_usage_stays_unknown(self):
        cost, metered = runs._row_cost(row("google/gemini-3.1-flash-lite"))
        self.assertTrue(metered)
        self.assertIsNone(cost)


class MeteredTotals(unittest.TestCase):
    def test_zero_token_sentinels_do_not_count_unknown(self):
        lines = [
            row("default", "twt"),
            {
                "model": "Qwen/Qwen3-235B-A22B-Instruct-2507",
                "provider": "nebius",
                "usage": {"input_tokens": 100000, "output_tokens": 50000},
            },
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as handle:
            for entry in lines:
                handle.write(json.dumps(entry) + "\n")
            path = handle.name
        try:
            self.assertEqual(
                runs.total_metered_spend(path),
                {"spent": 0.05, "unknown": 0},
            )
        finally:
            os.unlink(path)


class PrefixedOpenRouterUsageMissing(unittest.TestCase):
    """#1960: prefixed free OpenRouter labels keep $0 when usage_missing is True."""

    def _record(self, model, provider=None, extra_env=None):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = os.path.join(tmp, "ledger.jsonl")
            env = {
                "EVAL_LEDGER": ledger_path,
                "DEEP_AGENT_STATE_DIR": tmp,
            }
            if extra_env:
                env.update(extra_env)
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("DEEP_AGENT_QUEUE_OWNER", None)
                if not extra_env or "METERED_RATE_IN_PER_1M" not in extra_env:
                    os.environ.pop("METERED_RATE_IN_PER_1M", None)
                    os.environ.pop("METERED_RATE_OUT_PER_1M", None)
                entry = ledger.record(
                    "deep_chat.py",
                    model,
                    "prod-thread-1960",
                    [],
                    100.0,
                    extra={"usage_missing": True},
                    usage={},
                    provider=provider,
                )
                spend = runs.total_metered_spend(ledger_path)
            return entry, spend

    def test_prefixed_openrouter_free_router_keeps_zero_cost(self):
        for provider in (None, "openrouter"):
            with self.subTest(provider=provider):
                entry, spend = self._record(
                    "openrouter:openrouter/free", provider=provider
                )
                self.assertEqual(entry["provider"], "openrouter")
                self.assertEqual(entry["cost_usd"], 0.0)
                self.assertTrue(entry["metered"])
                self.assertEqual(spend, {"spent": 0.0, "unknown": 0})

    def test_unprefixed_openrouter_free_router_with_provider_keeps_zero_cost(self):
        entry, spend = self._record("openrouter/free", provider="openrouter")
        self.assertEqual(entry["provider"], "openrouter")
        self.assertEqual(entry["cost_usd"], 0.0)
        self.assertTrue(entry["metered"])
        self.assertEqual(spend, {"spent": 0.0, "unknown": 0})

    def test_prefixed_openrouter_free_variant_keeps_zero_cost(self):
        entry, spend = self._record(
            "openrouter:meta-llama/llama-3.3-70b-instruct:free",
            provider="openrouter",
        )
        self.assertEqual(entry["provider"], "openrouter")
        self.assertEqual(entry["cost_usd"], 0.0)
        self.assertTrue(entry["metered"])
        self.assertEqual(spend, {"spent": 0.0, "unknown": 0})

    def test_paid_nebius_usage_missing_still_fails_closed(self):
        for model, provider in (
            ("nebius:zai-org/GLM-5.3-Flash", None),
            ("zai-org/GLM-5.3-Flash", "nebius"),
        ):
            with self.subTest(model=model, provider=provider):
                entry, spend = self._record(model, provider=provider)
                self.assertIsNone(entry["cost_usd"])
                self.assertTrue(entry["metered"])
                self.assertEqual(spend["unknown"], 1)

    def test_paid_openrouter_usage_missing_still_fails_closed(self):
        for extra_env in (
            None,
            {"METERED_RATE_IN_PER_1M": "3.0", "METERED_RATE_OUT_PER_1M": "15.0"},
        ):
            with self.subTest(extra_env=extra_env):
                entry, spend = self._record(
                    "openrouter:anthropic/claude-3.5-sonnet",
                    extra_env=extra_env,
                )
                self.assertIsNone(entry["cost_usd"])
                self.assertTrue(entry["metered"])
                self.assertEqual(spend["unknown"], 1)


if __name__ == "__main__":
    unittest.main()
