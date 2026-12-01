"""Exercise the reviewer loop with OpenAI-format patch tool calls."""

import json
import unittest

from langchain_core.messages import AIMessage, ToolMessage

from backend.shared import done_review


class ScriptedReviewer:
    def __init__(self, exchanges):
        self.exchanges = iter(exchanges)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        check, result = next(self.exchanges)
        if check:
            check(messages[-1])
        return result


class ReviewPatchFeedback(unittest.TestCase):
    def test_invalid_offset_can_be_corrected_before_verdict(self):
        patch = "a" * done_review.INLINE_DIFF_CHARS + "omitted excerpt"
        calls = [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_patch", "args": {"offset": offset}, "id": call_id}
                ],
            )
            for offset, call_id in (
                (len(patch), "bad"),
                (done_review.INLINE_DIFF_CHARS, "corrected"),
            )
        ]
        verdict = AIMessage(content='{"unmet":[]}')
        events = []

        class Audit:
            def emit(self, kind, **fields):
                events.append(kind)

        def rejected(message):
            self.assertIsInstance(message, ToolMessage)
            self.assertEqual((message.tool_call_id, message.status), ("bad", "error"))
            self.assertIn(
                f"0 through {len(patch) - 1}", json.loads(message.content)["error"]
            )

        def read(message):
            self.assertEqual(
                (message.tool_call_id, message.status), ("corrected", "success")
            )
            self.assertEqual(json.loads(message.content)["excerpt"], "omitted excerpt")

        reviewer = ScriptedReviewer(
            [(None, calls[0]), (rejected, calls[1]), (read, verdict)]
        )
        self.assertIs(
            done_review.review_reply(reviewer, [], patch, Audit(), "owner/repo#1"),
            verdict,
        )
        self.assertEqual(events, ["review_patch_error", "review_patch_read"])
