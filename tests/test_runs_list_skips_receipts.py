"""list_runs shows agent runs, not TwT receipt bookkeeping rows."""

import json
import os
import tempfile
import unittest

from backend.shared import runs


def row(script, ts, **extra):
    return {
        "kind": "deep-agent-run",
        "ts": ts,
        "script": script,
        "model": "default",
        "provider": "twt",
        "thread_id": f"t-{ts}",
        "duration_s": 1.0,
        "tool_calls": [],
        "tool_results": [],
        "usage": {},
        "cost_usd": 0.001,
        "metered": True,
        "final_preview": "hi",
        "extra": extra,
    }


class ListRunsSkipsReceipts(unittest.TestCase):
    def test_receipt_rows_are_left_out_and_still_count_as_spend(self):
        rows = [
            row("deep_chat.py", 1),
            row("twt_receipts.py", 2, llm_call=True, error="response not delivered"),
            row("twt_receipts.py", 3, llm_call=True, error="response not delivered"),
            row("deep_chat.py", 4),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            listed = runs.list_runs(limit=50, ledger_path=path)
            spend = runs.total_metered_spend(ledger_path=path)
        self.assertEqual([r["script"] for r in listed], ["deep_chat.py"] * 2)
        self.assertAlmostEqual(spend["spent"], 0.004)

    def test_rows_with_no_script_are_left_out_and_still_count_as_spend(self):
        direct = row(None, 2, llm_call=True, audit="direct-codex.jsonl")
        del direct["script"]
        rows = [row("deep_chat.py", 1), direct, row("deep_chat.py", 3)]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            listed = runs.list_runs(limit=50, ledger_path=path)
            spend = runs.total_metered_spend(ledger_path=path)
        self.assertEqual([r["script"] for r in listed], ["deep_chat.py"] * 2)
        self.assertAlmostEqual(spend["spent"], 0.003)

    def test_a_cost_ceiling_is_marked_as_one(self):
        capped = row("issue_generator.py", 2, llm_call=True, usage_missing=True)
        capped.update(cost_usd=5.0, cost_basis="upper_bound", cost_upper_bound_usd=5.0)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(
                    json.dumps(r) + "\n" for r in [row("deep_chat.py", 1), capped]
                )
            listed = runs.list_runs(limit=50, ledger_path=path)
        by_script = {r["script"]: r for r in listed}
        self.assertTrue(by_script["issue_generator.py"]["cost_is_upper_bound"])
        self.assertFalse(by_script["deep_chat.py"]["cost_is_upper_bound"])


if __name__ == "__main__":
    unittest.main()
