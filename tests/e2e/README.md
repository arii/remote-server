# Console E2E smoke suite

Playwright specs proving the console-critical flows against a live
buttons stack: agent launch→turn→abort, the approve→merge gate
matrix (including the #848 self-approval lock), review-pane
merge-block context, and job trigger→green run.

## Run it (one command)

Inside S5's `remote-terminal-1`, use the image's Python, `td`, and browser
OS dependencies. For the full clean-worktree sequence see
[S5 container smoke](../../docs/workstation-onboarding.md#s5-container-workspace-smoke).

```sh
tests/e2e/run.sh
```

That builds the frontend SPA, installs the suite's locked dependencies and
Chromium headless shell in the worktree, seeds the stub state, and runs Playwright
against a real backend (`uvicorn backend.server:app`) on
`http://127.0.0.1:8931` — the backend serves `frontend/dist`
itself, exactly like the production image. Set `E2E_REBUILD=1`
to force a fresh SPA build. The runner does not install system packages.
It fails if the port is already in use rather than reusing another server.

## How it stays hermetic (no product-code changes)

The suite touches **no product code**. Hermeticity comes from two
`PATH` stubs in `fixtures/bin/` plus the backend's own env seams:

- `gh` — canned PR/issue answers from `.state/gh-state.json`
  (re-seeded every run from `fixtures/state/seed.json`).
  Approve/merge mutate the rows, so list refreshes observe the
  change. Self-approval fails with GitHub's own GraphQL error,
  which is what the #848 lock asserts the backend translates to
  a readable 400 instead of a 500.
- `docker` — provider probes report present; `muse exec` (the
  mock provider seam) prints a canned answer, or a slow drip
  when the prompt carries `SLOWTURN` so the abort spec has a
  live turn to kill; `python3 -m dev_tools.maintenance doctor` prints a canned green report.
- Env: the stack, job and notification state are scoped to the checkout;
  push notification targets are disabled.

Unknown stub argv fails LOUD (exit 1): a backend call the
harness does not model reddens the suite instead of sliding
through as a silent pass.

## Layout

- `tests/` — one spec file per flow; serial, one worker (the
  stub gh state is shared, so parallelism would race rows).
  New spec/global files must start with the bare
  `// fallow-ignore-file unused-file` directive (Playwright
  loads them by glob, invisible to the dead-code audit).
- `fixtures/bin/` — the `gh` + `docker` stubs.
- `fixtures/twt_gateway.py` — the real TwT gateway on a Unix socket (`.state/twt/gateway.sock`) with one stub provider and a fresh database each run. `twt-observability.spec.ts` uses it for the catalog, billed routes, refusals, receipts and an absent-socket case. It needs the gateway package: `pip install "git+https://github.com/arii/boomtick.git#subdirectory=tokens-with-taste"`.
- `fixtures/state/seed.json` — PRs 101–103, one issue, viewer.
- `playwright.config.ts` / `global-setup.ts` — backend
  lifecycle + seeding. No retries anywhere: a flake must
  redden the run, not hide behind a second attempt.

## Debugging

- `.state/gh.log` + `.state/docker.log` record every stub call.
- `tests/e2e/run.sh --debug` starts its own backend. Headed mode needs a separate full Chromium installation.
- `npx playwright show-report` after a failure.

## CI

`.github/workflows/e2e.yml` runs the suite on PRs touching
`frontend/`, `backend/`, or the suite itself. Deliberately
**non-required** until three consecutive green runs prove it
stable — only then should it become a required context.
