"""Closed-loop audit of one queue attempt, before the next dispatch."""

from contextvars import ContextVar
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time


RESTORE_TOOL = "restore_default_file"
MUTATIONS = {"edit_file", "write_file", "delete", "replace_lines", RESTORE_TOOL}
PROGRESS_TOOLS = MUTATIONS | {"run_check"}
current = ContextVar("queue_audit", default=None)
SECRETS = re.compile(
    r"(?i)bearer\s+[a-z0-9._-]+|(?:sk-|gh[pousr]_|AIza)[a-z0-9_.-]{12,}"
)
TRACE_READER = """
import json, sqlite3, sys
from twt.gateway import eligible_models

db = sqlite3.connect("file:/data/catalog.sqlite3?mode=ro", uri=True)
models = [json.loads(row[0]) for row in db.execute("SELECT data FROM models")]
for trace_id in sys.argv[1:]:
    row = db.execute("SELECT data FROM traces WHERE id=?", (trace_id,)).fetchone()
    if row is None:
        raise SystemExit(f"Missing TwT audit trace: {trace_id}")
    trace = json.loads(row[0])
    request = trace["request"]
    eligible = {}
    for provider in {m["provider"] for m in models}:
        for model in eligible_models(models, {"id": provider}, request):
            eligible[provider, model["id"]] = model["free"]
    attempts = [{**{key: a.get(key) for key in (
                     "provider", "model", "http_status", "reason", "cost_usd",
                     "cost_upper_bound_usd", "prompt_tokens", "completion_tokens")},
                 "choices": [{"message": {
                     "content": message.get("content"),
                     "tool_calls": message.get("tool_calls") or [],
                 }} for choice in (a.get("response") or {}).get("choices") or []
                     for message in [choice.get("message") or {}]],
                 "strong_eligible": (a["provider"], a["model"]) in eligible,
                 "free": eligible.get((a["provider"], a["model"]))}
                for a in trace["attempts"] if a["called"]]
    print(json.dumps({"trace_id": trace_id, "model": request.get("model"),
                      "input": [(m["role"], len(str(m.get("content") or "")))
                                for m in request.get("messages", [])],
                      "request": request, "attempts": attempts}))
"""


class IssueHold(RuntimeError):
    pass


class AuditUnavailable(RuntimeError):
    pass


def result_excerpt(value):
    if len(value) <= 2000:
        return value
    return value[:980] + "\n… result excerpt …\n" + value[-980:]


def is_unit_test_path(path):
    candidate = Path(path)
    directories = set(candidate.parts[:-1])
    if directories & {"unit", "__mocks__", "__tests__"}:
        return True
    return (
        ".test." in candidate.name
        or candidate.suffix == ".py"
        and (candidate.stem.startswith("test_") or candidate.stem.endswith("_test"))
    ) and not directories & {"integration", "e2e"}


def brief_paths(brief):
    inline = re.findall(r"(?<!`)`([\w./-]+)`(?!`)", brief)
    explicit = []
    in_targets = False
    for line in brief.splitlines():
        heading = re.match(
            r"^\s*(?:#{1,6}\s+)?(?:\*\*)?target files"
            r"(?:(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.*)|(?:\*\*)?\s*)$",
            line,
            re.IGNORECASE,
        )
        if heading:
            in_targets = True
            line = heading[1] or ""
        elif re.match(r"^\s*#{1,6}\s+|^\s*(?:\*\*)?[\w ]+:", line):
            in_targets = False
        if in_targets:
            value = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?", "", line)
            explicit.extend(
                part.strip().strip("`")
                for part in value.split(",")
                if re.fullmatch(r"`?[\w./-]+`?", part.strip())
            )
    return set(explicit), set(inline)


