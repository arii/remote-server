#!/usr/bin/env bash
set -euo pipefail

log="$(mktemp)"
trap 'rm -f -- "$log"' EXIT
timeout -k 5s 60s muse exec --no-session-log --json \
  'Call the native Bash tool once with exactly: pwd. Then report the result. Do not read or change any other files.' \
  </dev/null >"$log"
python3 - "$log" "$(pwd -P)" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as events:
    for line in events:
        event = json.loads(line)
        if event.get("payload_type") != "tool.result":
            continue
        payload = event["payload"]
        if payload["correlation_facts"].get("tool_name") != "bash":
            continue
        result = json.loads(payload["text"])
        if result.get("command") == "pwd" and result.get("exit_code") == 0:
            if result.get("output", "").strip() == sys.argv[2]:
                print(f"Muse native Bash pwd: exit 0; {sys.argv[2]}")
                break
    else:
        sys.exit("Muse did not return a successful native Bash pwd result")
PY
