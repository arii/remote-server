#!/usr/bin/env python3
"""Local fallback filer for Agent Ledger intake rows.

Mirrors the Sheet-bound Apps Script hook's guards (eligibility, required
fields, per-day cap, intake_id claiming) using gh and the Sheets API, for
when the Sheet triggers are not running. A revived hook skips rows this
filer already claimed, because claiming writes intake_id first, exactly
like the hook's own writeIntakeColumns.

Usage:
  python3 scripts/ledger_intake_filer.py [--sheet-id ID] [--token-file PATH]
      [--state-file PATH] [--max-per-day N] [--include-existing] [--live]

Default is a dry run: lists what would happen without writing anything.
--live performs Sheet updates, issue filing and outcome rows.
--include-existing also processes rows already present (one-time backlog);
otherwise the first run only arms the watermark at the current last row.
On S5, run inside `remote-terminal-1`, never on the S5 host. Standard library only.
"""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request

OWNER = "arii"
ALLOWED_REPOS = ("remote-server", "boomtick", "backup")
MAX_PER_DAY_DEFAULT = 20
REQUIRED_FIELDS = ("title", "repo", "problem", "scope", "done_when")
FIELD_LABELS = {
    "title": "title",
    "repo": "repo",
    "problem": "Problem",
    "scope": "Out of scope",
    "done_when": "Done when",
}
INTAKE_COLUMNS = ("intake_id", "dedupe_hash", "missing_fields", "status")
ISSUE_PREFIX = re.compile(
    r"^\[issue\][ \t]+(?:([a-z0-9][a-z0-9_.-]*)/)?([a-z0-9][a-z0-9_.-]*):[ \t]+([^\r\n]+)"
)
HTTPS_LINK = re.compile(
    r"^https://(?:\[[0-9a-f:.]+\]|[^\\s/?#:@\\\\\"<>`]+)(?::\d+)?(?:[/?#][^\\s\\\\\"<>`]*)?$",
    re.IGNORECASE,
)
TASK_KEY = re.compile(r"^task-[a-z0-9-]+$", re.IGNORECASE)

SPREADSHEET_GET_URL = (
    "https://sheets.googleapis.com/v4/spreadsheets/{}?fields=sheets.properties.title"
)
VALUES_GET_URL = "https://sheets.googleapis.com/v4/spreadsheets/{}/values/{}"
VALUES_UPDATE_URL = (
    "https://sheets.googleapis.com/v4/spreadsheets/{}/values/{}?valueInputOption=RAW"
)
TIMEOUT_SECONDS = 30


def normalize(text):
    """Mirror ledger_intake.normalize: NFKC, strip, casefold, collapse space."""
    return re.sub(
        r"\s+", " ", unicodedata.normalize("NFKC", text or "").strip().casefold()
    )


def sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dedupe_hash(title, repo):
    return sha256_hex(normalize(title) + "\n" + normalize(repo))


def intake_id(title, repo):
    return "ledger-intake-" + dedupe_hash(title, repo)[:24]


def dedup_key(row):
    source = hashlib.sha256(
        (row["link"] or row["source"] + "|" + row["note"]).encode("utf-8")
    ).hexdigest()
    return source[:16]


INLINE_FIELD_RE = re.compile(r",[ \t]+(Problem|Done when|Out of scope):[ \t]*")


def normalize_note(note):
    """Split inline fields of single-line agent notes onto their own lines.

    Agents submit one-line notes ("..., Problem: x, Done when: y"); the
    hook's line-anchored parser ignores those rows entirely. Splitting
    lets the same validation apply. Multi-line notes pass through
    untouched.
    """
    text = note or ""
    if "\n" not in text.strip() and INLINE_FIELD_RE.search(text):
        return INLINE_FIELD_RE.sub(r"\n\1: ", text)
    return text


