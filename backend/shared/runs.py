"""Run listing + detail reader over ledger.jsonl + traces/ (deep-agent/).

Backend-agnostic read API behind the /api/agents* redirect: list agent
runs newest-first with stable ids, fetch one run with its trace events,
resolve a loose ref (run id, path, stem, thread) to a trace file.
No Pi data, no backwards compat. Stdlib-only (system-python tests).

Ids are `run-<ledger-line-number>`; the ledger is append-only so ids
are stable. Corrupt lines are skipped, never fatal.

Reader CLI: `python3 -m backend.shared.runs [n|ref]`
  no arg  -> last 10 ledger runs, compact, newest first.
  integer -> last n ledger runs.
  other   -> resolve one run id / path / stem / thread and print
             its trace path.
"""

import fcntl
import json
import math
import os
import re
import sys
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from backend.shared import cli
from backend.shared import ledger
from backend.shared import pricing

TRACES = os.path.join(ledger.state_dir(), "traces")
RUN_RE = re.compile(r"^run-(\d+)$")

# search_turns caps: at most this many hit lines, each this long, and
# past this file size only the tail is scanned (live ledger is ~85KB,
# so the guard only bites on pathological growth).
SEARCH_MAX_ROWS = 5
SEARCH_LINE_CHARS = 400
SEARCH_MAX_BYTES = 1024 * 1024
SEARCH_USAGE = (
    'usage: search_turns(query, kind="", limit=5) — keyword recall '
    "over past agent turns, newest first; "
    'e.g. search_turns("triage verdict")'
)


def _read_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readlines()
    except OSError:
        return []


def _is_deleted(row):
    """Tombstoned rows stay in place so positional run-N ids stay stable."""
    return isinstance(row, dict) and row.get("deleted") is True


def _row_cost(row):
    """(cost_usd | None, metered) for one ledger row, live or
    tombstoned. Recorded quote wins; otherwise derive at the
    current card (display estimate, the row is untouched)."""
    cost_usd = row.get("cost_usd")
    metered = row.get("metered")
    if row.get("cost_basis") == "upper_bound":
        bound = row.get("cost_upper_bound_usd")
        if type(bound) not in (int, float) or not math.isfinite(bound) or bound < 0:
            return None, True
        previous = (
            cost_usd
            if type(cost_usd) in (int, float)
            and math.isfinite(cost_usd)
            and cost_usd >= 0
            else 0
        )
        return max(bound, previous), True
    if isinstance(cost_usd, (int, float)) and isinstance(metered, bool):
        return cost_usd, metered
    model, provider = row.get("model"), row.get("provider")
    usage = row.get("usage") or {}
    quote = pricing.quote(model, usage, provider=provider)
    label = f"{provider}:{model}" if provider else model
    if (
        quote[1]
        and not any(pricing._tokens(usage))
        and pricing.rate_for(label) != (0.0, 0.0)
    ):
        return None, True
    return quote


def _row_provider(model):
    """Provider slot for one ledger row, or None when unknown.

    Ledger model labels read `{provider}:{model}` and the router
    emits registered provider prefixes, so only those count: a
    bare `qwen3:8b` keeps its colon without minting a bogus
    provider. Never raises."""
    if isinstance(model, str):
        for prefix in (provider + ":" for provider in pricing.PROVIDERS):
            if model.startswith(prefix):
                return prefix[:-1]
    return None


def _row_latency(row):
    """Turn latency in seconds, or None when unrecorded.

    ledger.record stores -1 when the clock math fails, and old
    rows predate duration tracking entirely; both render as
    unknown, never as a bogus negative or zero. Never raises."""
    value = row.get("duration_s")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return value
    return None


# First prompt line for run titles (#960): rows without a final
# preview fall back to the user's words, not the bare run id.
def _prompt_first_line(extra):
    if not isinstance(extra, dict):
        return ""
    prompt = extra.get("prompt")
    if not isinstance(prompt, str):
        return ""
    first = prompt.split("\n", 1)[0].strip()
    return first[:119] + "…" if len(first) > 120 else first


