"""Agent-initiated co-browse handoff (#1097, adapted from
browser_research.pdf §Agent Wiring, cloud parts removed).

When the driving agent hits a login wall, MFA/2FA, CAPTCHA, payment
confirmation, or ambiguous UI, it calls ``request_human_cobrowse_handoff``
instead of stalling silently: the tool parks the agent on the shared
backend handoff contract (``POST /api/agent/handoff/request``) and
returns the interrupt-shaped payload the paper specifies
(``browser_handoff_requested`` + reason + live view URL). The human
acts in the Buttons co-browse view and hands back via
``POST /api/agent/handoff/resolve`` (the drawer's Hand Back button),
which resumes the agent with a mandatory DOM re-snapshot.

Local-first: no Stagehand/Steel/cloud bridge. The "live view" is our
CDP-direct viewer; an empty ``live_view_url`` means "open the Buttons
console co-browse view".
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

try:
    from langchain_core.tools import tool
except ImportError:  # deep-agent venv absent (plain unit runs)

    def tool(fn=None, **kwargs):  # type: ignore[no-redef]
        if fn is None:
            return lambda f: f
        return fn


AGENT_API = os.environ.get("AGENT_API", "http://127.0.0.1:8000/api/agent")


def live_view_url_for(live_view_url: str = "") -> str:
    """Explicit URL wins; else derive from BUTTONS_PUBLIC_URL; else the
    Buttons console co-browse view (empty = no direct link)."""
    if (live_view_url or "").strip():
        return live_view_url.strip()
    public = os.environ.get("BUTTONS_PUBLIC_URL", "").strip().rstrip("/")
    return f"{public}/buttons/cobrowse" if public else ""


def handoff_payload(
    thread_id: str, reason: str, current_url: str = "", live_view_url: str = ""
) -> dict[str, Any]:
    """Interrupt-shaped handoff payload (JSON-serializable)."""
    return {
        "event": "browser_handoff_requested",
        "thread_id": thread_id,
        "reason": reason,
        "current_url": current_url or "",
        "live_view_url": live_view_url_for(live_view_url),
        "instructions": (
            "Open the live view to complete the authentication/action, "
            "then hand back (the co-browse view's Hand Back button)."
        ),
    }


def _post_handoff_request(
    api_base: str, reason: str, current_url: str
) -> dict[str, Any]:
    body = json.dumps(
        {
            "reason": reason,
            "current_url": current_url or None,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        api_base.rstrip("/") + "/handoff/request",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def request_human_cobrowse_handoff_impl(
    thread_id: str,
    reason: str,
    current_url: str = "",
    live_view_url: str = "",
    post: Callable[..., dict[str, Any]] | None = None,
) -> str:
    """Park the browser agent on a human handoff and return the
    interrupt payload for the caller to raise.

    Call this IMMEDIATELY on a login wall, MFA/2FA prompt, CAPTCHA,
    payment confirmation, or ambiguous UI needing a human. Pauses
    agent driving (backend parks WAITING) and hands the live view to
    the user; the human's Hand Back resumes with a DOM re-snapshot.

    Args:
        thread_id: Co-browse session/thread owning the browser.
        reason: Why a human is needed (shown in the waiting banner).
        current_url: Page the agent is stuck on (may be blank).
        live_view_url: Direct live-view link; blank derives from
            BUTTONS_PUBLIC_URL or falls back to the console view.
        post: Injectable HTTP post (tests); defaults to the backend
            handoff endpoint.
    """
    if not (thread_id or "").strip():
        return "REJECTED: thread_id is required"
    if not (reason or "").strip():
        return "REJECTED: reason is required"
    payload = handoff_payload(
        thread_id.strip(), reason.strip(), (current_url or "").strip(), live_view_url
    )
    sender = post or _post_handoff_request
    try:
        sender(AGENT_API, payload["reason"], payload["current_url"])
    except Exception as exc:
        return f"handoff unavailable: {exc}"
    return json.dumps(payload)


request_human_cobrowse_handoff = tool(request_human_cobrowse_handoff_impl)


def browser_api_base(api_base: str = "") -> str:
    """Buttons /api/browser base, derived from the AGENT_API knob.

    One knob for every agent→backend call: strip the trailing
    /agent so chat tools and the handoff tool share configuration.
    """
    base = (api_base or AGENT_API or "").strip().rstrip("/")
    if base.endswith("/agent"):
        base = base[: -len("/agent")]
    return base + "/browser"


def _browser_http(
    method: str, path: str, payload: dict | None = None, timeout: int = 25
) -> str:
    url = browser_api_base() + path
    data = json.dumps(payload or {}).encode("utf-8") if method == "POST" else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method=method
    )
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as refused:
            # A refusal (human driving, site not approved) carries its
            # reason in the body. The agent needs it to know what to do.
            body = json.loads(refused.read().decode("utf-8"))
    except Exception as exc:
        return f"BROWSER_ERROR: {exc}"
    if isinstance(body, dict) and body.get("ok"):
        return json.dumps(body)
    detail = (body.get("detail") if isinstance(body, dict) else None) or body
    return f"BROWSER_ERROR: {detail}"


def browser_snapshot_impl(target: str = "grid") -> str:
    """Read URL, title and click targets from Grid or paired Chrome.

    Grid requires a live viewer session; paired requires Buttons pair.
    Returns masked page text.
    """
    if target not in ("grid", "paired"):
        return "REJECTED: unknown browser target"
    return _browser_http("GET", f"/snapshot?target={target}")


def browser_drive_impl(
    op: str,
    url: str = "",
    x: int = 0,
    y: int = 0,
    dx: int = 0,
    dy: int = 0,
    text: str = "",
    key: str = "",
    code: str = "",
    target: str = "grid",
    thread_id: str = "",
) -> str:
    """Drive Grid or paired Chrome: navigate (http(s) only),
    click, type, key, or wheel. Refuses while the human holds the
    wheel (PAUSED_BY_USER) — narrate instead of retrying. Never
    creates a Grid session; paired requires a connected extension.
    With a thread_id the server refuses click, type and key on a site
    the human has not approved for that chat."""
    if target not in ("grid", "paired"):
        return "REJECTED: unknown browser target"
    return _browser_http(
        "POST",
        f"/drive?target={target}",
        {
            "op": op,
            "url": url,
            "x": x,
            "y": y,
            "dx": dx,
            "dy": dy,
            "text": text,
            "key": key,
            "code": code or key,
            "thread_id": thread_id,
        },
        timeout=40,
    )


def _notes_path() -> str:
    from backend.shared import ledger

    state_dir = ledger.state_dir()
    return os.path.join(state_dir, "browser_notes.json")


def _notes_load() -> dict:
    try:
        with open(_notes_path(), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def browser_notes_impl(site: str = "", note: str = "") -> str:
    """Per-site browser memory (gitignored runtime state, survives
    recreates via DEEP_AGENT_STATE_DIR).

    Read first (blank site lists everything, capped): what worked
    here before — login quirks, selectors that land, pages that
    fight automation. Save after the human confirms a lesson
    (handoff outcomes are the main source): site names the page
    host or purpose, note is one or two sentences.
    """
    site = (site or "").strip()
    note = (note or "").strip()
    notes = _notes_load()
    if not note:
        if site:
            entry = notes.get(site)
            return (
                json.dumps({site: entry})
                if entry is not None
                else f"no notes for {site!r}"
            )
        trimmed = {k: notes[k] for k in list(notes)[:50]}
        return json.dumps(trimmed) if trimmed else "no browser notes yet"
    if not site:
        return "REJECTED: site is required to save a note"
    notes[site] = {"note": note[:500], "updated": int(time.time())}
    try:
        with open(_notes_path(), "w", encoding="utf-8") as f:
            json.dump(notes, f, indent=2)
    except Exception as exc:
        return f"BROWSER_ERROR: cannot persist notes: {exc}"
    return f"saved note for {site!r}"
