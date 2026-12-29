"""Who gets the local model. It answers one request at a time, so
background writing gives way to a chat message that needs it.

Chat turns run in a child process of this server, so a turn holds the
model for as long as its process lives, even after its page has gone.
"""

import http.client
import json
import socket
import threading
import urllib.parse

_lock = threading.Lock()
_chats: list = []
_background: set = set()


class ChatFirst(Exception):
    """A chat turn has the local model, or just took it."""


def _chatting() -> bool:
    _chats[:] = [proc for proc in _chats if proc.poll() is None]
    return bool(_chats)


def chat_started(proc) -> None:
    """Give the model to this chat turn. Hangs up on background requests:
    Ollama stops working on a request once its caller has gone."""
    with _lock:
        _chats.append(proc)
        waiting = list(_background)
    for sock in waiting:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already finished


def post_in_background(url: str, payload: dict, timeout: float) -> dict:
    """POST to the local model and read its JSON answer. Raises ChatFirst
    when a chat turn has the model or takes it before the answer is in."""
    parts = urllib.parse.urlsplit(url)
    kind = http.client.HTTPConnection
    if parts.scheme == "https":
        kind = http.client.HTTPSConnection
    conn = kind(parts.hostname, parts.port, timeout=timeout)
    try:
        conn.connect()
        sock = conn.sock
        with _lock:
            if _chatting():
                raise ChatFirst
            _background.add(sock)
        try:
            body = json.dumps(payload).encode()
            conn.request("POST", parts.path, body, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            text = resp.read()
        except (OSError, http.client.HTTPException):
            with _lock:
                if _chatting():
                    raise ChatFirst from None
            raise
        finally:
            with _lock:
                _background.discard(sock)
        if resp.status >= 400:
            raise RuntimeError(f"local model answered HTTP {resp.status}")
        return json.loads(text)
    finally:
        conn.close()
