#!/usr/bin/env bash
# Setup and configure Boomtick MCP (boomtick-mcp) for Antigravity.
# Idempotent — safe to re-run.
set -euo pipefail

TARGET_HOME="${TARGET_HOME:-${HOME}}"
GEMINI_DIR="${TARGET_HOME}/.gemini"
CONFIG_DIR="${GEMINI_DIR}/config"
AGY_CLI_DIR="${GEMINI_DIR}/antigravity-cli"
MCP_DIR="${AGY_CLI_DIR}/mcp"

GITHUB_OWNER="${GITHUB_OWNER:-arii}"
GITHUB_REPO="${GITHUB_REPO:-boomtick}"

echo "==> Setting up Boomtick MCP under ${GEMINI_DIR}..."

fail() { echo "setup-boomtick-mcp: $1" >&2; exit 1; }

BOOMTICK_DIR="${BOOMTICK_CHECKOUT:-/srv/repos/boomtick}"
BOOMTICK_REPO_PATH="${BOOMTICK_REPO_PATH:-$BOOMTICK_DIR}"
SCHEMAS_DIR="$BOOMTICK_DIR/mcp/.mcp/schemas"
[[ -d "$SCHEMAS_DIR" ]] || fail "schema directory not found: $SCHEMAS_DIR"
[[ -d "$BOOMTICK_REPO_PATH" ]] || fail "repository directory not found: $BOOMTICK_REPO_PATH"
SCHEMAS_DIR="$(cd "$SCHEMAS_DIR" && pwd -P)"
BOOMTICK_REPO_PATH="$(cd "$BOOMTICK_REPO_PATH" && pwd -P)"
SERVER_COMMAND="$(command -v boomtick-mcp)" || fail "boomtick-mcp not found on PATH"
[[ -x "$SERVER_COMMAND" ]] || fail "server binary is not executable: $SERVER_COMMAND"
command -v python3 >/dev/null || fail "python3 not found"
mkdir -p "$MCP_DIR"
ln -sfnT "$SCHEMAS_DIR" "$MCP_DIR/boomtick-mcp"

# Server entries in both the host-level and CLI-level configs.
# The MCP host expands token references from its environment at launch.
GITHUB_TOKEN_ENV=""
if [ -n "${GITHUB_TOKEN:-}" ]; then
  GITHUB_TOKEN_ENV="GITHUB_TOKEN"
elif [ -n "${BOOMTICK_GITHUB_TOKEN:-}" ]; then
  GITHUB_TOKEN_ENV="BOOMTICK_GITHUB_TOKEN"
fi
export TARGET_HOME CONFIG_DIR AGY_CLI_DIR SERVER_COMMAND
export BOOMTICK_REPO_PATH GITHUB_OWNER GITHUB_REPO GITHUB_TOKEN_ENV
# PATH for the server: start from this shell's live PATH (on the S5 that
# already includes /opt/venvs/td/bin where `td` lives — never replace it
# with a static list or the server fails with `td ENOENT`), then prepend
# the checkout venv when one exists.
SERVER_PATH="${PATH}"
if [ -n "${BOOMTICK_DIR}" ] && [ -d "${BOOMTICK_DIR}/.venv/bin" ]; then
  SERVER_PATH="${BOOMTICK_DIR}/.venv/bin:${SERVER_PATH}"
fi
export SERVER_PATH

python3 - <<'EOF'
import json
import os

command = os.environ["SERVER_COMMAND"]
env = {
    "BOOMTICK_REPO_PATH": os.environ["BOOMTICK_REPO_PATH"],
    "GITHUB_OWNER": os.environ["GITHUB_OWNER"],
    "GITHUB_REPO": os.environ["GITHUB_REPO"],
    "PATH": os.environ["SERVER_PATH"],
}
token_env = os.environ["GITHUB_TOKEN_ENV"]
if token_env:
    env["GITHUB_TOKEN"] = "${" + token_env + "}"

targets = [
    os.path.join(os.environ["CONFIG_DIR"], "mcp_config.json"),
    os.path.join(os.environ["AGY_CLI_DIR"], "mcp_config.json"),
]
for cfg_path in targets:
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    servers = cfg.setdefault("mcpServers", {})
    servers["boomtick-mcp"] = {"command": command, "args": [], "env": env}
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    print(f"Updated mcp_config: {cfg_path}")
EOF

if [ -z "${GITHUB_TOKEN_ENV}" ]; then
  echo "Reminder: export GITHUB_TOKEN before setup and when launching the MCP host for authenticated GitHub operations."
fi

echo "==> Boomtick MCP setup completed successfully."
