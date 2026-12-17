"""Frozen dispatch snapshot states (#2044).

The snapshot file is the real input; queue_list must present
queued work in it as retired terminal history, because dispatch
was retired and nothing will ever run it.
"""

from __future__ import annotations

import json

from backend import lane_dispatch


def _seed(tmp_path, monkeypatch, items):
    path = tmp_path / "dispatch_queue.json"
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    monkeypatch.setenv("BUTTONS_DISPATCH_QUEUE_PATH", str(path))
    return lane_dispatch.queue_list()


def test_queued_and_unknown_states_become_retired(tmp_path, monkeypatch):
    items = _seed(
        tmp_path,
        monkeypatch,
        [
            {"repo": "tech-dancer", "issue": 4835, "state": "queued", "added_at": 100},
            {"repo": "portfolio", "issue": 380, "state": "mystery", "added_at": 90},
            {
                "repo": "boomtick",
                "issue": 7,
                "state": "failed",
                "added_at": 80,
                "detail": "x",
            },
            {"repo": "boomtick", "issue": 8, "state": "done", "added_at": 70},
        ],
    )
    by_issue = {item["issue"]: item for item in items}
    assert by_issue[4835]["state"] == "retired"
    assert by_issue[380]["state"] == "retired"
    assert by_issue[7]["state"] == "failed"
    assert by_issue[8]["state"] == "done"


def test_running_at_snapshot_time_still_reports_restart_failure(tmp_path, monkeypatch):
    items = _seed(
        tmp_path,
        monkeypatch,
        [{"repo": "boomtick", "issue": 9, "state": "running", "added_at": 60}],
    )
    assert items[0]["state"] == "failed"
    assert "restarted" in items[0]["detail"]
