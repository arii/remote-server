"""Sites the operator approved for browser input, per chat thread (#2066).

The chat agent's browser_act may type, click and press keys only on
an origin (scheme + host + port) the operator approved in that thread
through a propose_action(kind='browser') card. deep_chat.py records
the approval on an approve resume and reads it in browser_act; the
server (backend/proposals.py) reads it back to report the outcome.
Both run with the same ledger.state_dir(), so they share one SQLite
file next to the chat thread DB.

Stdlib-only, like the other backend.shared modules.
"""

import contextlib
import os
import re
import sqlite3
import time

from backend.shared import ledger

ORIGIN_LIMIT = 300
# Hostnames and IPv4 only. Anything else (userinfo, IPv6 literals,
# trailing dots, paths) fails to match, so it is never approvable.
_ORIGIN_RE = re.compile(
    r"(https?)://([a-z0-9_-]+(?:\.[a-z0-9_-]+)*)(?::([0-9]{1,5}))?\Z"
)
_URL_ORIGIN_RE = re.compile(r"(https?://[^/?#]*)(?:[/?#]|\Z)", re.IGNORECASE)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_origin(value) -> str:
    """Canonical lower-case scheme://host[:port]. Raises ValueError."""
    if not isinstance(value, str) or not value or len(value) > ORIGIN_LIMIT:
        raise ValueError("needs an origin (http(s)://host[:port])")
    match = _ORIGIN_RE.match(value.lower())
    if not match:
        raise ValueError(
            "origin must be http(s)://host[:port] with no path, query or login"
        )
    scheme, host, port = match.groups()
    if port is None or int(port) == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    if not 1 <= int(port) <= 65535:
        raise ValueError("origin port must be 1-65535")
    return f"{scheme}://{host}:{int(port)}"


def origin_of_url(url) -> str:
    """Origin of a page URL as the browser reports it. Raises ValueError."""
    match = _URL_ORIGIN_RE.match(url) if isinstance(url, str) else None
    if not match:
        raise ValueError("not an http(s) URL")
    return normalize_origin(match.group(1))


def _db():
    root = os.path.join(ledger.state_dir(), ".chat_threads")
    os.makedirs(root, exist_ok=True)
    conn = sqlite3.connect(os.path.join(root, "browser_origins.db"), timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS approved (thread_id TEXT NOT NULL, "
        "origin TEXT NOT NULL, approved_at REAL NOT NULL, "
        "PRIMARY KEY (thread_id, origin))"
    )
    return conn


def approve(thread_id: str, origin: str) -> str:
    """Record origin as approved for the thread. Returns the canonical origin."""
    origin = normalize_origin(origin)
    with contextlib.closing(_db()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO approved VALUES (?, ?, ?)",
            (thread_id, origin, time.time()),
        )
    return origin


def is_approved(thread_id: str, origin: str) -> bool:
    with contextlib.closing(_db()) as db:
        row = db.execute(
            "SELECT 1 FROM approved WHERE thread_id = ? AND origin = ?",
            (thread_id, normalize_origin(origin)),
        ).fetchone()
    return row is not None
