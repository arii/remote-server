# Buttons — operator console

Phone-first SPA + FastAPI console at `/buttons` (same TLS + GitHub OAuth
gate as the terminal). Every destructive action runs a fixed allowlisted
command with a confirm gate; reads never mutate. As-built state: this
file. Symbol anchors (file + route/function name), never line numbers.

## Layout

`frontend/src/App.tsx`: `Tab`, `TABS`, `SECONDARY_TABS`.

- **Now** (`views/NowView.tsx`) — home. Always covers every repo
  (`fetchInbox('all')`, `nowPollMs`), whatever the picker says. "Do next"
  lists failures, then pull requests ready to merge, drafts to try and
  blocked ones; "To fix" lists issues labeled `ready` first, then every
  other open issue by repo without those labeled `hold` (`issuesByRepo`).
  "Fix with agent" only fills the prompt; nothing runs until Send. A row's action opens Review, Jobs or Chat on
  that row's repo. Server health, spending and checkouts sit in one closed
  block. Rows deferred in Review stay out.
- **Chat** (`views/ChatView.tsx`, `pumpStream`) — SSE agent chat
  (`api/chat/stream`, `api/chat/resume`, `api/chat/abort`,
  `api/chat/route-hint`). Backend picker (`CHAT_BACKEND_OPTIONS`:
  auto / local / cloud), prompt starters (`CHAT_PROMPT_CHIPS`),
  approval cards gate writes. Agent runs drawer reads
  `api/agents/runs`.
- **Briefing** (`views/BriefingView.tsx`) — structured repo briefing
  (`fetchBriefing` → `GET /api/briefing?repo=`): attention, open PRs,
  reviews, conflicts, overlaps, failing runs, next actions, recent
  activity (`cleanBriefingLine`). Digest + notification controls
  (`fetchNotificationStatus`, `triggerDigest`,
  `fetchNotificationPreferences`, `fetchDigestSchedule`).
- **History** (`views/HistoryView.tsx`, secondary nav) — audit trail:
  jobs + ledger rows (`fetchJobs`, `fetchLedger`, `toHistoryRows`,
  `historyRowMatches`) plus `views/ObservabilitySection.tsx`.

Header (`App.tsx`, `components/RepoPicker.tsx`): repo picker, dirty-diff
chip (`GET /api/repo/diff`), health pill (`healthSummary`,
`HEALTH_POLL_MS`, `singleFlight`), `SyncBanner` offline outbox,
Terminal/Code links.

## API mount

Browser calls `/buttons/api/*`; `caddy/Caddyfile` (`handle /buttons*`,
`strip_prefix /buttons`) strips the prefix so the backend sees `/api/*`.
Frontend `apiClient.ts` (`apiUrl`, `BASE_URL=/buttons/`) uses relative
`api/…` paths. Backend `backend/server.py` registers
`backend/api/routers/*` via `include_router`; `GET /health` is the
liveness probe.

Routes by router (verbs + paths; see router files for shapes):

- `system.py` — `GET /api/system/health`, `GET /api/system/stats`,
  `GET /api/system/containers/{service}/logs`,
  `POST /api/system/containers/{service}/restart`.