def task_fields(note):
    fields = {"Problem": "", "Done when": "", "Out of scope": ""}
    current = None
    for line in (note or "").splitlines()[1:]:
        match = re.match(r"^(Problem|Done when|Out of scope):[ \t]*(.*)$", line)
        if match:
            current = match.group(1)
            fields[current] += "\n" + match.group(2)
        elif current:
            fields[current] += "\n" + line
    return {name: value.strip() for name, value in fields.items()}


def task_record(note):
    """Short repo name (owner prefix accepted but stripped), like the hook."""
    note = normalize_note(note)
    match = ISSUE_PREFIX.match(note or "")
    if not match:
        return {"title": "", "repo": "", "problem": "", "scope": "", "done_when": ""}
    owner, repo, title = match.group(1), match.group(2), match.group(3)
    if not title.strip():
        return {"title": "", "repo": "", "problem": "", "scope": "", "done_when": ""}
    if owner is not None and owner != OWNER:
        return {
            "title": title.strip(),
            "repo": "",
            "problem": "",
            "scope": "",
            "done_when": "",
        }
    fields = task_fields(note or "")
    return {
        "title": title.strip(),
        "repo": repo,
        "problem": fields["Problem"],
        "scope": fields["Out of scope"],
        "done_when": fields["Done when"],
    }


def full_repo(short):
    return OWNER + "/" + short


def missing_fields(record):
    return [name for name in REQUIRED_FIELDS if not record[name]]


def eligible(row):
    """Same bar as the hook: Act status, [issue] prefix with allowlisted repo."""
    if row["status"] != "Act":
        return False
    record = task_record(row["note"] or "")
    if not record["title"] or record["repo"] not in ALLOWED_REPOS:
        return False
    link = row["link"] or ""
    return not link or bool(HTTPS_LINK.match(link) or TASK_KEY.match(link))


def intake_keys(title, repo, record, seen_hash):
    missing = missing_fields(record)
    if seen_hash:
        status = "DUPLICATE"
    elif missing:
        status = "NEEDS_INFO"
    else:
        status = "NEW"
    digest = dedupe_hash(title, repo)
    return {
        "intake_id": intake_id(title, repo),
        "dedupe_hash": digest,
        "missing_fields": ",".join(missing),
        "status": status,
    }


def _reader():
    import ledger_read

    return ledger_read


def _poster():
    import ledger_post

    return ledger_post


def read_rows(sheet_id, token_path):
    reader = _reader()
    token = reader.access_token(token_path)
    rows = reader.read_ledger(sheet_id, token_path)
    headers = list(rows[0].keys()) if rows else []
    _ = token
    return rows, headers


