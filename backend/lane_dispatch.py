"""Read the frozen dispatch queue snapshot without changing its bytes."""

from __future__ import annotations

import json
import os
import time

DEFAULT_DISPATCH_QUEUE_PATH = "/var/lib/buttons/dispatch_queue.json"
RESTART_DETAIL = "console restarted while this item was running; outcome unknown"


def queue_list() -> list[dict]:
    path = os.environ.get("BUTTONS_DISPATCH_QUEUE_PATH", DEFAULT_DISPATCH_QUEUE_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return []
    rows = state.get("items") if isinstance(state, dict) else None
    if not isinstance(rows, list):
        raise ValueError("dispatch history snapshot must contain an items list")

    now = time.time()
    items = []
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        repo = rec.get("repo")
        issue = rec.get("issue")
        if (
            not isinstance(repo, str)
            or not repo
            or type(issue) is not int
            or issue <= 0
        ):
            continue
        item = dict(rec)
        added = rec.get("added_at")
        if type(added) not in (int, float):
            item["added_at"] = now
        if item.get("state") == "running":
            item.update(state="failed", detail=RESTART_DETAIL)
        elif item.get("state") not in ("done", "failed"):
            # Dispatch is retired (#2019/#2041): nothing in the frozen
            # snapshot will ever run, so a queued or unknown state is
            # terminal history, not work waiting forever (#2044).
            item["state"] = "retired"
        for field in ("detail", "title", "artifact_url"):
            if not isinstance(item.get(field), str):
                item[field] = ""
        items.append(item)
    return sorted(
        items, key=lambda item: (item["added_at"], item["repo"], item["issue"])
    )
