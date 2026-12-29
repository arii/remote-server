"""Hosted Chat and the opt-in Briefing narrator go through TwT (#2015)."""

import os
import unittest
from unittest import mock

from backend.api.routers import briefing, chat

FAILING = {"repo": "a", "failing_runs": ["deploy failed"]}
REPLY = {
    "model": "openai/gpt-oss-120b",
    "choices": [{"message": {"content": "Deploy failed."}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 40, "completion_tokens": 5, "total_tokens": 45},
}
HEADERS = {
    "x-provider-used": "nebius",
    "x-cost-usd": "0.00002",
    "x-trace-id": "trace-1",
}


class ChatCloud(unittest.TestCase):
    def test_cloud_asks_for_twt(self):
        self.assertEqual(chat.CHAT_PREFER["cloud"], "twt")
        self.assertNotIn("nebius", chat.CHAT_PREFER.values())


class Narrator(unittest.TestCase):
    def narrate(self, post):
        rows = []
        env = {"BRIEFING_NARRATOR": "twt", "TWT_BASE_URL": "http://twt/v1"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(briefing, "_post_twt", post),
            mock.patch.object(briefing, "_post_narrator") as direct,
            mock.patch.object(
                briefing.run_ledger, "record", lambda **kw: rows.append(kw)
            ),
        ):
            text = briefing.narrate_briefing(dict(FAILING))
        direct.assert_not_called()
        return text, rows

    def test_twt_narrates_and_files_the_gateway_receipt(self):
        seen = []

        def post(url, payload, timeout):
            seen.append((url, payload["model"]))
            return REPLY, HEADERS

        text, rows = self.narrate(post)
        self.assertEqual(text, "Deploy failed.")
        self.assertEqual(seen, [("http://twt/v1/chat/completions", "default")])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["script"], row["provider"]), ("briefing", "twt"))
        meta = row["messages"][0]["response_metadata"]
        self.assertEqual(meta["headers"]["x-trace-id"], "trace-1")
        self.assertEqual(meta["model_name"], "openai/gpt-oss-120b")

    def test_gateway_outage_gives_no_intro_and_no_other_call(self):
        def post(url, payload, timeout):
            raise ConnectionError("no socket")

        with self.assertLogs(briefing.logger, "WARNING") as logs:
            text, rows = self.narrate(post)
        self.assertIsNone(text)
        self.assertEqual(rows, [])
        self.assertIn("no socket", "\n".join(logs.output))

    def test_nebius_is_no_longer_a_narrator(self):
        with mock.patch.dict(os.environ, {"BRIEFING_NARRATOR": "nebius"}):
            with self.assertLogs(briefing.logger, "WARNING"):
                self.assertIsNone(briefing.narrator_spec())


if __name__ == "__main__":
    unittest.main()
