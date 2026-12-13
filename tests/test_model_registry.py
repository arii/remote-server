"""Model registry seed + DB-first reader coverage for issue #2008."""

from __future__ import annotations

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
        self.assertEqual(
            model_registry.pin_for("briefing_nebius"), "zai-org/GLM-5.3-Flash"
        )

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
