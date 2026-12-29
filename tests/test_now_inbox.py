"""repo=all must answer while the page waits, whatever one repo does.

The Now page gives up after 30 seconds. With 22 repos the feed once ran
git on each checkout in turn and waited for the slowest GitHub call, so
the page never loaded.
"""

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import wait
from unittest import mock

from backend.api.cache import SWRCache
from backend.api.routers import attention, deferred, inbox, issues, ops, pulls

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

SOURCES = {
    "failed_jobs": [],
    "failing_schedules": [],
    "restart_loops": [],
    "failed_webhooks": [],
    "skipped_webhooks": [],
    "pending_approvals": [],
    "skill_problems": [],
    "failover_budget": None,
}


def slow(seconds, value):
    def read(name):
        time.sleep(seconds)
        return value

    return read


def settle():
    """Let running reads end before the stand-ins are taken away."""
    wait(list(inbox._reading.values()), timeout=30)
    inbox.invalidate_inbox_cache(reads=True)


class FirstLoad(unittest.TestCase):
    """Every cache empty, as after a restart. Real reads over 22 stand-in
    checkouts, with git, td and gh faked and every wait a tenth of the real
    one: 0.1 s per command, a hung call's own timeout, the page's 30 s."""

    def setUp(self):
        self.hung, self.failing = None, False
        self.now, self.most, self.count = 0, 0, threading.Lock()
        root = self.enterContext(tempfile.TemporaryDirectory())
        for name in REPOS:
            git = os.path.join(root, "repos", name, ".git")
            os.makedirs(git)
            with open(os.path.join(git, "config"), "w") as fh:
                fh.write('[remote "origin"]\n')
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
            mock.patch.object(inbox, "ROLLUP_WAIT", inbox.ROLLUP_WAIT * SCALE),
        ):
            self.enterContext(patcher)
        self.addCleanup(settle)

    def run_command(self, argv, timeout=None, **_):
        with self.count:
            self.now += 1
            self.most = max(self.most, self.now)
        try:
            return self.answer(argv, timeout)
        finally:
            with self.count:
                self.now -= 1

    def answer(self, argv, timeout):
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
            runs = [
                {
                    "id": i,
                    "name": f"W{i}",
                    "conclusion": "failure",
                    "head_branch": "main",
                }
                for i in range(1, 6)
            ]
            out = json.dumps({"workflow_runs": runs if self.failing else []})
        elif line.endswith("/jobs"):
            out = json.dumps({"jobs": []})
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

    def test_folders_that_are_not_on_github_are_left_out(self):
        repos = os.environ["BUTTONS_REPOS_DIR"]
        os.makedirs(os.path.join(repos, "broken", ".git"))
        os.makedirs(os.path.join(repos, "never-pushed", ".git"))
        with open(os.path.join(repos, "never-pushed", ".git", "config"), "w") as fh:
            fh.write("[core]\n")
        self.assertEqual(inbox.list_repo_names(), REPOS)
        self.assertEqual(issues.list_issue_repo_names(), REPOS)

    def test_failing_repos_stay_inside_the_slots(self):
        self.failing = True
        self.feed()
        self.assertGreater(self.most, 1)
        self.assertLessEqual(self.most, inbox.READ_SLOTS)

    def test_one_hung_repo_is_named_and_the_rest_answer_in_time(self):
        self.hung = "arii/repo07"
        feed, took = self.feed()
        self.assertEqual(feed["unchecked"], ["repo07"])
        self.assertEqual(len(feed["prs"]), 21)
        self.assertLess(took, PAGE_WAIT)


