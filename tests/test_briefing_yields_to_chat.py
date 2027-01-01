"""Briefing's intro gives up the local model when a chat turn needs it."""

import json
import os
import select
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from backend.api.routers import briefing, chat
from backend.shared import local_model


# The model writes the intro only when something is wrong.
FAILING = {"repo": "a", "failing_runs": ["deploy failed"]}


class OneAtATime(BaseHTTPRequestHandler):
    """Like Ollama here: one request at a time, and it stops working on a
    request when the caller hangs up."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        model = self.server
        model.asked.append(self.path)
        with model.slot:
            until = time.monotonic() + model.seconds
            while time.monotonic() < until:
                if select.select([self.connection], [], [], 0.02)[0]:
                    model.dropped += 1
                    return
        body = json.dumps({"response": "Fix CI first.", "done_reason": "stop"})
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())


class BriefingYieldsToChat(unittest.TestCase):
    def setUp(self):
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), OneAtATime)
        self.model.slot = threading.Lock()
        self.model.asked, self.model.dropped, self.model.seconds = [], 0, 0.1
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.model.server_port}"
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "OLLAMA_URL": url,
                    "BRIEFING_NARRATOR": "",
                    "ASK_MODEL": "test-local-model",
                },
            )
        )
        self.enterContext(mock.patch.object(local_model, "_chats", []))

    def chat(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdin.close)
        return proc

    def test_a_chat_turn_cuts_the_running_intro_short(self):
        self.model.seconds = 30
        out = []
        intro = threading.Thread(
            target=lambda: out.append(briefing.narrate_briefing(FAILING))
        )
        intro.start()
        while not self.model.slot.locked():
            time.sleep(0.01)
        started = time.monotonic()
        local_model.chat_started(self.chat())
        intro.join(5)
        self.assertEqual(out, [None])
        with self.model.slot:  # free for the chat turn
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.model.dropped, 1)

    def test_no_intro_starts_during_a_turn_and_one_does_after(self):
        proc = self.chat()
        local_model.chat_started(proc)
        self.assertIsNone(briefing.narrate_briefing(FAILING))
        self.assertEqual(self.model.asked, [])
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        proc.wait()
        self.assertEqual(briefing.narrate_briefing(FAILING), "Fix CI first.")

    def test_only_turns_on_the_local_model_take_it(self):
        here = os.path.abspath(__file__)
        for provider, takes in (("ollama", 1), ("twt", 0)):
            with (
                mock.patch.object(chat, "get_repo_info", lambda repo: {"gh": "a/b"}),
                mock.patch.object(chat, "deep_agent_python", lambda: here),
                mock.patch.object(chat, "deep_agent_script", lambda name: here),
                mock.patch.object(chat, "ledger_append"),
                mock.patch.object(
                    chat.model_router, "resolve_llm", lambda **_: {"provider": provider}
                ),
                mock.patch.object(chat, "spawn_chat_process", lambda argv: self.chat()),
                mock.patch.object(local_model, "chat_started") as started,
            ):
                turn = chat._chat_events("hi", "b", f"turn-{provider}")
                next(turn)
                with mock.patch.object(chat, "StderrTail", side_effect=GeneratorExit):
                    self.assertRaises((GeneratorExit, StopIteration), next, turn)
                self.assertEqual(started.call_count, takes, provider)

    def test_the_last_intro_stays_up_when_the_new_one_gives_way(self):
        local_model.chat_started(self.chat())
        before = {"narrative": "Old intro.", "narrative_at": 5}
        after = briefing._attach_narrative(FAILING, before)
        self.assertEqual(after["narrative"], "Old intro.")
        self.assertEqual(after["narrative_at"], 5)


if __name__ == "__main__":
    unittest.main()
