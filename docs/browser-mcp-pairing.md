# BrowserMCP pairing — agent sees your Chrome (via extension)

BrowserMCP's relay is **loopback-only by design**: the extension talks to
`ws://127.0.0.1:<port>` on the machine where Chrome runs, and the daemon
binds the first free port of 9010–9012 (recorded in `~/.browsermcp/daemon.json`
next to the agent). Traffic goes through the in-stack `browser-relay` service
in `terminal`'s network namespace, which `terminal` publishes on S5 loopback
only:

- **S5 desktop Chrome:** `127.0.0.1:9010` (S5 host) -> `terminal:19010` (`browser-relay`) -> daemon `127.0.0.1:9010`
- **Laptop Chrome:** `localhost:9010` (laptop) -> `ssh -L` -> `127.0.0.1:9010` (S5 host) -> `terminal:19010` -> daemon `127.0.0.1:9010`

`browser-relay` shares `terminal`'s network namespace, so no terminal recreate
is needed when editing `config/browser-relay/Caddyfile`. It listens on `19010`
because the daemon already holds `127.0.0.1:9010` inside the namespace, and
`terminal` publishes `"127.0.0.1:9010:19010"` on S5 loopback (never `0.0.0.0`),
remaining stable across container recreates without tracking container IPs.

## One-time setup

1. Install the [Browser MCP extension](https://browsermcp.io/install) in
   Chrome and pin it to the toolbar.
2. **If using Chrome on S5 directly:** no SSH tunnel or host systemd unit is
   needed — the extension connects directly to `127.0.0.1:9010`.
3. **If using Chrome on your laptop:** join the tailnet on the laptop.
   From a checkout of this repo on a Linux laptop with systemd user services,
   run:

   ```sh
   bash scripts/setup-browsermcp-tunnel.sh
   ```

   The installer enables the user service and verifies the relay. Set
   `S5_SSH_TARGET` at install time to use a different SSH target. On a laptop
   without systemd, run the same forward in the foreground:

   ```sh
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:9010:127.0.0.1:9010 ari@100.98.78.1
   ```

4. In any S5 agent (`pi`, `muse`, `agy`), ask it to open a page. The first time,
   click **Allow** in the extension popup after matching the six-digit code.

## Troubleshooting

- Check `curl -s http://127.0.0.1:9010/browsermcp/status` on S5 (or on the
  laptop while the tunnel is up): it should answer with a browsermcp status line.
  If refused, check `docker compose logs browser-relay` on S5.
- `cat /root/.local/share/browsermcp/daemon.json` in `remote-terminal-1` shows
  the daemon's live port — the extension's port setting must match it (default `9010`).
- One browser at a time: a second Chrome (e.g. phone + laptop) replaces the
  first; the replaced one gets the connection back when the other goes away.
- The daemon exits after 10 idle minutes; agents respawn it on next use.
  Until an agent uses the browser, the status check answers 502.
- `browser-relay` shows `Exited` after the terminal was recreated without
  it: run `docker compose up -d terminal browser-relay`. Always recreate
  the two together (`scripts/check-terminal-recreate.sh` checks this).
