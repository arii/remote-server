#!/usr/bin/env python3
"""Check live S5 dependencies without modifying credentials, Docs or Sheets."""

import argparse
import json
import math
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

DEFAULT_SHEET_ID = "1UGejaFVAPUhNaJS34pBFgfp5m2Lz_n4DkD64EMFzm0U"
DEFAULT_TOKEN_PATH = "/srv/remote-server/gdocs-access/token.json"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
INTAKE_TAB = "Form Responses 1"
INBOX_ID = "1Ilt0n4MxgWBbuiMEYul0Mt0yJwJp28jHHAHS3kbB-K4"
TRACKER_ID = "1O9GiOpbFNJwDxJXkTX9LvOFEEAOM6TBCrcHOokkmHjc"
TIMEOUT = 15


class CheckFailure(Exception):
    """A diagnostic safe to print without exposing response data."""


def require_container_on_s5() -> None:
    """Fail loudly if invoked directly on the S5 host outside Docker."""
    if (
        not os.path.exists("/.dockerenv")
        and os.path.exists("/home/ari/remote-server/docker-compose.yml")
        and os.environ.get("S5_ALLOW_HOST_EXEC") != "1"
    ):
        raise SystemExit(
            "Refusing to run on the S5 host outside Docker. "
            "Run inside remote-terminal-1 instead: "
            "docker exec remote-terminal-1 bash -c 'cd /srv/remote-server && ...'"
        )


def access_token(token_path: str) -> str:
    """Mint a fresh access token from the refresh token in an authorized-user file."""
    with open(token_path) as handle:
        info = json.load(handle)
    body = urlencode(
        {
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "refresh_token": info["refresh_token"],
            "grant_type": "refresh_token",
        }
    ).encode()
    request = Request(
        info.get("token_uri") or DEFAULT_TOKEN_URI, data=body, method="POST"
    )
    with urlopen(request, timeout=TIMEOUT) as response:
        token = json.load(response).get("access_token")
    if not token:
        raise RuntimeError("token refresh returned no access_token")
    return token


def google_get(url, token):
    request = Request(url, headers={"Authorization": f"Bearer {token}"})
    with urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def read_doc(doc_id, title_prefix, token):
    doc = google_get(
        f"https://docs.googleapis.com/v1/documents/{quote(doc_id, safe='')}"
        "?fields=title,body(content(startIndex,endIndex))",
        token,
    )
    if not doc.get("title", "").startswith(title_prefix) or not doc.get("body", {}).get(
        "content"
    ):
        raise CheckFailure("unexpected document title or missing body")
    return {}


def sheet_column(index):
    column = ""
    while index >= 0:
        index, digit = divmod(index, 26)
        column = chr(ord("A") + digit) + column
        index -= 1
    return column


def ledger_counts(token):
    def values(address):
        return google_get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{DEFAULT_SHEET_ID}/values/"
            + quote(f"'{INTAKE_TAB}'!{address}", safe=""),
            token,
        ).get("values", [])

    rows = values("1:1")
    header = rows[0] if rows else []
    if header.count("status") != 1:
        raise CheckFailure("expected exactly one lowercase automation 'status' header")
    column = sheet_column(header.index("status"))
    counts = Counter(row[0] for row in values(f"{column}2:{column}") if row)
    return {status: counts[status] for status in ("PENDING", "FAILED")}


def twt_request(socket_path, endpoint, payload=None):
    command = [
        "curl",
        "--disable",
        "--silent",
        "--fail",
        "--max-time",
        str(TIMEOUT),
        "--unix-socket",
        socket_path,
        "--noproxy",
        "*",
        f"http://twt/v1/{endpoint}",
    ]
    if payload is not None:
        command += [
            "--header",
            "Content-Type: application/json",
            "--data-binary",
            payload,
        ]
    result = subprocess.run(
        command, capture_output=True, timeout=TIMEOUT + 1, check=False
    )
    if result.returncode:
        raise CheckFailure(
            f"TwT /v1/{endpoint} failed (curl exit {result.returncode}); check socket and gateway"
        )
    return json.loads(result.stdout)


def twt_health(socket_path):
    models = twt_request(socket_path, "models")
    if (
        models.get("object") != "list"
        or not isinstance(models.get("data"), list)
        or not models["data"]
    ):
        raise CheckFailure("TwT /v1/models returned no models")
    return {}


def twt_receipts(socket_path):
    receipts = twt_request(
        socket_path,
        "receipts",
        '{"trace_ids":["00000000-0000-0000-0000-000000000000"]}',
    )
    if not isinstance(receipts.get("receipts"), list):
        raise CheckFailure("TwT /v1/receipts did not return a receipt list")
    return {}


SPEND_LIMIT_KEYS = ("TWT_DAILY_BUDGET_USD", "TWT_SESSION_CAP_USD")


def read_env_file(path):
    """KEY=VALUE pairs from an env file. A later key replaces an earlier."""
    pairs = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pairs[key.strip()] = value.strip().strip("'\"")
    return pairs


