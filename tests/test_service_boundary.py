"""Only the proxy and the terminal may call the Buttons API (#2017)."""

import base64
import os
import unittest
from unittest import mock

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.core import service_boundary
from backend.core.service_boundary import ServiceBoundary

ADDRESSES = {
    "caddy": {"172.18.0.5"},
    "oauth2-proxy": {"172.18.0.2"},
    "terminal": {"172.18.0.4"},
}
BROWSER = "172.18.0.6"
TOKEN = "test-token"
AUTH_HEADERS = {
    "Authorization": "Basic "
    + base64.b64encode(f"terminal:{TOKEN}".encode()).decode("ascii")
}


def client(peer, addresses=ADDRESSES):
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/api/ops/run")
    def run():
        return {"ran": True}

    @app.websocket("/cdp-stream/ws")
    async def stream(ws: WebSocket):
        await ws.accept()
        await ws.send_text("frame")
        await ws.close()

    app.add_middleware(
        ServiceBoundary,
        proxy=["caddy"],
        proxy_clients=["oauth2-proxy"],
        direct=["terminal"],
        token=TOKEN,
        resolve=lambda name: set(addresses.get(name, ())),
    )
    return TestClient(app, client=(peer, 50000), headers=AUTH_HEADERS)


def post(peer, forwarded=None):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    return client(peer).post("/api/ops/run", headers=headers).status_code


class Boundary(unittest.TestCase):
    def test_allow_and_deny_matrix(self):
        caddy, proxy, terminal = "172.18.0.5", "172.18.0.2", "172.18.0.4"
        for name, peer, forwarded, want in (
            ("Buttons itself", "127.0.0.1", None, 200),
            ("terminal, direct", terminal, None, 200),
            ("signed-in user through the proxy", caddy, proxy, 200),
            ("terminal through the proxy", caddy, terminal, 200),
            ("browser, direct", BROWSER, None, 403),
            ("browser through the proxy", caddy, BROWSER, 403),
            ("proxy with no forwarded address", caddy, None, 403),
            ("browser claiming to be forwarded", BROWSER, proxy, 403),
            ("OAuth proxy, direct", proxy, None, 403),
        ):
            self.assertEqual(post(peer, forwarded), want, name)

    def test_only_the_last_forwarded_hop_counts(self):
        self.assertEqual(post("172.18.0.5", f"{BROWSER}, 172.18.0.2"), 200)
        self.assertEqual(post("172.18.0.5", f"172.18.0.2, {BROWSER}"), 403)

    def test_health_stays_open_and_a_refusal_says_why(self):
        browser = client(BROWSER)
        self.assertEqual(browser.get("/health").status_code, 200)
        with self.assertLogs(service_boundary.logger, "WARNING") as logs:
            refused = browser.post("/api/ops/run")
        self.assertEqual(
            refused.json(), {"detail": "This caller may not use the Buttons API."}
        )
        self.assertIn(BROWSER, logs.output[0])

    def test_websockets_are_covered(self):
        with client("172.18.0.4").websocket_connect("/cdp-stream/ws") as ws:
            self.assertEqual(ws.receive_text(), "frame")
        with self.assertRaises(WebSocketDisconnect):
            with client(BROWSER).websocket_connect("/cdp-stream/ws"):
                pass

    def test_a_recreated_proxy_is_known_at_once(self):
        addresses = {name: set(ips) for name, ips in ADDRESSES.items()}
        moved = client("172.18.0.9", addresses)
        headers = {"X-Forwarded-For": "172.18.0.2"}
        self.assertEqual(moved.post("/api/ops/run", headers=headers).status_code, 403)
        addresses["caddy"] = {"172.18.0.9"}
        self.assertEqual(moved.post("/api/ops/run", headers=headers).status_code, 200)

    def test_a_name_that_does_not_resolve_allows_nobody(self):
        lost = client("172.18.0.5", {"terminal": {"172.18.0.4"}})
        headers = {"X-Forwarded-For": "172.18.0.2"}
        self.assertEqual(lost.post("/api/ops/run", headers=headers).status_code, 403)


class Settings(unittest.TestCase):
    NAMES = (
        service_boundary.PROXY_ENV,
        service_boundary.PROXY_CLIENTS_ENV,
        service_boundary.DIRECT_ENV,
        service_boundary.TOKEN_ENV,
    )

    def settings(self, **env):
        clean = {k: v for k, v in os.environ.items() if k not in self.NAMES}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return service_boundary.settings_from_env()

    def test_off_when_nothing_is_set(self):
        self.assertIsNone(self.settings())

    def test_reads_all_four(self):
        got = self.settings(
            BUTTONS_BOUNDARY_PROXY="caddy",
            BUTTONS_BOUNDARY_PROXY_CLIENTS="oauth2-proxy",
            BUTTONS_BOUNDARY_DIRECT="terminal, hrm",
            BUTTONS_BOUNDARY_TOKEN=TOKEN,
        )
        self.assertEqual(got["direct"], ("terminal", "hrm"))
        self.assertEqual(got["token"], TOKEN)

    def test_a_half_set_boundary_refuses_to_start(self):
        with self.assertRaises(ValueError):
            self.settings(BUTTONS_BOUNDARY_PROXY="caddy")


if __name__ == "__main__":
    unittest.main()