LOG_TAIL_LINES = 20
# First matching category wins. Match words, not fragments such as
# "claimant", "pushup" or "digital" in unrelated agent errors.
_FAILURE_CLASSES = (
    (
        "claim_conflict",
        r"\b(?:claim(?:ed)?(?:\s+\w+){0,3}\s+conflict|claim conflict|already running|conflict with)\b",
    ),
    ("timeout", r"\b(?:timeout|timed out|deadline)\b"),
    ("git_pr_error", r"\b(?:git|push|pull request|gh pr|merge|branch)\b"),
    ("tests", r"\b(?:tests?|verify|verification|lint|assert(?:ion)?)\b"),
)


def _recorded_exit_code(extra):
    code = extra.get("exit_code")
    if isinstance(code, str) and re.fullmatch(r"[+-]?\d{1,4}", code.strip()):
        return int(code)
    return code if type(code) is int else None


def _failure_class(extra):
    """Use recorded flags/codes first, then bounded error keywords."""
    explicit = extra.get("failure_class")
    if explicit in (
        "tests",
        "agent_error",
        "timeout",
        "git_pr_error",
        "claim_conflict",
    ):
        return explicit
    code = _recorded_exit_code(extra)
    if extra.get("claim_conflict") is True or type(code) is int and code == 75:
        return "claim_conflict"
    if (
        extra.get("timed_out") is True
        or extra.get("timeout") is True
        or type(code) is int
        and code == 124
    ):
        return "timeout"
    text = str(extra.get("error") or extra.get("reason") or "").lower()
    for name, pattern in _FAILURE_CLASSES:
        if re.search(pattern, text):
            return name
    return "agent_error"


_CREDENTIAL_KEY = re.compile(
    r"^(?:password|passwd|token|access[_-]?token|refresh[_-]?token|secret|api[-_]?key|auth(?:orization)?|cookies?|session|signature)$",
    re.IGNORECASE,
)
_URL = re.compile(r"https?://[^\s<>\"']+")
_CREDENTIAL_VALUE = re.compile(
    r"(\b(?:password|passwd|token|secret|api[-_]?key|authorization|cookie)"
    r"\s*[:=]\s*)(?:Bearer\s+)?([^\s,;&]+)",
    re.IGNORECASE,
)


