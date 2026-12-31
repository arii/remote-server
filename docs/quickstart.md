# Quickstart and launch checklist

One path from an installed host to a working console, and the checks that
say it works. Each line under "Checked" was run on the S5 on the date
given. Anything not run is listed under [Not verified](#not-verified).

Last checked on S5: **2026-12-29**, `main` at `83f7d1f`.

## 1. Set up

Supported: one Ubuntu 24.04 host with Docker, a hostname with a certbot
certificate, and a GitHub OAuth App. Everything else runs in Compose.

1. Install the host with [the setup plan](setup-plan.md). A host with no OS
   yet starts at [USB install and network](usb-install-and-network.md).
2. Copy `.env.example` to `.env` and fill in the domain, port, host paths and
   OAuth settings. Generate `BUTTONS_BOUNDARY_TOKEN` with
   `openssl rand -hex 32`. Never commit `.env`.
3. Create the GitHub OAuth App with callback
   `https://<TERMINAL_DOMAIN>:<TERMINAL_PORT>/oauth2/callback`.
4. Check the Compose file reads: `docker compose --env-file .env.example config --quiet`.
5. Start the stack from the host checkout: `docker compose up -d --build`.

After that, coding work happens inside the `remote-terminal-1` container,
never on the host. The checkout is `/srv/remote-server` in the container.

To update a running stack, pull `main` in the container checkout, then on
the host run `docker compose up -d --build buttons`. This restarts Buttons
only. For the #2161 boundary change, also recreate `oauth2-proxy`,
`terminal` and `caddy` with the reviewed Compose deployment so they receive
the shared credential and route configuration; updating Buttons alone is
not enough.

## 2. Health checks that change nothing

| Check | Command | Good result |
| --- | --- | --- |
| Containers | `docker compose ps` | `terminal`, `buttons`, `caddy`, `oauth2-proxy` and `twt` are up, and those with a health check say healthy |
| Buttons answers | `docker compose exec -T buttons python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health').status)"` | `200` |
| Stack and ledger | Inside `remote-terminal-1`: `python3 scripts/s5-stack-health.py --json` | `"status": "ok"` and eight checks, each `ok` |
| The same, in the console | Buttons → Now → **Stack & Ledger Health** | No failed check |
| TwT gateway | `docker compose exec -T terminal curl --fail --unix-socket /run/twt/gateway.sock http://twt/v1/models` | A JSON model list |

The stack probe reads Google Docs and the TwT socket. It sends no model
request and writes nothing. [STATUS.md](../STATUS.md) says what each check covers.

Checked 2026-12-29: all five rows. The probe returned eight checks, each `ok`.

## 3. First run

Open `https://<TERMINAL_DOMAIN>:<TERMINAL_PORT>/buttons/` and sign in with
the allowed GitHub account.

| Step | What to do | Good result | Checked |
| --- | --- | --- | --- |
| Now | Open **Now** | Open pull requests in order: ready, ready release, blocked, drafts | 2026-12-29 |
| Chat | Pick a repo, ask "which pull requests are open?" | A reply naming real pull requests. The past-runs line names the route, such as `twt → nebius:openai/gpt-oss-120b`, and the cost | 2026-12-29 |
| Review | Open **Review** | Each pull request shows why it can or cannot merge. A draft shows how to make it ready | 2026-12-29 |
| History | Open **History**, search a word | One list of pulls and actions, filtered | 2026-12-29 |
| Briefing | Open **Briefing** | A headline such as "Nothing is failing or conflicted. 1 draft." | 2026-12-29 |
| Terminal | Open `/` | A zellij session in `remote-terminal-1` | Not opened. The terminal answered 200 inside its container on 2026-12-29 |

## 4. Failures to expect, and what to do

| What you see | Why | Recovery |
| --- | --- | --- |
| The console is slow for about 3 minutes after a Buttons rebuild | Buttons rebuilds its search index at start and uses 5 to 6 cores | Wait. Nothing to fix |
| One 404 for `api/chat/session/<id>` in the browser console when Chat opens | Chat asks about a thread from before the last Buttons restart, which the server no longer holds | Nothing to fix. The saved messages still show |
| The stack probe reports `twt_models` and `twt_receipts` as `error` | The TwT socket is missing or the gateway is down | `docker compose up -d twt`, then run the probe again |
| The stack probe reports `twt_spend_limits` as `error` | A spend cap in `twt.env` is zero, missing, or the session cap is above the day cap | Fix the cap ([TwT guide](twt-agents.md)), then `docker compose up -d --no-deps --force-recreate twt` with no job running |
| A chat turn fails with "no worker attached" and a reason | No model route answered. With "Cloud allowed" that means the TwT gateway | Fix what the reason names. No other provider takes the turn |
| The agent's browser step fails with "browser busy — no shared session" | Nobody has the Browser view open | Open **Browser** in the console, then retry |
| The agent's browser step is refused for a site | You have not approved that site for this chat, or the 12-hour approval ended | Approve the card in Chat. "Stop allowing" under the chat ends an approval early |
| A call to `buttons:8000` from another container answers 403 "This caller may not use the Buttons API." | Only the terminal and the OAuth-gated proxy with the shared operator credential may call Buttons ([access model](remote-access.md)) | Call it from `remote-terminal-1` with the credential, or through the signed-in site |
| `docker compose up` fails with `127.0.0.1:9010 ... address already in use` and the site returns 502 | Open defect #2024. The cause is not known. Three recreates on 2026-12-29 did not show it | `docker compose up -d terminal`. To catch it, run `scripts/check-terminal-recreate.sh` on the host with the terminal idle: it records who holds the port |
| `remote-browser-relay-1` shows `Exited` after the terminal was recreated | The relay shares the terminal's network and still points at the removed container | Not run here: `docker compose up -d --force-recreate browser-relay` |

Checked 2026-12-29: the first, second, third (with `--twt-socket /run/twt/nonexistent.sock`)
and sixth rows. The others come from the code and its tests, or from the issue named.

## Not verified

No one has run these on S5, so treat them as unproven:

- A fresh install following section 1 from start to finish, and `tests/e2e/run.sh` on S5.
- Merging from Review on a repo with no CI, and merging a release pull request.
- The browser relay, extension pairing and the paired-Chrome target
  ([Browser MCP pairing](browser-mcp-pairing.md)), and browser profile persistence (#1546).
- The site approval check against the shared Grid browser. It was run against a local Chrome only.
- Certificate rotation, Tailscale recovery and Buttons volume recovery.

## Historical documents

These describe earlier designs. Do not follow them as instructions:
[S5 deploy and verification checklist](s5-deploy-verification.md) (five-tab console and Ask Pi),
[Pi setup](pi-setup.md), [agent-harness evaluation](agent-harness.md),
[DeepAgents direction](deepagents.md) and [LangChain migration notes](langchain-execution-guide.md).
The issue queue and deep-coder are retired: issue coding uses the
[cross-repo runbook](xrepo-lane-runbook.md).
