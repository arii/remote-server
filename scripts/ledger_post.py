#!/usr/bin/env python3
"""Submit an entry to the Agent Ledger.

Posts via a Drive-authenticated Sheet append (GOOGLE_TOKEN_FILE, defaulting
to the reader's token path). Without a token, only issue intakes can use the
public Google Form. On S5, run inside `remote-terminal-1` (where
/srv/remote-server/gdocs-access/token.json is mounted), never on the S5 host.
"""

import datetime
import json
import os
import re
import sys
import urllib.parse
import urllib.request

FORM_RESPONSE_URL = (
    "https://docs.google.com/forms/d/e/"
    "1FAIpQLSeYyysgPaLfgYTUWb7uDGlnqppQgkZXuT2WINzhzOxzy7FxNQ/formResponse"
)

DEFAULT_SHEET_ID = "1UGejaFVAPUhNaJS34pBFgfp5m2Lz_n4DkD64EMFzm0U"
DEFAULT_TOKEN_PATH = "/srv/remote-server/gdocs-access/token.json"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
INTAKE_TAB = "Form Responses 1"
BOOKKEEPING_TAB = "Bookkeeping"
APPEND_URL = (
    "https://sheets.googleapis.com/v4/spreadsheets/{}/values/{}:append"
    "?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
)
TIMEOUT_SECONDS = 30

CONFIRMATION = "recorded"  # "Your response has been recorded."

ENTRY_MAP = {
    "agent": "entry.421540333",  # Agent / Source
    "note": "entry.526880121",  # Item / Note
    "status": "entry.910915240",  # Status (Act | Later | Needs Okay | Done)
    "link": "entry.1391612799",  # Link
}


def format_out_of_scope_finding(issue: str, title: str, problem: str) -> dict:
    """Build a task-shaped ledger row for an out-of-scope finding."""
    return {"issue": issue, "title": title, "problem": problem}


def post_out_of_scope_finding(
    agent: str, issue: str, title: str, problem: str, link: str = ""
) -> int:
    """Post an out-of-scope finding as a task-shaped Agent Ledger row."""
    row = format_out_of_scope_finding(issue, title, problem)
    note = f"[{row['issue']}] {row['title']} / Problem: {row['problem']}"
    return post_entry(agent, note, status="Act", link=link or row["issue"])


def post_claim_row(issue_url: str, run_id: str) -> int:
    """Post an Act claim row keyed by the issue URL (Link column)."""
    return post_entry(
        "S5-Queue", f"claimed by queue run {run_id}", status="Act", link=issue_url
    )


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


def token_file() -> str:
    return os.environ.get("GOOGLE_TOKEN_FILE", DEFAULT_TOKEN_PATH)


def sheet_id() -> str:
    return os.environ.get("AGENT_LEDGER_SHEET_ID", DEFAULT_SHEET_ID)


def access_token(token_path: str) -> str:
    """Mint a fresh access token from the refresh token in an authorized-user file."""
    with open(token_path) as handle:
        info = json.load(handle)
    body = urllib.parse.urlencode(
        {
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "refresh_token": info["refresh_token"],
            "grant_type": "refresh_token",
        }
    ).encode()
    request = urllib.request.Request(
        info.get("token_uri") or DEFAULT_TOKEN_URI, data=body, method="POST"
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        token = json.load(response).get("access_token")
    if not token:
        raise RuntimeError("token refresh returned no access_token")
    return token


def is_intake(note: str, status: str) -> bool:
    return status not in ("Done", "Later") and bool(
        re.match(r"\[issue\](?:\s|$)", note.strip())
    )


def append_entry_direct(
    agent: str,
    note: str,
    status: str = "Act",
    link: str = "",
    sheet: str | None = None,
    token_path: str | None = None,
) -> int:
    """Append one row straight to the Sheet; returns updated cell count."""
    token = access_token(token_path or token_file())
    sheet = sheet or sheet_id()
    title = INTAKE_TAB if is_intake(note, status) else BOOKKEEPING_TAB
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    row = [stamp, "", agent, note, status, link]
    request = urllib.request.Request(
        APPEND_URL.format(
            urllib.parse.quote(sheet, safe=""),
            urllib.parse.quote(f"'{title}'!A:F", safe=""),
        ),
        data=json.dumps({"values": [row]}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        updates = json.load(response).get("updates", {})
    if not updates.get("updatedCells"):
        raise RuntimeError("sheet append reported no updated cells")
    return updates["updatedCells"]


def post_entry(agent: str, note: str, status: str = "Act", link: str = "") -> int:
    if os.path.exists(token_file()):
        append_entry_direct(agent, note, status=status, link=link)
        return 200
    if not is_intake(note, status):
        raise RuntimeError("Agent Ledger Bookkeeping requires GOOGLE_TOKEN_FILE.")
    payload = {
        ENTRY_MAP["agent"]: agent,
        ENTRY_MAP["note"]: note,
        ENTRY_MAP["status"]: status,
        ENTRY_MAP["link"]: link,
    }
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        FORM_RESPONSE_URL,
        data=data,
        method="POST",
        headers={"User-Agent": "Mozilla/5.0 (compatible; AgentLedgerBot/1.0)"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read().decode("utf-8", "replace")
        # A closed or redirected Form can answer 200 without storing the row.
        if resp.status != 200 or CONFIRMATION not in body:
            raise RuntimeError(
                f"ledger form did not confirm the row (HTTP {resp.status})"
            )
        return resp.status


def main() -> None:
    require_container_on_s5()
    if len(sys.argv) < 3:
        print("Usage: ledger_post.py <agent> <note> [status] [link]")
        sys.exit(1)

    agent = sys.argv[1]
    note = sys.argv[2]
    status = sys.argv[3] if len(sys.argv) > 3 else "Act"
    link = sys.argv[4] if len(sys.argv) > 4 else ""

    code = post_entry(agent, note, status, link)
    print(f"Logged entry (HTTP {code}): [{agent}] {note}")


if __name__ == "__main__":
    main()
