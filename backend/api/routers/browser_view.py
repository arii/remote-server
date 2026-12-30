"""CDP-direct shared-autonomy viewer (no VNC in the loop).

Streams the headed Grid browser to a lightweight canvas viewer over one
websocket and relays human input back as CDP Input events. Mounted at
/cdp-stream in backend/server.py. One viewer connection attaches to the
live agent session when one exists, else opens its own (deleted on
disconnect). Human input pauses the agent via the agent_control API,
so the drawer needs no takeover overlay.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import os
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from backend.browser_config import data_path, grid_url
from backend.skill_trace import page_hash_of, redact_persistence

GRID_BASE = grid_url()
VIEWPORT = {"width": 1280, "height": 800}
MOBILE_VIEWPORT = {"width": 390, "height": 844}


def is_phone_user_agent(user_agent):
    """True when a viewer User-Agent looks like a phone (or phone-
    sized tablet): the Mobi token covers mobile Chrome/Safari/Firefox,
    the rest catch platform UAs that omit it. Known gap (accepted):
    iPads in desktop mode send a Macintosh UA with no iPad token and
    are indistinguishable from a Mac — they get the desktop view."""
    ua = user_agent or ""
    return any(token in ua for token in ("Mobi", "Android", "iPhone", "iPad"))


def viewport_for(kind, user_agent):
    """Initial (viewport, mobile) defaults before adopting shared state."""
    if kind == "own" and is_phone_user_agent(user_agent):
        return dict(MOBILE_VIEWPORT), True
    return dict(VIEWPORT), False


# Requested device pixels per CSS pixel. This MUST be 1: the
# viewer maps pointer coords as frame_px / advertised_dsf, which
# only lands when frames equal CSS px in every world — override
# applied (1280x800 view, DSF 1), override ignored (default 800x600
# view, DSF 1). DSF=2 was tried and measured broken live: frames
# arrived 1280px while the client divided by 2, so every click
# landed at half coords (quadrant probe HIT_B=Q1). Crispness via
# device pixels is sacrificed for a mapping that cannot be wrong;
# the bridge still measures window.devicePixelRatio per attach and
# advertises THAT (plus sizes the screencast from it) as backstop.
DSF = 1

# Start page for fresh viewer sessions (also the URL-box default).
# A new tab never repaints, so without an initial navigation the
# viewer sits on a black canvas until the human types a URL. Start
# on a neutral page, not the console itself (issue #1023:
# Buttons-inside-Buttons as first paint is disorienting).
DEFAULT_URL = "https://example.com"

VIEWER_HTML = (
    Path(__file__).with_name("browser_viewer.html").read_text(encoding="utf-8")
)

# simple-keyboard is vendored, not CDN-loaded: the viewer page must
# render with zero external requests. A render-blocking CDN <script>
# stalls the whole page (and the console iframe's onLoad) whenever
# the CDN is unreachable — this reddened the console E2E smoke when
# CI DNS hiccuped, and stalls phones on flaky networks the same way.
# Pristine upstream bytes (MIT, hodgef/simple-keyboard) under vendor/
# (fallow-ignored: minified third-party code trips complexity, dupes,
# and unused-file findings by design). Upgrade by replacing both
# files and the two refs in browser_viewer.html, then updating the
# version assertions in test_browser_view.py.
VENDOR_JS = (
    Path(__file__).parent / "vendor" / "simple-keyboard-3.8.205.js"
).read_bytes()
VENDOR_CSS = (
    Path(__file__).parent / "vendor" / "simple-keyboard-3.8.205.css"
).read_bytes()


def _grid_session_create():
    # --disable-dev-shm-usage complements the 2gb shm_size: when raster
    # buffers spike, Chromium falls back to /tmp instead of SIGBUS/SIGKILL
    # on /dev/shm exhaustion (the #1 silent renderer crash in Docker).
    caps = {
        "browserName": "chrome",
        "goog:chromeOptions": {
            "args": [
                f"--user-data-dir={data_path('BROWSER_PROFILE_DIR', 'agent')}",
                "--disable-dev-shm-usage",
                "--enable-features=WebMCP",
                # Drop the AutomationControlled blink flag so pages
                # cannot trivially fingerprint the Grid session.
                # Measured 2026-11-09 on the pinned Grid: with
                # enable-automation excluded, navigator.webdriver
                # reads false and Google proceeds past email entry.
                # CDP attach itself stays detectable, so a fully
                # cold profile may still trip heavier risk checks.
                "--disable-blink-features=AutomationControlled",
            ],
            # Never pass --enable-automation: it forces the
            # automation banner and hardcodes navigator.webdriver.
            "excludeSwitches": ["enable-automation"],
        },
    }
    req = urllib.request.Request(
        GRID_BASE + "/session",
        data=json.dumps({"capabilities": {"alwaysMatch": caps}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["value"]["sessionId"]


def _grid_session_delete(session_id, *, strict=False):
    try:
        with urllib.request.urlopen(
            urllib.request.Request(
                GRID_BASE + f"/session/{session_id}", method="DELETE"
            ),
            timeout=15,
        ):
            pass
    except Exception:
        if strict:
            raise


_profile_probe_lock = threading.Lock()
PROFILE_PROBE_TITLE = "Browser profile probe"
PROFILE_PROBE_FIXTURE = "/api/browser/profile-probe-fixture"


class ProfileProbeBusy(Exception):
    pass


def _profile_grid_command(path, *, method="GET", payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        GRID_BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)["value"]


def _idle_profile_session():
    status = _profile_grid_command("/status")
    slots = [slot for node in status["nodes"] for slot in node["slots"]]
    if any(slot.get("session") for slot in slots):
        raise ProfileProbeBusy("Grid already has an active session")
    if not slots or not status["ready"]:
        raise RuntimeError("Grid is not ready")
    return _grid_session_create()


def _open_profile_fixture(session_id):
    base = f"/session/{session_id}"
    origin = os.environ.get("BROWSER_PROFILE_PROBE_ORIGIN", "http://buttons:8000")
    _profile_grid_command(
        base + "/url", method="POST", payload={"url": origin + PROFILE_PROBE_FIXTURE}
    )
    if _profile_grid_command(base + "/title") != PROFILE_PROBE_TITLE:
        raise RuntimeError("profile probe fixture did not load")
    return base + "/cookie"


def _profile_marker_present(cookie_url):
    try:
        _profile_grid_command(cookie_url)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 404 and json.load(exc)["value"]["error"] == "no such cookie":
                return False
        raise
    return True


def probe_profile_persistence():
    if not _profile_probe_lock.acquire(blocking=False):
        raise ProfileProbeBusy("profile probe already running")
    session_id = cookie_url = None
    marker = f"s5_profile_probe_{uuid.uuid4().hex}"
    try:
        session_id = _idle_profile_session()
        cookies = _open_profile_fixture(session_id)
        cookie_url = f"{cookies}/{marker}"
        _profile_grid_command(
            cookies,
            method="POST",
            payload={
                "cookie": {
                    "name": marker,
                    "value": "present",
                    "expiry": int(time.time()) + 300,
                }
            },
        )
        _grid_session_delete(session_id, strict=True)
        session_id = cookie_url = None
        session_id = _idle_profile_session()
        cookie_url = f"{_open_profile_fixture(session_id)}/{marker}"
        return "present" if _profile_marker_present(cookie_url) else "absent"
    finally:
        try:
            if session_id is not None:
                try:
                    if cookie_url is not None:
                        _profile_grid_command(cookie_url, method="DELETE")
                finally:
                    _grid_session_delete(session_id, strict=True)
        finally:
            _profile_probe_lock.release()


#: Sessions carrying this capability were opened by an agent
#: driver (boomtick browser_cdp). Viewer/human sessions lack it —
#: attaching to one would mirror the viewer recursively.
AGENT_SESSION_MARKER = "boomtick:agentSession"


#: Shared viewer session (issue #1026). With a single Grid slot,
#: every viewer tab minting its own session wedges all but the
#: first — and each shows a different browser. The first viewer
#: tab creates the session and records it here; later tabs attach
#: to it while it is alive, so all tabs show the same page. Agent
#: sessions still take precedence for new viewers. Refcounted: the
#: last viewer disconnect deletes it (no warm-TTL policy to tune).
#: Single-worker uvicorn owns this registry (Dockerfile CMD sets
#: no --workers); a restart orphans the Grid session to its idle
#: timeout, and the next viewer transparently creates a new one.
_viewer_lock = threading.Lock()
_viewer_session_id: "str | None" = None
_viewer_refcount = 0
# Canonical viewport for the active Grid session, set by the owner
# or an explicit view-mode change, including on agent sessions.
_viewer_viewport: "dict | None" = None


def _grid_session_alive(session_id):
    """True when Grid still has the session (cheap read-only probe)."""
    try:
        with urllib.request.urlopen(GRID_BASE + "/status", timeout=10) as resp:
            nodes = json.load(resp)["value"]["nodes"]
        return any(
            slot["session"] and slot["session"]["sessionId"] == session_id
            for node in nodes
            for slot in node["slots"]
        )
    except Exception:
        return True


def _viewer_claim():
    """Attach to the live shared viewer session, if any.

    Returns the session id (refcounted) or None. Stale records are
    cleared so the next claim creates fresh.
    """
    global _viewer_session_id, _viewer_refcount, _viewer_viewport
    with _viewer_lock:
        sid = _viewer_session_id
        if sid is None:
            return None
    # Validate outside the lock: network I/O under a mutex serializes
    # every viewer connect behind Grid latency and stalls disconnect
    # teardown (which needs the same lock) behind a wedged Grid
    # probe — the slot then leaks (issue #1202).
    alive = _grid_session_alive(sid)
    with _viewer_lock:
        if not alive or _viewer_session_id != sid:
            if _viewer_session_id == sid:
                _viewer_session_id = None
                _viewer_refcount = 0
                if _viewer_viewport and _viewer_viewport["session_id"] == sid:
                    _viewer_viewport = None
            return None
        _viewer_refcount += 1
        return sid


def _viewer_create(session_id, viewport=None, mobile=False):
    """Record a fresh viewer-owned session (refcount starts at 1).

    The owner's viewport is canonical for the session lifetime;
    joiners adopt it (see bridge construction) instead of
    re-emulating with their own.
    """
    global _viewer_session_id, _viewer_refcount, _viewer_viewport
    with _viewer_lock:
        _viewer_session_id = session_id
        _viewer_refcount = 1
        _viewer_viewport = {
            "session_id": session_id,
            "viewport": dict(viewport) if viewport is not None else dict(VIEWPORT),
            "mobile": bool(mobile),
        }


def _viewer_viewport_for(session_id):
    """Canonical (viewport, mobile) for the matching Grid session."""
    with _viewer_lock:
        if _viewer_viewport is None or _viewer_viewport["session_id"] != session_id:
            return None
        return (dict(_viewer_viewport["viewport"]), _viewer_viewport["mobile"])


def _viewer_release(session_id):
    """Drop one viewer reference; True when the session must be
    deleted (last viewer out and the record is still ours)."""
    global _viewer_session_id, _viewer_refcount, _viewer_viewport
    with _viewer_lock:
        if _viewer_session_id != session_id:
            return False
        _viewer_refcount -= 1
        if _viewer_refcount <= 0:
            _viewer_session_id = None
            _viewer_refcount = 0
            if _viewer_viewport and _viewer_viewport["session_id"] == session_id:
                _viewer_viewport = None
            return True
        return False


async def _viewer_teardown(session_id, kind):
    """Refcounted teardown for viewer-owned sessions (issue #1026):
    the last viewer out deletes the Grid session; agent attaches
    own nothing. Split out so the policy is unit-testable — the
    websocket finally only calls it."""
    import asyncio as aio

    if kind not in ("own", "viewer-shared"):
        return False
    last_out = await aio.to_thread(_viewer_release, session_id)
    if last_out:
        await aio.to_thread(_grid_session_delete, session_id)
    return last_out


def _grid_live_session():
    """Return an existing *agent* Grid session id, if any."""
    try:
        with urllib.request.urlopen(GRID_BASE + "/status", timeout=10) as resp:
            value = json.load(resp)["value"]
    except Exception:
        return None
    for node in value.get("nodes", []):
        for slot in node.get("slots", []):
            session = slot.get("session") or {}
            if not session.get("sessionId"):
                continue
            caps = session.get("capabilities") or {}
            if caps.get(AGENT_SESSION_MARKER):
                return session["sessionId"]
    return None


AGENT_API = os.environ.get("AGENT_API", "http://127.0.0.1:8000/api/agent")


def _pause_agent():
    try:
        req = urllib.request.Request(
            AGENT_API.rstrip("/") + "/pause",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
        return True
    except Exception:
        return False


#: Shared input history both sides learn from (issue: agent
#: observes the human). Every viewer input (human) and every drive
#: API op (agent) lands here with its origin, capped — the agent
#: reads it back via GET /api/browser/activity to see what the
#: human did while it was away and what worked before.
_ACTIVITY = collections.deque(maxlen=100)
_ACTIVITY_LOCK = threading.Lock()


def _log_activity(
    kind: str,
    detail: str = "",
    via: str = "human",
    *,
    action: str | None = None,
    selector: str | None = None,
    x: int | None = None,
    y: int | None = None,
    dx: int | None = None,
    dy: int | None = None,
    url: str | None = None,
    page_hash: str | None = None,
    target: str = "grid",
) -> None:
    """Append one action event to the ring and the JSONL log.

    The kind/detail/via fields feed banners and the learn summarizer;
    the keyword fields make the
    event replayable on its own: what ran (action), where
    (selector and/or x/y), on which page (url + page_hash).
    """
    event = {
        "t": time.time(),
        "kind": kind,
        "detail": str(detail)[:200],
        "via": via,
        "action": action or kind,
        "selector": selector,
        "x": x,
        "y": y,
        "dx": dx,
        "dy": dy,
        "url": url,
        "page_hash": page_hash,
        "target": target,
    }
    event = redact_persistence(event)
    with _ACTIVITY_LOCK:
        _ACTIVITY.append(event)
        # The pass's own marker and read-only snapshots must not
        # feed the next trigger: 25 snapshots alone carry no signal
        # worth a learn pass.
        if kind not in ("learn", "snapshot"):
            _LEARN_TOTAL[0] += 1
    _append_jsonl(event)
    _maybe_auto_learn()


def activity_log_file() -> Path:
    """Resolve the JSONL action log at call time so tests redirect it."""
    return data_path("BROWSER_ACTIVITY_FILE", "browser_activity.jsonl")


def _append_jsonl(event: dict) -> None:
    """Persist one event outside the capped ring. Best-effort: a
    full disk must never break input relay or the drive API."""
    try:
        path = activity_log_file()
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def selector_for(target: dict) -> str | None:
    """Best-effort replay selector for a snapshot target.

    data-testid first, then id, name, ARIA role — never XPath,
    never bare text (the frozen skill format forbids both).
    Targets without a stable hook return None: the event still
    carries x/y so it stays replayable.
    """
    tid = target.get("tid")
    if tid:
        return f"[data-testid='{str(tid).replace(chr(39), '')}']"
    eid = target.get("id")
    if eid and " " not in str(eid):
        return f"#{eid}"
    name = target.get("name")
    if name:
        # Lowercase the tag only: attribute values are
        # case-sensitive, so lowercasing them would log a selector
        # that matches nothing on replay.
        return f"{target.get('tag', '').lower()}[name='{name}']"
    role = target.get("role")
    if role:
        return f"{target.get('tag', '').lower()}[role='{role}']"
    return None


def match_target(page: dict | None, x: int, y: int) -> dict | None:
    """Target whose rect holds (x, y), else the nearest center
    within 48px, else None. Drives match against the pre-op page
    (the last remembered snapshot), never the post-op one."""
    if not page:
        return None
    best = None
    best_dist = 48.0
    for el in page.get("elements", []) or []:
        try:
            cx, cy = int(el.get("x", 0)), int(el.get("y", 0))
            w, h = int(el.get("w", 0)), int(el.get("h", 0))
        except (TypeError, ValueError):
            continue
        if abs(x - cx) <= w / 2 and abs(y - cy) <= h / 2:
            return el
        dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
        if dist < best_dist:
            best, best_dist = el, dist
    return best


#: Last snapshot page, for pre-op selector matching and human-input
#: context (the human viewer is pixels-only and never snapshots).
_LAST_PAGE: dict = {"page": None, "hash": None}
_PAGES_BY_TARGET: dict = {"grid": _LAST_PAGE, "paired": {"page": None, "hash": None}}


def remember_page(page: dict, target: str = "grid") -> dict:
    """Cache a snapshot page and its hash; returns the same page."""
    _PAGES_BY_TARGET[target]["page"] = page
    _PAGES_BY_TARGET[target]["hash"] = page_hash_of(page)
    return page


def last_page(target: str = "grid") -> tuple[dict | None, str | None]:
    """Cached page context; hash is unset until a current snapshot."""
    cache = _PAGES_BY_TARGET[target]
    return cache["page"], cache["hash"]


def clear_page(target: str) -> None:
    _PAGES_BY_TARGET[target].update(page=None, hash=None)


def remember_url(url: str, *, new_document: bool = False, target: str = "grid") -> None:
    cache = _PAGES_BY_TARGET[target]
    page = cache["page"]
    if new_document or page is None or page.get("url") != url:
        cache.update(page={"url": url, "elements": []}, hash=None)


def _human_context(x: int | None = None, y: int | None = None) -> dict:
    """Current URL and, when available, snapshot-derived selector and hash."""
    page, phash = last_page()
    selector = None
    if x is not None and y is not None:
        target = match_target(page, x, y)
        selector = selector_for(target) if target else None
    return {
        "selector": selector,
        "x": x,
        "y": y,
        "url": page.get("url") if page else None,
        "page_hash": phash,
    }


def recent_activity(limit: int = 50) -> list:
    with _ACTIVITY_LOCK:
        items = list(_ACTIVITY)[-max(1, min(limit, 100)) :]
    return [dict(item) for item in items]


def notes_file() -> Path:
    """Resolve the shared notebook at call time so tests can redirect it."""
    return data_path("BROWSER_NOTES_FILE", "browser_notes.md")


#: Volume trigger for the automatic learn pass: activity fires it,
#: never idleness — quiet stretches write nothing.
LEARN_THRESHOLD = 25
#: Minimum seconds between automatic passes; a burst of 25+ events
#: in seconds still yields one pass, not one per event.
LEARN_MIN_INTERVAL_S = 120
#: Monotonic event count (the ring is capped, so len() cannot tell
#: how many events a pass has already covered).
_LEARN_TOTAL = [0]
_LEARN_STATE = {"covered": 0, "last_learn_at": 0.0}

_NOTES_HEADER = (
    "# Browser notebook\n\nShared between the human and the browsing "
    "agent: auto-notes land here on their own, agent lessons too. "
    "Human-editable — corrections teach the next turn.\n"
)


def learn_status() -> dict:
    with _ACTIVITY_LOCK:
        total = _LEARN_TOTAL[0]
        covered = _LEARN_STATE["covered"]
    return {
        "events_since_learn": max(0, total - covered),
        "last_learn_at": _LEARN_STATE["last_learn_at"],
        "threshold": LEARN_THRESHOLD,
    }


def read_notes(max_chars: int = 20000) -> dict:
    try:
        text = notes_file().read_text(encoding="utf-8")
    except OSError:
        return {"notes": "", "truncated": False}
    if len(text) > max_chars:
        return {"notes": text[-max_chars:], "truncated": True}
    return {"notes": text, "truncated": False}


def summarize_events(events: list) -> list:
    """Deterministic bullets over one learn window. No model, no
    spend: counts and destinations only, safe to run automatically."""
    human: dict[str, int] = {}
    agent: dict[str, int] = {}
    dests: list[str] = []
    typed_chars = 0
    for ev in events:
        if ev.get("kind") == "learn":
            continue
        bucket = human if ev.get("via") == "human" else agent
        kind = str(ev.get("kind", "?"))
        bucket[kind] = bucket.get(kind, 0) + 1
        if kind == "go":
            dests.append(str(ev.get("detail", ""))[:120])
        elif kind == "drive" and "navigate" in str(ev.get("detail", "")):
            dests.append(str(ev.get("detail", ""))[:120])
        elif kind == "type" and ev.get("via") == "human":
            try:
                typed_chars += int(str(ev.get("detail", "")).split()[0])
            except (ValueError, IndexError):
                pass
    bullets = []
    if dests:
        seen = list(dict.fromkeys(dests))[:5]
        extra = len(dests) - len(seen)
        line = "visited: " + "; ".join(seen)
        if extra > 0:
            line += f" (+{extra} more)"
        bullets.append(line)
    if human:
        parts = [f"{k} x{v}" for k, v in sorted(human.items())]
        if typed_chars:
            parts.append(f"~{typed_chars} chars typed")
        bullets.append("human did: " + ", ".join(parts))
    if agent:
        parts = [f"{k} x{v}" for k, v in sorted(agent.items())]
        bullets.append("agent did: " + ", ".join(parts))
    if events:
        span = events[-1].get("t", 0) - events[0].get("t", 0)
        bullets.append(f"window: {len(events)} events over {span:.0f}s")
    return bullets


def run_learn_pass(manual: bool = False) -> dict:
    """Append one auto-notes section covering events since the last
    pass. Returns {wrote, bullets, events_covered}."""
    with _ACTIVITY_LOCK:
        total = _LEARN_TOTAL[0]
        covered = _LEARN_STATE["covered"]
        pending = max(0, total - covered)
        window = (
            [e for e in list(_ACTIVITY) if e.get("kind") != "learn"][-pending:]
            if pending
            else []
        )
        now = time.time()
        if not manual:
            if total - covered < LEARN_THRESHOLD:
                return {"wrote": False, "reason": "below threshold"}
            if now - _LEARN_STATE["last_learn_at"] < LEARN_MIN_INTERVAL_S:
                return {"wrote": False, "reason": "cooling down"}
        if not window:
            return {"wrote": False, "reason": "nothing new"}
        bullets = summarize_events(window)
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))
        section = f"\n## Auto-notes {stamp}\n" + "".join(f"- {b}\n" for b in bullets)
        path = notes_file()
        try:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(_NOTES_HEADER, encoding="utf-8")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(section)
        except OSError as exc:
            return {"wrote": False, "reason": f"notebook unwritable: {exc}"}
        _LEARN_STATE["covered"] = total
        _LEARN_STATE["last_learn_at"] = now
    _log_activity("learn", f"{len(window)} events -> notebook", via="system")
    return {"wrote": True, "bullets": bullets, "events_covered": len(window)}


def _maybe_auto_learn() -> None:
    with _ACTIVITY_LOCK:
        due = (
            _LEARN_TOTAL[0] - _LEARN_STATE["covered"] >= LEARN_THRESHOLD
            and time.time() - _LEARN_STATE["last_learn_at"] >= LEARN_MIN_INTERVAL_S
        )
    if due:
        run_learn_pass()


# CDP `modifiers` bitmask for Input.dispatchKeyEvent: Alt=1,
# Control=2, Meta/Command=4, Shift=8. Pure modifiers travel as
# rawKeyDown/rawKeyUp WITH the mask so Chromium tracks the held
# state server-side; later keys in the same chord then resolve
# correctly (Shift+Arrow, Ctrl+Enter). A bare physical Shift used
# to die here as "unknown key: 'Shift'" and reject the whole op.
_MODIFIER_MASK = {"Shift": 8, "Control": 2, "Alt": 1, "AltGraph": 1, "Meta": 4}

KEYCODES = {
    "Enter": 13,
    "Backspace": 8,
    "Tab": 9,
    "Escape": 27,
    "Delete": 46,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
    "Home": 36,
    "End": 35,
    "Shift": 16,
    "ShiftLeft": 16,
    "ShiftRight": 16,
    "Control": 17,
    "ControlLeft": 17,
    "ControlRight": 17,
    "Alt": 18,
    "AltLeft": 18,
    "AltRight": 18,
    "AltGraph": 18,
    "Meta": 91,
    "MetaLeft": 91,
    "MetaRight": 91,
}
KEYCODES.update({f"F{n}": 111 + n for n in range(1, 25)})

_UNMODIFIED_KEYS = {
    **{f"Key{letter}": letter.lower() for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    **{f"Digit{digit}": str(digit) for digit in range(10)},
    **{f"Numpad{digit}": str(digit) for digit in range(10)},
    "Space": " ",
    "Backquote": "`",
    "Minus": "-",
    "Equal": "=",
    "BracketLeft": "[",
    "BracketRight": "]",
    "Backslash": "\\",
    "Semicolon": ";",
    "Quote": "'",
    "Comma": ",",
    "Period": ".",
    "Slash": "/",
    "NumpadAdd": "+",
    "NumpadSubtract": "-",
    "NumpadMultiply": "*",
    "NumpadDivide": "/",
    "NumpadDecimal": ".",
    "NumpadEqual": "=",
}


def _is_text_key(key, code, modifiers, alt_graph):
    if len(key) != 1 or unicodedata.category(key) == "Cc":
        return False
    if not modifiers & 7:
        return True
    if not modifiers & 1 or modifiers & 4 or (modifiers & 2 and not alt_graph):
        return False
    base = _UNMODIFIED_KEYS.get(code)
    return base is None or key not in (base, base.upper())


CREDENTIAL_FOCUS_JS = """(() => {
    let e = document.activeElement;
    while (e && e.shadowRoot && e.shadowRoot.activeElement) {
        e = e.shadowRoot.activeElement;
    }
    if (!e) return false;
    if (e.tagName === 'IFRAME' || e.tagName === 'FRAME' || e.tagName.includes('-')) return true;
    const tokens = (e.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
    return e.matches('input[type="password"]') || tokens.some(t =>
        ['username', 'current-password', 'new-password', 'one-time-code', 'webauthn'].includes(t));
})()"""


async def credential_focused(bridge):
    try:
        await bridge.ensure_focus()
        raw = await bridge.call(
            "Runtime.evaluate",
            {"expression": CREDENTIAL_FOCUS_JS, "returnByValue": True},
        )
        return "exceptionDetails" in raw or raw["result"]["value"] is not False
    except Exception:
        # Unknown focus must not expose credential text.
        return True


class CDPBridge:
    """Minimal CDP client over the per-session Grid endpoint.

    Screencast policy: every frame is acknowledged to Chromium
    immediately on receipt (the compositor blocks until
    Page.screencastFrameAck arrives), and only the latest frame is
    flushed to the UI websocket — intermediate frames are dropped
    while a send is in flight so a laggy viewer cannot wedge the
    renderer or balloon server memory.
    """

    def __init__(self, session_id, viewport=None, mobile=False):
        self.session_id = session_id
        # The emulated viewport travels with the bridge: reattach
        # metrics and screencast sizing both follow it, so a phone
        # viewer stays 390x844 across target swaps and restarts.
        self.viewport = dict(viewport) if viewport is not None else dict(VIEWPORT)
        self._owns_emulation = viewport is not None
        self.mobile = mobile
        self._id = 0
        # Fire-and-forget ack ids live far above call ids so an ack
        # response can never collide with a tracked call future.
        self._ack_id = 10**9
        self._pending = {}
        self._pending_inputs: set[int] = set()
        self.dialog: dict | None = None
        # Held-modifier bitmask (CDP bits: Alt=1, Control=2,
        # Meta=4, Shift=8), maintained from rawKeyDown/rawKeyUp
        # so chorded keys carry the live physical state.
        self._modifiers = 0
        self.ws = None
        self.closed = asyncio.Event()
        self._url_cb = None
        self._dialog_cb = None
        self._main_frame_id = None
        self._latest_params = None
        self._dispatch_in_flight = False
        # Set by the app: reattach + restart the screencast after a
        # renderer crash instead of letting the socket die.
        self._crash_cb = None
        # Advertised device-pixel ratio, measured per attach in
        # reattach(); DSF until the first measure lands.
        self.dsf = DSF

    def _ws_url(self):
        base = urlsplit(GRID_BASE)
        return urlunsplit(
            (
                "wss" if base.scheme == "https" else "ws",
                base.netloc,
                f"{base.path}/session/{self.session_id}/se/cdp",
                "",
                "",
            )
        )

    async def connect(self):
        import websockets

        self.ws = await websockets.connect(self._ws_url(), max_size=8 << 20)
        asyncio.get_event_loop().create_task(self._reader())
        await self.reattach()

    async def reattach(self):
        # The Grid endpoint fronts the browser target: attach to the
        # page target (flattened) before any Page.* command resolves.
        # Re-run after every navigation: a cross-origin load can swap
        # the page target, leaving the old session (and its screencast)
        # pointed at a dead target with zero frames and dead input.
        adopted = _viewer_viewport_for(self.session_id)
        if adopted is not None:
            self.viewport, self.mobile = adopted
        targets = await self.call("Target.getTargets")
        pages = [t for t in targets["targetInfos"] if t["type"] == "page"]
        if not pages:
            # Crash/nav gap with no page target yet: raw StopIteration
            # would surface as an inscrutable 500-class failure.
            raise RuntimeError("no page target to attach")
        page = pages[0]
        attached = await self.call(
            "Target.attachToTarget", {"targetId": page["targetId"], "flatten": True}
        )
        self.cdp_session = attached["sessionId"]
        self.dialog = None
        await self.call("Page.enable")
        if self.dialog is not None:
            return
        # Crisp text: render at device pixels, input stays in CSS px.
        # Detaching an emulation writer resets the renderer, even if its
        # override matched the viewer. Observers must remain read-only.
        if self._owns_emulation:
            await self.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self.viewport["width"],
                    "height": self.viewport["height"],
                    "deviceScaleFactor": DSF,
                    "mobile": self.mobile,
                },
            )
        if self.mobile and self._owns_emulation:
            # Phone-owned sessions get touch input: without this,
            # taps land as mouse events and mobile pages misbehave.
            # Best-effort: a Grid that rejects it must not fail the
            # attach the desktop path just completed.
            with contextlib.suppress(Exception):
                await self.call(
                    "Emulation.setTouchEmulationEnabled", {"enabled": True}
                )  # Trust but verify: the override may not apply (headless
        # quirks, swapped targets). Advertise the measured ratio so
        # clicks never land at half coords again; on any error keep
        # the previous value (DSF until the first measure lands).
        try:
            dpr = await self.call(
                "Runtime.evaluate",
                {"expression": "window.devicePixelRatio", "returnByValue": True},
            )
            measured = (dpr or {}).get("result", {}).get("value")
            if isinstance(measured, (int, float)) and measured > 0:
                self.dsf = float(measured)
        except Exception:
            pass

    async def _reader(self):
        error = ConnectionError("browser connection closed")
        try:
            async for raw in self.ws:
                self.on_message(json.loads(raw))
        except Exception as exc:
            error = ConnectionError(f"browser connection closed: {exc}")
        finally:
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(error)
            self.closed.set()

    async def wait_closed(self):
        while not self.closed.is_set():
            try:
                await asyncio.wait_for(self.closed.wait(), timeout=2)
            except asyncio.TimeoutError:
                # Grid can keep its CDP proxy open after deleting the session.
                if not await asyncio.to_thread(_grid_session_alive, self.session_id):
                    self.closed.set()

    def on_message(self, msg):
        # Unwrap flattened target messages to the inner page event.
        if msg.get("method") == "Target.receivedMessageFromTarget":
            try:
                msg = json.loads(msg["params"]["message"])
            except Exception:
                return
        method = msg.get("method", "")
        url = None
        if method == "Page.frameNavigated":
            frame = msg["params"]["frame"]
            if not frame.get("parentId"):
                self._main_frame_id = frame["id"]
                url = frame.get("url")
        elif method == "Page.navigatedWithinDocument":
            if msg["params"]["frameId"] == self._main_frame_id:
                url = msg["params"].get("url")
        if url:
            remember_url(url, new_document=method == "Page.frameNavigated")
            if self._url_cb is not None:
                asyncio.get_running_loop().create_task(self._url_cb(url))
        if method in ("Page.javascriptDialogOpening", "Page.javascriptDialogClosed"):
            params = msg.get("params", {})
            dialog = (
                {
                    "type": params["type"],
                    "message": params["message"],
                    "defaultPrompt": params.get("defaultPrompt", ""),
                }
                if method == "Page.javascriptDialogOpening"
                else None
            )
            self.dialog = (
                {key: dialog[key] for key in ("type", "message")}
                if dialog is not None
                else None
            )
            if dialog is not None:
                # Chrome holds input replies until the dialog closes.
                for identifier in tuple(self._pending_inputs):
                    future = self._pending.get(identifier)
                    if future is not None and not future.done():
                        future.set_result({})
            if self._dialog_cb is not None:
                asyncio.get_running_loop().create_task(self._dialog_cb(dialog))
        if method == "Page.screencastFrame":
            if getattr(self, "_frame_cb", None) is not None:
                try:
                    loop = asyncio.get_event_loop()
                except Exception:
                    return
                loop.create_task(self._ack_and_dispatch(msg.get("params", {})))
            return
        if "targetCrashed" in method:
            cb = getattr(self, "_crash_cb", None)
            if cb is not None:

                async def _run():
                    try:
                        res = cb()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:
                        pass

                try:
                    asyncio.get_event_loop().create_task(_run())
                except Exception:
                    pass
            return
        if "id" in msg and msg["id"] in self._pending:
            fut = self._pending.pop(msg["id"])
            if not fut.done():
                fut.set_result(msg.get("result", {}))

    async def _ack_and_dispatch(self, params):
        # Ack first so the compositor never blocks; then coalesce —
        # only the latest frame is flushed while a send is in flight.
        try:
            await self.ack_frame(params.get("sessionId"))
        except Exception:
            pass
        self._latest_params = params
        if self._dispatch_in_flight:
            return
        self._dispatch_in_flight = True
        try:
            while self._latest_params is not None:
                current = self._latest_params
                self._latest_params = None
                try:
                    await self._frame_cb(current)
                except Exception:
                    return
        finally:
            self._dispatch_in_flight = False

    async def call(self, method, params=None, timeout=15):
        import asyncio as aio

        if self.closed.is_set():
            raise ConnectionError("browser connection closed")
        self._id += 1
        fut = aio.get_event_loop().create_future()
        self._pending[self._id] = fut
        is_input = method.startswith("Input.")
        if is_input:
            self._pending_inputs.add(self._id)
        envelope = {"id": self._id, "method": method, "params": params or {}}
        if getattr(self, "cdp_session", None):
            envelope["sessionId"] = self.cdp_session
        try:
            await self.ws.send(json.dumps(envelope))
            if is_input and self.dialog is not None and not fut.done():
                fut.set_result({})
            return await aio.wait_for(fut, timeout)
        finally:
            self._pending.pop(envelope["id"], None)
            self._pending_inputs.discard(envelope["id"])
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                fut.exception()

    async def start_screencast(self, on_frame):
        self._frame_cb = on_frame
        self._latest_params = None
        self._dispatch_in_flight = False
        if self._url_cb is not None:
            tree = await self.call("Page.getFrameTree")
            frame = tree["frameTree"]["frame"]
            self._main_frame_id = frame["id"]
            remember_url(frame["url"])
            await self._url_cb(frame["url"])
        try:
            await self.call("Page.stopScreencast")
        except Exception:
            pass
        # Size the capture from the MEASURED ratio, not the request:
        # clamping below device px would reintroduce a scale the
        # viewer does not know about.
        scale = self.dsf if isinstance(self.dsf, (int, float)) and self.dsf > 0 else 1
        await self.call(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": 70,
                "maxWidth": int(self.viewport["width"] * scale),
                "maxHeight": int(self.viewport["height"] * scale),
                "everyNthFrame": 1,
            },
        )

    async def ack_frame(self, session_id):
        self._ack_id += 1
        envelope = {
            "id": self._ack_id,
            "method": "Page.screencastFrameAck",
            "params": {"sessionId": session_id},
        }
        if getattr(self, "cdp_session", None):
            envelope["sessionId"] = self.cdp_session
        await self.ws.send(json.dumps(envelope))

    async def click(self, x, y):
        base = {"x": x, "y": y, "button": "left", "clickCount": 1}
        await self.call("Input.dispatchMouseEvent", {**base, "type": "mousePressed"})
        await self.call("Input.dispatchMouseEvent", {**base, "type": "mouseReleased"})

    async def move(self, x, y):
        # Hover-only: no buttons, no agent pause. Lets the remote
        # page fire :hover and repaint under the cursor.
        await self.call(
            "Input.dispatchMouseEvent", {"x": x, "y": y, "type": "mouseMoved"}
        )

    async def wheel(self, x, y, dx, dy):
        # Scroll the remote page, not the viewer chrome. No agent
        # pause: scrolling is look-around input, like a hover.
        await self.call(
            "Input.dispatchMouseEvent",
            {"x": x, "y": y, "type": "mouseWheel", "deltaX": dx, "deltaY": dy},
        )

    async def touch(self, phase, x, y):
        # One-finger drag-scroll. touchEnd carries no points: the
        # finger is gone by definition.
        if phase == "end":
            await self.call(
                "Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}
            )
            return
        await self.call(
            "Input.dispatchTouchEvent",
            {
                "type": "touchStart" if phase == "start" else "touchMove",
                "touchPoints": [{"x": x, "y": y}],
            },
        )

    async def ensure_focus(self):
        # Keystrokes drop when nothing is focused: focus the active
        # element, else the first field, else the body.
        await self.call(
            "Runtime.evaluate",
            {
                "expression": (
                    "(()=>{const a=document.activeElement;"
                    "if(a&&a!==document.body)return a.tagName;"
                    "(document.querySelector("
                    "'input,textarea,[contenteditable=\"true\"]')"
                    "||document.body).focus();"
                    "return document.activeElement.tagName;})()"
                )
            },
        )

    async def credential_focused(self):
        return await credential_focused(self)

    async def key(self, key, code, modifiers=None, alt_graph=False):
        try:
            await self.ensure_focus()
        except Exception:
            # Focus is best-effort: a failed focus probe must not
            # eat the keystroke when something is already focused.
            pass
        modifiers = self._modifiers if modifiers is None else modifiers
        if _is_text_key(key, code, modifiers, alt_graph):
            await self.call("Input.insertText", {"text": key})
            return
        if len(key) == 1:
            upper = key.upper()
            vk = ord(upper) if len(upper) == 1 else 0
        else:
            vk = KEYCODES.get(key)
        if vk is None:
            raise ValueError(f"unknown key: {key!r}")
        mask = _MODIFIER_MASK.get(key)
        if mask is not None:
            for typ in ("rawKeyDown", "rawKeyUp"):
                if typ == "rawKeyDown":
                    self._modifiers |= mask
                else:
                    self._modifiers &= ~mask
                await self.call(
                    "Input.dispatchKeyEvent",
                    {
                        "type": typ,
                        "key": key,
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                        "code": code or key,
                        "modifiers": self._modifiers,
                    },
                )
            return
        for typ in ("keyDown", "keyUp"):
            params = {
                "type": typ,
                "key": key,
                "windowsVirtualKeyCode": vk,
                "code": code or key,
                "modifiers": modifiers,
            }
            if typ == "keyDown":
                params["text"] = "\r" if key == "Enter" else ""
            if len(key) == 1:
                params["unmodifiedText"] = key
            await self.call("Input.dispatchKeyEvent", params)

    async def type_text(self, text):
        # Bulk commit from the on-screen keyboard: text that never
        # existed as key presses takes the protocol-blessed IME path.
        # Focus first, same best-effort deal as key(): a fresh tab
        # has nothing focused, and insertText needs a target.
        with contextlib.suppress(Exception):
            await self.ensure_focus()
        await self.call("Input.insertText", {"text": text})

    async def set_viewport_mode(self, mobile):
        # Mobile/desktop toggle from the viewer: swap the emulated
        # metrics + touch emulation, then reattach so the new size
        # applies to the live target (same path as post-crash
        # reattach, so a swapped target can't wedge the toggle).
        # Shared/agent sessions are single-slot: the toggle applies
        # to the session every attached tab sees.
        self.mobile = bool(mobile)
        self._owns_emulation = True
        self.viewport = dict(MOBILE_VIEWPORT if self.mobile else VIEWPORT)
        global _viewer_viewport
        with _viewer_lock:
            _viewer_viewport = {
                "session_id": self.session_id,
                "viewport": dict(self.viewport),
                "mobile": self.mobile,
            }
        await self.reattach()

    async def navigate(self, url):
        await self.call("Page.navigate", {"url": url})

    async def close(self):
        try:
            await self.ws.close()
        except Exception:
            pass


async def _ws_send_text(send, lock, text):
    async with lock:
        await send({"type": "websocket.send", "text": text})


def create_app():
    """Raw ASGI app (no framework router: the baked FastAPI/Starlette
    combo in terminal images rejects websocket routes at the
    handshake; raw ASGI speaks directly to uvicorn)."""

    async def app(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http":
            # Vendored keyboard assets ride the same mount (relative
            # refs in the page, prefix-agnostic match like /ws): same
            # origin, no extra route or Caddy rule. Cache headers stay
            # edge-owned (Caddy no-store covers this handle).
            if path.endswith("/vendor/simple-keyboard-3.8.205.js"):
                body, content_type = VENDOR_JS, b"application/javascript"
            elif path.endswith("/vendor/simple-keyboard-3.8.205.css"):
                body, content_type = VENDOR_CSS, b"text/css"
            else:
                body = VIEWER_HTML.replace("__DEFAULT_URL__", DEFAULT_URL).encode()
                content_type = b"text/html; charset=utf-8"
            # No-store is edge-owned (Caddy sets Cache-Control on the
            # /cdp-stream* handle); the app must not set it.
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", content_type)],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        if scope["type"] != "websocket" or not path.endswith("/ws"):
            await send({"type": "websocket.close", "code": 4404})
            return
        await send({"type": "websocket.accept"})
        # Phone detection for viewport choice: read the viewer UA
        # from the handshake headers (kind=='own' + phone => 390x844
        # mobile emulation; shared/agent sessions stay desktop so
        # every tab sees the same page).
        user_agent = ""
        for _name, _value in scope.get("headers", []):
            # errors="ignore": a malformed header must not break the
            # handshake (and decode then cannot raise, so no handler).
            if _name.decode("latin-1", "ignore").lower() == "user-agent":
                user_agent = _value.decode("latin-1", "ignore")
                break
        # Shared autonomy: attach to the live agent session when one
        # exists; otherwise open our own (deleted on disconnect).
        # A full Grid (single slot) or a down Grid raises here: tell
        # the viewer instead of dying before 'attached' (the page
        # would hang on "connecting…" with an ASGI traceback).
        try:
            session_id = await asyncio.to_thread(_grid_live_session)
            if session_id is not None:
                kind = "agent"
            else:
                claimed = await asyncio.to_thread(_viewer_claim)
                if claimed is not None:
                    session_id = claimed
                    kind = "viewer-shared"
                else:
                    try:
                        session_id = await asyncio.to_thread(_grid_session_create)
                    except Exception:
                        # Lost the create race: another tab just
                        # stored the shared session — attach to it
                        # instead of reporting busy for a slot we
                        # now share.
                        claimed = await asyncio.to_thread(_viewer_claim)
                        if claimed is None:
                            raise
                        session_id = claimed
                        kind = "viewer-shared"
                    else:
                        kind = "own"
                        # Record the owner's viewport as canonical:
                        # joiners adopt it below so heterogeneous
                        # tabs never re-emulate the shared session.
                        _viewer_create(session_id, *viewport_for(kind, user_agent))
        except Exception:
            try:
                await _ws_send_text(
                    send,
                    asyncio.Lock(),
                    json.dumps(
                        {
                            "type": "error",
                            "msg": ("browser busy — no free Grid slot; retry shortly"),
                        }
                    ),
                )
            except Exception:
                pass
            await send({"type": "websocket.close", "code": 1013})
            return
        await _ws_send_text(
            send,
            asyncio.Lock(),
            json.dumps(
                {
                    "type": "attached",
                    "kind": kind,
                    "session": session_id[:8],
                    "dsf": DSF,
                }
            ),
        )
        bridge = None
        receive_task = None
        closed_task = None
        lock = asyncio.Lock()

        async def on_frame(params):
            # Ack-first + latest-wins live in the bridge: this only
            # flushes the coalesced frame to the viewer.
            await _ws_send_text(
                send,
                lock,
                json.dumps(
                    {
                        "type": "frame",
                        "data": params["data"],
                        "metadata": params.get("metadata", {}),
                    }
                ),
            )

        async def on_url(url):
            await _ws_send_text(send, lock, json.dumps({"type": "url", "url": url}))

        async def on_dialog(dialog):
            await _ws_send_text(
                send, lock, json.dumps({"type": "dialog", "dialog": dialog})
            )

        async def human_input():
            from backend.api.routers import agent_control

            state = await asyncio.to_thread(agent_control.read_control_state)
            if state.state != "PAUSED_BY_USER":
                await asyncio.to_thread(_pause_agent)

        async def recover_once(op):
            # One reattach + screencast restart, then retry: a swapped
            # or crashed target must not kill the viewer socket.
            # Deterministic input rejections (ValueError: unknown key,
            # no page target) skip the retry and report immediately.
            async def report(msg):
                try:
                    await _ws_send_text(
                        send, lock, json.dumps({"type": "error", "msg": msg})
                    )
                except Exception:
                    pass

            try:
                await op()
                return
            except ValueError as exc:
                await report(f"browser op rejected: {exc}")
                return
            except Exception:
                pass
            try:
                await bridge.reattach()
                await bridge.start_screencast(on_frame)
                await op()
            except ValueError as exc:
                await report(f"browser op rejected: {exc}")
            except Exception:
                await report("browser op failed")

        async def on_crash():
            try:
                await bridge.reattach()
                await bridge.start_screencast(on_frame)
            except Exception:
                return
            try:
                await _ws_send_text(
                    send, lock, json.dumps({"type": "dsf", "dsf": bridge.dsf})
                )
                await _ws_send_text(
                    send,
                    lock,
                    json.dumps(
                        {"type": "reattached", "msg": "reattached after target crash"}
                    ),
                )
            except Exception:
                pass

        try:
            viewport, mobile = viewport_for(kind, user_agent)
            if kind == "viewer-shared":
                # Adopt the owner's canonical viewport: a desktop
                # tab joining a phone-owned session must not
                # re-emulate the shared Grid session to 1280px
                # (and vice versa). None when the owner predates
                # this worker — then compute our own as before.
                adopted = _viewer_viewport_for(session_id)
                if adopted is not None:
                    viewport, mobile = adopted
            bridge = CDPBridge(session_id, viewport=viewport, mobile=mobile)
            bridge._owns_emulation = kind == "own"
            bridge._url_cb = on_url
            bridge._dialog_cb = on_dialog
            try:
                await bridge.connect()
            except Exception as exc:
                # Past 'attached' with no bridge: without this the
                # viewer gets frames-never plus silence. Name it and
                # close so the viewer re-dials instead of hanging.
                try:
                    await _ws_send_text(
                        send,
                        lock,
                        json.dumps(
                            {"type": "error", "msg": f"browser connect failed: {exc}"}
                        ),
                    )
                except Exception:
                    pass
                await send({"type": "websocket.close", "code": 1011})
                return
            bridge._crash_cb = on_crash
            # Measured ratio beats the assumed DSF: the viewer maps
            # pointer coords with this, before the first frame lands.
            await _ws_send_text(
                send, lock, json.dumps({"type": "dsf", "dsf": bridge.dsf})
            )
            # Initial view mode for the toggle button (phone-owned
            # sessions start mobile, everything else desktop).
            await _ws_send_text(
                send,
                lock,
                json.dumps({"type": "view", "mobile": bridge.mobile}),
            )
            await bridge.start_screencast(on_frame)
            closed_task = asyncio.create_task(bridge.wait_closed())

            async def do_go(url):
                await bridge.navigate(url)
                # Let the load commit, then bind the (possibly
                # swapped) page target and restart the screencast
                # on it — otherwise the viewer goes dark.
                await asyncio.sleep(1.5)
                await bridge.reattach()
                # Reattach re-measures: push the fresh divisor or
                # post-nav clicks use the stale one and mis-land.
                await _ws_send_text(
                    send, lock, json.dumps({"type": "dsf", "dsf": bridge.dsf})
                )
                await bridge.start_screencast(on_frame)

            async def do_viewport(mobile):
                await bridge.set_viewport_mode(mobile)
                await bridge.start_screencast(on_frame)
                await _ws_send_text(
                    send, lock, json.dumps({"type": "dsf", "dsf": bridge.dsf})
                )
                await _ws_send_text(
                    send, lock, json.dumps({"type": "view", "mobile": bridge.mobile})
                )

            if kind == "own":
                # A fresh tab never repaints: without this the new
                # viewer sits on a black canvas (fps: -) until the
                # human types a URL. Start on the neutral page.
                # Shared/agent attaches skip this: re-navigating
                # would yank the other tabs' page out from under them.
                await recover_once(lambda: do_go(DEFAULT_URL))
            while True:
                receive_task = asyncio.create_task(receive())
                done, _ = await asyncio.wait(
                    (receive_task, closed_task), return_when=asyncio.FIRST_COMPLETED
                )
                if closed_task in done:
                    await _ws_send_text(
                        send,
                        lock,
                        json.dumps({"type": "error", "msg": "browser disconnected"}),
                    )
                    await send({"type": "websocket.close", "code": 1011})
                    return
                event = receive_task.result()
                if event["type"] == "websocket.disconnect":
                    break
                if event["type"] != "websocket.receive":
                    continue
                try:
                    msg = json.loads(event.get("text") or "{}")
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("t") == "click":
                    await human_input()
                    try:
                        x, y = int(msg["x"]), int(msg["y"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    _log_activity("click", f"{x},{y}", **_human_context(x, y))
                    await recover_once(lambda: bridge.click(x, y))
                elif msg.get("t") == "move":
                    try:
                        x, y = int(msg["x"]), int(msg["y"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    await recover_once(lambda: bridge.move(x, y))
                elif msg.get("t") == "wheel":
                    try:
                        x, y = int(msg["x"]), int(msg["y"])
                        dx, dy = int(msg.get("dx", 0)), int(msg.get("dy", 0))
                    except (KeyError, TypeError, ValueError):
                        continue
                    _log_activity(
                        "wheel",
                        f"{x},{y} d{dx},{dy}",
                        dx=dx,
                        dy=dy,
                        **_human_context(x, y),
                    )
                    await recover_once(lambda: bridge.wheel(x, y, dx, dy))
                elif msg.get("t") == "touch":
                    phase = str(msg.get("phase", ""))
                    if phase not in ("start", "move", "end"):
                        continue
                    try:
                        x, y = int(msg["x"]), int(msg["y"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    await human_input()
                    if phase != "move":
                        _log_activity(
                            "touch", f"{phase} {x},{y}", **_human_context(x, y)
                        )
                    await recover_once(lambda: bridge.touch(phase, x, y))
                elif msg.get("t") == "dialog":
                    if not isinstance(msg.get("accept"), bool):
                        continue
                    await human_input()
                    _log_activity(
                        "dialog",
                        "accept" if msg["accept"] else "cancel",
                        **_human_context(),
                    )
                    await recover_once(
                        lambda: bridge.call(
                            "Page.handleJavaScriptDialog",
                            {
                                "accept": msg["accept"],
                                "promptText": str(msg.get("promptText", "")),
                            },
                        )
                    )
                elif msg.get("t") == "key":
                    await human_input()
                    key, code = (str(msg.get("key", "")), str(msg.get("code", "")))
                    try:
                        modifiers = int(msg.get("modifiers", 0))
                    except (TypeError, ValueError):
                        continue
                    if not 0 <= modifiers <= 15:
                        continue
                    sensitive = await bridge.credential_focused()
                    _log_activity(
                        "key",
                        "[redacted]" if sensitive else key or code,
                        **_human_context(),
                    )
                    await recover_once(
                        lambda: bridge.key(
                            key, code, modifiers, msg.get("altGraph") is True
                        )
                    )
                elif msg.get("t") == "type":
                    await human_input()
                    text = str(msg.get("text", ""))
                    if not text:
                        continue
                    sensitive = await bridge.credential_focused()
                    _log_activity(
                        "type",
                        "[redacted]" if sensitive else f"{len(text)} chars",
                        **_human_context(),
                    )
                    await recover_once(lambda: bridge.type_text(text))
                elif msg.get("t") == "viewport":
                    mode = str(msg.get("mode", ""))
                    if mode not in ("mobile", "desktop"):
                        continue
                    _log_activity("viewport", mode, **_human_context())
                    await recover_once(lambda: do_viewport(mode == "mobile"))
                elif msg.get("t") == "go":
                    await human_input()
                    url = str(msg.get("url") or "")
                    if not url:
                        continue
                    ctx = _human_context()
                    ctx["url"] = url
                    # The destination hash is unknown until the
                    # post-go snapshot: never pair the new URL with
                    # the previous page's hash.
                    ctx["page_hash"] = None
                    _log_activity("go", url, **ctx)
                    await recover_once(lambda: do_go(url))
        finally:
            for task in (receive_task, closed_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            # The Grid session must release even when the bridge is
            # wedged: close() handshakes on the same Grid connection
            # that just died, so an unbounded close starves the
            # delete below and the single slot leaks (issue #1202).
            # Bound it, then tear down unconditionally.
            if bridge is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(bridge.close(), timeout=5)
            await _viewer_teardown(session_id, kind)

    return app


async def self_test():
    """Headless proof: frames flow, click + typing land, cleanup."""
    session_id = await asyncio.to_thread(_grid_session_create)
    got = []
    typed = None
    try:
        bridge = CDPBridge(session_id)
        await bridge.connect()

        async def on_frame(params):
            # The bridge acks each frame on receipt; this only records.
            got.append((time.monotonic(), len(params["data"])))

        await bridge.start_screencast(on_frame)
        # A page the shared browser may load: it is not on Caddy's
        # network and Buttons refuses it everything but this (#2017).
        await bridge.navigate("http://buttons:8000" + PROFILE_PROBE_FIXTURE)
        await asyncio.sleep(3)
        # Screencast is repaint-driven: force continuous visual change.
        await bridge.call(
            "Runtime.evaluate",
            {
                "expression": "setInterval(() => {document.body.style."
                "background = '#' + Math.floor(Math.random()*"
                "16777215).toString(16);}, 100);"
            },
        )
        await asyncio.sleep(4)
        await bridge.click(640, 200)
        await asyncio.sleep(3)
        # Typing round-trip on a real input (focus guaranteed by key()).
        await bridge.navigate("data:text/html,<input id=t value=''>")
        await asyncio.sleep(1)
        for ch in "hi42":
            await bridge.key(ch, "Key" + ch.upper())
        typed = await bridge.call(
            "Runtime.evaluate", {"expression": "document.getElementById('t').value"}
        )
        await bridge.close()
    finally:
        await asyncio.to_thread(_grid_session_delete, session_id)
    n = len(got)
    span = (got[-1][0] - got[0][0]) if n > 1 else 0.0
    fps = n / span if span > 0 else 0.0
    sizes = sorted(s for _, s in got)
    typed_value = (typed or {}).get("result", {}).get("value")
    print(
        f"frames={n} span_s={span:.1f} fps={fps:.1f} "
        f"median_bytes={sizes[len(sizes) // 2] if sizes else 0} "
        f"typed={typed_value!r}"
    )
    print("OK" if (n >= 10 and fps >= 5 and typed_value == "hi42") else "WEAK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        asyncio.run(self_test())
        return
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
