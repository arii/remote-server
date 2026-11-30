# Component status

Last verified: 2026-11-21 on `main` at #1521, Python 3.11, Node 22, no Docker, no openssl, no live S5 host. "Working" means the automated checks below pass in that sandbox. It does not mean the component is healthy on the S5 host.

| Component | Status | Evidence |
| --- | --- | --- |
| backend (`backend/`) | working | Unit suites removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); gated by compile-check, ruff, config validation, and console-e2e. The modules the backend shares with deep-agent (`cli`, `runs`, `pricing`, `model_router`, `s5tools`, `ledger`, `twt_*`) live in `backend/shared/` ([#1508](https://github.com/arii/remote-server/issues/1508)). |
| frontend (`frontend/`) | working | Unit suite removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); gated by `pnpm --filter frontend lint` (tsc, knip, oxlint, 0 errors), `pnpm --filter frontend build`, and console-e2e. |
| deep-agent (`deep-agent/`) | experimental | Unit suites removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); covered by console-e2e smoke. Live model calls are not run in the sandbox. `run_coder` honors `model_tier` ([#1521](https://github.com/arii/remote-server/pull/1521)): `strong` always resolves via `route:strong` with no environment override path ([#1798](https://github.com/arii/remote-server/issues/1798)); `fast` or none keeps `CODER_MODEL` or the router default. Gaps: tests stub `build_model`, so a real gateway route value is unconfirmed against `model_router`; `scripts/queue_runner.py` now routes `model:strong` issues and auto-escalated issues (default 2 counted failures) straight to the strong tier (see `docs/twt-queue.md`); the plan path (`_default_plan_fn`) and the resume path still call `build_model(CODER_MODEL)` and never escalate. `backend/shared/task_router.py` now picks concrete `provider/id` pins per tier from the live TwT catalog at dispatch (task features -> tier suggestion + model pick, audited as `routing-decision` ledger rows); the worker applies `picks.fast`/`picks.strong` as `CODER_MODEL`/`CODER_STRONG_MODEL`. |
| TwT queue (`scripts/queue_runner.py`) | experimental | Redispatch retains the issue worktree and resumes matching stage checkpoints under the same cumulative spend cap. Unpinned calls use a free-only route and bounded cooldown replays, then a logged Nebius-only fallback. Requires the gateway's `queue_routing_phases` feature; see [queue operations](docs/twt-queue.md). |
| terminal (`terminal/`) | unverified | Image build needs Docker. CI builds it, this sandbox cannot. |
| caddy (`caddy/`) | unverified | Needs Docker and the S5 host. |
| docker-compose stack | unverified | No Docker in the sandbox. Compose validation runs in CI only. The `/var/lib/buttons` named-volume contract and a read-only check (`scripts/buttons-volume-check.sh`) are documented in `docs/buttons.md`; the check has not been run against the live S5 volume: [#1517](https://github.com/arii/remote-server/issues/1517). |
| webhook and certbot hooks (`hooks/`) | experimental | Unit tests removed ([#1827](https://github.com/arii/remote-server/issues/1827)). Not exercised against a real certificate. |
| chrome-extension (`chrome-extension/`) | experimental | Local tests verified 2026-11-24 against 30eb931 plus this patch. Working and covered by tests: form fill from the local profile vault (deterministic matcher and mocked AI paths), Review & Merge Queue, per-field fill outcomes with kept-rate, and correction learning into quarantined mappings (297 vitest tests pass, `npm test`); the offline fill-accuracy eval scores a committed 79.25% baseline and replays recorded corrections to 100% (upper bound), gating regressions (`npm run eval`); `npm run build` packages `dist/localform-ai-extension.zip`. Profile learning from pasted text, files, fetched URLs and read-only Google Drive import feeds the Review & Merge Queue with user-editable prompt guidance, accept-only guidance suggestions and an Ask card answering from ticked page/tab/vault/target sources. Firebase AI Logic hybrid SDK integration has contract/unit tests and a bundled extension build, but no real hybrid inference proof yet. Experimental or unverified: AI Model tab per-model download state and prompt-sample scoring untested against real Chrome downloads; Google Drive import disabled until an OAuth client ID is set; Drive appDataFolder sync of vault and learned state is new ([#1709](https://github.com/arii/remote-server/issues/1709)); canonical form-observer extension is undecided: [#1510](https://github.com/arii/remote-server/issues/1510). |
| buttons-pair | experimental | 31 tests pass. Lint runs in `npm run lint`. |
| browser relay | broken on S5, untested here | Compose coverage was in the removed unit suites ([#1827](https://github.com/arii/remote-server/issues/1827)). Upstream not restored on S5: [#1513](https://github.com/arii/remote-server/issues/1513). |
| gdocs-access | experimental | No automated tests run in this sandbox. Not exercised against Google. |
| scripts (`scripts/`) | working | `bash -n` and shellcheck run in `npm run lint` and CI. `scripts/check-no-shadow-skills.sh` passes. |
| root tests (`tests/`) | working | Unit suites removed from CI ([#1827](https://github.com/arii/remote-server/issues/1827)); `tests/` now holds the integration remainder (`tests/e2e/`, `tests/test_pipeline_e2e.py`). The blocking gate is console-e2e. |

## Not verifiable in the sandbox

- Docker builds and `docker compose` behavior.
- Live S5 services: Tailscale, relay, runtime data, S5 storage.
- Live LLM provider calls.

## Reproduce

```
npm run lint && npm test
pnpm --filter frontend build
```

`npm test` runs the integration remainder (`test:root`), the frontend suite, and the extension suites. The blocking CI gate is console-e2e ([#1827](https://github.com/arii/remote-server/issues/1827)).
