#!/usr/bin/env bash
# Install Browser MCP schemas and rules for Antigravity.
# Idempotent — safe to re-run.
set -euo pipefail

TARGET_HOME="${TARGET_HOME:-${HOME}}"
GEMINI_DIR="${TARGET_HOME}/.gemini"
CONFIG_DIR="${GEMINI_DIR}/config"
RULES_DIR="${CONFIG_DIR}/rules"
AGY_CLI_DIR="${GEMINI_DIR}/antigravity-cli"
MCP_DIR="${AGY_CLI_DIR}/mcp"
BROWSER_MCP_DIR="${MCP_DIR}/browser-mcp"

echo "==> Setting up Browser MCP & Antigravity directory layout under ${GEMINI_DIR}..."

mkdir -p "${RULES_DIR}"
mkdir -p "${BROWSER_MCP_DIR}"

# Schema: browser.json
BROWSER_JSON="${BROWSER_MCP_DIR}/browser.json"
cat > "${BROWSER_JSON}" <<'EOF'
{
  "name": "browser",
  "description": "Controls the user's Chrome. Runs one command per line, stopping at the first error. Actions print one ✓ line, reads print their output. Do many steps per call.\ngoto <url> | back | forward | reload\nclick <target>\nfill <target> \"<text>\" [--submit]\ntype \"<text>\"\npress <key>\nselect <target> \"<value>\"\ncheck <target> | uncheck <target>\nwait <ms> | wait --text \"<text>\" | wait <target>\ntab list | tab new [<url>] | tab select <id> | tab close\nsnapshot [<target>] [-i] [--depth N]\nfind \"<text>\"\nget text|value|count|url|title [<target>]\nscreenshot [<target>]\neval \"<js function>\"\nMore (help <command>): scroll, hover, drag, upload, dialog, console, requests, request\nTargets: e12 (a snapshot ref), getByRole('button', { name: 'Go' }), getByLabel/getByText/getByPlaceholder('…'), or CSS.\nQuote text with spaces: \"like this\".",
  "parameters": {
    "properties": {
      "commands": {
        "description": "Command lines, one per line",
        "type": "string"
      }
    },
    "required": [
      "commands"
    ],
    "type": "object"
  }
}
EOF
echo "Created schema: ${BROWSER_JSON}"

# Instructions: instructions.md
INSTRUCTIONS_MD="${BROWSER_MCP_DIR}/instructions.md"
cat > "${INSTRUCTIONS_MD}" <<'EOF'
Browser MCP controls the user's Chrome through the `browser` tool:
1. Act in batches: put every step you can predict in one call (targets like getByLabel('Email') work without a snapshot).
2. Look with `snapshot -i` or `find "<text>"`; read a whole page with `get text --max all`.
3. Re-snapshot after navigating: refs from an older page fail.
EOF
echo "Created instructions: ${INSTRUCTIONS_MD}"

if [[ -L "${MCP_DIR}/browsermcp" ]] && [[ "$(readlink "${MCP_DIR}/browsermcp")" == "${BROWSER_MCP_DIR}" ]]; then
  rm -- "${MCP_DIR}/browsermcp"
fi

# Global rules: browser_mcp_troubleshooting.md
TROUBLESHOOTING_MD="${RULES_DIR}/browser_mcp_troubleshooting.md"
cat > "${TROUBLESHOOTING_MD}" <<'EOF'
# Browser MCP Guidelines & Troubleshooting

## How to Use Browser MCP Best
Browser MCP v2.3.0 uses a single unified browser batch command interface rather than multiple fine-grained MCP tools.

### Best Practices
- **Batch Execution (Crucial for Speed):**
  Combine predictable actions into one multi-line commands string:
  ```
  goto https://example.com/login
  wait getByLabel('Email')
  fill getByLabel('Email') "user@example.com"
  fill getByLabel('Password') "secret" --submit
  ```

- **Use `snapshot -i` for Compact Inspection:**
  - `snapshot` dumps full accessibility tree.
  - `snapshot -i` inspects interactive elements only.
  - `find "<text>"` searches without dumping tree.

- **Selector Priorities:**
  1. Semantic queries (`getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`).
  2. Snapshot references (`e1`, `e12`) — invalidate on navigation/reload!
  3. CSS / XPath fallback.

- **Iframe / Dialog Workarounds:**
  - Keyboard emulation: `press Tab`, `press ArrowDown`, `press Enter`.
  - Capture visual state with `screenshot`.

## Troubleshooting Browser MCP
- **"No connection to browser extension":** the relay is loopback-only: the daemon binds the first free port of 9010-9012 (see `~/.browsermcp/daemon.json` next to the agent) and the extension dials that port on localhost. A remote Chrome needs the SSH tunnel + `browser-relay` from `docs/browser-mcp-pairing.md` — without it, "no connection" is expected.
- **First use asks to click Allow:** match the six-digit code in the extension popup and click Allow, then ask the agent to try again.
- **Cannot attach to tab:** Restricted internal page (`chrome://*`, blank New Tab). Navigate to HTTP/HTTPS first.
- **Snapshot refs fail (e12 not found):** Re-run `snapshot -i` to refresh element references.
- **One browser at a time:** a second Chrome replaces the first; the replaced one reconnects when the other goes away.
EOF
echo "Created rules: ${TROUBLESHOOTING_MD}"

echo "==> Browser MCP schemas and rules installed."
