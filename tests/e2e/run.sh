#!/usr/bin/env bash
# One-command local run for the console E2E smoke suite (issue #854):
#   tests/e2e/run.sh
#
# Builds the frontend, installs workspace-local dependencies and runs the
# existing Playwright suite against a fresh backend on 127.0.0.1:8931.
# Use the terminal image's Python and browser OS dependencies.
# Set E2E_REBUILD=1 to force a fresh frontend build.
set -euo pipefail

E2E_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$E2E_DIR/../.." && pwd)"

python3 -c 'import fastapi, uvicorn, jsonschema, httpx, websockets' || {
  echo "error: use the terminal image runtime or install terminal/requirements.txt into an isolated venv" >&2
  exit 1
}
command -v td >/dev/null || { echo "error: td not found; use the terminal image runtime" >&2; exit 1; }
python3 -c 'import twt' || {
  echo 'error: the TwT gateway is not installed: pip install "git+https://github.com/arii/boomtick.git#subdirectory=tokens-with-taste" into the same isolated venv' >&2
  exit 1
}

if [ ! -d "$REPO_ROOT/node_modules" ]; then
  (cd "$REPO_ROOT" && pnpm install --frozen-lockfile)
fi

if [ ! -f "$REPO_ROOT/frontend/dist/index.html" ] || [ "${E2E_REBUILD:-}" = "1" ]; then
  echo "==> building frontend SPA" >&2
  (cd "$REPO_ROOT" && pnpm --filter frontend build)
fi

if [ ! -d "$E2E_DIR/node_modules" ]; then
  echo "==> installing e2e deps" >&2
  (cd "$E2E_DIR" && npm ci)
fi

export PLAYWRIGHT_BROWSERS_PATH="$E2E_DIR/.state/browsers"
echo "==> ensuring chromium" >&2
(cd "$E2E_DIR" && npm exec -- playwright install --only-shell chromium)

echo "==> running suite" >&2
(cd "$E2E_DIR" && npm test -- "$@")
