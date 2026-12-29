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

    def test_a_chat_names_its_thread_to_twt(self):
        from backend.shared import model_router

        spec = {"provider": "twt", "model": "default", "base_url": "http://twt/v1"}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "unused"}):
            named, _ = model_router.build_chat_model(dict(spec), session_id="t-1")
            bare, _ = model_router.build_chat_model(dict(spec))
        self.assertEqual(named.default_headers, {"X-Session-Id": "t-1"})
        self.assertFalse(bare.default_headers)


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

        def post(url, payload, timeout, headers):
            seen.append((url, payload["model"], headers))
            return REPLY, HEADERS

        text, rows = self.narrate(post)
        self.assertEqual(text, "Deploy failed.")
        url, route, sent = seen[0]
        self.assertEqual((url, route), ("http://twt/v1/chat/completions", "default"))
        self.assertRegex(sent["X-Session-Id"], r"^briefing-\d{4}-\d\d-\d\d$")
        self.assertEqual(sent["X-Max-Cost-Usd"], "0.02")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["script"], row["provider"]), ("briefing", "twt"))
        meta = row["messages"][0]["response_metadata"]
        self.assertEqual(meta["headers"]["x-trace-id"], "trace-1")
        self.assertEqual(meta["model_name"], "openai/gpt-oss-120b")

    def test_gateway_outage_gives_no_intro_and_no_other_call(self):
        def post(url, payload, timeout, headers):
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
