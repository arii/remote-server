"""Who may call the Buttons API from inside the Compose network (#2017).

Buttons holds the Docker socket, so its API is host control. The
OAuth gate guards the public way in, but every Compose service can
also reach buttons:8000 directly, the shared browser among them, and
a page in that browser can send requests there.

With the boundary on, a request is served only when it comes from:

- Buttons itself (loopback),
- a service named in BUTTONS_BOUNDARY_DIRECT (the terminal, where the
  agents run), or
- the reverse proxy named in BUTTONS_BOUNDARY_PROXY, forwarding for a
  service named in BUTTONS_BOUNDARY_PROXY_CLIENTS (the OAuth proxy) or
  for a direct caller. The proxy reports who connected to it in
  X-Forwarded-For, which it overwrites, so a caller cannot forge it.

Everything else gets 403. The webhook and the pairing socket arrive
through the proxy like any browser request and keep their own checks.

Callers are told apart by source address on the Compose network. That
stops a web page or a service making ordinary requests. It does not
stop a container that can forge addresses on the bridge.

The boundary is off when none of the three variables is set, which is
how local runs and the E2E suite start the backend.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import time

logger = logging.getLogger(__name__)

PROXY_ENV = "BUTTONS_BOUNDARY_PROXY"
PROXY_CLIENTS_ENV = "BUTTONS_BOUNDARY_PROXY_CLIENTS"
DIRECT_ENV = "BUTTONS_BOUNDARY_DIRECT"
#: Served to any caller: the container health check, and the static
#: page the shared browser loads for the profile probe.
OPEN_PATHS = frozenset(
    {("GET", "/health"), ("GET", "/api/browser/profile-probe-fixture")}
)
#: How long a service name's addresses are reused before a new lookup.
RESOLVE_TTL_S = 10.0


def _names(env: str) -> tuple[str, ...]:
    return tuple(n.strip() for n in os.environ.get(env, "").split(",") if n.strip())


def settings_from_env() -> dict | None:
    """The boundary's settings, or None when it is off. Raises
    ValueError when only part of it is set: a half-set boundary would
    either lock the console out or guard nothing."""
    proxy, clients, direct = (
        _names(PROXY_ENV),
        _names(PROXY_CLIENTS_ENV),
        _names(DIRECT_ENV),
    )
    if not (proxy or clients or direct):
        return None
    if not (proxy and clients and direct):
        raise ValueError(
            f"set all of {PROXY_ENV}, {PROXY_CLIENTS_ENV} and {DIRECT_ENV}, or none"
        )
    return {"proxy": proxy, "proxy_clients": clients, "direct": direct}


def lookup(name: str) -> set[str]:
    """Addresses a service name has now. Empty when it has none."""
    try:
        return {info[4][0] for info in socket.getaddrinfo(name, None)}
    except OSError:
        return set()


class ServiceBoundary:
    """ASGI middleware. Covers HTTP and WebSocket requests."""

    def __init__(self, app, *, proxy, proxy_clients, direct, resolve=lookup):
        self.app = app
        self.proxy = tuple(proxy)
        self.proxy_clients = tuple(proxy_clients)
        self.direct = tuple(direct)
        self._resolve = resolve
        self._cache: dict[str, tuple[float, set[str]]] = {}

    def _addresses(self, names: tuple[str, ...], fresh: bool) -> set[str]:
        now = time.monotonic()
        found: set[str] = set()
        for name in names:
            cached = self._cache.get(name)
            if fresh or cached is None or cached[0] <= now:
                cached = (now + RESOLVE_TTL_S, self._resolve(name))
                self._cache[name] = cached
            found |= cached[1]
        return found

    def _is(self, address: str, names: tuple[str, ...]) -> bool:
        """address belongs to one of names. A miss looks the names up
        again once, so a recreated container is known at once."""
        return address in self._addresses(names, False) or address in self._addresses(
            names, True
        )

    def refusal(self, scope) -> str:
        """Why this request is not served, or ""."""
        client = scope.get("client")
        peer = client[0] if client else ""
        try:
            if ipaddress.ip_address(peer).is_loopback:
                return ""
        except ValueError:
            return "caller has no network address"
        if (scope.get("method", "GET"), scope.get("path", "")) in OPEN_PATHS:
            return ""
        if self._is(peer, self.direct):
            return ""
        if not self._is(peer, self.proxy):
            return f"{peer} is not the proxy or an allowed service"
        forwarded = [
            value.decode("latin-1")
            for key, value in scope.get("headers") or []
            if key == b"x-forwarded-for"
        ]
        # The nearest proxy's entry is the last one.
        hop = forwarded[-1].split(",")[-1].strip() if forwarded else ""
        if hop and self._is(hop, self.proxy_clients + self.direct):
            return ""
        return f"the proxy forwarded this for {hop or 'an unnamed caller'}"

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        reason = await asyncio.to_thread(self.refusal, scope)
        if not reason:
            await self.app(scope, receive, send)
            return
        logger.warning(
            "service boundary refused %s %s: %s",
            scope.get("method", scope["type"]),
            scope.get("path", ""),
            reason,
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps(
            {"detail": "This caller may not use the Buttons API."}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
