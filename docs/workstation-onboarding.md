# Workstation Configuration & Multi-Agent Onboarding Guide

This guide details how to configure a new machine from scratch to run the engineering portfolio, Antigravity multi-agent toolset, Boomtick MCP, and Browser MCP (v2.3.0).

> [!IMPORTANT]
> **S5 home server exception:** This guide is for onboarding a separate developer workstation, **not** the S5 host. On S5, never install Node, pnpm, Python venvs, MCP servers, or coding CLIs (`pi`, `muse`, `kiro-cli`, `copilot`) on the host (`/home/ari`). All S5 coding agents and repository commands run exclusively inside the `remote-terminal-1` Docker container defined in `docker-compose.yml` and `terminal/Dockerfile` (host exceptions: `momentum-ws`, `claude`, and temporarily `sf-promises` until Archil FUSE works inside `remote-terminal-1`).

## S5 container workspace smoke

Run this **inside `remote-terminal-1`**, using the container's user and image
toolchain, not the S5 host's `ari` account or a copied host virtualenv. Use a
new worktree so builds and caches are writable without changing the ownership
of the mounted checkout. From `/srv/remote-server`:

```sh
scratch=$(mktemp -d /srv/repos/.worktrees/remote-server-smoke.XXXXXX)
git worktree add --detach "$scratch/checkout" origin/main
cd "$scratch/checkout"
/opt/venvs/td/bin/python -m pip check
export PATH="/opt/venvs/td/bin:$PATH"
python3 -m pytest -q tests/test_skill_setup.py
tests/e2e/run.sh
bash scripts/check-format-diff.sh && npm run lint
pnpm --filter frontend test
npm run test:extension
```

Use a candidate ref instead of `origin/main` when verifying a change. The E2E
runner builds the frontend and starts a scratch backend, checks its
`/health`, and runs console flows. It does not restart any container.
`test:extension` tests **Buttons Pair**; this checkout no longer owns
`chrome-extension/`. For laptop Chrome setup, see
[BrowserMCP pairing](browser-mcp-pairing.md); pairing is not part of this smoke.

