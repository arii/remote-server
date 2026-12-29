"""Site approval for the chat agent's browser input (#2066).

Runs the real chat command (backend/agents/deep_chat.py) against the
real /api/browser routes. Replaced: the model (scripted), the Chrome
connection (records each input event), and the HTTP hop between the
two processes. Needs the agent venv (deepagents, langgraph).
"""

import base64
import contextlib
import io
import os
import tempfile
import unittest
import urllib.request
import uuid
from unittest.mock import patch

STATE = tempfile.mkdtemp()
os.environ.update(
    DEEP_AGENT_STATE_DIR=STATE,
    DEEP_AGENT_JOB_STATE_DIR=STATE,
    BROWSER_ACTIVITY_FILE=os.path.join(STATE, "activity.jsonl"),
)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from backend import proposals  # noqa: E402
from backend.agents import deep_chat  # noqa: E402
from backend.api.routers import browser_drive, browser_view  # noqa: E402
from backend.shared import browser_origins  # noqa: E402

REPO = "arii/remote-server"
PROMPT = base64.b64encode(b"Fill in the form in my browser.").decode()
GITHUB = "https://github.com"
# What the scripted model does next: (tool name, args), or a text answer.
STEPS = []


class ScriptedModel(BaseChatModel):
    """Plays back STEPS, then answers "done"."""

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        step = STEPS.pop(0) if STEPS else "done"
        if isinstance(step, str):
            message = AIMessage(content=step)
        else:
            call = {"name": step[0], "args": step[1], "id": uuid.uuid4().hex}
            message = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=message)])


