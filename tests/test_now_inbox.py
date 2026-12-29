"""The all-repos feed has to answer before the Now page stops waiting.

Real reads over 22 stand-in checkouts, with git, td and gh faked. Every
wait is a tenth of the real one: a command takes 10 ms for 0.1 s, a hung
call ends at a tenth of its own timeout, and the page's 30 s is 3 s.
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from backend.api.cache import SWRCache
from backend.api.routers import attention, inbox, pulls

REPOS = [f"repo{i:02d}" for i in range(22)]
SCALE = 0.1
PAGE_WAIT = 30 * SCALE  # API_TIMEOUT_MS in frontend/src/apiClient.ts
PR = {
    "number": 1,
    "title": "A change",
    "url": "u",
    "isDraft": False,
    "updatedAt": "2026-12-01T00:00:00Z",
}


class AllReposFeed(unittest.TestCase):
    def setUp(self):
        self.hung = None
        root = self.enterContext(tempfile.TemporaryDirectory())
        for name in REPOS:
            os.makedirs(os.path.join(root, "repos", name, ".git"))
        env = {
            "BUTTONS_REPOS_DIR": os.path.join(root, "repos"),
            "BACKEND_STACK_DIR": os.path.join(root, "none"),
            "BUTTONS_STACK": root,
            "BUTTONS_LEDGER_PATH": os.path.join(root, "ledger.jsonl"),
            "DEEP_AGENT_STATE_DIR": root,
        }
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch("subprocess.run", self.run_command),
            mock.patch.object(attention, "ollama_up", lambda: True),
            mock.patch.object(attention, "_WF_CACHE", {}),
            mock.patch.object(pulls, "_PRS_CACHE", SWRCache()),
            mock.patch.object(inbox, "_INBOX_CACHE", SWRCache()),
        ):
            self.enterContext(patcher)

    def run_command(self, argv, timeout=None, **_):
        line = " ".join(argv)
        if self.hung and self.hung in line and argv[0] != "git":
            time.sleep(timeout * SCALE)
            raise subprocess.TimeoutExpired(argv, timeout)
        time.sleep(0.1 * SCALE)
        out = ""
        if "pr list" in line:
            out = json.dumps([PR])
        elif "issue list" in line:
            out = json.dumps([{"number": 2, "title": "An issue"}])
        elif "workflow-runs" in line:
            out = json.dumps({"workflow_runs": []})
        return subprocess.CompletedProcess(argv, 0, out, "")

    def feed(self):
        started = time.monotonic()
        feed = inbox.inbox("all")
        return feed, time.monotonic() - started

    def test_22_repos_answer_in_time(self):
        feed, took = self.feed()
        self.assertEqual(feed["unchecked"], [])
        self.assertEqual(len(feed["prs"]), 22)
        self.assertEqual(len(feed["issues"]), 22)
        self.assertLess(took, PAGE_WAIT)

    def test_one_hung_repo_is_named_and_the_rest_answer_in_time(self):
        self.hung = "arii/repo07"
        feed, took = self.feed()
        self.assertEqual(feed["unchecked"], ["repo07"])
        self.assertEqual(len(feed["prs"]), 21)
        self.assertLess(took, PAGE_WAIT)


if __name__ == "__main__":
    unittest.main()
