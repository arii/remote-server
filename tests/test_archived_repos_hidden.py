"""A repo GitHub marks archived is not listed, even with a checkout."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from backend.api.routers import attention
from backend.core import git_helpers


def checkouts(root, names):
    for name in names:
        (Path(root) / name / ".git").mkdir(parents=True)


class ArchivedReposHidden(unittest.TestCase):
    def test_an_archived_repo_is_left_out(self):
        with tempfile.TemporaryDirectory() as root:
            checkouts(root, ["SAD", "boomtick"])
            found = git_helpers.checkout_dirs(
                root, Path(root) / "none", archived=frozenset({"SAD"})
            )
        self.assertEqual([name for name, _ in found], ["boomtick"])

    def test_the_answer_is_kept_and_a_failed_read_changes_nothing(self):
        calls = []

        def ok(argv, **_):
            calls.append(argv)
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([{"name": "SAD"}]), stderr=""
            )

        def broken(argv, **_):
            calls.append(argv)
            return SimpleNamespace(returncode=1, stdout="", stderr="no network")

        git_helpers._archived.update(names=frozenset(), next=0.0)
        self.addCleanup(git_helpers._archived.update, names=frozenset(), next=0.0)
        self.assertEqual(git_helpers.archived_repo_names(ok, now=0), {"SAD"})
        self.assertEqual(git_helpers.archived_repo_names(broken, now=10), {"SAD"})
        self.assertEqual(len(calls), 1)
        late = git_helpers.ARCHIVED_TTL + 1
        with self.assertLogs(git_helpers.logger, "WARNING"):
            self.assertEqual(git_helpers.archived_repo_names(broken, now=late), {"SAD"})
        self.assertEqual(len(calls), 2)

    def test_an_archived_repo_with_a_failing_schedule_is_not_an_orphan(self):
        patches = {
            "list_archived_repo_names": lambda: frozenset({"feels"}),
            "list_failing_schedules": lambda: [{"repo": "feels"}, {"repo": "gone"}],
            "list_failed_jobs": lambda: [],
        }
        for name, value in patches.items():
            self.addCleanup(setattr, attention, name, getattr(attention, name))
            setattr(attention, name, value)
        self.assertEqual(attention.orphan_repo_names(["boomtick"]), ["gone"])


if __name__ == "__main__":
    unittest.main()
