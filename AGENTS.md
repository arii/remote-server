# Context: Working Directory & Repository Mapping

This machine runs the S5 remote server stack. You are running inside the terminal container where host checkouts are bind-mounted.

Always determine your target repository from your current working directory (`cwd`):
- `/srv/remote-server` (or subdirectories) → Repository is `arii/remote-server` (short name: `remote-server`).
- `/srv/repos/<name>` (or subdirectories) → Repository is `arii/<name>` (short name: `<name>`, e.g. `/srv/repos/boomtick` → `arii/boomtick`).
- If in another directory, check `git remote get-url origin` or `git rev-parse --show-toplevel`.

**Do not ask the user for the repository name (e.g. org/repo).** The current repository is always established by your working directory.

## S5 Execution Boundary (Docker Container Only)

On the S5 home server, **all CLI coding agents** (`agy`, `muse`, `kiro-cli`, `pi`, `copilot`, etc.) and **all repository coding, worktrees, builds, tests, `td`, MCP, and Agent Ledger CLI commands** MUST run exclusively inside the Docker container `remote-terminal-1` (defined in `docker-compose.yml` / `terminal/Dockerfile`), working under `/srv/remote-server` and `/srv/repos/<name>`.

- This includes `sf-promises`, which runs inside `remote-terminal-1` using the mounted `/mnt/archil/workspace` (`SF_PROMISES_WORKSPACE`).
- Never write logs, git worktrees, scratch scripts, or pip/npm installs to `/home/ari` (use `/tmp` inside the container for ephemeral logs).
- SSH to S5 is transport only (`docker exec remote-terminal-1 ...`). Missing tools or config on the S5 host are never a blocker.
- **Explicit host exceptions:** only `claude` and `momentum-ws` remain on the host.

## Google Drive, Docs & Sheets Access

Agents inside `remote-terminal-1` can read/write Google Docs and Sheets and search/export Google Drive directly via the pre-authorized OAuth token at `/srv/remote-server/gdocs-access/token.json` (project `237690545533`; scopes: `documents`, `drive.readonly`, `spreadsheets`):

- See [gdocs-access/README.md](gdocs-access/README.md) for the `gdocs.py` CLI (`/srv/remote-server/gdocs-access/.venv/bin/python`), the Agent Ledger CLI (`/srv/repos/boomtick/scripts/agent_ledger.py`), and the zero-dependency Python stdlib token-refresh pattern.
- `drive.readonly` cannot trash or move Drive files (`403` without full `drive` scope).
- Never print, log, or commit `token.json`, `.env`, or `client_secret*.json`.
- Never raw-delete rows from the Agent Ledger Sheet (`Form Responses 1`) via the Sheets API while Apps Script `scanPendingRows` is active.

When using the flat BoomTick MCP tools:
- The default MCP server configuration points to `arii/tech-dancer`.
- If you are in `/srv/remote-server` or another repository under `/srv/repos/`, provide the `repo` parameter override in `"owner/repo"` format (for example: `"repo": "arii/remote-server"`).
- Never pass placeholder string `"org/repo"` or null values to optional schema fields.

## Shared MCP and product feedback

Inside `remote-terminal-1`, agy, Pi, Muse and Copilot use
[`terminal/mcp-servers.json`](terminal/mcp-servers.json), installed by
`bash scripts/setup-boomtick-mcp.sh`. See [onboarding](docs/workstation-onboarding.md).

- `boomtick`: repo and GitHub tools. Use the explicit repo override above.
- `browser-mcp`: interact with a paired browser; follow the [pairing guide](docs/browser-mcp-pairing.md).
- `google-drive`: read-only Drive tools, including `drive_read_doc` for the Factory Plan Tracker. Use the separate [container Docs CLI](gdocs-access/README.md) for authorized writes.
- `diff_ux` (BoomTick) or `td diff-ux --base <url> --head <url> --routes <paths>`: compare already-served revisions with screenshots and UX/SEO checks. For product feedback, reproduce in the browser, capture the affected route and evidence, and record it in the relevant issue. After a fix, compare the served base/head and attach the verification evidence.

## Code discipline

- **Ban workaround chains**: Never write fallback chains that retry the same operation with tweaked flags/arguments to dodge a failure (e.g. `cmd || slightly-different cmd`, chained `try ... except` ladders papering over sequential errors, or fallback ladders where each rung papers over the previous failure).
- **Fix root causes**: Diagnose the actual failure, fix the root cause, and keep ONE canonical command or code path.
- **Allowed exception**: A fallback is permitted ONLY for genuine platform variance (e.g., Linux vs macOS) and MUST include an explanatory comment documenting why the platform variance exists.

## Current-version and failure contract (issue #1605)

