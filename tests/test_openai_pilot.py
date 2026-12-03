"""Integration coverage for the pilot's streaming receipt and queue ownership."""

import json
import os
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.shared import cli, openai_direct, twt_receipts
from scripts import openai_pilot_forwarder as forwarder, queue_runner


class DirectPilot(unittest.TestCase):
    def test_coder_identity_is_used_for_pre_submit_and_saved_for_exact_head_review(
        self,
    ):
        pipeline = runpy.run_path(
            str(Path(cli.repo_root()) / "deep-agent/pipeline.py")
        )["Pipeline"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "audit-test.jsonl"
            prior = ("nebius", "previous-coder")
            audit = SimpleNamespace(
                log=log,
                coder_models={prior},
                coder_paths=lambda _: {"README.md"},
                git=lambda *_: "saved-head",
                can_write=lambda _: True,
                path=lambda value: value,
            )

            def emit(kind, **fields):
                with log.open("a") as handle:
                    handle.write(json.dumps({"type": kind, **fields}) + "\n")

            audit.emit = emit
            instance = SimpleNamespace(
                submit_pr=True,
                external_coder=(None, lambda: {"direct_response_ids": ["resp_test"]}),
                _changed_files=lambda _: {"README.md"},
                _coder_brief=lambda _: "Update README",
                stage_code=lambda *_: (
                    0,
                    root / "codex.jsonl",
                    {"model": "gpt-5.6-sol"},
                ),
                stage_submit=lambda: (True, "submitted"),
            )
            identity = ("openai-direct", "gpt-5.6-sol")

            def verify(*_):
                self.assertEqual(sorted(audit.coder_models), [prior, identity])
                return True, "verified"

            instance._verify_submission = verify
            self.assertEqual(
                pipeline._run_external_coder(instance, "arii/boomtick", audit, None),
                ("APPROVED", "submitted"),
            )
            self.assertEqual(queue_runner.prior_coder_models(root), {identity})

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
            with patch.dict(os.environ, {"EVAL_LEDGER": path}):
                openai_direct.materialize(root)
                openai_direct.materialize(root)
                scope = SimpleNamespace(
                    ids={"review-trace"},
                    local_ids=set(),
                    base_url="http://twt/v1",
                    uds=None,
                )
                with patch.object(
                    twt_receipts,
                    "fetch",
                    return_value=[
                        {
                            "trace_id": "review-trace",
                            "cost_complete": True,
                            "cost_usd": 0.01,
                        }
                    ],
                ):
                    self.assertAlmostEqual(queue_runner.refresh_spend(scope), 0.01042)
                reconciled = queue_runner.coverage(state)
                artifact = root / "direct-test-codex.jsonl"
                artifact.write_text(
                    json.dumps(
                        {
                            "type": "turn.completed",
                            "usage": {
                                "input_tokens": 100,
                                "cached_input_tokens": 50,
                                "output_tokens": 10,
                            },
                        }
                    )
                    + "\n"
                )
                self.assertEqual(openai_direct.saved_run(root)[:2], (0, artifact))
                with Path(path).open("a") as ledger_file:
                    ledger_file.write(Path(path).read_text())
                with self.assertRaises(queue_runner.ReceiptOwnershipStop):
                    queue_runner.coverage(state)
            self.assertEqual(reconciled["direct_response_ids"], ["resp_test"])
            self.assertAlmostEqual(reconciled["cost_usd"], 0.00042)
            self.assertTrue(openai_direct.events(Path(path))[0]["costs_api_unverified"])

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
            "cap_usd": 1,
            "issue_harnesses": {"arii/boomtick#1550": {"direct": True}},
        }
        self.assertEqual(queue_runner.issue_cap(config, "arii/boomtick#1550"), 20)
        self.assertEqual(queue_runner.issue_cap(config, "arii/boomtick#1548"), 1)
        with self.assertRaisesRegex(ValueError, r"at most \$1\.00"):
            queue_runner.issue_cap({**config, "cap_usd": 5}, "arii/boomtick#1548")