class QueueAudit:
    def __init__(self, directory, attempt_id, container):
        self.log = directory / f"audit-{attempt_id}.jsonl"
        self.reader = [
            "docker",
            "exec",
            container,
            "/app/venv/bin/python",
            "-c",
            TRACE_READER,
        ]
        self.tool_results = {}
        self.trace_ids = set()
        self.coder_models = set()
        self.reviewing = False
        self.tool_lock = threading.Lock()
        self.hold_reason = None
        self.audit_error = None
        self.no_progress_turns = 0
        self.worktree = None
        self.worktree_state = None
        self.targets = set()
        self.tracked = set()
        subprocess.run(self.reader, check=True, capture_output=True, timeout=10)

    def emit(self, kind, **fields):
        line = SECRETS.sub(
            "[REDACTED SECRET]", json.dumps(dict(type=kind, ts=time.time(), **fields))
        )
        fd = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as handle:
            handle.write(line + "\n")

    @staticmethod
    def redact(value):
        return SECRETS.sub("[REDACTED SECRET]", value)

    def resolution_evidence(self, calls):
        if not self.log.exists():
            return []
        with self.log.open() as handle:
            rows = [json.loads(line) for line in handle]
        verified = []
        for call in calls:
            if (
                not isinstance(call, dict)
                or call.get("name")
                not in (
                    "grep",
                    "read_file",
                    "ls",
                )
                or not isinstance(call.get("args"), dict)
            ):
                return []
            matched = next(
                (
                    row
                    for row in rows
                    if row["type"] == "tool"
                    and row.get("status") in ("success", "not_found")
                    and row.get("name") == call["name"]
                    and row.get("args") == call["args"]
                ),
                None,
            )
            if matched is None:
                return []
            evidence = {key: matched[key] for key in ("name", "args", "status")}
            if evidence not in verified:
                verified.append(evidence)
        return verified

    @staticmethod
    def coder_paths(directory):
        paths = set()
        for log in directory.glob("audit-*.jsonl"):
            with log.open() as handle:
                for line in handle:
                    row = json.loads(line)
                    if (
                        row["type"] == "tool"
                        and row.get("name") in MUTATIONS
                        and row.get("status") == "success"
                        and row.get("path")
                        and not row.get("result", "").startswith("Change in ")
                    ):
                        paths.add(row["path"])
        return paths

    @staticmethod
    def unaudited_commit_paths(worktree, base, head, allowed):
        changed = subprocess.check_output(
            [
                "git",
                "-C",
                worktree,
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                base,
                head,
                "--",
            ]
        )
        return {os.fsdecode(path) for path in changed.split(b"\0") if path} - allowed

    def unavailable(self, reason):
        self.audit_error = reason
        self.emit("audit_error", error=reason)
        raise AuditUnavailable(reason)

    def require_valid(self):
        if self.audit_error:
            raise AuditUnavailable(self.audit_error)
        if self.hold_reason:
            raise IssueHold(self.hold_reason)

    def hold(self, reason):
        self.hold_reason = reason
        self.emit("issue_hold", reason=reason)
        raise IssueHold(reason)

    def bind(self, worktree, brief):
        self.worktree = Path(worktree).resolve()
        self.tool_results.clear()
        self.worktree_state = None
        self.no_progress_turns = 0
        explicit, inline = brief_paths(brief)
        self.targets = {
            path
            for target in explicit | inline
            if not Path(target).is_absolute()
            and ".." not in Path(target).parts
            and ".git" not in Path(target).parts
            and (path := self.path(target)) not in (None, ".")
            and (target in explicit or (self.worktree / path).exists())
        }
        self.tracked = {
            os.fsdecode(path)
            for path in self.git("ls-files", "-z").split(b"\0")
            if path
        }

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.worktree, "-c", "core.fsmonitor=false", *args],
            timeout=30,
        )

    def fingerprint(self):
        state = sha256(self.git("rev-parse", "HEAD"))
        state.update(
            self.git("diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--")
        )
        for name in self.git("ls-files", "--others", "--exclude-standard", "-z").split(
            b"\0"
        ):
            if not name:
                continue
            path = self.worktree / os.fsdecode(name)
            metadata = path.lstat()
            state.update(name + b"\0" + str(metadata.st_mode).encode() + b"\0")
            if stat.S_ISLNK(metadata.st_mode):
                state.update(sha256(os.fsencode(os.readlink(path))).digest())
            elif stat.S_ISREG(metadata.st_mode):
                with path.open("rb") as handle:
                    state.update(file_digest(handle, "sha256").digest())
        return state.hexdigest()

    def path(self, value):
        if not isinstance(value, str) or self.worktree is None:
            return None
        candidate = (self.worktree / value.lstrip("/")).resolve()
        supplied = Path(value)
        if supplied.is_absolute() and supplied.is_relative_to(self.worktree):
            candidate = supplied.resolve()
        return (
            candidate.relative_to(self.worktree).as_posix()
            if candidate.is_relative_to(self.worktree)
            else None
        )

    def can_write(self, path):
        if path in (None, "."):
            return False
        candidate = Path(path)
        if ".git" in candidate.parts:
            return False
        protected = (
            candidate.is_relative_to(".github/workflows")
            or any(
                part.lower() in {"secrets", "credentials"} for part in candidate.parts
            )
            or candidate.name.lower().startswith((".env", "secret.", "credentials."))
            or candidate.suffix.lower() in {".pem", ".key", ".p12", ".pfx", ".lock"}
            or candidate.name
            in {"pnpm-lock.yaml", "package-lock.json", "npm-shrinkwrap.json", "go.sum"}
        )
        return path in self.targets or not protected and path in self.tracked

    def restore_path(self, value):
        if not isinstance(value, str):
            return None
        path = Path(value)
        if (
            path.is_absolute()
            or not path.parts
            or any(part == ".." or part.casefold() == ".git" for part in path.parts)
        ):
            return None
        target = self.worktree / path
        if target.parent.resolve() != target.parent:
            return None
        return path.as_posix()

    def restore_default_file(self, file_path, branch):
        path = self.restore_path(file_path)
        if path is None:
            return "REJECTED: restore requires a worktree-relative file with no symlink parent."
        target = self.worktree / path
        if target.is_dir() and not target.is_symlink():
            return "REJECTED: restore one file at a time, not a directory."
        ref = (
            self.git(
                "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"
            )
            .decode()
            .strip()
        )

        def git(*args):
            return self.git("--literal-pathspecs", *args)

        tree = git("ls-tree", "-z", ref, "--", path)
        if tree:
            metadata, name = tree.removesuffix(b"\0").split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if kind != b"blob" or name != os.fsencode(path):
                return "REJECTED: default-branch path is not a file."
            expected = self.git("cat-file", "blob", oid.decode())
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as directory:
                candidate = Path(directory) / "file"
                if mode == b"120000":
                    candidate.symlink_to(os.fsdecode(expected))
                else:
                    candidate.write_bytes(expected)
                    candidate.chmod(0o755 if mode == b"100755" else 0o644)
                candidate.replace(target)
            actual = (
                os.fsencode(os.readlink(target))
                if target.is_symlink()
                else target.read_bytes()
            )
            if actual != expected:
                raise ValueError("Restored file does not match the default-branch blob")
            git(
                "update-index",
                "--add",
                "--cacheinfo",
                mode.decode(),
                oid.decode(),
                path,
            )
        else:
            indexed = git("ls-files", "-z", "--", path)
            if (
                not indexed
                and subprocess.run(
                    ["git", "-C", self.worktree, "check-ignore", "-q", "--", path],
                    check=False,
                    timeout=30,
                ).returncode
                != 1
            ):
                return "REJECTED: cannot remove ignored or unverifiable local files."
            target.unlink(missing_ok=True)
            git("update-index", "--force-remove", "--", path)
            if target.exists() or target.is_symlink():
                raise ValueError("File should be absent on the default branch")
        if git("diff", "--cached", "--name-only", ref, "--", path):
            raise ValueError("Restored index entry does not match the default branch")
        return f"Restored and verified {path} against origin/{branch} ({ref})."

    def model(self, scope, previous, *, completed):
        expected = scope.ids - previous
        if not expected:
            if completed:
                self.unavailable("model returned without a TwT audit trace")
            return
        try:
            entries = {
                row["trace_id"]: row.get("cost_ceiling")
                for line in scope.path.read_text().splitlines()
                if (row := json.loads(line))["trace_id"] in expected
            }
            if entries.keys() != expected:
                raise ValueError("TwT audit is missing journal entries")
            output = subprocess.run(
                [*self.reader, *entries],
                capture_output=True,
                check=True,
                text=True,
                timeout=10,
            ).stdout
            rows = [json.loads(line) for line in output.splitlines()]
            if [row["trace_id"] for row in rows] != list(entries):
                raise ValueError("TwT audit returned the wrong trace IDs")
            for row in rows:
                self.review(row, entries[row["trace_id"]])
        except IssueHold:
            raise
        except subprocess.CalledProcessError as error:
            self.unavailable((error.stderr or str(error)).strip())
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.TimeoutExpired,
        ) as error:
            self.unavailable(str(error))

    def review(self, row, ceiling):
        attempts = row["attempts"]
        calls = []
        charges = []
        for attempt in attempts:
            for choice in attempt["choices"] or []:
                calls.extend((choice.get("message") or {}).get("tool_calls") or [])
            charge = attempt.get("cost_usd")
            charges.append(
                attempt.get("cost_upper_bound_usd") if charge is None else charge
            )
        self.emit(
            "model",
            **row,
            request_ceiling=ceiling,
            phase="review" if self.reviewing else "coder",
        )
        self.trace_ids.add(row["trace_id"])
        if row["model"] != "route:strong" or any(
            not a["strong_eligible"] for a in attempts
        ):
            self.hold("weak or excluded model on queue request")
        if any(
            not a["free"]
            or any((a[key] or 0) > 0 for key in ("cost_usd", "cost_upper_bound_usd"))
            for a in attempts
        ):
            limit = float(ceiling) if ceiling is not None else math.nan
            if (
                not math.isfinite(limit)
                or limit < 0
                or any(c is None or not math.isfinite(c) or c < 0 for c in charges)
                or sum(charges) > limit
            ):
                self.hold(
                    "paid request exceeded or could not prove its request ceiling"
                )
        if self.reviewing or not any(a["http_status"] == 200 for a in attempts):
            return
        self.coder_models.update(
            (a["provider"], a["model"]) for a in attempts if a["http_status"] == 200
        )
        self.no_progress_turns += 1
        if calls and not any(
            call["function"]["name"] in PROGRESS_TOOLS for call in calls
        ):
            self.require_progress()

    def require_progress(self):
        if self.no_progress_turns >= 10:
            self.hold(
                "10 consecutive turns without an edit, write, delete or run_check"
            )

    def before_tool(self, name, args):
        raw_path = args.get("file_path", args.get("path"))
        path = (
            self.restore_path(raw_path) if name == RESTORE_TOOL else self.path(raw_path)
        )
        normalized = {
            key: path if path is not None and key in {"path", "file_path"} else value
            for key, value in args.items()
        }
        if name == "read_file":
            normalized.setdefault("offset", 0)
            limit = normalized.get("limit")
            if limit is None or (type(limit) is int and limit > 200):
                normalized["limit"] = 200
        self.require_valid()
        state = self.fingerprint() if self.worktree else None
        if state != self.worktree_state:
            self.worktree_state = state
            self.tool_results.clear()
        signature = state, name, json.dumps(normalized, sort_keys=True)
        if signature in self.tool_results:
            earlier = self.tool_results[signature]
            self.emit(
                "tool",
                name=name,
                args=args,
                path=path,
                status="replayed",
                result=result_excerpt(earlier),
                result_chars=len(earlier),
            )
            return signature, (
                "replayed",
                (
                    "You already ran this exact call. It was not dispatched again. "
                    "Act on the earlier result instead of repeating the call.\n\n"
                    "If no edit or check is needed, use a DONE ending: DONE, "
                    "already_resolved with evidence, or needs_clarification with a concrete question.\n\n"
                    f"Earlier result:\n{earlier}"
                ),
            )
        lexical = (
            Path(os.path.abspath(self.worktree / raw_path.lstrip("/")))
            if self.worktree and isinstance(raw_path, str)
            else None
        )
        if lexical is not None and Path(raw_path).is_relative_to(self.worktree):
            lexical = Path(os.path.abspath(raw_path))
        if name in MUTATIONS - {RESTORE_TOOL} and (
            not self.can_write(path)
            or lexical is None
            or not lexical.is_relative_to(self.worktree)
            or not self.can_write(lexical.relative_to(self.worktree).as_posix())
        ):
            value = f"REJECTED: protected or untracked path not named in issue: {path or raw_path}"
            self.after_tool(name, args, value, "rejected", signature=signature)
            return signature, ("rejected", value)
        return signature, None

    def after_tool(
        self, name, args, content, status, *, mutation_applied=False, signature=None
    ):
        value = str(content)
        if signature is not None:
            self.tool_results[signature] = value
        raw_path = args.get("file_path", args.get("path"))
        path = (
            self.restore_path(raw_path) if name == RESTORE_TOOL else self.path(raw_path)
        )
        missing = not isinstance(content, BaseException) and (
            name == "read_file"
            and value.startswith("File not found.")
            or name == "ls"
            and value.startswith("Error: Path ")
            and value.endswith(": path_not_found")
        )
        check_failed = (
            name == "run_check"
            and not isinstance(content, BaseException)
            and (
                value.startswith("TIMEOUT after ")
                or re.match(r"exit=(?!0\b)-?\d+", value)
            )
        )
        failed = not (missing or check_failed) and (
            status == "error"
            or value.startswith("REJECTED:")
            or name == "run_check"
            and value.startswith("exec failed:")
        )
        self.emit(
            "tool",
            name=name,
            args=args,
            path=path,
            status="rejected"
            if status == "rejected" or value.startswith("REJECTED:")
            else "error"
            if failed
            else "not_found"
            if missing
            else "check_failed"
            if check_failed
            else status,
            result=result_excerpt(value),
            result_chars=len(value),
        )
        if not failed and (
            mutation_applied or (name == "run_check" and signature is not None)
        ):
            self.no_progress_turns = 0
