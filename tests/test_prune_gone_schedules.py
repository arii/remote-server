"""Default schedules of a repo that is gone are deleted, others stay."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.api.routers import jobs
from backend.core import git_helpers, repos


def sched(action, repo):
    return {"action": action, "repo": repo, "enabled": True, "last_result": {}}


class PruneGoneSchedules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repos = os.path.join(self.tmp.name, "repos")
        for name in ("boomtick", "feels"):
            os.makedirs(os.path.join(self.repos, name, ".git"))
        self.path = os.path.join(self.tmp.name, "schedules.json")
        env = {"BUTTONS_JOBS_SCHEDULE_PATH": self.path, "BUTTONS_REPOS_DIR": self.repos}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        archived = mock.patch.object(
            git_helpers, "archived_repo_names", lambda *a, **k: frozenset({"feels"})
        )
        archived.start()
        self.addCleanup(archived.stop)

    def save(self, state):
        jobs.save_action_schedules(state)
        jobs._save_notify_seeded(["boomtick", "feels", "sfp-weekday"])

    def test_gone_and_archived_repos_lose_their_default_schedules(self):
        self.save(
            {
                "a": sched("check-notifications", "boomtick"),
                "b": sched("check-notifications", "sfp-weekday"),
                "c": sched("supervise", "arii/sfp-weekday"),
                "d": sched("autofile-scan", "feels"),
                "e": sched("check-notifications", "remote-server"),
                "f": sched("deploy", "sfp-weekday"),
            }
        )
        self.assertEqual(jobs._prune_gone_seed_schedules(), 3)
        self.assertEqual(sorted(jobs.load_action_schedules()), ["a", "e", "f"])
        self.assertEqual(jobs._load_notify_seeded(), ["boomtick"])

    def test_nothing_is_deleted_when_the_repos_folder_is_missing(self):
        self.save({"a": sched("check-notifications", "boomtick")})
        unmounted = Path(self.tmp.name) / "unmounted"
        with mock.patch.object(repos, "get_repos_dir", lambda: unmounted):
            self.assertEqual(jobs._prune_gone_seed_schedules(), 0)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)), ["a"])


if __name__ == "__main__":
    unittest.main()
