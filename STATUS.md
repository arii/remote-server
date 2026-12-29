# Component status

Last verified on S5: **2026-12-09**. Container health, API responses and
tool checks are not an end-to-end test of every workflow.

| Component | Live state and evidence |
| --- | --- |
| Terminal, Buttons and Caddy | Containers running and reported healthy by Docker. Buttons returned HTTP 200 from `/api/system/stack-health` and `/api/system/twt/observability`. Console-e2e remains the blocking CI gate for backend/frontend behavior. |
| TwT | Running `remote-twt:release-967e9cd`. The private socket answered model and receipt queries; the catalog reported 7 AMD Token Lab and 47 OpenAI tool-capable models. The live deployment canaries verified structured tool calls on both providers and receipts for all four routes. |
| Buttons → Now | **Stack & Ledger Health** uses the terminal probe. **Tokens with Taste** reports UTC-day settled spend, latest recorded route outcomes and recent rejection receipts from the live gateway. |
| CLI and MCP | agy, Pi and Muse have the shared `boomtick`, `browser-mcp` and `google-drive` entries. Installed parity verified 13 BoomTick tools and a flat `td_ux_diff` schema. Agy's running policy allows `drive_read_doc`; native agy and Pi reads of the Factory Plan Tracker were verified. The Drive MCP is read-only; authorized Docs/Sheets writes use the separate container CLI. |
| Deep-coder and retired issue queue | Issue coding uses an approved CLI runner and the [cross-repo runbook](docs/xrepo-lane-runbook.md). Run history remains readable; the Queue page is gone. |
| Browser, relay and Buttons Pair | Browser and relay containers are running. End-to-end relay, profile persistence and fresh extension pairing were not verified. See [Browser MCP pairing](docs/browser-mcp-pairing.md). |
| Host and hardware | Certificate rotation, Tailscale recovery and Buttons volume recovery were not exercised. See [Buttons volume maintenance](docs/buttons.md). |
| LocalForm AI | Moved to [arii/localform-ai](https://github.com/arii/localform-ai). |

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

## Unverified live workflow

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
