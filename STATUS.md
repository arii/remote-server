# Component status

Last verified: 2026-11-21 on `main` at #1521, Python 3.11, Node 22, no Docker, no openssl, no live S5 host. "Working" means the automated checks below pass in that sandbox. It does not mean the component is healthy on the S5 host.

| Component | Status | Evidence |
| --- | --- | --- |
| backend (`backend/`) | working | Unit suites removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); gated by compile-check, ruff, config validation, and console-e2e. The modules the backend shares with console agents (`cli`, `runs`, `pricing`, `model_router`, `s5tools`, `ledger`, `twt_*`) live in `backend/shared/` ([#1508](https://github.com/arii/remote-server/issues/1508)). |
| frontend (`frontend/`) | working | Unit suite removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); gated by `pnpm --filter frontend lint` (tsc, knip, oxlint, 0 errors), `pnpm --filter frontend build`, and console-e2e. |
| Now: TwT observability | canary only | Reads the gateway ledger via `/v1/observability` for UTC-day settled spend, the latest four route outcomes, and recent rejection receipts. The section reports unavailable until the gateway endpoint is deployed. |
| Deep-coder | removed | Issue coding uses an approved CLI runner and the [cross-repo runbook](docs/xrepo-lane-runbook.md). Independent console agents live under `backend/agents/`. |
| Retired issue queue | history only | Supervisor, worker, retry and direct pilot code are removed. Existing Queue and run history stay readable; TwT is unchanged. |
| terminal (`terminal/`) | unverified | Image build needs Docker. CI builds it, this sandbox cannot. |
| caddy (`caddy/`) | unverified | Needs Docker and the S5 host. |
| docker-compose stack | unverified | No Docker in the sandbox. Compose validation runs in CI only. The `/var/lib/buttons` named-volume contract and a read-only check (`scripts/buttons-volume-check.sh`) are documented in `docs/buttons.md`; the check has not been run against the live S5 volume: [#1517](https://github.com/arii/remote-server/issues/1517). |
| webhook and certbot hooks (`hooks/`) | experimental | Unit tests removed ([#1827](https://github.com/arii/remote-server/issues/1827)). Not exercised against a real certificate. |
| LocalForm AI | moved | Extension source, build and tests live in [arii/localform-ai](https://github.com/arii/localform-ai). |
| buttons-pair | experimental | 31 tests pass. Lint runs in `npm run lint`. |
| browser relay | broken on S5, untested here | Compose coverage was in the removed unit suites ([#1827](https://github.com/arii/remote-server/issues/1827)). Upstream not restored on S5: [#1513](https://github.com/arii/remote-server/issues/1513). |
| gdocs-access | working | The container CLI retains Docs and Sheets write access; the shared `google-drive` MCP exposes only Drive reads. See [gdocs-access/README.md](gdocs-access/README.md). |
| scripts (`scripts/`) | working | `bash -n` and shellcheck run in `npm run lint` and CI. `scripts/check-no-shadow-skills.sh` passes. |
| root tests (`tests/`) | working | Unit suites removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); `tests/` now holds the integration remainder (`tests/e2e/`). The blocking gate is console-e2e. |

## Live S5 health check

Run inside `remote-terminal-1` (with its normal CLI and OAuth environment):

```sh
make s5-stack-health
python3 scripts/s5-stack-health.py --json
```

The check refreshes OAuth in memory, reads both Ledger/Tracker Docs and counts
`PENDING` and `FAILED` rows using the lowercase automation `status` column of
`Form Responses 1` (not the form's `Status` column). It checks the live TwT
model listing and read-only receipt lookup over the Unix socket, then runs the
terminal image's installed CLI/MCP parity check. It does not dispatch a model
request, persist the refreshed token, or write to Docs or Sheets. It returns
nonzero if any check fails. To exercise failure handling, run with
`--inbox-doc-id invalid` or `--twt-socket /run/twt/nonexistent.sock`; both should fail.

Buttons → Now → **Stack & Ledger Health** uses the same probe in the terminal
container via `GET /api/system/stack-health`. A failed check returns HTTP 503
with per-check diagnostics; an unreachable terminal or a probe timeout is also
reported as unavailable, not as zero Ledger counts.

## Not verifiable in the sandbox

### Browser profile persistence (#1546)

On an authorized idle deployment, POST to the authenticated
`/buttons/api/browser/profile-probe` with header `X-Profile-Probe: 1`.
The operator shell can call the same endpoint inside Buttons:

```sh
docker compose exec -T buttons curl --fail-with-body -sS -X POST \
  -H 'X-Profile-Probe: 1' http://127.0.0.1:8000/api/browser/profile-probe
```

This **writes** one short-lived marker to the shared Chromium profile,
recreates the probe session and removes the marker; it is not a read-only
check. It makes no provider requests. `present` or `absent` describes only
that marker; HTTP 409 means busy and HTTP 502 means the probe could not
complete (Grid, fixture or cleanup failure). Do not run it on a busy Grid.
The first-party fixture is served by Buttons on the Compose network.

- Docker builds and `docker compose` behavior.
- Live S5 services: Tailscale, relay, runtime data, S5 storage.
- Live LLM provider calls.

## Reproduce

```
npm run lint && npm test
pnpm --filter frontend build
```

`npm test` runs the integration remainder (`test:root`), the frontend suite, and the extension suites. The blocking CI gate is console-e2e ([#1827](https://github.com/arii/remote-server/issues/1827)).