The live [Buttons state volume](buttons.md#state-volume) is separate from
scratch tests. Check it with `sh scripts/buttons-volume-check.sh` inside the
terminal container, never by creating or changing `/var/lib/buttons` on the host.

---

## 1. System Prerequisites & Base Tooling

Ensure your machine (Linux/Debian/Ubuntu or macOS) has the core system packages and runtimes installed:

### A. Core Package Managers & Utilities

```bash
# Ubuntu / Debian
sudo apt update && sudo apt install -y git curl wget jq python3 python3-venv python3-pip build-essential

# macOS (Homebrew)
brew install git curl wget jq python3
```

### B. Node.js & pnpm

Use Node 24.x (matching workspace engines) and pnpm 10.28.2:

```bash
# Recommended: via nvm
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
source ~/.bashrc # or ~/.zshrc
nvm install 24.16.0
nvm use 24.16.0
nvm alias default 24.16.0

# Install pnpm pinned version
npm install -g pnpm@10.28.2
```

### C. Docker

Docker is required for isolated deployment impact analyses, visual regression diffs, and Playwright container runs:

```bash
# Add current user to docker group to run without sudo
sudo usermod -aG docker "$USER"
newgrp docker
```

### D. GitHub CLI (gh) & Authentication

Authenticate with GitHub to allow PR retrieval and merge conflict analysis:

```bash
gh auth login
```

---

## 2. Repository Layout & Initial Bootstrap

Clone the main repositories side-by-side in your home directory:

```bash
cd ~
git clone https://github.com/arii/portfolio.git ~/portfolio
git clone https://github.com/arii/boomtick.git ~/boomtick
```

### A. Bootstrap portfolio

The portfolio includes an automated bootstrap script:

```bash
cd ~/portfolio
chmod +x setup-agent.sh
./setup-agent.sh
```

This script:
- Verifies Node.js & installs pnpm@10.28.2
- Runs `pnpm install`
- Creates `.venv` and installs boomtick-cli (`td` CLI)
- Installs Playwright browsers with system dependencies
- Primes `.agent-context.json` via `pnpm run agent:prime`

### B. Bootstrap boomtick

```bash
cd ~/boomtick
# Python venv for td CLI & automation
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .

# Node dependencies & MCP contracts build
pnpm install
pnpm --filter @arii/boomtick-mcp run build
```

---

## 3. Shared container agent setup

Inside the terminal container, provision the same skills and MCP servers for agy,
Pi, and Muse:

```bash
bash scripts/provision-skills.sh
bash scripts/setup-boomtick-mcp.sh
```

`scripts/provision-skills.sh` verifies the lock and links the resulting
`.agents/skills` into each client's skill directory. This replaces links into
the retired `/srv/repos/hello/.agents/skills` tree without deleting unrelated
skills.

## 4. Configuring BoomTick MCP

`terminal/mcp-servers.json` is the shared server manifest.
`scripts/setup-boomtick-mcp.sh` validates the Boomtick binary and target
checkout and generates the managed entries in:

- agy: `~/.gemini/config/mcp_config.json`. The installer migrates older entries
  out of the Antigravity CLI config and preserves non-MCP settings.
- Pi: `~/.pi/agent/mcp.json` (or `$PI_CODING_AGENT_DIR/mcp.json`).
- Muse: `~/.config/muse/settings.json` (or `$XDG_CONFIG_HOME/muse/settings.json`).

The default checkout is `/srv/repos/boomtick`. agy discovers tool schemas
from the server, so setup does not write a separate schema cache.
Set `BOOMTICK_REPO_PATH` and `GITHUB_REPO` to change the target repository.
In the container, BoomTick uses the exported `GITHUB_TOKEN`. Muse forwards
it by reference; no token value is written to the generated configs.

## 5. Configuring Browser MCP

The same generator installs one `browser-mcp` entry in each client, pinned
in the shared manifest, and calls `scripts/setup-browser-mcp.sh` for the agy
schemas and rules. No `browsermcp` alias is needed.

### Chrome Extension Installation & Pairing

1. Open Google Chrome.
2. Install the **Browser MCP** extension from the Chrome Web Store.
3. Open `chrome://extensions/` ➔ **Browser MCP** ➔ **Details**:
   - Ensure **Site access** is set to **"On all sites"**.
4. The extension communicates with the local MCP server over a local WebSocket on port `9009`.

---

## 6. How to Use Browser MCP Best

Browser MCP v2.3.0 uses a single unified browser batch command interface rather than multiple fine-grained MCP tools.

### Best Practices

- **Batch Execution (Crucial for Speed):**
  Avoid making separate tool calls for each click or keystroke. Combine predictable actions into one multi-line commands string:
  ```
  goto https://example.com/login
  wait getByLabel('Email')
  fill getByLabel('Email') "user@example.com"
  fill getByLabel('Password') "secret" --submit
  ```

- **Use `snapshot -i` for Compact Inspection:**
  - `snapshot` dumps the full accessibility tree, which can quickly consume context window space.
  - Use `snapshot -i` to inspect interactive elements only (inputs, buttons, links).
  - Use `find "<text>"` to search for specific text on the page without dumping the tree.

- **Selector Priorities:**
  1. Semantic queries (work without prior snapshots):
     - `getByRole('button', { name: 'Submit' })`
     - `getByLabel('Username')`
     - `getByPlaceholder('Search...')`
     - `getByText('Continue')`
  2. Snapshot references (`e1`, `e12`):
     - Fast and unambiguous when referencing an immediately preceding snapshot.
     - *Warning:* References are invalidated upon navigation or page reload. Always re-snapshot after navigating!
  3. CSS / XPath: Use as a fallback when semantic locators or refs are ambiguous.

- **Iframe & Complex Dialog Workarounds:**
  If an embedded iframe or dialog doesn't expose its DOM hierarchy:
  - Use keyboard emulation:
    ```
    press Tab
    press ArrowDown
    press Enter
    ```
  - Capture visual state with `screenshot`.

- **Uploading Files:**
  ```
  upload getByLabel('Upload File') /home/user/Downloads/document.pdf
  ```

### Quick Command Reference

| Action | Command Syntax |
|---|---|
| Navigation | `goto <url>`, `back`, `forward`, `reload` |
| Click / Focus | `click <target>`, `hover <target>`, `scroll` |
| Typing | `fill <target> "<text>" [--submit]`, `type "<text>"` |
| Keys | `press Enter`, `press Tab`, `press Escape` |
| Dropdown / Check | `select <target> "<value>"`, `check <target>`, `uncheck <target>` |
| Waiting | `wait 2000`, `wait --text "Success"`, `wait <target>` |
| Tabs | `tab list`, `tab new [<url>]`, `tab select <id>`, `tab close` |
| Inspection | `snapshot [-i]`, `find "<text>"`, `get text <target>`, `screenshot` |
| JavaScript | `eval "() => document.title"` |

---

## 7. Troubleshooting Browser MCP

| Problem | Root Cause | Solution |
|---|---|---|
| "No connection to browser extension" | Extension not paired or server restarted. | Click the extension icon in Chrome toolbar. Click Disconnect then Connect to re-handshake. |
| Cannot attach to tab | Tab is a restricted browser internal page. | Extensions cannot connect to `chrome://*`, `edge://*`, or blank "New Tab". Navigate to any standard HTTP/HTTPS page first. |
| Multi-profile mismatch | Extension connected to a different profile. | Close other Chrome profile windows or ensure extension is active in the current profile. |
| Port 9009 unavailable | Stale node process holding port. | Check with `ss -tulpn \| grep 9009`. Kill stale process with `fuser -k 9009/tcp`. |
| Snapshot refs fail (`e12` not found) | Page navigated or re-rendered. | Re-run `snapshot -i` on the current page to acquire fresh element IDs. |

---

## 8. Antigravity Tool Hierarchy & Standards

When working in this ecosystem, agents and developers must adhere to the three-tier tool hierarchy defined in `AGENTS.md`:

1. **Tier 1 (MCP Protocol — Primary Interface):**
   - Connect via `boomtick-mcp` and `browser-mcp`.
   - Strongly-typed, contract-validated tools for PR triage, git branches, test execution, and browser automation.

2. **Tier 2 (CLI Entrypoint — `td`):**
   - `td` is the unified binary entrypoint:
     - `td doctor`: Full-stack runtime and diagnostic checks.
     - `td pr detect-conflicts`: Pull request conflict inspection.
     - `td audit`: Code quality and dependency audit.

3. **Tier 3 (Raw Shell / Git Operations — Fallback Only):**
   - Bash/git commands should only be used when no higher-tier MCP or td command exists.

---

## 9. Verification Checklist

Run these commands to verify the new computer configuration:

```bash
# 1. Verify Node and pnpm
node -v    # v24.x
pnpm -v    # 10.28.2

# 2. Verify td CLI diagnostics
td doctor

# 3. Verify the shared servers
agy mcp list
pi mcp list
muse mcp list --user

# 4. Verify portfolio test and media build
cd ~/portfolio
pnpm run verify
pnpm run build:media
```

## 10. Fresh-Server Reinstall

Everything the stack needs is either in git or recreated at bring-up.
Only two items live outside revision control — back these up:

| Item | Location | Why not in git |
|---|---|---|
| Secrets | `.env` (copy of `.env.example` with real values) | Credentials — never commit |
| Named volumes | `pi-data`, `ollama-data`, `local-data`, `muse-data`, `gh-data`, `code-server-*` | Runtime state (sessions, auth, models); recreated empty if lost |

Reinstall procedure:

```bash
# 1. Clone and configure secrets (the ONLY manual step).
git clone git@github.com:arii/remote-server.git /srv/remote-server
cd /srv/remote-server
cp .env.example .env   # then fill in real values
# Host checkouts the terminal mounts (see § repos in docs/pi-setup.md):
#   ${HOST_HOME}/repos, ${HOST_HOME}/.ssh (ro), ${LE_DIR:-/etc/letsencrypt} (ro)

# 2. Provision from the lock and link the skills into this shell's HOME.
bash scripts/provision-skills.sh
bash scripts/verify-skills.sh
```

The Compose `skills-provisioner` must succeed before terminal startup.
The terminal startup runs the shared skill linker and MCP generator.
To link from another checkout, set `AGENT_SKILLS_SOURCE` when running
`bash scripts/setup-agent-skills.sh`.

**Private skills source (`arii/skills`, owner Ari).** Five skills are pinned from
the private repo `arii/skills` (layout `skills/<name>/SKILL.md`) in
`skills-lock.json` at a full commit `ref`. `provision-skills.sh` fetches them
over HTTPS Git and fails without credentials that can read that repo. Configure
your Git credential helper for manual setup and `BOOMTICK_GITHUB_TOKEN` for Compose.

- Skills whose `.agents/skills/<name>` is git-tracked (`td-tools`,
  `independent-tests`, `swarm`) are never
  overwritten by provisioning, and local `verify-skills.sh` and `--repin` leave
  them alone. Their lock pins record the upstream copy for `--check-upstream`.
  Local verify prints `TRACKED-DRIFT` (a warning, never a failure) when the
  tracked file's hash differs from its pin.
- Bump a pin: set the new 40-char `ref` and SHA-256 `computedHash` of
  that commit's `SKILL.md`, then run `bash scripts/provision-skills.sh`,
  review the lock diff and commit it.
- CI `skills-lock` job: the default `GITHUB_TOKEN` cannot read `arii/skills`, so
  `--check-upstream` prints `SKIPPED` for that source only. Mismatches on
  readable sources, and any failure on other sources, still fail. Run
  `bash scripts/verify-skills.sh --check-upstream` locally with access to
  check the private pins.
