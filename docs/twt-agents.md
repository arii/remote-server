# Audited hosted agents and local agents on S5

The Compose `twt` service builds the pinned BoomTick revision in
`docker-compose.yml`. It stores the catalog and receipts in the `twt-data`
volume and serves a private Unix socket. Terminal and buttons mount only
the socket directory, read-only at `/run/twt`.
Their `TWT_BASE_URL=http://twt/v1` and
`TWT_UDS=/run/twt/gateway.sock` select HTTPX Unix-socket transports for
sync/async OpenAI clients, plus receipt lookup/recovery.
Explicit diagnostic provider clients do not use the TwT socket.
There is no TCP fallback when
a configured socket is missing or unavailable.

Compose mount/environment changes require a later container recreate;
do not restart containers running jobs. After they are available, probe
without inference:

```sh
docker compose exec -T terminal curl --fail --unix-socket /run/twt/gateway.sock http://twt/v1/models
```

Configure provider credentials in the untracked `twt.env` (mode 0600).
The tracked `twt.defaults.env` enables Groq, NVIDIA, OpenRouter, SambaNova,
Cloudflare, Google, and Nebius, and sets a $5.00 UTC-day cap
(`TWT_DAILY_BUDGET_USD`) and a $1.00 session cap (`TWT_SESSION_CAP_USD`).
A key set in `twt.env` replaces the default. Both caps must be dollar amounts above 0, and the session cap must not exceed the day cap: the stack health probe (`scripts/s5-stack-health.py`, shown on Now as TwT) fails its `twt_spend_limits` check otherwise. One key is the exception: `OPENAI_API_KEY` comes from the stack's `.env` through Compose's `environment`, which beats both files, so set it in `.env` and not in `twt.env`. TwT reserves each paid attempt
against the configured UTC-day cap before dispatch, and refuses one whose cost
it cannot bound. That cap is the only spending limit on chats through the TwT
socket: `NEBIUS_SPEND_CAP_USD` covers direct Nebius and OpenRouter calls, and
any TwT gateway reached without the socket. The session cap applies per
`X-Session-Id`: a Buttons chat sends its thread id, so one thread can spend
up to the session cap, and the Briefing intro sends one id a day plus a
$0.02 ceiling on each call (`X-Max-Cost-Usd`). Factory routing
prefers eligible free catalog rows, then paid Google, then paid Nebius.
Recreate only `twt` when changing its environment,
with the queue idle. The service does not accept a static strong-model
list: `route:strong` selects eligible models from the live catalog.
For configuration or catalog changes, use Compose rather than host
SSH or systemd:

```sh
docker compose up -d --no-deps --force-recreate twt
docker compose exec -T twt /app/venv/bin/twt models
docker compose exec -T twt /app/venv/bin/twt sync
docker compose exec -T twt /app/venv/bin/twt report
```

The `twt-sync` service runs `twt sync` at start and every 12 hours, because
TwT stops serving catalog rows 24 hours after their last sync.

## Routing

`TWT_BASE_URL` defaults to `http://127.0.0.1:8000/v1`. Hosted requests use
TwT's OpenAI-compatible `/v1/chat/completions` default route. Automatic hosted
selection never connects directly to OpenRouter/Nebius. Explicit diagnostic
provider preferences remain available.

Local requests go straight to Ollama at `OLLAMA_URL`. TwT does not log them;
they appear in the run ledger only. Model names containing `cloud` are
rejected. `S5_LOCAL_ONLY=1` allows local requests only. `NEBIUS_ONLY=1` is a
legacy force-remote flag and now selects TwT, not direct Nebius.

Hosted provider catalog includes Google, Groq, NVIDIA, OpenRouter,
SambaNova, Cloudflare (with 10,000 daily free Neurons), Mistral, and Nebius.
Google, Groq, NVIDIA, OpenRouter, SambaNova, and Cloudflare are free-only
providers and serve only zero-priced models on the default route. Mistral
is metered, not free-only: its API requires active billing, so Mistral
attempts bill per token instead of serving as a zero-cost fallback, and
when TWT_DAILY_BUDGET_USD is set they pass through the same daily budget
gate as Nebius.

### Pipeline model routing

The pipeline coder sends `route:strong` on its first call. TwT chooses from its
synced catalog using model eligibility, task effectiveness, and the remaining
issue budget, not a fixed provider order or a local-first policy. The pipeline
sends no provider pins and does not preflight model availability. The former
`CODER_STRONG_MODEL` override has been removed.

The shared model router caps every pipeline stage at 8192 output tokens
and 64000 serialized history characters. Oversized tool results and old
assistant output are compacted before complete old tool exchanges are
dropped; system/user instructions and the latest exchange are preserved.
Oversized instructions fail rather than being silently discarded.
TwT waits up to 60 seconds total per request for free-provider RPM or
Retry-After cooldowns, with at most one retry of a free-provider 429.
Metered attempts must fit the remaining request and applicable provider budgets.
Zero-priced free attempts cost zero even when errors omit token usage.

Chat's "Cloud allowed" choice and the opt-in Briefing intro (`BRIEFING_NARRATOR=twt`) both send to TwT and to no other provider. If the gateway is down, the chat turn fails with the reason and the Briefing shows no intro.
Hosted ledger costs use TwT's `x-cost-usd` header or `usage.cost`.
Coder trace aggregation preserves the reported cost. Missing, partial,
negative, or non-finite costs remain unknown and block direct provider calls
rather than being repriced from the gateway's dynamic model name.
HTTP errors also retain TwT's cost headers in the ledger, independently
of whether completion token usage is available.

Each pipeline request carries a UUID trace ID, durably journaled under
`<state>/receipts/`. On return, timeout, or cancellation the pipeline asks
TwT's loopback-only `/v1/receipts` endpoint to stop undispatched fallbacks
and waits at most 200 seconds for already-dispatched calls to settle.
Reconciliation joins exact IDs against ledger rows, refreshes aggregate
costs, and inserts missing receipts without double billing. Unsettled or
unknown receipts fail closed; a journal can be resumed after a hard kill
with `python3 -m backend.shared.twt_receipts <journal.jsonl>` using the original
ledger/state environment. Receipt responses contain billing metadata, not
prompts. TwT checks client disconnection again after cooldowns and before
upstream dispatch, so a disconnected client cannot start a new billable attempt.

Coder command execution remains the allowlisted `run_check` tool with its
cwd pinned to the issue worktree. The disk backend deliberately does not
implement an unrestricted sandbox shell; its unavailable `execute` tool
is removed from the tool registry, not merely hidden from the model.

The service adapter tests require installing the pinned TwT package in
the test environment in addition to the deep-agent dependencies.
