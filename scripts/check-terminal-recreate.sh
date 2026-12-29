#!/usr/bin/env bash
# Recreate the terminal container and check it comes back in one try (#2024).
#
# On 2026-12-13 a recreate failed with "failed to bind host port
# 127.0.0.1:9010/tcp: address already in use" and the site returned 502
# until a second `docker compose up -d terminal`. This repeats the
# recreate and records who listens on the port the whole time, so the
# next failure names its cause.
#
# Run it on the S5 host from the stack checkout, with nothing running in
# the terminal: every round ends the terminal's sessions.
#
#   scripts/check-terminal-recreate.sh [rounds]     # default 3
set -uo pipefail

ROUNDS="${1:-3}"
PORT=9010
LOG="$(mktemp -d)/recreate"
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

watch_port() {
  while :; do
    printf '%s listening=[%s] %s\n' "$(date +%T.%N | cut -c1-12)" \
      "$(ss -ltnpH "sport = :$PORT" 2>/dev/null | tr -s ' ' | cut -d' ' -f4,6 | tr '\n' ',')" \
      "$(docker compose ps -a --format '{{.Service}}={{.State}}' terminal browser-relay 2>/dev/null | tr '\n' ' ')"
    sleep 0.2
  done
}
watch_port > "$LOG.watch" 2>&1 &
WATCHER=$!
trap 'kill "$WATCHER" 2>/dev/null' EXIT

failed=0
for round in $(seq 1 "$ROUNDS"); do
  echo "MARK round $round" >> "$LOG.watch"
  if docker compose up -d --force-recreate terminal > "$LOG.$round" 2>&1 \
    && docker compose up -d --wait terminal >> "$LOG.$round" 2>&1; then
    echo "ok    round $round: terminal healthy after one recreate"
  else
    failed=1
    echo "FAIL  round $round: $(grep -i -m1 'error' "$LOG.$round")"
    echo "      port $PORT around the failure:"
    sed -n "/MARK round $round/,\$p" "$LOG.watch" | tail -15 | sed 's/^/      /'
    echo "      root can name the holder: sudo ss -ltnp 'sport = :$PORT'"
    # Leave the stack as the known recovery leaves it.
    docker compose up -d --wait terminal >> "$LOG.$round" 2>&1 \
      && echo "      a second up brought the terminal back"
  fi
done
echo "logs: $LOG.*"
exit "$failed"
