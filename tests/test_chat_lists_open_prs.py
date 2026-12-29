"""The chat's PR tool can list a repo's open pull requests and issues."""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from backend.shared import s5tools

PRS = [
    {
        "number": 7,
        "title": "Add search",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        "updatedAt": "2026-12-29T10:00:00Z",
        "author": {"login": "arii"},
    },
    {
        "number": 8,
        "title": "Try a new layout",
        "isDraft": True,
        "reviewDecision": "",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
        "updatedAt": "2026-12-01T10:00:00Z",
        "author": {"login": "arii"},
    },
]


def gh(stdout="", code=0, stderr=""):
    done = SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
    return mock.patch.object(s5tools.subprocess, "run", return_value=done)


class ChatListsOpenPrs(unittest.TestCase):
    def test_each_pull_request_gets_a_line_with_its_state(self):
        with gh(json.dumps(PRS)) as run:
            text = s5tools.list_open("prs", "glossy")
        self.assertEqual(run.call_args.args[0][:3], ["gh", "pr", "list"])
        self.assertIn("arii/glossy", run.call_args.args[0])
        lines = text.splitlines()
        self.assertEqual(lines[0], "2 open pull requests in arii/glossy:")
        self.assertIn(
            "#7 Add search: READY TO MERGE (CI passing; review approved", lines[1]
        )
        self.assertIn("#8 Try a new layout: NOT READY: draft (no CI;", lines[2])

    def test_open_is_not_ready(self):
        base = {**PRS[0], "isDraft": False}
        cases = [
            ({"isDraft": True, "mergeStateStatus": "BEHIND"}, "NOT READY: draft"),
            ({"mergeStateStatus": "BEHIND"}, "NOT READY: behind the base branch"),
            ({"mergeStateStatus": "DIRTY"}, "NOT READY: has merge conflicts"),
            ({"mergeStateStatus": None}, "NOT READY: merge state unknown"),
            (
                {"statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": None}]},
                "NOT READY: CI running",
            ),
            ({"statusCheckRollup": []}, "READY TO MERGE"),
        ]
        for over, want in cases:
            self.assertEqual(s5tools._pr_verdict({**base, **over}), want)

    def test_a_release_pull_request_says_what_merging_does(self):
        row = {**PRS[0], "headRefName": "release-please--branches--main"}
        with gh(json.dumps([row])):
            text = s5tools.list_open("prs", "boomtick")
        self.assertIn("RELEASE PR: merging it publishes a new version", text)

    def test_issues_and_an_empty_list(self):
        issues = [
            {
                "number": 3,
                "title": "Fix it",
                "labels": [{"name": "bug"}],
                "updatedAt": "2026-12-02T00:00:00Z",
            }
        ]
        with gh(json.dumps(issues)):
            self.assertIn(
                "#3 Fix it [bug] (changed 2026-12-02)",
                s5tools.list_open("issues", "glossy"),
            )
        with gh("[]"):
            self.assertEqual(
                s5tools.list_open("prs", "glossy"),
                "No open pull requests in arii/glossy.",
            )

    def test_a_failure_is_one_error_line(self):
        with gh(code=1, stderr="HTTP 404: Not Found\nmore"):
            self.assertEqual(
                s5tools.list_open("prs", "glossy"), "PR_ERROR: HTTP 404: Not Found"
            )
        self.assertTrue(
            s5tools.list_open("prs", "not a repo").startswith("PR_ERROR: bad repo")
        )


if __name__ == "__main__":
    unittest.main()
