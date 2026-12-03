"""Scheduled jobs use the canonical repository registry at dispatch time."""

import unittest
from unittest.mock import patch

from backend.api.routers import jobs
from backend.core import git_helpers


class ActionScheduleRepos(unittest.TestCase):
    def test_tick_claims_the_canonical_repo_and_records_an_unknown_repo(self):
        rows = [
            {"name": "sf-promises", "full": "arii/sf-promises"},
            {"name": "sfp-recover", "full": "arii/sf-promises"},
        ]
        schedule = {"action": "check-notifications", "cadence": "daily", "next_run": 1}
        state = {
            "alias": {**schedule, "repo": "sfp-recover"},
            "unknown": {**schedule, "repo": "unknown"},
        }
        with (
            patch.object(git_helpers, "list_repos", return_value=rows),
            patch.object(jobs, "load_action_schedules", return_value=state),
            patch.object(jobs, "save_action_schedules") as save,
        ):
            claimed = jobs._claim_due_action_schedules(2)

        self.assertEqual(
            [(sid, row["repo"]) for sid, row in claimed], [("alias", "sf-promises")]
        )
        self.assertEqual(state["alias"]["repo"], "sf-promises")
        self.assertEqual(
            state["unknown"]["last_result"],
            {"ok": False, "at": 2, "error": "unknown repo"},
        )
        self.assertEqual(
            state["unknown"]["next_run"], 2 + jobs.ACTION_SCHEDULE_INTERVALS["daily"]
        )
        save.assert_called_once_with(state)
