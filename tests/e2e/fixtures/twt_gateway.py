"""The real TwT gateway on a Unix socket, for the console E2E suite (#2016).

This is the production gateway app (twt.gateway.create_app) with its
own SQLite file, one loopback stub provider and one seeded paid model.
Routing, pricing, budget refusal and receipts are the gateway's own
code. The stub provider answers every completion with a fixed reply,
so no provider credential exists and nothing is billed.

    python3 tests/e2e/fixtures/twt_gateway.py --uds PATH --db PATH --port P

Every start begins from an empty database. The loopback TCP port is
there for the test runner to wait on. Buttons uses the socket.

The stub's API key is a placeholder in an env var the gateway reads.
"""

import argparse
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

os.environ.setdefault("TWT_STUB_KEY", "test-only-placeholder")

import uvicorn  # noqa: E402
from twt.gateway import create_app  # noqa: E402
from twt.store import Store  # noqa: E402

STUB_MODEL = {
    "id": "chat",
    "provider": "stub",
    "chat": True,
    "free": False,
    "tools": True,
    "json": True,
    "json_schema": True,
    "input_price": 0.000001,
    "output_price": 0.000002,
    "context_length": 8000,
    "rpm": 600,
    "daily": None,
}
REPLY = {
    "id": "stub-1",
    "object": "chat.completion",
    "model": "chat",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "stub reply"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
}


class StubProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps(REPLY).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uds", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    for stale in (args.db, Path(f"{args.db}-wal"), Path(f"{args.db}-shm")):
        stale.unlink(missing_ok=True)

    provider = HTTPServer(("127.0.0.1", 0), StubProvider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()

    store = Store(str(args.db))
    store.replace_models("stub", [STUB_MODEL])
    configuration = [
        {
            "id": "stub",
            "base_url": f"http://127.0.0.1:{provider.server_port}",
            "key_env": "TWT_STUB_KEY",
            "strict": True,
            "trains_on_free_tier": False,
        }
    ]
    args.uds.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.uds.unlink(missing_ok=True)
    app = create_app(store=store, configuration=configuration)
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning")
    with socket.socket(socket.AF_UNIX) as local, config.bind_socket() as tcp:
        local.bind(str(args.uds))
        try:
            uvicorn.Server(config).run(sockets=[tcp, local])
        finally:
            args.uds.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
