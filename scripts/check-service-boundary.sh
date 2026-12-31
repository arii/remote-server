#!/usr/bin/env bash
# Prove who can reach Buttons, the terminal and code-server on real
# Docker networks (#2017).
#
# Starts a throwaway Compose project (tests/boundary/) with the same
# networks as the real stack, the real Caddyfile and the real boundary
# middleware in front of a harmless app. Sends one GET from each kind
# of caller and compares the result with what the stack promises: an
# HTTP status, or "none" when the caller must get no reply at all. Touches nothing in the live
# stack. Needs Docker and network access for the first image pull.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="boundary-check-$$"
compose() { docker compose -p "$PROJECT" -f "$ROOT/tests/boundary/docker-compose.yml" "$@"; }
trap 'compose down -v --remove-orphans >/dev/null 2>&1' EXIT

TOKEN="${BUTTONS_BOUNDARY_TOKEN:-boundary-test-token}"
export BUTTONS_BOUNDARY_TOKEN="$TOKEN"
compose up -d --wait >/dev/null

DIRECT="http://buttons:8000/api/system/health"
VIA_PROXY="http://caddy:8080/buttons/api/system/health"
PROXY_IP="$(compose exec -T terminal sh -c 'getent hosts oauth2-proxy' | awk '{print $1}')"
AUTH_HEADER="Authorization: Basic $(printf '%s' "terminal:$TOKEN" | base64 | tr -d '\n')"
BAD_AUTH_HEADER="Authorization: Basic $(printf '%s' 'terminal:wrong' | base64 | tr -d '\n')"

status() { # status <service> <url> [header] [auth_header]
  local from="$1" url="$2" header="${3:-}" auth_header="${4:-}"
  compose exec -T "$from" sh -c \
    'wget -T 3 -S -O /dev/null ${2:+--header "$2"} ${3:+--header "$3"} "$1" 2>&1 | awk "/^  HTTP\\//{code=\$2} END{print code ? code : \"none\"}"' \
    sh "$url" "$header" "$auth_header"
}

failed=0
expect() { # expect <want> <what> <service> <url> [header] [auth_header]
  local want="$1" what="$2" got
  got="$(status "$3" "$4" "${5:-}" "${6:-}")"
  if [ "$got" = "$want" ]; then
    echo "ok    $want  $what"
  else
    echo "FAIL  want $want, got $got  $what"
    failed=1
  fi
}

expect 200 "signed-in user: OAuth proxy -> Caddy -> Buttons" oauth2-proxy "$VIA_PROXY" "" "$AUTH_HEADER"
expect 200 "signed-in user: OAuth proxy -> Caddy -> terminal" oauth2-proxy "http://caddy:8080/"
expect 200 "signed-in user: OAuth proxy -> Caddy -> code-server" oauth2-proxy "http://caddy:8080/code/"
expect 200 "terminal -> Buttons" terminal "$DIRECT" "" "$AUTH_HEADER"
expect 403 "terminal -> Buttons without credential" terminal "$DIRECT"
expect 403 "terminal -> Buttons with wrong credential" terminal "$DIRECT" "" "$BAD_AUTH_HEADER"
# The terminal shares three networks with Buttons. A request to
# Buttons' address on one of them leaves from the terminal's address
# on the same one, and Buttons must know all three.
for network in operator models browsing; do
  address="$(docker inspect "$(compose ps -q buttons)" \
    --format "{{(index .NetworkSettings.Networks \"${PROJECT}_$network\").IPAddress}}")"
  expect 200 "terminal -> Buttons over the $network network" terminal \
    "http://$address:8000/api/system/health" "" "$AUTH_HEADER"
done
expect 200 "terminal -> Caddy -> Buttons" terminal "$VIA_PROXY" "" "$AUTH_HEADER"
expect 403 "proxy peer forwarding OAuth hop without credential" caddy "$DIRECT" "X-Forwarded-For: $PROXY_IP"
expect 200 "proxy peer forwarding OAuth hop with credential" caddy "$DIRECT" "X-Forwarded-For: $PROXY_IP" "$AUTH_HEADER"
expect 200 "browser -> Buttons /health" browser "http://buttons:8000/health"
expect 403 "browser -> Buttons with valid credential" browser "$DIRECT" "" "$AUTH_HEADER"
expect 403 "browser -> Buttons, forged X-Forwarded-For" browser "$DIRECT" "X-Forwarded-For: $PROXY_IP" "$AUTH_HEADER"
expect 403 "ollama -> Buttons with valid credential" ollama "$DIRECT" "" "$AUTH_HEADER"
expect 403 "code-server -> Buttons with valid credential" code-server "$DIRECT" "" "$AUTH_HEADER"
expect 403 "code-server -> Caddy -> Buttons with valid credential" code-server "$VIA_PROXY" "" "$AUTH_HEADER"
expect 403 "code-server -> Caddy -> Buttons, forged X-Forwarded-For" code-server "$VIA_PROXY" "X-Forwarded-For: $PROXY_IP" "$AUTH_HEADER"
expect 403 "OAuth proxy -> Buttons, skipping Caddy" oauth2-proxy "$DIRECT" "" "$AUTH_HEADER"
expect none "browser -> Caddy" browser "$VIA_PROXY"
expect none "browser -> terminal shell" browser "http://terminal:7681/"
expect none "ollama -> terminal shell" ollama "http://terminal:7681/"
expect none "ollama -> code-server" ollama "http://code-server:8080/"
expect none "ollama -> Caddy" ollama "http://caddy:8080/"
expect none "terminal shell on its own loopback" terminal "http://127.0.0.1:7681/"

exit "$failed"
