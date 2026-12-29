"""Every finished chat turn shows its reply, or says that there was none.

Runs the real deep_chat turn against stand-in Ollama and TwT servers. The
prompt is not a greeting: greetings take a shorter path of their own.
"""

import base64
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from backend.agents import deep_chat
from backend.shared.cli import repo_root


class StandIn(BaseHTTPRequestHandler):
    reply = ""

    def log_message(self, *args):
        pass

    def send(self, body):
        data = json.dumps(body).encode() + b"\n"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.send({"models": [{"name": "qwen3:8b"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        message = {"role": "assistant", "content": self.reply}
        if "completions" in self.path:
            choice = {"index": 0, "finish_reason": "stop", "message": message}
            usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
            self.send(
                {
                    "id": "x",
                    "object": "chat.completion",
                    "model": "m",
                    "choices": [choice],
                    "usage": usage,
                }
            )
        else:
            self.send(
                {
                    "model": "qwen3:8b",
                    "created_at": "2026-12-29T00:00:00Z",
                    "message": message,
                    "done": True,
                    "done_reason": "stop",
                }
            )


@unittest.skipUnless(
    importlib.util.find_spec("deepagents"), "needs backend/agents/requirements.txt"
)
class ChatReplies(unittest.TestCase):
    def turn(self, provider, reply):
        handler = type("Handler", (StandIn,), {"reply": reply})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        state = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(os.path.join(state, "repos", "remote-server", ".git"))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": state,
            "PYTHONPATH": repo_root(),
            "OLLAMA_URL": url,
            "TWT_BASE_URL": url + "/v1",
            "ASK_MODEL": "qwen3:8b",
            "DEEP_AGENT_STATE_DIR": state,
            "BUTTONS_REPOS_DIR": os.path.join(state, "repos"),
            "BUTTONS_LEDGER_PATH": os.path.join(state, "console.jsonl"),
        }
        prompt = base64.b64encode(b"ping").decode()
        script = os.path.join(repo_root(), "backend", "agents", "deep_chat.py")
        done = subprocess.run(
            [sys.executable, script, "arii/remote-server", "t1", prompt]
            + [f"--prefer={provider}"],
            env=env,
            cwd=repo_root(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout.strip()

    def test_whole_replies_show_in_both_modes(self):
        for provider in ("ollama", "twt"):
            with self.subTest(provider=provider):
                self.assertEqual(self.turn(provider, "hello there"), (0, "hello there"))

    def test_no_reply_is_an_error_not_a_blank(self):
        for provider in ("ollama", "twt"):
            with self.subTest(provider=provider):
                self.assertEqual(self.turn(provider, ""), (1, deep_chat.EMPTY_REPLY))

    def stream(self, *events):
        agent = SimpleNamespace(stream=lambda *args, **kwargs: iter(events))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reply = deep_chat._stream(agent, {}, {})[0]
        return reply, out.getvalue().strip()

    def test_a_streamed_reply_shows_once(self):
        from langchain_core.messages import AIMessage, AIMessageChunk

        self.assertEqual(
            self.stream(
                ("messages", (AIMessageChunk(content="hello "), {})),
                ("messages", (AIMessageChunk(content="there"), {})),
                ("updates", {"model": {"messages": [AIMessage("hello there")]}}),
            ),
            ("hello there", "hello there"),
        )

    def test_an_earlier_reply_never_stands_in_for_an_empty_one(self):
        from langchain_core.messages import AIMessage

        self.assertEqual(
            self.stream(
                ("updates", {"history": {"messages": [AIMessage("old answer")]}}),
                ("updates", {"model": {"messages": [AIMessage("")]}}),
            ),
            ("", ""),
        )


if __name__ == "__main__":
    unittest.main()