def twt_spend_limits(root):
    """The spend limits the twt service will start with: the tracked
    defaults, then the untracked twt.env on top, as Compose loads them.
    The day cap is the only limit on hosted chat spend, so a typo in
    it should fail a check and not wait to be noticed on a bill."""
    root = Path(root)
    settings = read_env_file(root / "twt.defaults.env")
    override = root / "twt.env"
    if override.exists():
        settings.update(read_env_file(override))
    limits = {}
    for key in SPEND_LIMIT_KEYS:
        raw = settings.get(key, "")
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if not math.isfinite(value) or value <= 0:
            raise CheckFailure(
                f"{key} must be a dollar amount above 0; fix it in twt.env and recreate twt"
            )
        limits[key] = value
    if limits["TWT_SESSION_CAP_USD"] > limits["TWT_DAILY_BUDGET_USD"]:
        raise CheckFailure(
            "TWT_SESSION_CAP_USD is above TWT_DAILY_BUDGET_USD; fix it in twt.env and recreate twt"
        )
    return {}


def terminal_parity():
    result = subprocess.run(
        ["node", "terminal/check-boomtick-parity.cjs"],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode or not result.stdout.startswith(b"BoomTick terminal parity:"):
        raise CheckFailure(
            "installed td/MCP parity probe failed; check the terminal image pin and executable paths"
        )
    for command, key, expected in (
        ("mcp", "mcpServers", ("boomtick", "browser-mcp", "google-drive")),
        ("skill", None, ("browser", "issue-coder")),
    ):
        listing = subprocess.run(
            ["copilot", command, "list", "--json"],
            cwd="/",
            capture_output=True,
            timeout=TIMEOUT,
            check=False,
        )
        if listing.returncode:
            raise CheckFailure(f"copilot {command} list failed")
        config = json.loads(listing.stdout)
        if key:
            enabled = {name for name, item in config[key].items() if item["enabled"]}
        else:
            enabled = {
                item["name"]
                for item in config
                if item["enabled"]
                and Path(item["path"]).resolve().is_relative_to("/srv")
                and ".worktrees" not in Path(item["path"]).resolve().parts
            }
        if missing := set(expected) - enabled:
            raise CheckFailure(
                f"copilot {command} missing: {', '.join(sorted(missing))}"
            )
    return {}


def run_check(results, name, action):
    try:
        detail = action()
    except CheckFailure as error:
        message = str(error)
    except HTTPError as error:
        message = f"Google returned HTTP {error.code}; check access and resource configuration"
    except (URLError, TimeoutError, subprocess.TimeoutExpired):
        message = (
            "request failed or timed out; check connectivity and service availability"
        )
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        message = (
            f"{type(error).__name__}; check runtime files or endpoint response format"
        )
    else:
        results[name] = {"status": "ok", **detail}
        return
    results[name] = {"status": "error", "diagnostic": message}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit a JSON summary")
    parser.add_argument("--inbox-doc-id", default=INBOX_ID)
    parser.add_argument("--tracker-doc-id", default=TRACKER_ID)
    parser.add_argument(
        "--twt-socket", default=os.environ.get("TWT_UDS") or "/run/twt/gateway.sock"
    )
    args = parser.parse_args()
    checks = {}
    token = None

    def refresh():
        nonlocal token
        try:
            token = access_token(DEFAULT_TOKEN_PATH)
        except RuntimeError:
            raise CheckFailure(
                "Google OAuth refresh returned no access token"
            ) from None
        return {}

    try:
        require_container_on_s5()
    except SystemExit as error:
        print(error, file=sys.stderr)
        return 1
    run_check(checks, "google_oauth_refresh", refresh)
    for name, action in (
        (
            "agent_ledger_inbox",
            lambda: read_doc(args.inbox_doc_id, "Agent Ledger Inbox", token),
        ),
        (
            "factory_plan_tracker",
            lambda: read_doc(args.tracker_doc_id, "Factory Plan Tracker", token),
        ),
        ("form_responses_1", lambda: ledger_counts(token)),
    ):
        if token:
            run_check(checks, name, action)
        else:
            checks[name] = {"status": "blocked", "diagnostic": "OAuth refresh failed"}
    run_check(checks, "twt_models", lambda: twt_health(args.twt_socket))
    run_check(checks, "twt_receipts", lambda: twt_receipts(args.twt_socket))
    # Run from the repo root, as the Buttons probe and the runbook do.
    run_check(checks, "twt_spend_limits", lambda: twt_spend_limits("."))
    run_check(checks, "terminal_td_mcp_parity", terminal_parity)
    healthy = all(check["status"] == "ok" for check in checks.values())
    if args.json:
        print(json.dumps({"status": "ok" if healthy else "error", "checks": checks}))
    else:
        for name, check in checks.items():
            details = ", ".join(
                f"{key}={value}" for key, value in check.items() if key != "status"
            )
            print(f"{name}: {check['status']}" + (f" ({details})" if details else ""))
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
