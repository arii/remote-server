import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class LaneDispatchTestCase(unittest.TestCase):
    """Retained Queue history contract (#2019): the frozen dispatch
    snapshot is read-only history for /api/dispatch and attention."""

    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.snapshot = Path(directory) / "dispatch_queue.json"
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {"BUTTONS_DISPATCH_QUEUE_PATH": str(self.snapshot)},
            )
        )

    def _write(self, payload) -> str:
        text = json.dumps(payload)
        self.snapshot.write_text(text, encoding="utf-8")
        return text

    def test_missing_snapshot_reads_as_empty_queue(self):
        from backend import lane_dispatch

        self.assertEqual(lane_dispatch.queue_list(), [])

    def test_snapshot_is_read_without_changing_its_bytes(self):
        from backend import lane_dispatch

        original = self._write({"items": []})
        lane_dispatch.queue_list()
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), original)

    def test_running_items_become_failed_and_unknown_states_queue(self):
        from backend import lane_dispatch

        self._write(
            {
                "items": [
                    {
                        "repo": "arii/remote-server",
                        "issue": 7,
                        "state": "running",
                        "added_at": 10.0,
                        "title": "was live at restart",
                    },
                    {
                        "repo": "arii/remote-server",
                        "issue": 3,
                        "state": "mystery",
                        "added_at": 5.0,
                    },
                    {
                        "repo": "arii/remote-server",
                        "issue": 9,
                        "state": "done",
                        "added_at": 20.0,
                        "detail": "shipped",
                        "artifact_url": "https://example.invalid/pr/1",
                    },
                    {"repo": "", "issue": 1, "state": "done"},
                    {"repo": "arii/remote-server", "issue": "9", "state": "done"},
                ]
            }
        )
        items = lane_dispatch.queue_list()
        self.assertEqual([item["issue"] for item in items], [3, 7, 9])
        by_issue = {item["issue"]: item for item in items}
        self.assertEqual(by_issue[7]["state"], "failed")
        self.assertEqual(by_issue[7]["detail"], lane_dispatch.RESTART_DETAIL)
        self.assertEqual(by_issue[3]["state"], "queued")
        self.assertEqual(by_issue[3]["title"], "")
        self.assertEqual(by_issue[9]["state"], "done")
        self.assertEqual(by_issue[9]["detail"], "shipped")

    def test_malformed_snapshot_fails_loudly(self):
        from backend import lane_dispatch

        self._write({"items": {"not": "a list"}})
        with self.assertRaises(ValueError):
            lane_dispatch.queue_list()

    def test_dispatch_endpoint_serves_the_same_items(self):
        from backend import lane_dispatch
        from backend.api.routers.dispatch import queue

        self._write(
            {
                "items": [
                    {
                        "repo": "arii/boomtick",
                        "issue": 42,
                        "state": "done",
                        "added_at": 1.0,
                    }
                ]
            }
        )
        self.assertEqual(queue()["items"], lane_dispatch.queue_list())
        self.assertEqual(queue()["items"][0]["issue"], 42)
