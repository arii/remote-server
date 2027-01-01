"""Functional registry, routing, and pricing integration coverage for #2008."""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from backend.shared import model_registry
from backend.shared import model_router
from backend.shared import pricing


class RegistryIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.path = os.path.join(self.tmp, "model_registry.sqlite3")
        env = mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": self.path})
        env.start()
        self.addCleanup(env.stop)
        model_registry.ensure_schema(self.path)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = model_registry.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def add_model(self, provider, model, *, free=False):
        return model_registry.add_model(provider, model, is_free=free, path=self.path)

    def pin(self, target, model, reason):
        return model_registry.set_pin(
            target, model, reason, "integration-test", path=self.path
        )

    def router_env(self, **extra):
        return mock.patch.dict(
            os.environ,
            {
                "MODEL_REGISTRY_DB": self.path,
                "EVAL_LEDGER": os.path.join(self.tmp, "ledger.jsonl"),
                "DEEP_AGENT_STATE_DIR": self.tmp,
                "NEBIUS_API_KEY": "test-only-placeholder",
                "NEBIUS_SPEND_CAP_USD": "5.00",
                **extra,
            },
            clear=True,
        )

    def test_schema_starts_empty_and_snapshot_reads_live_rows(self):
        empty = model_registry.snapshot_rows()
        for table in (
            "model_registry",
            "model_pricing",
            "model_route_policy",
            "model_pin_history",
        ):
            self.assertEqual(empty[table], [])

        self.add_model("ollama", "local-a", free=True)
        model_registry.set_price("local-a", 0, 0, path=self.path)
        self.pin("default", "local-a", "initial")
        with sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO model_route_policy VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "default",
                    "ollama",
                    0,
                    1,
                    0,
                    '["ollama"]',
                    1,
                ),
            )

        snapshot = model_registry.snapshot_rows()
        self.assertEqual(
            [row["model_id"] for row in snapshot["model_registry"]], ["local-a"]
        )
        self.assertEqual(snapshot["model_pin_history"][0]["new_model_id"], "local-a")
        self.assertEqual(model_registry.pin_for("default"), "local-a")
        self.assertEqual(
            model_registry.policy_row("default")["fallback_order"], ["ollama"]
        )
        self.assertEqual(
            [row["model_id"] for row in model_registry.active_models(free_only=True)],
            ["local-a"],
        )

    def test_cli_pin_changes_are_live_for_router_and_briefing(self):
        for model in ("local-a", "local-b"):
            self.add_model("ollama", model, free=True)
        for model in ("remote-a", "remote-b"):
            self.add_model("nebius", model)
        self.pin("default", "local-a", "initial")
        self.pin("triage", "remote-a", "initial")
        self.pin("briefing", "local-a", "initial")

        from backend.api.routers import briefing

        with self.router_env():
            self.assertEqual(model_router._default_ollama_model(), "local-a")
            self.assertEqual(model_router._nebius_spec()["model"], "remote-a")
        with self.router_env(BRIEFING_NARRATOR="ollama"):
            self.assertEqual(briefing.narrator_spec()["model"], "local-a")

        for target, model in (
            ("default", "local-b"),
            ("triage", "remote-b"),
            ("briefing", "local-b"),
        ):
            code, _, err = self.run_cli(
                "pin", target, model, "--reason", "live change", "--by", "test"
            )
            self.assertEqual((code, err), (0, ""))

        with self.router_env():
            self.assertEqual(model_router._default_ollama_model(), "local-b")
            self.assertEqual(model_router._nebius_spec()["model"], "remote-b")
        with self.router_env(BRIEFING_NARRATOR="ollama"):
            self.assertEqual(briefing.narrator_spec()["model"], "local-b")

        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                "SELECT target, old_model_id, new_model_id FROM model_pin_history "
                "ORDER BY rowid"
            ).fetchall()
        self.assertEqual(
            rows,
            [
                ("default", None, "local-a"),
                ("triage", None, "remote-a"),
                ("briefing", None, "local-a"),
                ("default", "local-a", "local-b"),
                ("triage", "remote-a", "remote-b"),
                ("briefing", "local-a", "local-b"),
            ],
        )

    def test_cli_price_changes_are_live_for_rates_and_quotes(self):
        self.add_model("nebius", "remote-a")
        self.assertEqual(self.run_cli("price", "remote-a", "1", "2")[0], 0)
        usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
        self.assertEqual(pricing.rate_for("nebius:remote-a"), (1.0, 2.0))
        self.assertEqual(
            pricing.quote("remote-a", usage, provider="nebius"), (3.0, True)
        )

        with mock.patch.object(model_registry, "_now", lambda: "2099-01-01T00:00:00Z"):
            self.assertEqual(self.run_cli("price", "remote-a", "9", "11")[0], 0)
        self.assertEqual(pricing.rate_for("nebius:remote-a"), (9.0, 11.0))
        self.assertEqual(pricing.quote("nebius:remote-a", usage), (20.0, True))
        with sqlite3.connect(self.path) as db:
            prices = db.execute(
                "SELECT prompt_per_1m, completion_per_1m, effective_to "
                "FROM model_pricing ORDER BY effective_from"
            ).fetchall()
        self.assertEqual(prices[0][:2], (1.0, 2.0))
        self.assertIsNotNone(prices[0][2])
        self.assertEqual(prices[1], (9.0, 11.0, None))

    def test_free_and_paid_labels_follow_registry_not_model_suffixes(self):
        self.add_model("openrouter", "market/free-model", free=True)
        self.add_model("openrouter", "market/paid:free")
        model_registry.set_price("market/paid:free", 2, 3, path=self.path)
        usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}

        self.assertEqual(
            pricing.quote("market/free-model", usage, provider="openrouter"),
            (0.0, True),
        )
        self.assertEqual(
            pricing.quote("market/paid:free", usage, provider="openrouter"),
            (5.0, True),
        )

    def test_missing_database_and_required_pin_fail_loudly(self):
        missing = os.path.join(self.tmp, "missing.sqlite3")
        with mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": missing}, clear=True):
            with self.assertRaises(sqlite3.Error):
                model_registry.pin_for("default")
            code, _, err = self.run_cli("show")
            self.assertEqual(code, 2)
            self.assertIn("error:", err)
            self.assertFalse(os.path.exists(missing))

        with self.router_env():
            with self.assertRaisesRegex(RuntimeError, "default model pin"):
                model_router._default_ollama_model()

    def test_default_hosted_resolution_still_delegates_each_task_to_twt(self):
        with self.router_env(
            TWT_BASE_URL="http://twt/v1",
            TWT_UDS=os.path.join(self.tmp, "gateway.sock"),
        ):
            spec = model_router.resolve_llm()
            self.assertEqual(spec["provider"], "twt")
            self.assertEqual(spec["model"], model_router.TWT_DEFAULT_MODEL)
            self.assertNotIn("provider_models", spec)
            strong = model_router._pipeline_model_spec(spec, "coder")
            self.assertEqual(strong["model"], "route:strong")
            self.assertNotIn("provider_models", strong)


if __name__ == "__main__":
    unittest.main()
