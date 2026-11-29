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
import os
import unittest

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
        import json
        import tempfile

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


if __name__ == "__main__":
    unittest.main()
