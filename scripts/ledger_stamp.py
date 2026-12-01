#!/usr/bin/env python3
"""Write the kiro-gate ledger-ok stamps for ready issues without a fresh foreign
Agent Ledger claim. A failed ledger read writes no stamps (fail closed).

Runs as the Compose `ledger-stamp` service. One failed `gh issue list`
or any other error skips that repo or that cycle and is logged; it never ends the
process (#1705: one transient gh failure killed it and every ready issue was then
skipped for hours). After each cycle that read the ledger and listed every repo,
the heartbeat file is touched, so `queue_runner.py --status` can report a stale
stamp daemon (config key `ledger_stamp_heartbeat`).

"""

import argparse
import datetime
import json
import subprocess
import time
import traceback
from pathlib import Path

from scripts import queue_runner

INTERVAL_SECONDS = 300
GH_TIMEOUT_SECONDS = 120


def describe(error):
    """Class and message, short enough for one log line."""
    return f"{type(error).__name__}: {error}"[:200]


def log_stamp(line):
    print(f"STAMP {line}", flush=True)


def ready_issues(repo):
    """Open issues labelled ready in repo. Raises on any gh or JSON failure."""
    out = subprocess.check_output(
        [
            "/usr/bin/gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--label",
            "ready",
            "--json",
            "number",
            "--limit",
            "100",
        ],
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
    )
    return json.loads(out)


def held_reason(runner, rows, link, now):
    """Why this issue must not be stamped (a fresh Act claim by another agent), or None."""
    mine = [r for r in rows if (r.get("Link") or "").strip() == link]
    if not mine:
        return None
    last = mine[-1]
    source = (last.get("Agent / Source") or "").strip()
    if (last.get("Status") or "").strip() == "Act" and source != runner.LEDGER_AGENT:
        age = runner.ledger_age_hours(last.get("Timestamp") or "", now)
        if age is None or age < runner.LEDGER_STALE_HOURS:
            return f"fresh Act claim by {source[:40]}"
    return None


def stamp_cycle(runner, repos, stamps, log, list_issues=ready_issues, now=None):
    """One pass. Returns True when the ledger was read and every repo was listed.

    A repo whose listing fails is skipped this cycle: its stamps are left as they
    are (neither created nor removed), so the gate's own freshness check decides."""
    try:
        rows = runner.ledger_rows()
    except Exception as error:
        log(f"ledger unreadable ({describe(error)}), no stamps written")
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    complete = True
    for repo in repos:
        try:
            numbers = [int(issue["number"]) for issue in list_issues(repo)]
        except Exception as error:
            log(f"{repo} issue list failed ({describe(error)}), skipped this cycle")
            complete = False
            continue
        for number in numbers:
            held = held_reason(
                runner, rows, f"https://github.com/{repo}/issues/{number}", now
            )
            stamp = stamps / f"{repo.replace('/', '_')}_{number}"
            if held:
                stamp.unlink(missing_ok=True)
                log(f"{repo}#{number} held: {held}")
            else:
                stamp.touch()
    return complete


def run_forever(runner, repos, stamps, heartbeat, log, sleep=time.sleep, cycles=None):
    """Stamp every INTERVAL_SECONDS until killed. `cycles` bounds the loop for tests."""
    n = 0
    while cycles is None or n < cycles:
        n += 1
        try:
            if stamp_cycle(runner, repos, stamps, log):
                heartbeat.touch()
        except Exception as error:  # never let one bad cycle end the daemon
            log(f"cycle failed ({describe(error)}), retrying next cycle")
            log("traceback " + traceback.format_exc().replace("\n", " | ")[:1000])
        sleep(INTERVAL_SECONDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    config = queue_runner.read_json(parser.parse_args().config)
    heartbeat = Path(config["ledger_stamp_heartbeat"])
    stamps = heartbeat.parent / "ledger-ok"
    stamps.mkdir(parents=True, exist_ok=True)
    run_forever(queue_runner, config["discover_repos"], stamps, heartbeat, log_stamp)


if __name__ == "__main__":
    main()