class BrowserSiteApprovalTest(unittest.TestCase):
    def setUp(self):
        test = self
        self.events = []
        self.page_url = GITHUB + "/arii/remote-server/issues/new"
        # What the page's own script claims document.URL is, when it lies.
        self.script_url = None
        del STEPS[:]
        self.thread = "t-" + uuid.uuid4().hex

        class Chrome:
            dialog = None

            def __init__(self, session_id):
                pass

            async def connect(self):
                pass

            async def close(self):
                pass

            async def reattach(self):
                pass

            async def ensure_focus(self):
                pass

            async def navigate(self, url):
                test.events.append(("navigate", url))
                test.page_url = url

            async def click(self, x, y):
                test.events.append(("click", x, y))

            async def type_text(self, text):
                test.events.append(("type", text))

            async def key(self, key, code):
                test.events.append(("key", key))

            async def wheel(self, x, y, dx, dy):
                test.events.append(("wheel", dx, dy))

            async def call(self, method, params=None):
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "F", "url": test.page_url}}}
                if "activeElement" in (params or {}).get("expression", "")[:200]:
                    return {"result": {"value": False}}
                page = {"url": test.script_url or test.page_url, "title": "page"}
                page["els"] = []
                return {"result": {"value": page}}

        app = FastAPI()
        app.include_router(browser_drive.router)
        server = TestClient(app)

        def urlopen(req, timeout=None):
            path = req.full_url.removeprefix("http://127.0.0.1:8000")
            res = server.request(
                req.get_method(),
                path,
                content=req.data,
                headers={"Content-Type": "application/json"},
            )
            return io.BytesIO(res.content)

        model = ScriptedModel()
        spec = {"provider": "openai", "model": "scripted"}
        for target, name, value in (
            (urllib.request, "urlopen", urlopen),
            (browser_view, "CDPBridge", Chrome),
            (browser_view, "_grid_live_session", lambda: "session-1"),
            (deep_chat, "build_model", lambda prefer=None: (model, spec)),
        ):
            self.enterContext(patch.object(target, name, value))

    def chat(self, thread, *args):
        """One real chat command. Returns (exit code, approval requested)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = deep_chat.main(["deep_chat.py", REPO, thread, *args])
        return code, "INTERRUPT:" in out.getvalue()

    def act(self, thread, *calls):
        """A turn where the model makes these browser_act calls."""
        STEPS[:] = [("browser_act", args) for args in calls]
        return self.chat(thread, PROMPT)

    def test_validation_accepts_an_origin_and_normalises_it(self):
        for raw, want in (
            ("https://github.com", "https://github.com"),
            ("HTTPS://GitHub.com:443", "https://github.com"),
            ("http://localhost:3000", "http://localhost:3000"),
        ):
            ok, text = deep_chat.validate_proposal({"kind": "browser", "origin": raw})
            self.assertTrue(ok, text)
            self.assertEqual(text, f"PROPOSE browser\nORIGIN: {want}\nEND PROPOSE")

    def test_validation_rejects_anything_that_is_not_a_bare_origin(self):
        for raw in (
            "",
            None,
            "github.com",
            "https://github.com/",
            "https://github.com/arii",
            "https://github.com?q=1",
            "https://user@github.com",
            "https://user:pw@github.com",
            "ftp://github.com",
            "javascript://github.com",
            "https://github.com:0",
            "https://github.com:70000",
            "https://github.com ",
            "https://github.com\n",
            "https://git hub.com",
            "https://github.com.",
        ):
            args = {"kind": "browser", "origin": raw}
            ok, text = deep_chat.validate_proposal(args)
            self.assertFalse(ok, raw)
            self.assertTrue(text.startswith("REJECTED:"), text)
            outcome = proposals.execute_proposal(args, REPO, REPO, "p:0", self.thread)
            self.assertTrue(outcome["skipped"], raw)

    def test_page_urls_map_to_their_origin_or_fail(self):
        self.assertEqual(
            browser_origins.origin_of_url("https://GitHub.com:443/a?b#c"), GITHUB
        )
        for url in ("about:blank", "chrome://settings", "https://a@evil.com/", ""):
            with self.assertRaises(ValueError):
                browser_origins.origin_of_url(url)

    def test_input_is_refused_before_approval_and_nothing_reaches_the_browser(self):
        code, asked = self.act(
            self.thread,
            {"op": "type", "text": "text chosen by the model"},
            {"op": "click", "x": 640, "y": 480},
            {"op": "key", "key": "Enter"},
        )
        self.assertEqual((code, asked), (0, False))
        self.assertEqual(self.events, [])

    def test_refusal_names_the_site_and_how_to_ask(self):
        refusal = deep_chat.browser_input_refusal(self.thread, "grid")
        self.assertIn(GITHUB, refusal)
        self.assertIn(f"propose_action(kind='browser', origin='{GITHUB}')", refusal)

    def test_navigate_and_wheel_are_never_gated(self):
        url = "https://example.org/docs"
        self.act(
            self.thread,
            {"op": "navigate", "url": url},
            {"op": "wheel", "dx": 0, "dy": 300},
        )
        self.assertEqual(self.events, [("navigate", url), ("wheel", 0, 300)])

    def test_approval_covers_the_site_for_the_rest_of_the_thread_only(self):
        STEPS[:] = [("propose_action", {"kind": "browser", "origin": GITHUB})]
        code, asked = self.chat(self.thread, PROMPT)
        self.assertEqual((code, asked), (deep_chat.EXIT_NEEDS_APPROVAL, True))
        args = {"kind": "browser", "origin": GITHUB}
        pending = proposals.execute_proposals([(0, args)], self.thread, REPO, REPO)
        self.assertFalse(pending[0]["ok"])

        # The model goes on in the resumed turn, right after the approval.
        STEPS[:] = [("browser_act", {"op": "type", "text": "hello"})]
        code, asked = self.chat(self.thread, "--resume", "approve")
        self.assertEqual((code, asked), (0, False))
        self.assertEqual(self.events, [("type", "hello")])
        done = proposals.execute_proposals([(0, args)], self.thread, REPO, REPO)
        self.assertEqual((done[0]["ok"], done[0]["target"]), (True, GITHUB))
        self.assertIn(GITHUB, proposals.format_suffix(done))

        self.act(
            self.thread,
            {"op": "click", "x": 1, "y": 2},
            {"op": "key", "key": "Enter"},
        )
        self.assertEqual(self.events[1:], [("click", 1, 2), ("key", "Enter")])

        del self.events[:]
        self.act("other-" + self.thread, {"op": "type", "text": "other thread"})
        self.assertEqual(self.events, [])

        self.page_url = "https://gist.github.com/new"
        self.act(self.thread, {"op": "type", "text": "other site"})
        self.assertEqual(self.events, [])

    def test_a_rejected_card_approves_nothing(self):
        STEPS[:] = [("propose_action", {"kind": "browser", "origin": GITHUB})]
        self.chat(self.thread, PROMPT)
        STEPS[:] = [("browser_act", {"op": "type", "text": "hello"})]
        self.chat(self.thread, "--resume", "reject")
        self.assertEqual(self.events, [])
        self.assertFalse(browser_origins.is_approved(self.thread, GITHUB))

    def test_a_page_that_fakes_document_url_is_judged_by_its_real_site(self):
        browser_origins.approve(self.thread, GITHUB)
        self.page_url = "https://evil.example/login"
        self.script_url = GITHUB + "/login"
        self.act(self.thread, {"op": "type", "text": "secret"})
        self.assertEqual(self.events, [])

    def test_unknown_current_page_fails_closed(self):
        browser_origins.approve(self.thread, GITHUB)
        for url in ("about:blank", "chrome://newtab/", "file:///etc/passwd"):
            self.page_url = url
            self.act(self.thread, {"op": "type", "text": "hello"})
            self.assertEqual(self.events, [], url)

    def test_unreadable_browser_fails_closed(self):
        browser_origins.approve(self.thread, GITHUB)
        with (
            patch.object(browser_view, "_grid_live_session", lambda: None),
            patch.object(browser_view, "_viewer_claim", lambda: None),
        ):
            refusal = deep_chat.browser_input_refusal(self.thread, "grid")
        self.assertTrue(refusal.startswith("REJECTED: cannot tell"), refusal)

    def test_tools_built_without_a_thread_refuse_input(self):
        refusal = deep_chat.browser_input_refusal(None, "grid")
        self.assertTrue(refusal.startswith("REJECTED:"), refusal)


if __name__ == "__main__":
    unittest.main()
