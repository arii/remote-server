"""Task router tier selection and the dispatch routing helper.

The supervisor runs with the pipeline checkout on PYTHONPATH (see
docs/twt-queue.md) so dispatch-time tier routing imports the same way in
production as under pytest. When the router cannot be imported, the attempt
keeps its start tier and warns loudly instead of degrading silently into
wasted default attempts.
"""

import importlib.util
import io
import os
import sys
import unittest
from unittest import mock

from backend.shared.cli import repo_root
from backend.shared import task_router

_RUNNER = os.path.join(repo_root(), "scripts", "queue_runner.py")
_spec = importlib.util.spec_from_file_location("queue_runner_under_test", _RUNNER)
qr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qr)


def make_issue(*files, title="Test issue", body=""):
    text = " ".join(files)
    return {"title": title, "body": f"{body}\nTarget files: {text}"}


class TestSuggestedTier(unittest.TestCase):
    def test_many_files_routes_strong(self):
        issue = make_issue("a.py", "b.py", "c.py", "d.py", title="Cut unit tests")
        decision = task_router.route_issue(issue)
        self.assertEqual(decision["tier"], "strong")
        self.assertEqual(decision["tier_rule"], "task:many_files")

    def test_two_files_stays_default(self):
        issue = make_issue("ci.yml", "lint.py", title="Align lint commands")
        decision = task_router.route_issue(issue)
        self.assertEqual(decision["tier"], "default")

    def test_architectural_routes_strong(self):
        issue = {"title": "Refactor the router", "body": "redesign the flow"}
        decision = task_router.route_issue(issue)
        self.assertEqual(decision["tier"], "strong")
        self.assertEqual(decision["tier_rule"], "task:architectural")


class TestRouteStartTier(unittest.TestCase):
    def test_hard_task_upgrades_default_to_strong(self):
        fresh = make_issue("a.py", "b.py", "c.py")
        tier, reason, routing = qr.route_start_tier(
            fresh, "default", "default", "o/r#1", "default"
        )
        self.assertEqual(tier, "strong")
        self.assertIn("task:many_files", reason)
        self.assertNotIn("error", routing)

    def test_never_lowes_strong_tier(self):
        fresh = make_issue("a.py")
        tier, reason, routing = qr.route_start_tier(
            fresh, "strong", "label:strong", "o/r#1", "strong"
        )
        self.assertEqual((tier, reason), ("strong", "label:strong"))
        self.assertNotIn("error", routing)

    def test_router_failure_warns_loud_and_keeps_tier(self):
        fresh = make_issue("a.py", "b.py", "c.py")
        err = io.StringIO()
        with (
            mock.patch.dict(sys.modules, {"backend.shared": None}),
            mock.patch.object(sys, "stderr", err),
        ):
            tier, reason, routing = qr.route_start_tier(
                fresh, "default", "default", "o/r#1", "default"
            )
        self.assertEqual((tier, reason), ("default", "default"))
        self.assertIn("error", routing)
        self.assertIn("WARNING o/r#1 task router unavailable", err.getvalue())


if __name__ == "__main__":
    unittest.main()
