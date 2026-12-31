# Remote access — browser terminal without SSH, GitHub OAuth auth

Researched October 2026; **revised 2026-10-22** for Ari's actual setup:
he already runs dynamic DDNS + certbot serving on a separate (non-443) port.
This design **reuses that existing DDNS hostname and those Let's Encrypt certs**
for the terminal's TLS instead of provisioning new ones. Target: Ubuntu Server
24.04, Docker, residential NAT, dynamic IP. Single user (Ari). Phone web
browser, no SSH client. GitHub OAuth as the identity.

## Recommendation

**`https://<DDNS>:<PORT>` → oauth2-proxy (terminates TLS with Ari's existing
Let's Encrypt certs, GitHub provider, single-GitHub-user allowlist) →
ttyd + zellij. Tailscale runs on the host only, as the VPN mesh for admin access; the
terminal does not require it.**

Request flow:

```
phone browser ──https://TERMINAL_DOMAIN:TERMINAL_PORT──▶ oauth2-proxy
   (any network, no app)                                  │ TLS w/ existing LE cert
                                                          │ GitHub OAuth, 1-user allowlist
                                                          ▼
                                                   caddy:8080 (compose net)
                                                     ├── / (terminal:7681, ttyd + zellij)
                                                     ├── /buttons* (buttons:8000)
                                                     ├── /code* (code-server:8080)
                                                     │     └─ Continue extension (Ollama qwen3:8b)
                                                     └── /hrm* + future /<name>* repo previews
                                                           (pattern: docs/repo-previews.md)
```

### code-server behind GitHub OAuth gate via /code subpath
`code-server` is served under the `/code` subpath through the existing chain (`oauth2-proxy` → Caddy) on the single public port `TERMINAL_PORT` without requiring a second port forward or extra firewall rule:
- Reuses the existing Let's Encrypt certificate and GitHub OAuth single-user allowlist on `TERMINAL_PORT` (cookie path `/` covers `/code`).
- Caddy strips the `/code` prefix (`uri strip_prefix /code`) and reverse proxies requests and websocket upgrades to `code-server:8080`.
- Runs `code-server` with `--auth none` inside the private compose network, treating oauth2-proxy as the sole security boundary.
- Persists user extensions and settings across container recreates via named volumes `code-server-data` and `code-server-config`. Workspace files such as `User/Workspaces/*.code-workspace` live on `code-server-data`, and the folders they point at (`/srv/repos`, `/srv/remote-server`) are host bind mounts — so both the workspace and its trees survive recreates.
- Installs the declarative extension set in `config/code-server/entrypoint.d/extensions.txt` on every start (idempotent boot hook via `$ENTRYPOINTD`; edit the list, then `docker compose up -d --no-deps code-server`).
- Preconfigures the Continue extension in `config/continue/config.yaml` pointing to local Ollama at `http://ollama:11434` with `qwen3:8b` for offline, zero-external-call in-IDE assistance.
- Buttons dashboard provides launcher tiles to quickly switch between the terminal (`/`) and VS Code (`/code`).

Why this shape: Ari already owns the hard parts (DDNS hostname, valid certs,
a forwarded port). oauth2-proxy terminates TLS *itself*
(`--tls-cert-file`/`--tls-key-file`, verified flags in v7.x), so there is no
Caddy/Traefik to run and no new certificate to babysit — the certbot
deploy-hook restarts the proxy on renewal. GitHub is enforced at the only
public listener. Tailscale remains for everything the terminal shouldn't
expose (SSH, future services) and as a fallback path if the public port is
blocked on some network (see §VPN).

## Terminal stack — what was evaluated

### Web terminal: ttyd vs wetty vs GoTTY

All serious web terminals render with **xterm.js** (ttyd, wetty, VS Code,
code-server) — so the on-screen terminal itself is near-identical. The choice
is about the server side:

| | ttyd | wetty (WeTTY) | GoTTY |
|---|---|---|---|
| Language / size | C, single static binary (~2 MB) | Node.js app | Go |
| Frontend | xterm.js | xterm.js | hterm (older, worse mobile) |
| Maintenance (Oct 2026) | Active: v1.7.7, 12.5k stars, releases current | Maintained (butlerx/wetty) | Effectively stale (yudai/gotty) |
| Auth story | None built-in — designed for a proxy in front (`-H` auth-proxy header support) | SSH/login based; heavier | Basic-auth password only |
| Mobile-relevant | `-W` writable, `--max-clients`, `-t` client options (fontSize), ping keepalive | Comparable xterm.js UX, needs an SSH daemon | Skip |

**Pick: ttyd 1.7.7.** Lightest, actively maintained, built for exactly this
"proxy handles auth" topology. Two gotchas baked into the compose file:
(1) ttyd ≥ 1.7.5 is **read-only by default** — `--writable` is required or the
shell is view-only; (2) `--max-clients 1` — one phone, one session.

wetty is the fallback if you ever want SSH-credential login instead of OAuth;
GoTTY is out (stale, hterm).

### Session persistence: zellij vs tmux vs abduco/dtach

The phone problem with tmux is not tmux — it's the **prefix key**. Touch
keyboards (Gboard etc.) have no usable Ctrl/Alt, so tmux's invisible
`Ctrl-b`-then-key system is unusable on a phone without switching to a hacker
keyboard. What actually matters on a phone:

| | zellij (picked) | tmux | abduco / dtach |
|---|---|---|---|
| Discoverability | **On-screen hint bar** — bindings visible, no memorization | Must memorize prefix sequences | N/A (no panes at all) |
| Touch | **Mouse mode on by default**: tap-to-focus panes, touch scroll | Needs `set -g mouse on` config | N/A |
| Keybindings | Modal, no prefix key for pane ops | `Ctrl-b` prefix for everything | Detach-only (`Ctrl+\`-class) |
| Resume | `zellij attach --create main`; sessions auto-persist | `tmux new -A -s main` | Attach/detach only, **no scrollback restore** |
| Config | `simplified_ui`, `pane_frames` — tuned for small screens | Needs a full `.tmux.conf` to get close | Nothing to configure |
| Footprint | Rust binary, ~22 MB RSS | C, ~2 MB/session | 52 KB |

**Pick: zellij 0.45.1.** The decisive phone-UX points: the hint bar (you can
see what to press), tap-to-focus without any modifier key, and
`simplified_ui` (no nerd-font glyphs the phone can't render).

Key design insight: **with `zellij attach --create main` as the ttyd command,
the user never needs the detach keybinding at all.** Closing the browser tab
kills the websocket; ttyd SIGHUPs the zellij client; the session persists
server-side; reopening the URL re-attaches to the exact same session,
scrollback intact. Detach becomes "close the tab" — the most phone-native
gesture there is. abduco/dtach were considered for their zero-keybinding
minimalism, but they restore no terminal state on reattach (blank screen),
which is worse than zellij on every axis that matters here.

Concrete mobile tuning (in `terminal/config.kdl`, baked into the image):
`simplified_ui true`, `mouse_mode true`, `pane_frames false`
(small screens), `default_shell "bash"`. ttyd flags:
`--writable --max-clients=1 --ping-interval=30 -t fontSize=15`
(30s ping keeps the websocket alive on flaky mobile data).

The terminal image (`terminal/Dockerfile`, built by compose) bundles
ttyd + zellij + the Docker CLI, mounts the repo at `/srv/remote-server` and
the Docker socket — so `docker compose ps/up/logs` all work from the phone.
The socket mount is root-equivalent by design; the GitHub OAuth single-user
gate is the security boundary (see threat model).

## VPN — Tailscale on the host only, WireGuard documented as the alternative

Ari asked for a VPN. Decision: **Tailscale only, owned by the host.**
`tailscaled` runs as a systemd service on the host and is the single owner of
`tailscale0`. Docker no longer runs Tailscale (#1514): the former `tailscale`
compose service fought the host daemon for the TUN device
(`TUN device tailscale0 is busy`) and restarted in a loop, so the service,
its `tailscale-state` volume, `scripts/tailscale-entrypoint.sh` and the
`TS_*` env vars were deleted. Install, auth and upgrade Tailscale with the
host package manager and `tailscale up`, not with compose.

One-time host steps for an existing deployment (run by the repo owner on S5;
the compose file no longer starts the container, but it does not remove the
old one):

```sh
docker compose rm -sf tailscale        # remove the old container
docker volume rm remote_tailscale-state  # old state; host tailscaled keeps its own
docker compose up -d --remove-orphans
systemctl status tailscaled && tailscale status
docker compose ps                      # no restarting containers
```

(The volume name carries the compose project prefix; check `docker volume ls`.)
Rationale for Tailscale at all:

- The terminal's primary path is the public DDNS URL — no VPN needed for it.
- Tailscale covers what the public path must not: SSH, and any future service
  (dashboards, Ollama if the agent profile is ever enabled) — all reachable
  over the mesh with zero additional public listeners.
- It is the fallback when the public port is unreachable: restrictive
  hotel/café firewalls often block non-443 ports, while Tailscale's NAT
  traversal usually gets through. Serving the proxy over the tailnet is a manual host
  command (`tailscale serve`), not part of the deployment.
- Phone UX is one app toggle; full-tunnel mode is available in the app.

**Alternative (documented, not chosen): self-hosted WireGuard**
(`linuxserver/wireguard` container). You get no third-party coordination
server and full control of keys — at the cost of a UDP port forward on the
router, manual key distribution, and configuring the WireGuard app on the
phone yourself. Choose this if Tailscale-the-company ever becomes a problem;
the compose change is one service.

**Rejected: both.** Two VPNs for one user is two key systems, two phone apps,
two things to debug — with no additional capability.

## Reusing the existing DDNS + certbot — concrete mechanism

Nothing new is provisioned. The moving parts:

1. **`.env` parameters** (`TERMINAL_DOMAIN`, `TERMINAL_PORT`, `LE_DIR`):
   `TERMINAL_DOMAIN` must be a hostname your DDNS already keeps pointed at
   the box **and** a domain certbot already holds a cert for — verify with
   `certbot certificates`. `TERMINAL_PORT` is the separate port your existing
   setup already serves (your router presumably already forwards it; confirm
   it forwards to the S5). Works with any DDNS provider — only the hostname
   changes.
2. **TLS termination in oauth2-proxy**: `--https-address=0.0.0.0:${TERMINAL_PORT}`
   with `--tls-cert-file=/certs/live/${TERMINAL_DOMAIN}/fullchain.pem` and
   `--tls-key-file=.../privkey.pem`. The **whole** `${LE_DIR}` (`/etc/letsencrypt`)
   is mounted read-only at `/certs` — not individual files — because `live/`
   contains symlinks that certbot re-points on every renewal; file-level mounts
   would pin the old certificate. The proxy runs as root in-container solely
   to read the root-owned privkey; the key never leaves the host.
3. **Renewal**: `scripts/install-certbot-deploy-hook.sh` (run once as root)
   installs `scripts/certbot-deploy-hook.sh` into
   `/etc/letsencrypt/renewal-hooks/deploy/`. certbot runs deploy-hooks only
   when a cert actually renews; the hook restarts the oauth2-proxy container
   so it loads the new certificate. oauth2-proxy reads certs once at startup —
   without the restart it would serve the expired cert indefinitely.
4. **GitHub OAuth App**: callback URL
   `https://<TERMINAL_DOMAIN>:<TERMINAL_PORT>/oauth2/callback`, registered
   **exactly** (GitHub allows non-443 ports in callback URLs). Put it in
   `.env` as `OAUTH2_PROXY_REDIRECT_URL`.
5. **No Tailscale needed for the terminal.** The phone opens the public URL
   directly — GitHub login in the mobile browser, then the terminal.

## Threat model note (updated for public exposure)

This design **does** expose a port to the internet (unlike the earlier
Tailscale-only draft) — deliberately, reusing Ari's existing public setup.
The consequences:

- **The oauth2-proxy GitHub gate is the entire auth boundary.** There are no
  passwords anywhere; identity is GitHub OAuth with a single-username
  allowlist (`GITHUB_USER`), 12h cookie expiry, 1h refresh against GitHub.
  A GitHub account takeover = shell access. **Protect the GitHub account with
  a passkey/2FA** — this is the sharpest residual risk and it is unchanged
  from the earlier design.
- **The gate fails closed when `GITHUB_USER` is missing.** An empty or unset
  `GITHUB_USER` would leave oauth2-proxy with no user restriction, and with
  `email_domains = ["*"]` in `config/oauth2-proxy.cfg` that admits ANY
  GitHub-authenticated user. To make that misconfiguration impossible,
  `docker-compose.yml` interpolates the var as
  `${GITHUB_USER:?...}`, so `docker compose config`/`up` refuse to start
  with an actionable error instead of silently running an open gate. Never
  remove the `:?` guard or default the var to an empty value.
- **What the public sees**: one TLS port serving an OAuth login page. No
  terminal bytes, no headers, no version strings leak before authentication
  (oauth2-proxy serves its own sign-in page; ttyd is unreachable except
  through the proxy on the compose network).
- **Defense in depth**: `--max-clients 1` on ttyd (no concurrent sessions);
  `reverse_proxy = false` (don't trust client X-Forwarded headers at the
  edge); `cookie_secure/httponly/samesite`; UFW default-deny with exactly two
  allow rules (terminal port public, SSH LAN-only); fail2ban on the SSH jail.
  Consider adding fail2ban or rate-limiting on the oauth2-proxy logs later —
  not in this revision.
- **Terminal container = root-equivalent** (Docker socket mounted so the
  stack is manageable from the phone). This is intentional and documented;
  it means the OAuth gate's integrity is load-bearing — same as SSH key
  auth on a normal admin box.
- **Out of scope**: physical security of the box; Tailscale control-plane
  trust (only used for admin VPN, not the terminal path); GitHub's own
  security.

## Inside the Compose stack (issue #2017)

The OAuth gate guards the public way in. Inside the stack three things
keep a service from reaching what it does not use.

1. Four networks in `docker-compose.yml`, one per kind of traffic:

   | Network | Members | For |
   |---|---|---|
   | `operator` | oauth2-proxy, caddy, terminal, code-server, buttons | The signed-in way in, and the terminal's calls to Buttons |
   | `models` | ollama, terminal, code-server, buttons | Local model calls |
   | `browsing` | browser, terminal, buttons | Driving the shared browser |
   | `twt` | twt, twt-sync | The gateway's own outbound calls. Callers use its socket |

2. ttyd and code-server have no login of their own, so each listens
   only on its `operator` address. The browser and Ollama share other
   networks with the terminal and get no reply from `terminal:7681`.

3. Buttons checks every caller. It serves a request only when it comes
   from Buttons itself, from the terminal, or from Caddy forwarding for
   the OAuth proxy or the terminal, and the operator caller presents the
   shared Basic-auth credential. OAuth2-Proxy injects that credential
   after login; terminal clients send it directly. Any other service gets
   403, even with a valid credential. `/health` and the profile probe's
   static page stay open. The rule is `backend/core/service_boundary.py`,
   switched on by four `BUTTONS_BOUNDARY_*` variables in
   `docker-compose.yml`.

The shared browser can no longer open the console at `caddy:8080`: it
is not on that network.

Check all of it on a throwaway project, not the live stack:
`bash scripts/check-service-boundary.sh` (26 requests, about 25 seconds).

Still open:

- The terminal, code-server and Buttons share the `operator` network,
  so each can reach the other two and Caddy. All three are operator
  tools, and Buttons still refuses code-server.

## What I could not verify

- **ttyd release asset name** (`ttyd.x86_64`): the Dockerfile downloads it
  from the GitHub release and smoke-tests with `--version` at build time, so
  a rename fails loudly with the fix location in the comment. zellij's
  `zellij-x86_64-unknown-linux-musl.tar.gz` naming is long-standing.
- **zellij `attach --create` flag name** in 0.45.x: stable for years, but
  confirm with `zellij attach --help` inside the built image if attach fails.
- **zellij KDL keys** (`simplified_ui`, `mouse_mode`, `pane_frames`,
  `default_shell`): long-standing; zellij warns (does not crash) on unknown
  keys — check `docker compose logs terminal` after first start.
- **GitHub OAuth callback with port**: allowed per GitHub's docs and widely
  used, but register the URL exactly — a mismatch fails closed at GitHub.
- **oauth2-proxy `user: "0:0"`**: the official image already runs as root;
  the directive makes the LE-privkey read explicit. If a future image ships
  non-root, this line is what keeps TLS working.
- **quay.io/oauth2-proxy v7.9.0 flag names**: `--tls-cert-file`,
  `--tls-key-file`, `--https-address`, `--http-address=` (empty disables) are
  current v7.x; flag names occasionally deprecate — check `--help` at deploy.
- **Phone UX specifics** (touch keyboard behavior, pinch-zoom in xterm.js):
  assessed from xterm.js/ttyd/zellij docs, not hands-on testing on Ari's
  phone — verify on first login.

## Shared terminal safety

The terminal is a **shared zellij session**: every attached browser,
agent, and device sees the same panes.

- **Secrets broadcast to every attached client.** A pane showing a
  file with API keys or tokens is visible to all attached sessions.
  Do not open secret-bearing files in the shared session; view them in
  a private shell (SSH) instead. If a secret was displayed
  and there is any doubt about which sessions were attached, rotate
  it. Access is still gated to the owner's GitHub account. The risk
  is inside that boundary, across her own agents and devices.
