# Ideas parked outside `main`

Items marked **Maybe** during the salvage triage. They are not on the roadmap. Each one needs a decision before it returns to `main` or moves out.

Archive reference: tag `pre-cleanup-2026-11-21`, branch [`archive/pre-cleanup`](https://github.com/arii/remote-server/tree/archive/pre-cleanup), commit [`7f3a2cc`](https://github.com/arii/remote-server/commit/7f3a2cc9db42156a9549145839ff99819cacce78).

Nothing here has been deleted. Any removal from `main` happens only after the exact file list is reviewed in a PR.

## 8. Shared Chromium, browser relay and `buttons-pair/`

- **What:** a shared Chromium service and browser relay (see `docker-compose.yml`), plus `buttons-pair/` for pairing your own Chrome.
- **Open question:** does browser driving belong in `remote-server` or in a dedicated browser-agent repo?
- **Until decided:** keep in place. Archived at [`archive/pre-cleanup`](https://github.com/arii/remote-server/tree/archive/pre-cleanup) ([`7f3a2cc`](https://github.com/arii/remote-server/commit/7f3a2cc9db42156a9549145839ff99819cacce78)).
- **Note:** the relay tests (`test_browser_relay`) need openssl and docker, so they only run on a full host.

## 11. Multi-agent lane orchestration (`.agents/skills`)

- **What:** `lane-coder`, `lane-orchestrator`, `swarm`, `talker-*`, `td-tools`, `audit-*`, `independent-tests`.
- **Extraction boundary (decided Dec 28, 2026):** shared skills live in `arii/boomtick`, personal ones in the private `arii/skills` repository, and `remote-server` tracks only server-specific ones.
- **Archived at:** [`archive/pre-cleanup`](https://github.com/arii/remote-server/tree/archive/pre-cleanup) ([`7f3a2cc`](https://github.com/arii/remote-server/commit/7f3a2cc9db42156a9549145839ff99819cacce78)).
- **Next step:** list which skills are reusable and which are repo-specific.

## 13. Skills provisioning and lockfile

- **What:** `skills-lock.json`, `deep-agent/skills-lock.json`, `scripts/provision-skills.sh`, `scripts/verify-skills.sh`.
- **Decision (Dec 28, 2026):** `skills-lock.json` and its provision and verify scripts stay in `remote-server`. The lockfile lists what this checkout installs, like `pnpm-lock.yaml`.
- **Archived at:** [`archive/pre-cleanup`](https://github.com/arii/remote-server/tree/archive/pre-cleanup) ([`7f3a2cc`](https://github.com/arii/remote-server/commit/7f3a2cc9db42156a9549145839ff99819cacce78)).
- **Depends on:** idea 11.

## 9. LocalForm AI: moved

- **What:** the LocalForm AI form export/import extension. It is the hybrid AI form and job-application filling workflow.
- **Decision:** develop and package the extension in [arii/localform-ai](https://github.com/arii/localform-ai).

## 10. Google Docs access (`gdocs-access/`): Reconfigure

- **What:** a Google Docs access spike that currently hardcodes a personal doc ID.
- **Decision:** keep. Replace the hardcoded doc ID with proper config and OAuth, then use it for the agent ledger and webhook plans. Not a removal candidate.
