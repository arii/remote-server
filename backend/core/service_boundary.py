"""Who may call the Buttons API from inside the Compose network (#2017).

Buttons holds the Docker socket, so its API is host control. The
OAuth gate guards the public way in, but every Compose service can
also reach buttons:8000 directly, the shared browser among them, and
a page in that browser can send requests there.

With the boundary on, a request is served only when it comes from:

- Buttons itself (loopback),
- a service named in BUTTONS_BOUNDARY_DIRECT (the terminal, where the
  agents run), presenting the shared operator credential, or
- the reverse proxy named in BUTTONS_BOUNDARY_PROXY, forwarding for a
  service named in BUTTONS_BOUNDARY_PROXY_CLIENTS (the OAuth proxy) or
  for a direct caller, with that credential. The proxy reports who
  connected to it in X-Forwarded-For, which it overwrites.

Everything else gets 403. The source-address checks still select the
allowed network path, and every operator request must also present the
Basic-auth password in BUTTONS_BOUNDARY_TOKEN. OAuth2-Proxy injects that
password after login; terminal clients send it directly. Forging an
address therefore does not forge the credential.

The webhook and the pairing socket arrive through the proxy like any
browser request and keep their own checks. The public manifest and icons
keep their existing public behavior.

The boundary is off when none of the four variables is set, which is
how local runs and the E2E suite start the backend.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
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
TOKEN_ENV = "BUTTONS_BOUNDARY_TOKEN"
#: Served to any caller: the container health check, and the static
#: page the shared browser loads for the profile probe.
OPEN_PATHS = frozenset(
    {("GET", "/health"), ("GET", "/api/browser/profile-probe-fixture")}
)
INDEPENDENT_PATHS = frozenset(
    {
        ("POST", "/api/webhook"),
        ("GET", "/api/browser/ext"),
        ("GET", "/manifest.json"),
    }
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
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not (proxy or clients or direct or token):
        return None
    if not (proxy and clients and direct and token):
        raise ValueError(
            f"set all of {PROXY_ENV}, {PROXY_CLIENTS_ENV}, {DIRECT_ENV} and "
            f"{TOKEN_ENV}, or none"
        )
    return {
        "proxy": proxy,
        "proxy_clients": clients,
        "direct": direct,
        "token": token,
    }


def lookup(name: str) -> set[str]:
    """Addresses a service name has now. Empty when it has none."""
    try:
        return {info[4][0] for info in socket.getaddrinfo(name, None)}
    except OSError:
        return set()


class ServiceBoundary:
    """ASGI middleware. Covers HTTP and WebSocket requests."""

    def __init__(self, app, *, proxy, proxy_clients, direct, token, resolve=lookup):
        if not token:
            raise ValueError(f"{TOKEN_ENV} must be non-empty when the boundary is on")
        self.app = app
        self.proxy = tuple(proxy)
        self.proxy_clients = tuple(proxy_clients)
        self.direct = tuple(direct)
        self.token = token.encode("utf-8")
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

    def _credential_refusal(self, scope) -> str:
        method, path = scope.get("method", "GET"), scope.get("path", "")
        if (method, path) in INDEPENDENT_PATHS or (
            method == "GET" and path.startswith("/icons/") and path != "/icons/"
        ):
            return ""
        authorization = [
            value.decode("latin-1")
            for key, value in scope.get("headers") or []
            if key.lower() == b"authorization"
        ]
        reason = "operator credential missing or invalid"
        if len(authorization) != 1:
            return reason
        scheme, _, encoded = authorization[0].partition(" ")
        if scheme.lower() != "basic" or not encoded:
            return reason
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            _, separator, password = decoded.partition(":")
            if not separator:
                return reason
        except (ValueError, UnicodeDecodeError, binascii.Error):
            return reason
        if not hmac.compare_digest(password.encode("utf-8"), self.token):
            return reason
        return ""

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
            return self._credential_refusal(scope)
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
            return self._credential_refusal(scope)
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