- No legacy or backward-compatibility branches, deprecated aliases, or silent downgrade paths. Update callers to the current supported contract instead of preserving an old interface.
- Pin dependencies and owned Actions to the latest verified upstream main/release revision appropriate to that component. Record an immutable revision, not a floating `latest` reference. Review the change and run the affected checks before merging; do not keep a feature-branch pin after its main replacement exists.
- Failures must fail loudly: return a nonzero exit or an explicit failed result with the failing operation and cause. Never turn missing tools, failed execution or unavailable evidence into success, a warning-only pass, or invented output.
- We own the actions in our repositories. An obsolete pin or broken owned action is a correctness/maintenance defect, not automatically a security restriction. Diagnose and fix it. A security claim needs concrete evidence of an actual security boundary or threat; ownership does not waive secrets protection, access controls, user approval or spending limits.
- The platform-variance exception above does not permit support for retired versions or fallback chains that hide errors. If the current contract cannot run, report the failure rather than retrying older APIs.

## Working rules

Why: cruft from earlier agent sessions (generated assets, unused pins, duplicate helpers, docs for code that never existed) cost more to remove than to write. These rules keep it from coming back.

- Search for an existing helper before writing one; duplicates cost us later.
- Edit before you add. New files need a one-line reason in the PR.
- No new dependency without saying what it replaces or enables.
- No placeholder code that returns fake success. Fail loudly or don't ship.
- Run the smoke test (`bash scripts/check-format-diff.sh && npm run lint`) before reporting done, and paste the result. Verify behavior with the relevant functional checks, including console-e2e where applicable. Do not require a full unit suite for local sign-off.
- Keep PRs small enough to read. Component status lives in [STATUS.md](STATUS.md); update it when a component's state changes.

## Commands

- `./scripts/buttons-up.sh` — restart the buttons service (buttons only; never bare `docker compose up -d` or the terminal service — that kills the shell you run in)
- `python3 scripts/s5-stack-health.py --json` — read-only live probe for OAuth, Ledger/Tracker and Sheet counts, TwT models/receipts, and installed CLI/MCP parity. Does not send a model request; exits nonzero on failure. See [STATUS.md](STATUS.md).
- `pnpm run lint` — run the lint task
- `bash scripts/check-format-diff.sh && npm run lint` — reproduce the CI gates locally (diff-aware ruff format check, shell + compile-check + ruff + tsc; lint:python needs `pip install ruff`)
- `bash scripts/prune-worktrees.sh [--prune]` — sweep stale worktrees (report-only by default). After a PR merges, remove its worktree and delete the branch the same turn; never leave merged worktrees behind. The script only removes clean trees whose branch landed, never the main checkout, dirty trees, or unmerged work.

## Agent lanes

- For explicitly approved implementation, use the [canonical BoomTick issue-coder skill](https://github.com/arii/boomtick/blob/main/.agents/skills/issue-coder/SKILL.md) and the [cross-repo issue coding runbook](docs/xrepo-lane-runbook.md). Do not enqueue or dispatch an issue through the retired queue.

## Agent harness

- Local overlay: if `.agent-local.md` exists at the repo root, read it after this file. It is gitignored, machine/user-local only, and must never be committed or quoted into PRs; it may narrow, but not override, the safety and verification rules above. `CLAUDE.md` is only `@AGENTS.md`, so Claude Code and other agents share this file as the source of truth.
- Per-repo MCP: `.mcp.json` at the repo root is the checked-in MCP config for this repo (currently the pinned `browser-mcp` server, matching `terminal/mcp-servers.json`). Keep secrets and host-specific paths out of it; use environment-variable references only, and keep terminal-only servers in `terminal/mcp-servers.json`.
- Hooks: shared Claude Code hooks live in `.claude/settings.json` (the `SessionStart` hook surfaces `.agent-local.md` when present). Personal overrides belong in `.claude/settings.local.json`, not in the shared file.
- Self-learning skills: lessons worth keeping go in `skills/learned/` (see its README) and land only via a branch + PR that a human reviews, never by committing directly to `main`, and never by editing provisioned skills in place.
- Lane skills live in `.agents/skills/` (force-added; the directory is otherwise ignored). Imported/upstream skills stay ignored as re-fetchable.
- `.agents/skills/` is the single skill source of truth; `.claude/skills/` holds only symlinks into it (CI-guarded by `scripts/check-no-shadow-skills.sh`).

## Code Map

- `backend` — application source (incl. relocated tooling: `python3 -m backend.impact_pass …`)
- `backend/shared` — modules shared by backend and console agents (`cli`, `runs`, `pricing`, `model_router`, `s5tools`, `ledger`, `twt_*`); import as `from backend.shared import <module>`, run entry points as `python3 -m backend.shared.<module>`
- `backend/agents` — Console chat and analysis agents, first-party runtime prompts and evals
- `tests` — automated tests
- `docs` — project documentation
- `config` — project configuration

## Conventions

- Use `import` and `from ... import` for Python module imports.
- Name test files `test_*.py`.