class AllReposFeed(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        for target, name, value in (
            (inbox, "list_repo_names", lambda: list(REPOS)),
            (inbox, "read_failures", slow(0, {"workflows": []})),
            (inbox, "read_prs", slow(0, [PR])),
            (inbox, "read_issues", slow(0, [{"number": 2, "title": "An issue"}])),
            (inbox, "ROLLUP_WAIT", 1.0),
            (attention, "read_sources", lambda: SOURCES),
            (attention, "orphan_repo_names", lambda known: []),
        ):
            self.patch(target, name, value)
        self.addCleanup(settle)
        self.addCleanup(self.release.set)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def hang(self, repo, value):
        def read(name):
            if name == repo:
                self.release.wait(30)
            return value

        return read

    def feed(self, within):
        started = time.monotonic()
        feed = inbox.inbox("all")
        self.assertLess(time.monotonic() - started, within)
        return feed

    def test_one_hung_list_is_named_and_the_rest_show(self):
        self.patch(inbox, "read_prs", self.hang("repo07", [PR]))
        feed = self.feed(within=2)
        self.assertEqual(feed["unchecked"], ["repo07"])
        self.assertEqual(len(feed["prs"]), 21)
        # What did answer for that repo still shows.
        self.assertIn("repo07", [i["repo"] for i in feed["issues"]])

    def test_retries_join_the_hung_read(self):
        self.patch(inbox, "read_prs", self.hang("repo07", [PR]))
        self.feed(within=2)
        before = threading.active_count()
        for _ in range(3):
            self.feed(within=2)
        self.assertEqual(threading.active_count(), before)
        # The read the page stopped waiting for still finishes and counts.
        self.release.set()
        self.assertEqual(self.feed(within=2)["unchecked"], [])

    def test_a_page_opened_during_the_startup_warm_joins_it(self):
        calls = []

        def read(name):
            calls.append(name)
            time.sleep(0.3)
            return [PR]

        self.patch(inbox, "read_prs", read)
        warm = threading.Thread(target=inbox.warm_rollup)
        warm.start()
        time.sleep(0.1)
        self.assertEqual(len(self.feed(within=2)["prs"]), 22)
        warm.join()
        self.assertEqual(sorted(calls), REPOS)

    def test_a_repo_without_a_checkout_shows_only_its_failures(self):
        failed = {"workflows": [{"id": 5, "name": "CI", "conclusion": "failure"}]}
        self.patch(attention, "orphan_repo_names", lambda known: ["gone"])
        self.patch(inbox, "read_failures", lambda n: failed if n == "gone" else {})
        feed = self.feed(within=2)
        self.assertEqual([i["repo"] for i in feed["attention"]], ["gone"])
        self.assertNotIn("gone", {r["repo"] for r in feed["prs"] + feed["issues"]})

    def test_changes_during_a_hung_read_add_no_more_reads(self):
        self.patch(inbox, "read_prs", self.hang("repo07", [PR]))
        self.feed(within=2)
        before = threading.active_count()
        for _ in range(5):
            inbox.invalidate_inbox_cache("repo07", reads=True)
            inbox._start_reads([("repo07", "prs")])
        self.assertEqual(threading.active_count(), before)

    def test_a_read_that_cannot_start_is_tried_again_later(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError):
            self.assertEqual(self.feed(within=1)["unchecked"], REPOS)
        self.patch(inbox, "READ_RETRY", 0)
        self.assertEqual(self.feed(within=2)["unchecked"], [])

    def test_a_failure_without_its_jobs_is_read_again_sooner(self):
        calls = []

        def read(name):
            calls.append(name)
            return {"workflows": [], "partial": name == "repo07"}

        self.patch(inbox, "read_failures", read)
        self.feed(within=2)
        later = time.time() + inbox.READ_RETRY + 1
        with mock.patch.object(inbox.time, "time", lambda: later):
            inbox._start_reads([(name, "failures") for name in REPOS])
        time.sleep(0.1)
        self.assertEqual(calls[len(REPOS) :], ["repo07"])

    def test_every_read_hanging_still_answers(self):
        for name in ("read_failures", "read_prs", "read_issues"):
            self.patch(inbox, name, lambda _: self.release.wait(30))
        self.assertEqual(self.feed(within=2)["unchecked"], REPOS)

    def test_a_failed_read_is_named_and_left_alone_for_a_while(self):
        calls = []

        def read(name):
            calls.append(name)
            raise RuntimeError("HTTP 403: rate limit exceeded")

        self.patch(inbox, "read_failures", read)
        self.assertEqual(self.feed(within=2)["unchecked"], REPOS)
        self.feed(within=2)
        self.assertEqual(len(calls), 22)

    def test_an_older_read_shows_with_its_age(self):
        self.feed(within=2)
        read_at = time.time() - 900
        for part in inbox.LISTS:
            key = ("repo07", part)
            inbox._reads[key] = (read_at, inbox._reads[key][1])
        self.patch(inbox, "read_prs", self.hang("repo07", []))
        feed = self.feed(within=2)
        self.assertEqual(feed["older"], [{"repo": "repo07", "read_at": read_at}])
        self.assertEqual(feed["unchecked"], [])
        self.assertEqual(len(feed["prs"]), 22)

    def test_deferring_a_row_keeps_what_github_said(self):
        self.feed(within=2)
        with tempfile.TemporaryDirectory() as tmp:
            path = {"BUTTONS_DEFERRED_PATH": f"{tmp}/deferred.json"}
            with mock.patch.dict(os.environ, path):
                self.patch(inbox, "read_prs", lambda name: 1 / 0)
                body = {"repo": "repo07", "kind": "issue", "number": 2}
                deferred.defer_row(deferred.DeferredRequest(**body))
                feed = self.feed(within=2)
        self.assertEqual(feed["unchecked"], [])
        self.assertEqual(len(feed["prs"]), 22)
        self.assertEqual(len(feed["issues"]), 21)

    def test_a_merge_does_not_come_back_from_a_read_started_before_it(self):
        self.patch(inbox, "read_prs", self.hang("repo07", [PR]))
        self.feed(within=2)
        inbox.invalidate_inbox_cache("arii/repo07", reads=True)
        self.patch(inbox, "read_prs", slow(0, []))
        self.release.set()
        feed = self.feed(within=2)
        self.assertNotIn("repo07", [p["repo"] for p in feed["prs"]])


class AlertsWithoutARepo(unittest.TestCase):
    """Alerts about the server show once, as remote-server. Records
    with no repo show nowhere."""

    SOURCES = {
        "failed_jobs": [{"id": "1", "created_at": 1}],
        "failing_schedules": [{"id": "2", "last_result": {"at": 1}}],
        "restart_loops": [{"name": "c", "service": "c", "restarts": 3, "since": 1}],
        "failed_webhooks": [
            {"id": "4", "ts": 9, "error": "timed out"},
            {"id": "own", "ts": 1, "error": "timed out", "repo": "arii/hrm"},
        ],
        "skipped_webhooks": [{"id": "5", "ts": 1, "detail": "skipped: tree dirty"}],
        "pending_approvals": [{"id": "6", "ts": 1}],
        "skill_problems": ["x changed"],
        "failover_budget": {"spent_usd": 0, "cap_usd": 1},
    }

    def items(self, names):
        with mock.patch.object(attention, "_read_snooze", dict):
            found = attention.rollup_items(dict.fromkeys(names), self.SOURCES)
        return sorted((i["id"], i["repo"]) for i in found)

    def test_they_go_to_remote_server_whatever_repos_are_listed(self):
        names = ["SAD", "hrm", "remote-server"]
        items = self.items(names)
        self.assertEqual(len(items), 4)
        # Its own failure is not lost to the one with the same words.
        self.assertEqual([i for i, repo in items if repo == "hrm"], ["webhook-own"])
        self.assertNotIn("SAD", [repo for _, repo in items])
        self.assertEqual(items, self.items(names[::-1]))
        # Also with SAD gone, and with remote-server itself not listed.
        self.assertEqual(items, self.items(["hrm", "remote-server"]))
        self.assertEqual(items, self.items(["SAD", "hrm"]))
        self.assertEqual(items, self.items(["hrm"]))

    def test_one_repo_on_its_own_still_shows_them(self):
        with mock.patch.object(attention, "read_sources", lambda: self.SOURCES):
            found = attention._assemble_items("SAD", 1.0, health={})
        self.assertEqual(len(found), 3)


class WorkflowHealth(unittest.TestCase):
    def test_says_when_the_failing_jobs_could_not_be_read(self):
        runs = json.dumps(
            {"workflow_runs": [{"id": 5, "name": "CI", "conclusion": "failure"}]}
        )
        for jobs, partial in (
            (RuntimeError("timed out"), True),
            ('{"jobs": []}', False),
        ):
            with mock.patch("backend.exec.engine.td_run", side_effect=[runs, jobs]):
                health = ops.fetch_workflow_health("a", "arii/a")
            self.assertEqual(health["total_failing"], 1)
            self.assertEqual(health["partial"], partial)


if __name__ == "__main__":
    unittest.main()