def _safe_log_line(line):
    """Hide structured credentials and labelled/URL credentials in previews.

    This is a display boundary, not a rewrite of the original trace. Arbitrary
    unlabelled secrets cannot be inferred from text.
    """

    def clean_url(match):
        try:
            url = urlsplit(match.group())
            query = [
                (k, "[redacted]" if _CREDENTIAL_KEY.search(k) else v)
                for k, v in parse_qsl(url.query, keep_blank_values=True)
            ]
            return urlunsplit(
                (
                    url.scheme,
                    url.netloc.rsplit("@", 1)[-1],
                    url.path,
                    urlencode(query),
                    "" if _CREDENTIAL_KEY.search(url.fragment) else url.fragment,
                )
            )
        except ValueError:
            return "[redacted]"

    def clean(value):
        if isinstance(value, dict):
            return {
                k: "[redacted]" if _CREDENTIAL_KEY.search(k) else clean(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            try:
                nested = json.loads(value)
            except (json.JSONDecodeError, ValueError):
                nested = None
            if isinstance(nested, (dict, list)):
                return json.dumps(clean(nested), ensure_ascii=False)
            value = _URL.sub(clean_url, value)
            value = re.sub(
                r"\bBearer\s+[^\s,;]+", "Bearer [redacted]", value, flags=re.IGNORECASE
            )
            return _CREDENTIAL_VALUE.sub(lambda m: m[1] + "[redacted]", value)
        return value

    try:
        value = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return clean(line)
    return json.dumps(clean(value), ensure_ascii=False)


def _log_tail(extra):
    """Last LOG_TAIL_LINES lines of the run's own trace file (whole file
    when shorter). Only files under traces/ are read."""
    path = extra.get("trace")
    if not isinstance(path, str) or not path:
        return ""
    full = os.path.realpath(path)
    if not full.startswith(os.path.realpath(TRACES) + os.sep):
        return ""
    lines = [ln.rstrip("\n") for ln in _read_lines(full)]
    return "\n".join(_safe_log_line(line) for line in lines[-LOG_TAIL_LINES:])


def _run_links(extra):
    """Branch/PR links recorded on the row, as {"branch", "pr"} URLs
    (None where the row has no such data)."""
    repo = extra.get("repo")
    branch = extra.get("branch")
    pr = extra.get("pr_url") or extra.get("pr")
    base = "https://github.com/%s" % repo if isinstance(repo, str) and repo else ""
    branch_url = None
    if base and isinstance(branch, str) and branch:
        branch_url = "%s/tree/%s" % (base, branch)
    pr_url = None
    if isinstance(pr, str) and pr.startswith("https://"):
        pr_url = pr
    elif base and isinstance(pr, int) and not isinstance(pr, bool):
        pr_url = "%s/pull/%d" % (base, pr)
    return {"branch": branch_url, "pr": pr_url}


def _entry_summary(index, row):
    extra = row.get("extra") or {}
    usage = row.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    cost_usd, metered = _row_cost(row)
    repo = extra.get("repo") if isinstance(extra, dict) else None
    exit_code = _recorded_exit_code(extra)
    if exit_code is None:
        exit_code = _recorded_exit_code(row)
        if exit_code is not None:
            extra = {**extra, "exit_code": exit_code}
    ok = exit_code == 0 if exit_code is not None else "error" not in extra
    return {
        "id": f"run-{index}",
        "script": row.get("script") or "?",
        "model": row.get("model") or "?",
        "provider": _row_provider(row.get("model")),
        "thread": row.get("thread_id") or "?",
        "repo": repo if isinstance(repo, str) and repo else None,
        "started_ts": row.get("ts", 0),
        "duration_s": _row_latency(row),
        "ok": ok,
        "failure_class": None if ok else _failure_class(extra),
        "log_tail": "" if ok else _log_tail(extra),
        "links": _run_links(extra),
        "tools": [c.get("name", "?") for c in row.get("tool_calls", []) or []],
        "tokens": usage.get("total_tokens", 0) or 0,
        "preview": (row.get("final_preview", "") or "")[:200],
        "prompt_first_line": _prompt_first_line(extra),
        "has_prompt": isinstance(extra.get("prompt"), str)
        and bool(extra.get("prompt")),
        "cost_usd": cost_usd,
        # The usage never arrived, so cost_usd is the most the call
        # could have cost and not what it did cost.
        "cost_is_upper_bound": row.get("cost_basis") == "upper_bound",
        # The route that answered, from the reply itself: a run asked
        # of "twt:default" was served by a model the gateway picked.
        "served": [s for s in usage.get("served") or [] if isinstance(s, str)][:4],
        "metered": metered,
    }


RECEIPT_SCRIPT = "twt_receipts.py"


def list_runs(limit=50, ledger_path=None):
    """Newest-first run summaries (at most `limit`). Never raises."""
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 50
    rows = []
    for index, line in enumerate(_read_lines(ledger_path or ledger.current_path())):
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        # Webhook and restart rows can share the file; they are not runs.
        # Neither are the rows twt_receipts.py writes for LLM calls whose
        # reply never arrived: they record spend, and listing them filled
        # History with thousands of "FAILED" runs nobody started. A row
        # with no script is a spend record too (a direct provider call
        # copied from an audit file), and History showed it as "?".
        if (
            isinstance(row, dict)
            and row.get("kind", "deep-agent-run") == "deep-agent-run"
            and row.get("script")
            and row.get("script") != RECEIPT_SCRIPT
            and not _is_deleted(row)
        ):
            rows.append(_entry_summary(index, row))
    rows.reverse()
    return rows[:limit]


def _read_recent_lines(path, max_bytes):
    """Ledger lines, newest-file tail only past max_bytes.

    Returns (lines, tail_only). Missing/unreadable file -> ([], False).
    The first tail chunk line is dropped (a partial row fragment).
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], False
    if size <= max_bytes:
        return _read_lines(path), False
    try:
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            chunk = f.read()
    except OSError:
        return [], False
    text = chunk.decode("utf-8", errors="replace")
    return text.splitlines(keepends=True)[1:], True


def _match_words(query):
    return str(query or "").lower().split()


def _row_haystack(row):
    """Lowercased searchable text: script/model/thread/final/prompt/tools.

    Tool names join the haystack so a later turn can recall what it
    *did* ("what did we click on linkedin"), not just what it said:
    browser errands narrate into the final answer, but the act names
    survive even terse ones.
    """
    extra = row.get("extra") or {}
    if not isinstance(extra, dict):
        extra = {}
    tool_names = " ".join(
        str(c.get("name", ""))
        for c in (row.get("tool_calls") or [])[:20]
        if isinstance(c, dict)
    )
    parts = [
        row.get("script"),
        row.get("model"),
        row.get("thread_id"),
        row.get("final_preview"),
        extra.get("prompt") if isinstance(extra.get("prompt"), str) else "",
        tool_names,
    ]
    return " ".join(str(p or "") for p in parts).lower()


def _hit_line(index, row):
    """One compact hit line, capped at SEARCH_LINE_CHARS."""
    try:
        stamp = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(float(row.get("ts", 0))))
    except (TypeError, ValueError, OverflowError):
        stamp = "?"
    cost = row.get("cost_usd")
    cost_txt = ("$%.6g" % cost) if isinstance(cost, (int, float)) else "?"
    preview = str(row.get("final_preview", "") or "")
    if not preview.strip():
        tools = [
            c.get("name", "?")
            for c in row.get("tool_calls", []) or []
            if isinstance(c, dict)
        ]
        preview = "tools=%s" % ",".join(tools) if tools else "(no output)"
    line = "%s run-%d %s %s thread=%s dur=%ss cost=%s :: %s" % (
        stamp,
        index,
        row.get("script", "?"),
        row.get("model", "?"),
        row.get("thread_id", "?"),
        row.get("duration_s", "?"),
        cost_txt,
        preview,
    )
    if len(line) > SEARCH_LINE_CHARS:
        line = line[: SEARCH_LINE_CHARS - 1] + "…"
    return " ".join(line.split())


def search_turns(query, kind="", limit=5, ledger_path=None):
    """Keyword grep over past ledger rows. Never raises; returns text.

    Case-insensitive AND-of-words match over each row's script,
    model, thread, final preview, stored prompt, and tool names;
    kind-filtered when given; newest first; capped lines. Empty
    query returns usage text, missing/empty ledger and no-match
    return graceful one-liners. Reads the EVAL_LEDGER-aware resolved
    path.
    """
    try:
        words = _match_words(query)
        if not words:
            return SEARCH_USAGE
        try:
            want = max(1, min(int(limit), SEARCH_MAX_ROWS))
        except (TypeError, ValueError):
            want = SEARCH_MAX_ROWS
        kind = str(kind or "").strip().lower()
        path = ledger_path or ledger.current_path()
        lines, tail_only = _read_recent_lines(path, SEARCH_MAX_BYTES)
        hits = []
        for index in range(len(lines) - 1, -1, -1):
            if len(hits) >= want:
                break
            try:
                row = json.loads(lines[index])
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(row, dict) or _is_deleted(row):
                continue
            if kind and str(row.get("kind", "")).lower() != kind:
                continue
            if all(w in _row_haystack(row) for w in words):
                hits.append(_hit_line(index, row))
        if not hits:
            if not lines:
                return "no past turns recorded yet"
            return "no past turns match %r%s" % (
                str(query)[:100],
                " (kind=%s)" % kind if kind else "",
            )
        head = "past turns, newest first" + (
            " (recent tail only: ledger exceeds 1MB)" if tail_only else ""
        )
        return head + ":\n" + "\n".join(hits)
    except Exception as exc:  # noqa: BLE001 - recall must never break a turn
        return "past-turn search unavailable: %s" % exc


def get_run(run_id, ledger_path=None):
    """Full run entry plus trace events, or None. Never raises."""
    match = RUN_RE.match(run_id or "")
    if not match:
        return None
    lines = _read_lines(ledger_path or ledger.current_path())
    index = int(match.group(1))
    if index >= len(lines):
        return None
    try:
        row = json.loads(lines[index])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(row, dict) or _is_deleted(row):
        return None
    trace = []
    tpath = (row.get("extra") or {}).get("trace") or ""
    # Only serve traces from our own traces/ dir (no path escape).
    full = os.path.realpath(tpath) if tpath else ""
    if full.startswith(os.path.realpath(TRACES) + os.sep):
        for line in _read_lines(full):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(event, dict):
                trace.append(event)
    return {"id": f"run-{index}", "entry": row, "trace": trace}


def delete_run(run_id, ledger_path=None):
    """Tombstone one ledger row. True when a live row was deleted."""
    match = RUN_RE.match(run_id or "")
    if not match:
        return False
    return (
        _tombstone_lines({int(match.group(1))}, ledger_path or ledger.current_path())
        == 1
    )


def clear_finished_runs(ledger_path=None):
    """Tombstone every live ledger row (all ledger rows are finished
    turns; in-flight runs live only in traces/). Returns the count."""
    try:
        with open(ledger_path or ledger.current_path(), encoding="utf-8") as f:
            total = len(f.readlines())
    except OSError:
        return 0
    return _tombstone_lines(set(range(total)), ledger_path or ledger.current_path())


def _tombstone_lines(indexes, path):
    try:
        with ledger.locked(path):
            return _tombstone_locked(indexes, path)
    except OSError:
        return 0


def _tombstone_locked(indexes, path):
    """Replace indexed lines with tombstones under an exclusive lock.

    The lock matches ledger.record's, so a concurrent turn append
    cannot interleave with the rewrite. Returns tombstoned count.
    """
    try:
        f = open(path, "r+", encoding="utf-8")
    except OSError:
        return 0
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            lines = f.readlines()
            tombstoned = 0
            for i in sorted(indexes):
                if i >= len(lines):
                    continue
                try:
                    row = json.loads(lines[i])
                except (json.JSONDecodeError, ValueError):
                    continue
                if _is_deleted(row):
                    continue
                # Spend is spend: the tombstone keeps cost evidence
                # so deletes hide runs without erasing the meter.
                tomb = {"deleted": True, "ts": time.time()}
                for key in (
                    "model",
                    "provider",
                    "usage",
                    "cost_usd",
                    "metered",
                    "cost_basis",
                    "cost_upper_bound_usd",
                ):
                    if key in row:
                        tomb[key] = row[key]
                extra = row.get("extra") if isinstance(row, dict) else None
                if isinstance(extra, dict):
                    markers = {
                        key: extra[key]
                        for key in ("llm_call", "twt_receipt_reconciled")
                        if key in extra
                    }
                    if markers:
                        tomb["extra"] = markers
                lines[i] = json.dumps(tomb) + "\n"
                tombstoned += 1
            f.seek(0)
            f.writelines(lines)
            f.truncate()
            return tombstoned
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _explicit_zero_usage(row):
    """True only with an explicit all-zero token usage record.

    A missing or partial usage dict is no evidence of zero spend
    (crash, streaming failure): those rows stay fail-closed. Never
    raises.
    """
    try:
        usage = row.get("usage")
        if not isinstance(usage, dict):
            return False
        triple = ("input_tokens", "output_tokens", "total_tokens")
        if any(key not in usage for key in triple):
            return False
        return all(int(usage[key] or 0) == 0 for key in triple)
    except (TypeError, ValueError, AttributeError):
        return False


def _needs_1121_note_fix(row):
    """True for rows stamped by the first backfill revision.

    That revision asserted provider "ollama" as fact; the evidence
    only supports zero tokens, which costs zero on any backend.
    These rows get the corrected note and lose the provider stamp.
    Never raises.
    """
    try:
        if not isinstance(row, dict) or _is_deleted(row):
            return False
        extra = row.get("extra")
        return (
            isinstance(extra, dict)
            and isinstance(extra.get("backfill"), str)
            and extra["backfill"].startswith("1121:")
            and "regardless of backend" not in extra["backfill"]
        )
    except (TypeError, ValueError, AttributeError):
        return False


def _needs_1121_backfill(row):
    """True for the poisoned rows behind issue #1121.

    Narrow by construction: live rows with no provider on the
    entry or derivable from the model label, a `test-`-prefixed
    harness thread (or `pipeline-` eval run), an explicit all-zero
    token usage record, filed metered with no rate. Real spend,
    rated rows, partial or missing usage, and rows with any provider
    evidence are never touched — those stay fail-closed. Never raises.
    """
    try:
        if not isinstance(row, dict) or _is_deleted(row):
            return False
        if row.get("provider") or ledger._model_provider(row.get("model")):
            return False
        tid = str(row.get("thread_id") or "")
        if not (ledger._is_test_thread(tid) or tid.startswith("pipeline-")):
            return False
        if not _explicit_zero_usage(row):
            return False
        return row.get("metered") is True and row.get("cost_usd") is None
    except (TypeError, ValueError, AttributeError):
        return False


def backfill_test_providers(ledger_path=None, dry_run=False):
    try:
        with ledger.locked(ledger_path or ledger.current_path()):
            return _backfill_test_providers_locked(ledger_path, dry_run)
    except OSError as exc:
        print(f"backfill: cannot lock ledger ({exc})", file=sys.stderr)
        return {"matched": [], "rewritten": 0}


def _backfill_test_providers_locked(ledger_path=None, dry_run=False):
    """Principled backfill for the #1121 poisoned rows.

    Rewrites only _needs_1121_backfill rows plus _needs_1121_note_fix
    rows from the first revision. Zero tokens cost zero on every
    backend (rates are per-token), so no provider is stamped — the
    rows file metered False, cost 0.0, with an audit note. The
    rewrite is atomic (locked read, tmp file, os.replace, the
    _persist_locked pattern), so a concurrent turn append and an
    ENOSPC mid-write can never leave a half-written ledger: on
    failure the original is untouched and the error goes to
    stderr. Returns {"matched": [indexes], "rewritten": n}. Dry
    run changes nothing. Never raises.
    """
    path = ledger_path or ledger.current_path()
    try:
        f = open(path, encoding="utf-8")
    except OSError as exc:
        print(f"backfill: cannot open {path} ({exc})", file=sys.stderr)
        return {"matched": [], "rewritten": 0}
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            lines = f.readlines()
        except OSError as exc:
            print(f"backfill: cannot read {path} ({exc})", file=sys.stderr)
            return {"matched": [], "rewritten": 0}
        finally:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    matched = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if _needs_1121_backfill(row) or _needs_1121_note_fix(row):
            matched.append(i)
    if not matched or dry_run:
        return {"matched": matched, "rewritten": 0}
    for i in matched:
        row = json.loads(lines[i])
        row["metered"] = False
        row["cost_usd"] = 0.0
        row.pop("provider", None)
        extra = row.get("extra")
        if not isinstance(extra, dict):
            extra = {}
            row["extra"] = extra
        extra["backfill"] = (
            "1121: test-harness row, zero tokens — "
            "cost 0 regardless of backend; provider "
            "not recorded by the pre-1121 writer"
        )
        lines[i] = json.dumps(row) + "\n"
    tmp = path + ".backfill.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as out:
            out.writelines(lines)
        os.replace(tmp, path)
        return {"matched": matched, "rewritten": len(matched)}
    except OSError as exc:
        print(
            f"backfill: cannot write {path} ({exc}); original untouched",
            file=sys.stderr,
        )
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return {"matched": matched, "rewritten": 0}


def total_metered_spend(ledger_path=None):
    """Lifetime metered spend over the whole ledger (uncapped scan).

    Returns {"spent": float, "unknown": int}: priced metered rows
    sum into spent; metered rows without a rate count as unknown.
    Tombstoned rows count — deletes hide runs, not spend — except
    bare delete markers with no model, usage, or cost evidence,
    which meter nothing (#968). The spend-cap gate and the budget
    endpoint share this. Never raises.
    """
    spent = 0.0
    unknown = 0
    scoped = ledger_path is None and bool(ledger.queue_owner())
    path = ledger_path or ledger.current_path()
    if scoped:
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.readlines()
        except FileNotFoundError:
            lines = []
    else:
        lines = _read_lines(path)
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            if scoped:
                raise
            continue
        if not isinstance(row, dict):
            if scoped:
                raise ValueError("expected a JSON object in the shared run ledger")
            continue
        if scoped and not ledger.owns_row(row):
            continue
        if (
            row.get("deleted")
            and "cost_usd" not in row
            and "model" not in row
            and "usage" not in row
        ):
            continue
        try:
            cost_usd, metered = _row_cost(row)
        except Exception:
            if scoped:
                raise
            continue
        if not metered:
            continue
        if cost_usd is None:
            unknown += 1
        else:
            spent += cost_usd
    return {"spent": round(spent, 6), "unknown": unknown}


def _trace_files(traces_dir=None):
    base = traces_dir or TRACES
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    return [os.path.join(base, n) for n in names if n.endswith(".jsonl")]


def _read_start(path):
    """First-line run_start summary, or {} when absent/unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    first = json.loads(line)
                except ValueError:
                    return {}
                if isinstance(first, dict) and first.get("type") == "run_start":
                    return first
                return {}
        return {}
    except OSError:
        return {}


def _count_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def _in_dir(path, base):
    try:
        full = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    return full.startswith(os.path.realpath(base) + os.sep)


def list_traces(traces_dir=None, limit=None):
    """Newest-first trace-file summaries (runs not yet in the ledger
    show up here). Never raises on bad files."""
    runs = []
    for path in _trace_files(traces_dir):
        start = _read_start(path)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        runs.append(
            {
                "run_id": os.path.basename(path)[: -len(".jsonl")],
                "trace_path": path,
                "script": start.get("script"),
                "thread": start.get("thread"),
                "model": start.get("model"),
                "ts": start.get("ts"),
                "n_lines": _count_lines(path),
                "mtime": mtime,
            }
        )
    runs.sort(key=lambda r: (r["mtime"], r["run_id"]), reverse=True)
    if limit is not None:
        runs = runs[: max(0, limit)]
    return runs


def _ledger_trace_for_thread(ref, ledger_path, traces_dir):
    """Newest existing extra.trace path for ledger thread_id == ref,
    confined to the traces dir."""
    try:
        with open(ledger_path or ledger.current_path(), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (
            not isinstance(entry, dict)
            or _is_deleted(entry)
            or entry.get("thread_id") != ref
        ):
            continue
        extra = entry.get("extra") or {}
        trace = extra.get("trace") if isinstance(extra, dict) else None
        if (
            isinstance(trace, str)
            and os.path.isfile(trace)
            and _in_dir(trace, traces_dir or TRACES)
        ):
            return trace
    return None


def resolve_run(ref, traces_dir=None, ledger_path=None):
    """Resolve a run ref to a trace file path, or None. Never raises.

    Resolution order:
      0. `run-<n>` id -> that ledger row's extra.trace.
      1. `ref` is an existing file path -> that file.
      2. `traces/<ref>[.jsonl]` exists -> that file.
      3. Newest trace whose stem equals / starts with `ref`, or whose
         run_start thread equals `ref`.
      4. Newest ledger entry (extra.trace) whose thread_id equals `ref`.
    """
    if not ref:
        return None
    if RUN_RE.match(ref):
        row = get_run(ref, ledger_path)
        trace = ((row or {}).get("entry", {}).get("extra") or {}).get("trace")
        if (
            isinstance(trace, str)
            and os.path.isfile(trace)
            and _in_dir(trace, traces_dir or TRACES)
        ):
            return trace
        return None
    if os.path.isfile(ref):
        return os.path.abspath(ref)
    base = traces_dir or TRACES
    for cand in (os.path.join(base, ref), os.path.join(base, ref + ".jsonl")):
        if os.path.isfile(cand):
            return cand
    candidates = []
    for path in _trace_files(base):
        stem = os.path.basename(path)[: -len(".jsonl")]
        if stem == ref:
            return path
        if stem.startswith(ref):
            candidates.append(path)
            continue
        if _read_start(path).get("thread") == ref:
            candidates.append(path)
    if candidates:
        candidates.sort(key=lambda p: os.path.basename(p))
        return candidates[-1]
    return _ledger_trace_for_thread(ref, ledger_path, base)


def _dur_txt(summary):
    """CLI latency slot: `12.5s`, or `?s` when unrecorded."""
    dur = summary.get("duration_s")
    return "%ss" % dur if isinstance(dur, (int, float)) else "?s"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--backfill-1121":
        dry = "--dry-run" in argv[1:]
        result = backfill_test_providers(dry_run=dry)
        print(json.dumps({"status": "backfilled" if not dry else "dry-run", **result}))
        return 0
    if not argv:
        found = list_runs(limit=10)
        if not found:
            print("no runs")
            return 0
        for r in found:
            print(
                f"{r['id']} script={r['script']} "
                f"thread={r['thread']} model={r['model']} "
                f"ok={r['ok']} dur={_dur_txt(r)} "
                f"tools={len(r['tools'])}"
            )
        return 0
    ref = argv[0]
    try:
        n = int(ref)
    except ValueError:
        n = None
    if n is not None:
        if n <= 0:
            return 0
        for r in list_runs(limit=n):
            print(
                f"{r['id']} script={r['script']} "
                f"thread={r['thread']} model={r['model']} "
                f"ok={r['ok']} dur={_dur_txt(r)} "
                f"tools={len(r['tools'])}"
            )
        return 0
    path = resolve_run(ref)
    if path is None:
        # Stdout, like every Sorry line: exit 1 promises the reply
        # on stdout so chunk readers show it on the phone.
        return cli.sorry(f"Sorry, no run found for {ref!r}.")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
