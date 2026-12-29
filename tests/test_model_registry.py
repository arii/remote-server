"""Model registry seed + DB-first reader coverage for issue #2008."""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from backend.shared import model_registry
from backend.shared import pricing
from backend.shared import model_router


class ModelRegistrySeedTests(unittest.TestCase):
    def test_seed_snapshot_includes_current_pins_and_prices(self):
        snapshot = model_registry.seed_snapshot()
        self.assertEqual(snapshot["version"], model_registry.REGISTRY_VERSION)
        self.assertGreaterEqual(len(snapshot["model_registry"]), 8)
        self.assertGreaterEqual(len(snapshot["model_pricing"]), 6)
        self.assertEqual(model_registry.pin_for("default"), "qwen3:8b")
        self.assertEqual(
            model_registry.pin_for("triage"), "nvidia/Nemotron-3_5-Lightning"
        )
        self.assertIsNone(model_registry.pin_for("briefing_nebius"))

    def test_backfill_creates_schema_and_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "model_registry.sqlite3")
            counts = model_registry.backfill_current_pins(path)
            self.assertGreater(counts["model_registry"], 0)
            self.assertGreater(counts["model_pricing"], 0)
            self.assertTrue(os.path.exists(path))
            with sqlite3.connect(path) as db:
                tables = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            self.assertTrue(
                {
                    "model_registry",
                    "model_pricing",
                    "model_route_policy",
                    "model_pin_history",
                    "model_registry_cache",
                }.issubset(tables)
            )


class RegistryEditTests(unittest.TestCase):
    """The command line edits the registry and every reader follows (#2008)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "model_registry.sqlite3")
        env = mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": self.path})
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = model_registry.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_show_works_before_any_database_exists(self):
        code, out, _ = self.run_cli("show")
        self.assertEqual(code, 0)
        self.assertIn("built-in seed", out)
        self.assertIn("pin   default -> qwen3:8b", out)
        self.assertFalse(os.path.exists(self.path))

    def test_a_pin_changes_what_readers_get_and_keeps_the_history(self):
        code, out, _ = self.run_cli(
            "pin", "triage", "openai/gpt-oss-120b", "--reason", "faster", "--by", "ari"
        )
        self.assertEqual(code, 0)
        self.assertIn("nvidia/Nemotron-3_5-Lightning -> openai/gpt-oss-120b", out)
        self.assertEqual(model_registry.pin_for("triage"), "openai/gpt-oss-120b")
        self.assertEqual(model_registry.pin_for("default"), "qwen3:8b")

        self.run_cli("pin", "triage", "qwen3:8b", "--reason", "back to local")
        self.assertEqual(model_registry.pin_for("triage"), "qwen3:8b")
        with sqlite3.connect(self.path) as db:
            rows = db.execute(
                "SELECT old_model_id, new_model_id, changed_by FROM model_pin_history "
                "WHERE target = 'triage' ORDER BY rowid"
            ).fetchall()
        self.assertEqual(
            [r[1] for r in rows],
            ["nvidia/Nemotron-3_5-Lightning", "openai/gpt-oss-120b", "qwen3:8b"],
        )
        self.assertEqual(rows[1][0], "nvidia/Nemotron-3_5-Lightning")
        self.assertEqual(rows[1][2], "ari")

    def test_a_pin_needs_a_reason_and_a_change(self):
        code, _, err = self.run_cli("pin", "default", "qwen3:8b", "--reason", "same")
        self.assertEqual(code, 2)
        self.assertIn("already pinned", err)
        code, _, err = self.run_cli("pin", "default", "other", "--reason", " ")
        self.assertEqual(code, 2)
        self.assertIn("needs a target", err)

    def test_a_new_model_gets_a_price_and_the_old_price_is_kept(self):
        from backend.shared import pricing

        code, _, err = self.run_cli("price", "acme/new-model", "1", "2")
        self.assertEqual(code, 2)
        self.assertIn("add-model it first", err)

        self.assertEqual(self.run_cli("add-model", "nebius", "acme/new-model")[0], 0)
        self.assertEqual(self.run_cli("add-model", "nebius", "acme/new-model")[0], 2)
        self.assertEqual(self.run_cli("price", "acme/new-model", "1", "2")[0], 0)
        self.assertEqual(pricing.rate_for("acme/new-model"), (1.0, 2.0))

        with mock.patch.object(model_registry, "_now", lambda: "2099-01-01T00:00:00Z"):
            self.assertEqual(self.run_cli("price", "acme/new-model", "3", "4")[0], 0)
        self.assertEqual(pricing.rate_for("acme/new-model"), (3.0, 4.0))
        with sqlite3.connect(self.path) as db:
            closed = db.execute(
                "SELECT prompt_per_1m, effective_to FROM model_pricing "
                "WHERE model_id = 'acme/new-model' AND effective_to IS NOT NULL"
            ).fetchall()
        self.assertEqual(closed, [(1.0, "2099-01-01T00:00:00Z")])


class RegistryDBFirstReaderTests(unittest.TestCase):
    def test_pricing_uses_db_override_before_hardcoded_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "model_registry.sqlite3")
            with mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": path}, clear=False):
                model_registry.backfill_current_pins(path)
                with sqlite3.connect(path) as db:
                    db.execute(
                        "UPDATE model_pricing SET prompt_per_1m = ?, completion_per_1m = ?"
                        " WHERE model_id = ?",
                        (9.0, 11.0, "nvidia/Nemotron-3_5-Lightning"),
                    )
                    db.commit()
                self.assertEqual(
                    pricing.rate_for("nvidia/Nemotron-3_5-Lightning"), (9.0, 11.0)
                )

    def test_router_default_model_reads_registry_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "model_registry.sqlite3")
            with mock.patch.dict(os.environ, {"MODEL_REGISTRY_DB": path}, clear=False):
                model_registry.backfill_current_pins(path)
                with sqlite3.connect(path) as db:
                    db.execute(
                        "INSERT INTO model_pin_history (target, old_model_id, new_model_id, reason, changed_by, changed_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            "default",
                            "qwen3:8b",
                            "qwen3:14b",
                            "manual registry override",
                            "test",
                            "2026-12-13T01:00:00Z",
                        ),
                    )
                    db.commit()
                self.assertEqual(model_router._default_ollama_model(), "qwen3:14b")


if __name__ == "__main__":
    unittest.main()
