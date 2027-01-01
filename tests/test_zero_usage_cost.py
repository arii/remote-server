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

from backend.agents import deep_chat
from backend.shared import ledger
from backend.shared import model_registry
from backend.shared import model_router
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
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            registry_path = os.path.join(tmp, "registry.sqlite3")
            with mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": registry_path}):
                model_registry.add_model("nebius", "Qwen/Qwen3-235B-A22B-Instruct-2507")
                model_registry.set_price(
                    "Qwen/Qwen3-235B-A22B-Instruct-2507", 0.20, 0.60
                )
                with open(path, "w", encoding="utf-8") as handle:
                    for entry in lines:
                        handle.write(json.dumps(entry) + "\n")
                self.assertEqual(
                    runs.total_metered_spend(path),
                    {"spent": 0.05, "unknown": 0},
                )


class PrefixedOpenRouterUsageMissing(unittest.TestCase):
    """Registry free/paid rows control labels when usage_missing is True."""

    def _record(self, model, provider=None, extra_env=None, registry_models=()):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = os.path.join(tmp, "ledger.jsonl")
            registry_path = os.path.join(tmp, "registry.sqlite3")
            env = {
                "EVAL_LEDGER": ledger_path,
                "DEEP_AGENT_STATE_DIR": tmp,
                "MODEL_REGISTRY_DB": registry_path,
            }
            if extra_env:
                env.update(extra_env)
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("DEEP_AGENT_QUEUE_OWNER", None)
                if not extra_env or "METERED_RATE_IN_PER_1M" not in extra_env:
                    os.environ.pop("METERED_RATE_IN_PER_1M", None)
                    os.environ.pop("METERED_RATE_OUT_PER_1M", None)
                for registry_provider, identifier, free, rate in registry_models:
                    model_registry.add_model(
                        registry_provider, identifier, is_free=free
                    )
                    if rate is not None:
                        model_registry.set_price(identifier, *rate)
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
                    "openrouter:openrouter/free",
                    provider=provider,
                    registry_models=(("openrouter", "openrouter/free", True, None),),
                )
                self.assertEqual(entry["provider"], "openrouter")
                self.assertEqual(entry["cost_usd"], 0.0)
                self.assertTrue(entry["metered"])
                self.assertEqual(spend, {"spent": 0.0, "unknown": 0})

    def test_unprefixed_openrouter_free_router_with_provider_keeps_zero_cost(self):
        entry, spend = self._record(
            "openrouter/free",
            provider="openrouter",
            registry_models=(("openrouter", "openrouter/free", True, None),),
        )
        self.assertEqual(entry["provider"], "openrouter")
        self.assertEqual(entry["cost_usd"], 0.0)
        self.assertTrue(entry["metered"])
        self.assertEqual(spend, {"spent": 0.0, "unknown": 0})

    def test_prefixed_openrouter_free_variant_keeps_zero_cost(self):
        entry, spend = self._record(
            "openrouter:meta-llama/llama-3.3-70b-instruct:free",
            provider="openrouter",
            registry_models=(
                (
                    "openrouter",
                    "meta-llama/llama-3.3-70b-instruct:free",
                    True,
                    None,
                ),
            ),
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
                entry, spend = self._record(
                    model,
                    provider=provider,
                    registry_models=(
                        (
                            "nebius",
                            "zai-org/GLM-5.3-Flash",
                            False,
                            (0.15, 0.50),
                        ),
                    ),
                )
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


class SpendLimitPerPath(unittest.TestCase):
    """The lifetime cap gates direct calls; TwT over its socket has a daily budget."""

    UNRATED = {"provider": None, "usage": {"input_tokens": 5}}
    FAILED_CHAT = row("twt:default", "twt")
    OVER_CAP = {"model": "twt:default", "metered": True, "cost_usd": 29.88}

    def _resolve(self, rows, prefer=None, **env):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.writelines(json.dumps(entry) + "\n" for entry in rows)
            env = {
                "EVAL_LEDGER": path,
                "DEEP_AGENT_STATE_DIR": tmp,
                "TWT_BASE_URL": "http://twt/v1",
                "NEBIUS_API_KEY": "test-only-placeholder",
                "NEBIUS_MODEL": "zai-org/GLM-5.3-Flash",
                "OPENROUTER_API_KEY": "test-only-placeholder",
                "OPENROUTER_MODEL": "openrouter/free",
                "OPENROUTER_ALLOW_PAID": "1",
                "NEBIUS_SPEND_CAP_USD": "2.00",
                **env,
            }
            with mock.patch.dict(os.environ, env, clear=True):
                return model_router.resolve_llm(prefer=prefer)["provider"]

    def test_history_never_blocks_twt_over_its_socket(self):
        for entry in (self.UNRATED, self.FAILED_CHAT, self.OVER_CAP):
            with self.subTest(entry=entry):
                self.assertEqual(
                    self._resolve([entry], TWT_UDS="/run/twt/gateway.sock"), "twt"
                )

    def test_every_other_metered_path_keeps_the_lifetime_cap(self):
        paths = (
            ("nebius", {"TWT_UDS": "/run/twt/gateway.sock"}),
            ("openrouter", {"TWT_UDS": "/run/twt/gateway.sock"}),
            ("twt", {}),  # TCP: that gateway may have no daily budget
        )
        for prefer, env in paths:
            for entry, reason in (
                (self.UNRATED, "unverifiable"),
                (self.OVER_CAP, "cap hit"),
            ):
                with self.subTest(prefer=prefer, reason=reason):
                    with self.assertRaisesRegex(RuntimeError, reason):
                        self._resolve([entry], prefer=prefer, **env)

    def test_compose_gives_the_socket_gateway_a_daily_budget(self):
        with open(os.path.join(repo_root(), "twt.defaults.env")) as handle:
            defaults = dict(
                line.strip().split("=", 1)
                for line in handle
                if "=" in line and not line.startswith("#")
            )
        self.assertGreater(float(defaults["TWT_DAILY_BUDGET_USD"]), 0)
        with open(os.path.join(repo_root(), "docker-compose.yml")) as handle:
            gateway = handle.read().split("\n  twt:\n", 1)[1]
        self.assertIn("- twt.defaults.env", gateway.split("\nvolumes:", 1)[0])

    def test_a_chat_over_the_daily_budget_only_retries_on_local_ollama(self):
        refused = RuntimeError("daily budget: worst case cannot fit")
        refused.status_code = 503  # what TwT answers when no attempt fits
        hosted, local = mock.Mock(), mock.Mock()
        hosted.invoke.side_effect = refused
        twt = {"provider": "twt", "model": "default"}
        ollama = {"provider": "ollama", "model": "qwen3:8b"}
        with mock.patch.object(
            deep_chat, "build_model", return_value=(local, ollama)
        ) as build:
            answer, _ = deep_chat._invoke_with_failover(hosted, twt, ["hi"])
        build.assert_called_once_with(prefer="ollama")
        self.assertIs(answer, local.invoke.return_value)
        hosted.invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
