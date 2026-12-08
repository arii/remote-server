#!/usr/bin/env bash
# Generate the shared MCP configuration for agy, Pi and Muse.
# Idempotent — safe to re-run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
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
SERVER_COMMAND="$(command -v boomtick-mcp)" || fail "boomtick-mcp not found on PATH"
[[ -x "$SERVER_COMMAND" ]] || fail "server binary is not executable: $SERVER_COMMAND"
[[ -d "$BOOMTICK_REPO_PATH" ]] || fail "repository directory not found: $BOOMTICK_REPO_PATH"
BOOMTICK_REPO_PATH="$(cd "$BOOMTICK_REPO_PATH" && pwd -P)"
command -v python3 >/dev/null || fail "python3 not found"
mkdir -p "$MCP_DIR"
if [[ -L "$MCP_DIR/boomtick-mcp" ]]; then
  rm -- "$MCP_DIR/boomtick-mcp"
fi

TARGET_HOME="$TARGET_HOME" bash "$ROOT/scripts/setup-browser-mcp.sh"

export TARGET_HOME CONFIG_DIR AGY_CLI_DIR SERVER_COMMAND
MCP_MANIFEST="$ROOT/terminal/mcp-servers.json"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$TARGET_HOME/.pi/agent}"
MUSE_DIR="${XDG_CONFIG_HOME:-$TARGET_HOME/.config}/muse"
export MCP_MANIFEST PI_AGENT_DIR MUSE_DIR
export BOOMTICK_REPO_PATH GITHUB_OWNER GITHUB_REPO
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
from pathlib import Path

manifest = Path(os.environ["MCP_MANIFEST"])
base = json.loads(manifest.read_text())["mcpServers"]
drive = base["google-drive"]
drive["args"] = [
    str(manifest.parent.parent / arg) for arg in drive["args"]
]
boomtick = base["boomtick"]
boomtick["command"] = os.environ["SERVER_COMMAND"]
env = boomtick["env"]
env.update({key: os.environ[key] for key in ("BOOMTICK_REPO_PATH", "GITHUB_OWNER", "GITHUB_REPO")})
env["PATH"] = os.environ["SERVER_PATH"]
base["browser-mcp"]["env"]["BROWSER_MCP_HOME"] = str(
    Path(os.environ["TARGET_HOME"]) / ".local/share/browsermcp"
)

def read(path):
    return json.loads(path.read_text()) if path.exists() else {}

def write(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(f"Updated MCP config: {path}")

def managed(entry, client):
    if client == "pi":
        return {key: value for key, value in entry.items() if key != "$comment"}
    result = {key: entry[key] for key in ("command", "args", "env")}
    if client == "muse":
        result["type"] = "stdio"
        if entry is boomtick:
            result["env"] = {**result["env"], "GITHUB_TOKEN": "${GITHUB_TOKEN}"}
    return result

config = Path(os.environ["CONFIG_DIR"]) / "mcp_config.json"
cli_dir = Path(os.environ["AGY_CLI_DIR"])
legacy_paths = (cli_dir / "mcp_config.json", cli_dir / "settings.json")
retired_names = {"browsermcp", "boomtick-mcp"}
agy_config = read(config)
agy_servers = agy_config.setdefault("mcpServers", {})
legacy = {}
for path in legacy_paths:
    if path.exists():
        old_config = legacy[path] = read(path)
        for name, entry in old_config.pop("mcpServers", {}).items():
            if name not in base and name not in retired_names:
                agy_servers.setdefault(name, entry)

targets = {
    "agy": (config, agy_config),
    "pi": (Path(os.environ["PI_AGENT_DIR"]) / "mcp.json", None),
    "muse": (Path(os.environ["MUSE_DIR"]) / "settings.json", None),
}
for client, (path, cfg) in targets.items():
    if cfg is None:
        cfg = read(path)
    if client == "muse":
        cfg.setdefault("schema_version", 1)
    servers = cfg.setdefault("mcpServers", {})
    for name in retired_names:
        servers.pop(name, None)
    servers.update({name: managed(entry, client) for name, entry in base.items()})
    write(path, cfg)

for path, cfg in legacy.items():
    if path.name == "mcp_config.json" and not cfg:
        path.unlink()
    else:
        write(path, cfg)
EOF

echo "==> Boomtick MCP setup completed successfully."
