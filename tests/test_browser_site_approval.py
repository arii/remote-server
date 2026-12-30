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
    BROWSER_RUNS_FILE=os.path.join(STATE, "runs.jsonl"),
    AGENT_CONTROL_STATE_FILE=os.path.join(STATE, "control.json"),
)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from backend import proposals, skill_replay  # noqa: E402
from backend.agents import deep_chat  # noqa: E402
from backend.api.routers import browser_drive, browser_view  # noqa: E402
from backend.browser_safety import BrowserDriverError  # noqa: E402
from backend.shared import browser_origins  # noqa: E402
from backend import skill_drivers  # noqa: E402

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
        # Frames inside the page: id -> address. A click lands in
        # click_frame and the keyboard focus sits in focus_frame. An id
        # with no address here is a frame Chrome runs in another process.
        self.frames = {}
        self.click_frame = None
        self.focus_frame = None
        self.last_refusal = ""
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
                params = params or {}
                if method == "Page.getFrameTree":
                    children = [
                        {"frame": {"id": fid, "url": url}}
                        for fid, url in test.frames.items()
                    ]
                    top = {"id": "F", "url": test.page_url}
                    return {"frameTree": {"frame": top, "childFrames": children}}
                if method == "DOM.getNodeForLocation":
                    inside = test.click_frame in test.frames
                    return {
                        "backendNodeId": 1,
                        "frameId": test.click_frame if inside else "F",
                    }
                if method == "Page.createIsolatedWorld":
                    return {"executionContextId": params["frameId"]}
                if method == "DOM.describeNode":
                    if "backendNodeId" in params:
                        # A frame in another process shows as the frame
                        # element, naming a frame the tree does not list.
                        if test.click_frame and test.click_frame not in test.frames:
                            return {"node": {"frameId": test.click_frame}}
                        return {"node": {}}
                    if params["objectId"] == "F" and test.focus_frame:
                        return {"node": {"frameId": test.focus_frame}}
                    return {"node": {}}
                if "contextId" in params:
                    return {"result": {"objectId": params["contextId"]}}
                if "activeElement" in params.get("expression", "")[:200]:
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
            if res.status_code == 403:
                test.last_refusal = res.json()["detail"]
            return io.BytesIO(res.content)

        self.server = server

        model = ScriptedModel()
        spec = {"provider": "openai", "model": "scripted"}
        for target, name, value in (
            (urllib.request, "urlopen", urlopen),
            (browser_view, "CDPBridge", Chrome),
            (browser_view, "_grid_live_session", lambda: "session-1"),
            (
                deep_chat,
                "build_model",
                lambda prefer=None, session_id=None: (model, spec),
            ),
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
        self.act(self.thread, {"op": "type", "text": "hello"})
        self.assertIn(GITHUB, self.last_refusal)
        self.assertIn(
            f"propose_action(kind='browser', origin='{GITHUB}')", self.last_refusal
        )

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

    def test_the_server_refuses_a_thread_even_when_the_agent_does_not_check(self):
        body = {"op": "type", "text": "hello", "thread_id": self.thread}
        res = self.server.post("/api/browser/drive", json=body)
        self.assertEqual(res.status_code, 403)
        self.assertIn(GITHUB, res.json()["detail"])
        self.assertEqual(self.events, [])

    def test_grid_skill_driver_uses_the_same_session_gate(self):
        driver = skill_drivers.GridCDPDriver()
        with self.assertRaises(BrowserDriverError):
            driver.type_text("no session")
        driver = skill_drivers.GridCDPDriver(self.thread)
        with self.assertRaises(BrowserDriverError):
            driver.type_text("not approved")
        self.assertEqual(self.events, [])

        browser_origins.approve(self.thread, GITHUB)
        driver.type_text("hello")
        self.assertEqual(self.events, [("type", "hello")])

    def test_replay_marks_a_driver_refusal_as_not_executed(self):
        result = skill_replay.run_skill(
            {
                "skill": "approval-gate",
                "version": 1,
                "source_url": GITHUB,
                "steps": [
                    {
                        "n": 1,
                        "action": "type",
                        "selector": "[data-testid='name']",
                        "value": "hello",
                        "check": {"type": "value_equals", "expected": "hello"},
                    }
                ],
            },
            skill_drivers.GridCDPDriver(self.thread),
        )
        self.assertFalse(result["passed"])
        self.assertFalse(result["steps"][0]["executed"])
        self.assertEqual(self.events, [])

    def test_tools_built_without_a_thread_refuse_input(self):
        built = deep_chat.build_tools(STATE, include_browser=True, thread_id=None)
        tools = {t.name: t for t in built}
        out = tools["browser_act"].invoke({"op": "type", "text": "hello"})
        self.assertIn("REJECTED:", out)
        self.assertEqual(self.events, [])

    def test_a_click_into_a_frame_from_another_site_is_refused(self):
        browser_origins.approve(self.thread, GITHUB)
        self.click_frame = "pay-widget"
        self.act(self.thread, {"op": "click", "x": 10, "y": 10})
        self.assertEqual(self.events, [])
        self.assertIn("another site", self.last_refusal)

    def test_typing_while_another_sites_frame_has_focus_is_refused(self):
        browser_origins.approve(self.thread, GITHUB)
        self.focus_frame = "login-widget"
        self.act(
            self.thread,
            {"op": "type", "text": "secret"},
            {"op": "key", "key": "Enter"},
        )
        self.assertEqual(self.events, [])

    def test_a_frame_on_another_origin_needs_its_own_approval(self):
        browser_origins.approve(self.thread, GITHUB)
        gist = "https://gist.github.com"
        self.frames = {"G": gist + "/embed", "blank": "about:blank"}
        self.click_frame = "G"
        self.act(self.thread, {"op": "click", "x": 10, "y": 10})
        self.assertEqual(self.events, [])
        self.assertIn(gist, self.last_refusal)

        browser_origins.approve(self.thread, gist)
        self.focus_frame = "G"
        self.act(
            self.thread,
            {"op": "click", "x": 10, "y": 10},
            {"op": "type", "text": "hello"},
        )
        self.assertEqual(self.events, [("click", 10, 10), ("type", "hello")])

    def test_an_approval_ends_after_its_time(self):
        browser_origins.approve(self.thread, GITHUB)
        late = browser_origins.time.time() + browser_origins.APPROVAL_MAX_AGE_S + 1
        with patch.object(browser_origins.time, "time", lambda: late):
            self.assertFalse(browser_origins.is_approved(self.thread, GITHUB))
            self.assertEqual(browser_origins.approved(self.thread), [])
            self.act(self.thread, {"op": "type", "text": "hello"})
        self.assertEqual(self.events, [])

    def test_the_operator_can_take_an_approval_back(self):
        browser_origins.approve(self.thread, GITHUB)
        listed = self.server.get(
            "/api/browser/approvals", params={"session_id": self.thread}
        ).json()["approvals"]
        self.assertEqual([a["origin"] for a in listed], [GITHUB])
        self.assertEqual(
            listed[0]["expires_at"] - listed[0]["approved_at"],
            browser_origins.APPROVAL_MAX_AGE_S,
        )

        body = {"session_id": self.thread, "origin": "HTTPS://GitHub.com:443"}
        res = self.server.post("/api/browser/approvals/revoke", json=body).json()
        self.assertEqual((res["revoked"], res["origin"]), (True, GITHUB))
        self.act(self.thread, {"op": "type", "text": "hello"})
        self.assertEqual(self.events, [])
        again = self.server.post("/api/browser/approvals/revoke", json=body).json()
        self.assertFalse(again["revoked"])

    def test_the_card_names_the_site_as_it_is_stored(self):
        from backend.api.routers import chat

        request = {"args": {"kind": "browser", "origin": "HTTPS://GitHub.com:443"}}
        record = {
            "value": {"action_requests": [request]},
            "approval_id": "a",
            "proposals": [],
        }
        shown = chat._approval_payload("s", record)["action_requests"][0]["args"]
        self.assertEqual(shown["origin"], GITHUB)
        self.assertEqual(request["args"]["origin"], "HTTPS://GitHub.com:443")


if __name__ == "__main__":
    unittest.main()
