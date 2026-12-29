#!/usr/bin/env bash
# Prove who can reach the Buttons API on a real Docker network (#2017).
#
# Starts a throwaway Compose project (tests/boundary/) with the real
# Caddyfile and the real boundary middleware in front of a harmless
# app, sends one GET from each kind of caller, and compares the HTTP
# status with what the boundary promises. Touches nothing in the live
# stack. Needs Docker and network access for the first image pull.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="boundary-check-$$"
compose() { docker compose -p "$PROJECT" -f "$ROOT/tests/boundary/docker-compose.yml" "$@"; }
trap 'compose down -v --remove-orphans >/dev/null 2>&1' EXIT

compose up -d --wait >/dev/null

DIRECT="http://buttons:8000/api/system/health"
VIA_PROXY="http://caddy:8080/buttons/api/system/health"
PROXY_IP="$(compose exec -T browser sh -c 'getent hosts oauth2-proxy' | awk '{print $1}')"

status() { # status <service> <url> [header]
  local from="$1" url="$2" header="${3:-}"
  compose exec -T "$from" sh -c \
    'wget -S -O /dev/null ${2:+--header "$2"} "$1" 2>&1 | awk "/^  HTTP\\//{code=\$2} END{print code}"' \
    sh "$url" "$header"
}

failed=0
expect() { # expect <want> <what> <service> <url> [header]
  local want="$1" what="$2" got
  got="$(status "$3" "$4" "${5:-}")"
  if [ "$got" = "$want" ]; then
    echo "ok    $want  $what"
  else
    echo "FAIL  want $want, got ${got:-no reply}  $what"
    failed=1
  fi
}

expect 200 "signed-in user: OAuth proxy -> Caddy -> Buttons" oauth2-proxy "$VIA_PROXY"
expect 200 "terminal -> Buttons" terminal "$DIRECT"
expect 200 "terminal -> Caddy -> Buttons" terminal "$VIA_PROXY"
expect 200 "browser -> Buttons /health" browser "http://buttons:8000/health"
expect 403 "browser -> Buttons" browser "$DIRECT"
expect 403 "browser -> Caddy -> Buttons" browser "$VIA_PROXY"
expect 403 "browser -> Buttons, forged X-Forwarded-For" browser "$DIRECT" "X-Forwarded-For: $PROXY_IP"
expect 403 "browser -> Caddy -> Buttons, forged X-Forwarded-For" browser "$VIA_PROXY" "X-Forwarded-For: $PROXY_IP"
expect 403 "OAuth proxy -> Buttons, skipping Caddy" oauth2-proxy "$DIRECT"

exit "$failed"
