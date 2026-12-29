"""An alert recorded with no repo belongs to this server's own repo."""

import time
import unittest

from backend.api.routers import attention

SOURCES = {
    "failed_jobs": [{"id": "j1", "name": "deploy", "error": "boom"}],
    "failing_schedules": [],
    "restart_loops": [],
    "failed_webhooks": [],
    "skipped_webhooks": [],
    "pending_approvals": [],
    "skill_problems": [],
    "failover_budget": None,
}


def ids(name):
    return [i["id"] for i in attention._assemble_items(name, time.time(), SOURCES, {})]


class LegacyAlertRepo(unittest.TestCase):
    def test_it_shows_under_the_home_repo_only(self):
        self.assertIn("job-j1", ids("remote-server"))
        self.assertNotIn("job-j1", ids("SAD"))

    def test_the_all_repos_page_files_it_under_the_home_repo(self):
        health = {"SAD": {}, "boomtick": {}, "remote-server": {}}
        items = attention.rollup_items(health, SOURCES)
        job = [i for i in items if i["id"] == "job-j1"]
        self.assertEqual([i["repo"] for i in job], ["remote-server"])


if __name__ == "__main__":
    unittest.main()