- `repo.py` — `GET /api/repos`, `GET /api/repo/status|diff|files|health`.
  `list_repos` (`backend/core/git_helpers.py`) filters tool-runtime
  clutter (`STATUS_IGNORED_PATHS`: `.td_rag/`,
  `.agent_tool_receipt.json`, `.agents/plans/`) out of `clean` and
  `status_count`, reporting it separately as `ignored_status_count`
  (#1386). The Now strip (`views/DirtyReposStrip.tsx`) lists Dirty
  (uncommitted changes) and Out of Sync (clean but ahead/behind)
  as separate groups.
- `attention.py`, `inbox.py` — `GET /api/attention`,
  `POST /api/attention/snooze|unsnooze`, `GET /api/inbox?repo=`
  (`repo=all` adds `prs`, `issues` and `unchecked`, the repos GitHub
  would not read).
- `pulls.py` — `GET /api/prs|pr-details|pr-diff`, `POST /api/pr-action`
  (merge / update / approve / request-changes, server re-checks
  fresh PR state at tap time; fix-ci retired, #428).
- `issues.py` — `GET /api/issues|labels`, `POST /api/create-issue`,
  `POST /api/issue-draft|issue-label`, `GET /api/repair/verify-command`.
- `jobs.py` (`RunRegistry` in `backend/exec/engine.py`) —
  `GET /api/jobs`, `GET /api/jobs/stream` (SSE),
  `POST /api/jobs/run|run-td|run-plan|clear`,
  `GET /api/jobs/runs/{rid}|runs/compare`,
  `GET /api/jobs/runs/{rid}/stream`, `POST /api/jobs/runs/{rid}/cancel`,
  `GET /api/jobs/plans|plans/{name}`, schedule CRUD
  (`GET|POST /api/jobs/schedule`, `DELETE /api/jobs/schedule/{sid}`).
  Single-flight: a second run 409s while one is active; cancel first.
- `chat.py`, `agent.py`, `agents.py` — `GET|POST /api/chat/stream`,
  `GET /api/chat/route-hint`, `POST /api/chat/abort|resume`,
  `GET /api/pi-progress/{rid}`, `GET /api/agent/providers`,
  `POST /api/agent/turn|abort`, `GET /api/agents/runs…|budget|health`.
- `briefing.py` — `GET /api/briefing?repo=`, `GET /api/status`,
  `GET /api/ledger?kind=&limit=&since=`, `POST /api/ledger/clear`
  (truncates + tombstone; gated like jobs/clear on
  `{intent: "ledger-clear", confirmed: true}`; briefing reads are not
  ledgered).
- `ops.py` — `POST /api/terminal/takeover`,
  `GET /api/workflow-health?repo=`, `POST /api/clear`, `GET /api/health`.
- `notify.py` — `POST /api/webhook` (GitHub push auto-pull, see below),
  `GET|POST /api/notifications/status|test|trigger-digest|preferences|digest-schedule`.
- `deferred.py` — `GET|POST|DELETE /api/deferred`, `POST /api/deferred/bulk`.

## Notifications

Push via ntfy (`NTFY_TOPIC`, `NTFY_URL`, `NTFY_TOKEN`) and/or a generic
JSON webhook (`NOTIFICATION_WEBHOOK_URL`); see `.env.example`. Digest
cadence via `DIGEST_INTERVAL_HOURS` / `POST /api/notifications/trigger-digest`;
event set via `NOTIFY_EVENTS`. Unconfigured state surfaces in Briefing
(`digestUnconfiguredReason`). The check loop (#822) is a `check-notifications`
jobs action on a `quarter-hourly` schedule, one per checkout, seeded
automatically — ci_fail/conflict/job_fail pushes and the interval digest fire
from the shared 60s tick with state dedup (`job_fail` covers engine runs that
finish nonzero, watermarked per repo+action so each red run pushes once);
failed fetches keep prior keys and failed digest sends never stamp (#532).
Delete a schedule to stop its repo (deletes stick; new checkouts seed on a
later tick).

## Webhook auto-pull

`POST /api/webhook` (edge: `/buttons/api/webhook`, a
`--skip-auth-route` in `docker-compose.yml`) pulls `main` on push:
HMAC-SHA256 (`WEBHOOK_SECRET`, fail closed when unset), push-only,
allowlisted repos, `--ff-only`. Pull only — never rebuild, never
install. The last pull per repo (ok, advanced, detail, skip reason) shows in
`GET /api/status` under `webhooks`; it is in-memory, so it resets when the
backend restarts. The ledger (`kind=webhook`) keeps the history.

## Architecture

```text
browser -> oauth2-proxy (TLS + GitHub OAuth)
        -> caddy:8080 (compose network only)
           -> /         -> terminal:7681
           -> /buttons* -> buttons:8000 (prefix stripped)
           -> /code*    -> code-server:8080
```

`buttons` is one image (`Dockerfile`): Vite SPA (`VITE_BASE=/buttons/`,
served as static files) + FastAPI backend (`backend/server.py`) on
`:8000`, compose-network only. Ledger persists on
`buttons-data:/var/lib/buttons` (never in a checkout). The container
mounts the Docker socket (root-equivalent, same trust as terminal) and
the checkouts at host-identical paths; never publish its port or bypass
oauth2-proxy.

## Security properties

- Allowlist, not a shell: fixed argv per action, validated repo/PR/enum
  inputs, shlex-quoted interpolations. A reached page can only run what
  the routers expose.
- Same gate as the terminal: no separate login. If oauth2-proxy is down,
  the console is down too.
- Webhook exception, tightly scoped: exact-path POST skip-auth + HMAC +
  repo/branch allowlist + fast-forward only; it can only pull checkouts.
- PWA install assets exception (#943): `GET /buttons/manifest.json` and
  `GET /buttons/icons/*` skip auth (public, non-sensitive) because
  browsers fetch the manifest without credentials; the shell and all
  `/api` routes stay gated. The manifest link also sends
  `crossorigin="use-credentials"` so credentialed fetches work.

## State volume

`/var/lib/buttons` is a **container path**, backed by the named compose volume
`buttons-data` (`remote_buttons-data` on S5, project prefix `remote_`). It is
mounted read-write in the `buttons` and `terminal` containers. It is not a
checkout path and not a host bind mount, so the S5 host has no
`/var/lib/buttons` directory and a missing host directory is not a fault.
A local test run that cannot find it (no Docker, stale venv, absent fixtures)
says nothing about the live volume.

Both containers run as root (no `USER` in the Dockerfile), so state files are
owned by `0:0`. Do not chown them or bind-mount a host directory over the
volume.

Expected state (written on first use; a fresh volume lacks the files until the
feature runs):

| File | Written by |
| --- | --- |
| `jobs_schedules.json` | action schedules (`backend/api/routers/jobs.py`) |
| `jobs_runs.json` | job run snapshot (`backend/exec/engine.py`) |
| `agent_control_state.json` | co-browse pause state (`agent_control.py`) |
| `attention_snooze.json`, `deferred.json` | attention snooze and deferred queue |
| `deep-agent/` | deep-agent state dir (`DEEP_AGENT_STATE_DIR`) |
| `impact-pass/` | impact pass state (`backend/impact_pass.py`) |

Inspect read-only on S5 (neither command changes anything):

```bash
docker volume inspect remote_buttons-data
docker compose exec -T buttons sh -c 'stat -c "%n %u:%g %s" /var/lib/buttons/* && find /var/lib/buttons -maxdepth 1'
```

Smoke check (run from the checkout inside the `terminal` container, which
mounts the volume; the buttons image does not ship `scripts/`. Read-only,
exits non-zero if the directory or `jobs_schedules.json` is unreadable):

```bash
cd /srv/remote-server && sh scripts/buttons-volume-check.sh
```

Override with `BUTTONS_DATA_DIR` and `BUTTONS_REQUIRED_STATE`. The script is
covered by `tests/test_buttons_volume_check.py` against a temp directory, which
is how local runs stay separate from live-deployment checks.

## Model registry

Model pins (which model a task such as `triage` or `briefing` uses), provider
metadata, route policies, and prices come from `backend/shared/model_registry.py`.
Terminal and Buttons read the same SQLite file on the state volume,
`/var/lib/buttons/model_registry.sqlite3`. There is no built-in model or price
fallback: a missing database or required pin fails explicitly, and Briefing
logs the error and omits only its optional narrative. Before deploying the
strict reader, verify that the existing volume contains every required pin,
price, and direct-provider free/paid row; missing rows fail closed. Edit the
registry from the Buttons container:

```sh
docker compose exec buttons python3 -m backend.shared.model_registry show
docker compose exec buttons python3 -m backend.shared.model_registry pin triage <model> --reason "<why>"
docker compose exec buttons python3 -m backend.shared.model_registry add-model <provider> <model>
docker compose exec buttons python3 -m backend.shared.model_registry price <model> <in per 1M> <out per 1M>
```

A pin adds a row to the history and never overwrites one. To undo a pin,
pin the earlier model again with a new reason. Chat, triage, and Briefing
read the current row for each new resolution, so a pin change does not require
a restart. On a new volume, `add-model` creates the empty schema; add the
models and prices before setting their pins. Hosted TwT routes continue to
select per task from their live catalog; the registry does not impose a
free-first or fixed provider order.

## Deploy

On the S5, from the stack checkout:

```bash
git pull --ff-only
docker compose up -d --build buttons
```

Verify: `/` still opens the terminal, `/buttons` shows Now, Status pill
reads `N/M containers up`. Rollback: repoint oauth2-proxy upstream to
`terminal:7681`, `up -d oauth2-proxy`, `down caddy buttons`.
