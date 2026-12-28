# Google Drive, Docs & Sheets Access (Container Agents)

Agents running inside `remote-terminal-1` have direct programmatic access to Google Docs, Drive (read-only), and Sheets using the pre-authorized Desktop OAuth token at `/srv/remote-server/gdocs-access/token.json` — no MCP server or browser login is required.

> **Secret hygiene:** `token.json`, `.env`, and `client_secret*.json` are gitignored in `gdocs-access/.gitignore`. Never print, log, or commit token values (`refresh_token`, `client_secret`, or exchanged `access_token`).

## How It Works

- **OAuth client:** Desktop (`installed`) OAuth client in Google Cloud project `237690545533` (`gen-lang-client-0299253826`), with Google Docs, Google Drive, and Google Sheets APIs enabled.
- **Token exchange:** Read `client_id`, `client_secret`, and `refresh_token` from `/srv/remote-server/gdocs-access/token.json` and `POST` to `https://oauth2.googleapis.com/token` (`grant_type=refresh_token`) to mint a short-lived Bearer `access_token`.
- **Current scopes on `/srv/remote-server/gdocs-access/token.json`:**
  - `https://www.googleapis.com/auth/documents` — Google Docs read/write (`docs.googleapis.com/v1/documents/{id}`)
  - `https://www.googleapis.com/auth/drive.readonly` — Google Drive search/list/export read-only (`www.googleapis.com/drive/v3/files`). **Cannot** move files to trash or modify Drive metadata (`403 Insufficient Permission` without full `drive` scope).
  - `https://www.googleapis.com/auth/spreadsheets` — Google Sheets read/write (`sheets.googleapis.com/v4/spreadsheets/{id}`).

## Read-only MCP for agy, Pi and Muse

The shared terminal setup registers `google-drive` over local stdio. Inside
`remote-terminal-1`, install the requirements once into the existing
`/srv/remote-server/gdocs-access/.venv` and regenerate the client configs with
`bash scripts/setup-boomtick-mcp.sh`. Start a new client session to pick up
the registration. No new OAuth consent is needed.

The MCP exposes only `drive_read_doc`, `drive_search` and `drive_read_file`.
It uses Drive's read-only scope, refreshes in memory, and never writes back to
the OAuth cache. Docs are returned as paginated text; stored Drive files are
returned as paginated base64 bytes. Other native Workspace types are not
exported. Search accepts a name prefix and returns file metadata and IDs.
The separate `gdocs.py` CLI can still write Docs; no MCP tool can invoke it.

Use this MCP only in trusted sessions: its reads are limited by the existing
account's Drive permissions, not confined to the tracker and `skills.md`.
Share only the excerpt needed for a task with a model.

## Other Ways to Use It Inside `remote-terminal-1`

### 1. CLI helper (`gdocs.py`)

```bash
/srv/remote-server/gdocs-access/.venv/bin/python /srv/remote-server/gdocs-access/gdocs.py read --doc-id <DOC_ID>
/srv/remote-server/gdocs-access/.venv/bin/python /srv/remote-server/gdocs-access/gdocs.py append --doc-id <DOC_ID> $'\n- note'
/srv/remote-server/gdocs-access/.venv/bin/python /srv/remote-server/gdocs-access/gdocs.py export --doc-id <DOC_ID>
```

### 2. Agent Ledger CLI (`/srv/repos/boomtick/scripts/agent_ledger.py`)

The terminal container sets `GOOGLE_TOKEN_FILE`, `AGENT_LEDGER_SHEET_ID` and `AGENT_LEDGER_FORM_URL` for it:

```bash
python3 /srv/repos/boomtick/scripts/agent_ledger.py --help
python3 /srv/repos/boomtick/scripts/agent_ledger.py read --live --status Act
```

### 3. Zero-dependency Python stdlib pattern (works from any repo/worktree)

When invoking from the S5 host via SSH/Docker, pipe Python via stdin (`docker exec -i remote-terminal-1 python3 - <<'PY'`) to avoid shell quote-nesting bugs:

```python
import json, urllib.parse, urllib.request

with open("/srv/remote-server/gdocs-access/token.json") as f:
    tok = json.load(f)

data = urllib.parse.urlencode({
    "client_id": tok["client_id"],
    "client_secret": tok["client_secret"],
    "refresh_token": tok["refresh_token"],
    "grant_type": "refresh_token",
}).encode()
access_token = json.loads(
    urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", data=data)).read()
)["access_token"]

def gapi(url, payload=None, method=None):
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    return json.loads(urllib.request.urlopen(req).read())

# Example: search Drive files (read-only)
q = urllib.parse.quote("trashed = false and mimeType = 'application/vnd.google-apps.document'")
files = gapi(f"https://www.googleapis.com/drive/v3/files?q={q}&fields=files(id,name,modifiedTime)&pageSize=20")

# Example: read Docs content & append safely before the final trailing newline
doc = gapi("https://docs.googleapis.com/v1/documents/<DOC_ID>")
end_idx = doc["body"]["content"][-1]["endIndex"]
gapi(
    "https://docs.googleapis.com/v1/documents/<DOC_ID>:batchUpdate",
    payload={"requests": [{"insertText": {"location": {"index": end_idx - 1}, "text": "\n- Dated note\n"}}]},
    method="POST",
)
```

## Guardrails & Gotchas

- **Docs append newline:** `doc["body"]["content"][-1]["endIndex"] - 1` sits right before the trailing paragraph newline. Start appended bullets with `\n` so they do not concatenate onto the previous line, then re-read the document tail to verify formatting.
- **Agent Ledger Sheet (`Form Responses 1`):** Never manually delete rows via the raw Sheets API while the 15-minute Apps Script trigger (`scanPendingRows`) is active; use the bound Apps Script archive functions (`archiveNonIntakeRows` / `archiveProcessedIntakeRows`) instead.
- **Remote Google Drive MCP vs. local OAuth:** Google's remote Drive MCP server (`https://drivemcp.googleapis.com/mcp/v1`) requires a separate Web-application OAuth client with redirect URI `https://antigravity.google/oauth-callback`, and is separate from this Desktop OAuth flow.

## Re-Authorizing or Expanding Scopes

To re-mint `token.json` (for example, to add full `https://www.googleapis.com/auth/drive` write/trash permissions alongside `documents` and `spreadsheets`):

```bash
cd /srv/remote-server/gdocs-access
source .venv/bin/activate
python gdocs.py auth-url
python gdocs.py auth-code <code-from-localhost-redirect>
```

> Auth uses user OAuth consent (same pattern as `previous_workouts`), not a service account — there is no service-account email to share docs with for documents owned by Ari.
