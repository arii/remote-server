"""A finished run records the route that answered, from the reply."""

import unittest

from backend.agents import observe
from backend.shared import ledger, runs


def reply(provider, model, cost="0.001"):
    return {
        "type": "ai",
        "response_metadata": {
            "model_name": model,
            "headers": {
                "X-Provider-Used": provider,
                "x-cost-usd": cost,
                "x-trace-id": "t",
            },
        },
    }


class ServedRoute(unittest.TestCase):
    def test_the_reply_names_its_provider_and_model(self):
        usage = ledger._usage_total([reply("nebius", "openai/gpt-oss-120b")])
        self.assertEqual(usage["served"], ["nebius:openai/gpt-oss-120b"])

    def test_two_routes_in_one_run_are_both_kept_once(self):
        messages = [reply("nebius", "a"), reply("nebius", "a"), reply("groq", "b")]
        self.assertEqual(ledger.served_routes(messages), ["nebius:a", "groq:b"])

    def test_a_reply_with_no_provider_header_claims_nothing(self):
        local = {"type": "ai", "response_metadata": {"model_name": "qwen3:8b"}}
        self.assertNotIn("served", ledger._usage_total([local]))

    def test_the_recorder_carries_routes_into_the_run_totals(self):
        recorder = observe.TraceRecorder("/nonexistent/dir/trace.jsonl")
        recorder.model_response(ledger._usage_total([reply("nebius", "a")]))
        recorder.model_response(ledger._usage_total([reply("nebius", "a")]))
        usage, _ = recorder.totals()
        self.assertEqual(usage["served"], ["nebius:a"])

    def test_the_run_summary_exposes_it(self):
        row = {
            "script": "deep_chat.py",
            "model": "twt:default",
            "usage": {"served": ["nebius:a"]},
        }
        self.assertEqual(runs._entry_summary(0, row)["served"], ["nebius:a"])
        self.assertEqual(
            runs._entry_summary(0, {"script": "x", "model": "m"})["served"], []
        )


if __name__ == "__main__":
    unittest.main()
