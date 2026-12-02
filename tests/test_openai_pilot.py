"""Integration coverage for the pilot's streaming receipt and queue ownership."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.shared import ledger, openai_direct, runs
from scripts import openai_pilot_forwarder as forwarder, queue_runner


class DirectPilot(unittest.TestCase):
    def test_stream_receipt_is_priced_once_and_reconciled_before_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            model, rates = "test-model", ("4", "0.4", "20")
            budget = forwarder.Budget(model, 128000, *rates)
            estimate = budget.admit({}, 100)
            (root / "direct-test-pricing.json").write_text(
                json.dumps(
                    {
                        "model": model,
                        "rates": rates,
                        "max_output": 128000,
                        "prior_spend_usd": "0",
                    }
                )
            )
            stream = [
                b"data: "
                + json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_test",
                            "usage": {
                                "input_tokens": 100,
                                "input_tokens_details": {"cached_tokens": 50},
                                "output_tokens": 10,
                            },
                        },
                    }
                ).encode()
                + b"\n",
                b"\n",
            ]
            received = []
            tracked = [
                {"event": "admitted", "started": 1, "reservation_usd": str(estimate)}
            ]
            with patch.object(
                forwarder,
                "emit",
                side_effect=lambda kind, **kwargs: tracked.append(
                    {"event": kind, **kwargs}
                ),
            ):
                forwarder.relay_stream(
                    stream,
                    received.append,
                    lambda data: budget.settle(data, estimate, 1),
                )
            self.assertEqual(received, stream)
            (root / "direct-test-requests.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in tracked)
            )
            path = str(root / "ledger.jsonl")
            with (
                patch.object(ledger, "LEDGER", path),
                patch.object(runs, "LEDGER", path),
            ):
                openai_direct.materialize(root)
                openai_direct.materialize(root)
                reconciled = queue_runner.coverage(state)
            self.assertEqual(reconciled["direct_response_ids"], ["resp_test"])
            self.assertAlmostEqual(reconciled["cost_usd"], 0.00042)
            self.assertTrue(json.loads(Path(path).read_text())["costs_api_unverified"])

    def test_refuses_request_whose_maximum_would_exceed_cap(self):
        budget = forwarder.Budget("test-model", 128000, "4", "0.4", "20")
        with self.assertRaisesRegex(ValueError, "exceed the"):
            budget.admit({}, 5_000_000)
        budget.admit({"max_output_tokens": 100}, 100)

    def test_preserves_prior_spend_and_regular_issue_cap(self):
        budget = forwarder.Budget("test-model", 128000, "4", "0.4", "20", spent="19")
        with self.assertRaisesRegex(ValueError, "exceed the"):
            budget.admit({}, 100)
        budget.admit({"max_output_tokens": 100}, 100)
        config = {
            "cap_usd": 5,
            "issue_harnesses": {"arii/boomtick#1550": {"direct": True}},
        }
        self.assertEqual(queue_runner.issue_cap(config, "arii/boomtick#1550"), 20)
        self.assertEqual(queue_runner.issue_cap(config, "arii/boomtick#1548"), 5)