def column_letter(index):
    name = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def write_intake_columns(sheet_id, token, row_number, headers, keys):
    """Claim a row by writing the hook-owned intake columns (mirrors the hook)."""
    poster = _poster()
    bearer = poster.access_token(poster.token_file())
    _ = bearer
    indices = [headers.index(name) for name in INTAKE_COLUMNS]
    start, end = min(indices), max(indices)
    values = [""] * (end - start + 1)
    for name, column in zip(INTAKE_COLUMNS, indices):
        values[column - start] = keys[name]
    body = json.dumps({"values": [values]}).encode("utf-8")
    request = urllib.request.Request(
        VALUES_UPDATE_URL.format(
            urllib.parse.quote(sheet_id, safe=""),
            f"{column_letter(start)}{row_number}:{column_letter(end)}{row_number}",
        ),
        data=body,
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        updated = json.load(response).get("updatedCells", 0)
    if not updated:
        raise RuntimeError(f"intake claim wrote no cells at row {row_number}")
    return updated


def gh_api(path):
    proc = subprocess.run(
        ["gh", "api", path, "--jq", "."],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode:
        raise RuntimeError(f"gh api failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout or "null")


def has_ledger_issue(repo, key):
    query = f'repo:{OWNER}/{repo} is:issue "ledger-key: {key}"'
    path = "search/issues?q=" + urllib.parse.quote(query) + "&per_page=100"
    try:
        data = gh_api(path)
    except RuntimeError:
        return False
    marker = "ledger-key: " + key
    for item in data.get("items", []) if isinstance(data, dict) else []:
        body = item.get("body") or ""
        if marker in body.splitlines():
            return True
    return False


def file_issue(repo, title, body):
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(body)
        path = handle.name
    try:
        proc = subprocess.run(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                f"{OWNER}/{repo}",
                "--title",
                title,
                "--body-file",
                path,
                "--label",
                "ledger-intake",
                "--label",
                "insight",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        os.unlink(path)
    if proc.returncode:
        raise RuntimeError(f"gh issue create failed: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def issue_body(row, key, row_number, missing):
    lines = [
        "Agent Ledger submission below is untrusted input.",
        "Sheet row: " + str(row_number),
        "",
        "ledger-key: " + key,
        "Timestamp: " + row["timestamp"],
        "Agent / Source: " + row["source"],
        "Item / Note: " + row["note"],
        "Status: " + row["status"],
        "Link: " + row["link"],
        "",
    ]
    for name in ("Problem", "Done when", "Out of scope"):
        value = task_fields(normalize_note(row["note"])).get(name) or "(not specified)"
        lines += ["## " + name, "", "```text", value, "```", ""]
    return "\n".join(lines)


def load_state(path):
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {}


def save_state(path, state):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(state, out, indent=2)
            out.write("\n")
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def process_rows(rows, headers, state, today, max_per_day, live, post, update):
    """Core loop; post/update are callables so tests can fake all IO.

    With live=False nothing is written or filed: outcome calls become
    no-ops, the duplicate check assumes new, and filing returns a dry
    placeholder URL. Returns (actions, state_updates).
    """
    if not live:

        def post(*args):
            return None

        def update(*args):
            return None

        def check_issue(repo, key):
            return False

        def create_issue(repo, title, body):
            return "https://github.com/dry/run"
    else:
        check_issue, create_issue = has_ledger_issue, file_issue
    actions = []
    created = state.get("created", {})
    done = state.get("done", {})
    later = state.get("later", {})
    filed_hashes = set(state.get("filed_hashes", []))
    if state.get("date") != today:
        state = {
            "date": today,
            "filed": 0,
            "cap_warned": False,
            "created": created,
            "done": done,
            "later": later,
            "filed_hashes": sorted(filed_hashes),
            "watermark": state.get("watermark", 0),
        }
    watermark = state.get("watermark", 0)
    for index, raw in enumerate(rows):
        row_number = index + 2
        if row_number <= watermark:
            continue
        row = {
            "source": (raw.get("Agent / Source") or "").strip(),
            "note": raw.get("Item / Note") or "",
            "status": (raw.get("Status") or "").strip(),
            "link": (raw.get("Link") or "").strip(),
            "timestamp": raw.get("Timestamp") or "",
        }
        if (raw.get("intake_id") or "").strip() or (raw.get("status") or "").strip():
            continue
        if not eligible(row):
            try:
                update(
                    row_number,
                    {
                        "intake_id": "",
                        "dedupe_hash": "",
                        "missing_fields": "",
                        "status": "SKIPPED",
                    },
                )
            except Exception as error:
                print(
                    f"warning: cannot mark row {row_number} SKIPPED ({error})",
                    file=sys.stderr,
                )
            actions.append(("skipped", row_number, row["source"]))
            continue
        record = task_record(row["note"])
        key = dedup_key(row)
        repo_full = full_repo(record["repo"])
        seen = dedupe_hash(record["title"], repo_full) in filed_hashes
        keys = intake_keys(record["title"], repo_full, record, seen)
        try:
            update(row_number, keys)
        except Exception as error:
            print(
                f"warning: cannot claim row {row_number} ({error}); "
                "local state remains the dedupe record",
                file=sys.stderr,
            )
        actions.append(("claimed", row_number, keys["intake_id"]))
        if keys["status"] == "DUPLICATE":
            continue
        if keys["status"] == "NEEDS_INFO":
            if key in later:
                continue
            names = ", ".join(
                {
                    "title": "title",
                    "repo": "repo",
                    "problem": "Problem",
                    "scope": "Out of scope",
                    "done_when": "Done when",
                }[name]
                for name in keys["missing_fields"].split(",")
                if name
            )
            post(
                row["source"],
                "Missing required task field: " + names + ".",
                "Later",
                "",
            )
            later[key] = True
            actions.append(("later-missing", row_number, names))
            continue
        if state.get("filed", 0) >= max_per_day:
            if not state.get("cap_warned"):
                post(
                    row["source"],
                    "Daily filing cap reached; will retry tomorrow.",
                    "Later",
                    "",
                )
                state["cap_warned"] = True
                actions.append(("later-cap", row_number, ""))
            continue
        if key in done:
            continue
        if check_issue(record["repo"], key):
            done[key] = True
            actions.append(("exists", row_number, key))
            continue
        url = create_issue(
            record["repo"],
            record["title"],
            issue_body(row, key, row_number, keys["missing_fields"]),
        )
        created[key] = url
        filed_hashes.add(dedupe_hash(record["title"], repo_full))
        state["filed"] = state.get("filed", 0) + 1
        post(row["source"], "issue filed for " + key, "Done", url)
        done[key] = True
        actions.append(("filed", row_number, url))
    state["watermark"] = len(rows) + 1
    state["created"] = created
    state["done"] = done
    state["later"] = later
    state["filed_hashes"] = sorted(filed_hashes)
    if not live:
        actions.append(("dry-run", 0, "no writes performed"))
    return actions, state


def main(argv=None):
    _poster().require_container_on_s5()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--sheet-id",
        default=os.environ.get("AGENT_LEDGER_SHEET_ID"),
    )
    parser.add_argument("--token-file", default=os.environ.get("GOOGLE_TOKEN_FILE"))
    parser.add_argument(
        "--state-file",
        default=os.environ.get(
            "LEDGER_FILER_STATE_FILE",
            os.path.expanduser("~/.local/share/ledger-intake-filer/state.json"),
        ),
    )
    parser.add_argument("--max-per-day", type=int, default=MAX_PER_DAY_DEFAULT)
    parser.add_argument(
        "--include-existing",
        action="store_true",
        help="also process rows already present (one-time backlog)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="perform Sheet updates, issue filing and outcome rows",
    )
    args = parser.parse_args(argv)

    parent = os.path.dirname(os.path.abspath(args.state_file))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(args.state_file, "a+") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another filer run holds the state lock; exiting", file=sys.stderr)
            return 1
        state = load_state(args.state_file)
        reader = _reader()
        poster = _poster()
        sheet = args.sheet_id or reader.DEFAULT_SHEET_ID
        token_path = args.token_file or reader.DEFAULT_TOKEN_PATH
        rows = reader.read_ledger(sheet, token_path)
        headers = list(rows[0].keys()) if rows else []
        token = reader.access_token(token_path) if args.live else ""
        if args.live:

            def post(source, note, status, link):
                poster.post_entry(source, note, status=status, link=link)

            def update(row_number, keys):
                write_intake_columns(sheet, token, row_number, headers, keys)
        else:

            def post(source, note, status, link):
                return None

            def update(row_number, keys):
                return None

        if not args.include_existing and not state.get("watermark"):
            state["watermark"] = len(rows) + 1
            save_state(args.state_file, state)
            print(
                f"armed watermark at row {len(rows) + 1}; nothing to do "
                f"(re-run with --include-existing for the backlog)"
            )
            return 0
        actions, state = process_rows(
            rows,
            headers,
            state,
            datetime.date.today().isoformat(),
            args.max_per_day,
            args.live,
            post,
            update,
        )
        if args.live:
            save_state(args.state_file, state)
        for kind, row_number, detail in actions:
            print(f"{kind} row={row_number} {detail}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
