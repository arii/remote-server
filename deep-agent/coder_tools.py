"""Worktree tools and tool execution middleware for the session coder."""

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Literal

from backend.shared import queue_audit
from backend.shared.s5tools import (
    active_checkout_path,
)

from coder_prompts import (
    marked_plan_files,
    validate_plan,
)

EXISTING_FILE_EDITS = frozenset({"edit_file", "replace_lines"})
MUTATING_TOOLS = EXISTING_FILE_EDITS | {
    "write_file",
    "delete",
    queue_audit.RESTORE_TOOL,
}
SYNTAX_REJECTION = "No changes written"
ALREADY_APPLIED = "already_applied"
REPAIR_TOOL_LIMIT = 20
REPAIR_REPEAT_LIMIT = 3
REPAIR_MODEL_LIMIT = 12
INITIAL_MODEL_LIMIT = 20
INITIAL_TOOL_LIMIT = 32
INSPECTION_TOOLS = frozenset({"read_file", "grep", "ls", "glob"})
EXPLORE_NUDGE = 12
EXPLORE_LIMIT = 20
INITIAL_STALL_CALL_LIMIT = 5
INITIAL_STALL_CALL_CAP = INITIAL_STALL_CALL_LIMIT
# Middleware adds graph steps beyond the model and tool calls themselves.
DEFAULT_TOOL_OUTPUT_LIMIT = 4000
READ_FILE_LINES = 200
FILE_NOT_FOUND = "File not found."


def missing_file_message(worktree, path):
    if path.endswith(".py"):
        package = path[:-3] + "/__init__.py"
        try:
            if os.path.isfile(active_checkout_path(worktree, package)):
                return f"{FILE_NOT_FOUND} Package exists at: {package}"
        except ValueError:
            pass
    return f"{FILE_NOT_FOUND} {path}"


def grep_lines(worktree, path, query, *, context=0):
    target = active_checkout_path(worktree, path)
    directory = os.path.isdir(target)
    if not directory and not os.path.isfile(target):
        raise ValueError(missing_file_message(worktree, path))
    proc = subprocess.run(
        [
            "rg",
            "--no-config",
            "--hidden",
            "--glob",
            "!.git",
            "-n",
            "--color=never",
            *(["--with-filename"] if directory else []),
            *(["--context", str(context)] if context else []),
            "-m",
            "20",
            "-e",
            query,
            "--",
            os.path.relpath(target, os.path.realpath(worktree)),
        ],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise ValueError(proc.stderr.strip() or "rg failed")
    return proc.stdout.splitlines()[: 20 * (2 * context + 2 if context else 1)]


def symbol_hints(worktree, brief, targets):
    symbols = list(dict.fromkeys(re.findall(r"`([A-Za-z_][A-Za-z_0-9]{2,})`", brief)))[
        :8
    ]
    hints = []
    for path, exists in targets.items():
        if not exists:
            continue
        for symbol in symbols:
            hits = grep_lines(worktree, path, symbol)
            if hits:
                hints.append(
                    f"{path} — {symbol}:\n" + "\n".join(line[:240] for line in hits[:3])
                )
    return "\n".join(hints[:12])


def build_grep_tool(worktree):
    from langchain_core.tools import ToolException, tool

    @tool
    def grep(query: str, path: str) -> str:
        """Find a ripgrep regular expression in a worktree-relative file or directory, with three numbered context lines on each side."""
        if not query or "\n" in query or "\r" in query:
            raise ToolException(
                "Provide one nonempty regular expression on a single line."
            )
        try:
            hits = grep_lines(worktree, path, query, context=3)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ToolException(str(exc)) from exc
        return (
            "\n".join(line[:500] for line in hits)
            if hits
            else f"No matches for {query!r} in {path}."
        )

    grep.handle_tool_error = True
    return grep


def _truncate_tool_output(text: str, limit: int = DEFAULT_TOOL_OUTPUT_LIMIT) -> str:
    """Deterministically bound tool output length with head/tail preservation.

    Preserves the first limit // 2 and last limit // 2 characters with an
    explicit omitted-character marker so command headers and trailing
    tracebacks/assertions remain visible.
    """
    if not isinstance(text, str) or len(text) <= limit:
        return text
    half = limit // 2
    head = text[:half]
    tail = text[-half:] if half > 0 else ""
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n... [{omitted} chars omitted] ...\n{tail}"


CODER_FILE_TOOL_DESCRIPTIONS = {
    "ls": "Lists files and directories at a worktree-relative path.",
    "read_file": (
        f"Reads up to {READ_FILE_LINES} lines of a worktree-relative file. "
        "To continue, pass the number in the header's 'next offset' field as "
        "offset on the next call for the same file. Offset starts at 0; omitting "
        "it reads from the beginning again. The @@ header is not file content."
    ),
}


def build_snapshot_filesystem(worktree, backend, default_branch, merge_base):
    from deepagents.middleware.filesystem import FilesystemMiddleware

    class SnapshotFilesystem(FilesystemMiddleware):
        def _create_read_file_tool(self):
            return snapshot_read_tool(
                super()._create_read_file_tool(), worktree, default_branch, merge_base
            )

    return SnapshotFilesystem(
        backend=backend,
        tools=["ls", "read_file", "delete"],
        custom_tool_descriptions=CODER_FILE_TOOL_DESCRIPTIONS,
    )


class SnapshotPathNotFound(ValueError):
    pass


def snapshot_read_tool(live_read, worktree, default_branch, merge_base):
    from langchain.tools import ToolRuntime
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import tool

    @tool(
        description=live_read.description + " Use ref='merge_base' or "
        "ref='default_branch' to read historical text, including deleted files."
    )
    def read_file(
        file_path: str,
        runtime: ToolRuntime,
        offset: int = 0,
        limit: int = READ_FILE_LINES,
        ref: Literal["merge_base", "default_branch"] | None = None,
    ):
        if ref is None:
            return live_read.func(file_path, runtime, offset, limit)
        try:
            content = read_snapshot_file(
                worktree,
                file_path,
                merge_base()
                if ref == "merge_base"
                else f"refs/remotes/origin/{default_branch}",
                offset,
                limit,
            )
        except SnapshotPathNotFound:
            return f"File not found. {file_path} does not exist at {ref}."
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return ToolMessage(
                content=f"Historical read failed ({ref}): {exc}",
                tool_call_id=runtime.tool_call_id,
                name="read_file",
                status="error",
            )
        return content

    return read_file


def read_snapshot_file(worktree, file_path, revision, offset, limit):
    path = PurePosixPath(file_path)
    if (
        path.is_absolute()
        or not path.parts
        or {"..", ".git", ".worktrees"}.intersection(path.parts)
    ):
        raise ValueError("use a worktree-relative file path")
    git = ["git", "-C", worktree]
    obj = f"{revision}:{path}"
    kind = subprocess.run(
        [*git, "cat-file", "-t", obj], capture_output=True, text=True, timeout=5
    )
    if kind.returncode:
        listed = subprocess.check_output(
            [*git, "--literal-pathspecs", "ls-tree", "-z", revision, "--", str(path)],
            stderr=subprocess.PIPE,
            timeout=5,
        )
        if not listed:
            raise SnapshotPathNotFound(file_path)
    if kind.returncode or kind.stdout.strip() != "blob":
        raise ValueError(kind.stderr.strip() or f"Not a file: {file_path}")
    result = subprocess.run(
        [*git, "show", "--no-ext-diff", "--no-textconv", obj],
        capture_output=True,
        timeout=5,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    if b"\0" in result.stdout:
        raise ValueError("historical reads support text files only")
    lines = result.stdout.decode().splitlines()
    start = min(len(lines), max(0, offset))
    end = min(len(lines), start + max(0, min(limit, READ_FILE_LINES)))
    if end == start:
        return f"No lines at offset {offset} ({len(lines)} total)."
    next_offset = f"; next offset: {end}" if end < len(lines) else ""
    body = "\n".join(f"{i + 1} | {lines[i][:2000]}" for i in range(start, end))
    return f"@@ lines {start + 1}-{end} of {len(lines)}{next_offset} @@\n{body}"


def format_written_python(worktree, file_path):
    """Best-effort `ruff format` on a just-written Python file (#1872).

    Runs after every successful coder write/edit so formatting lands at
    write time instead of failing CI post-hoc. Never raises: ruff may be
    absent and formatting must not fail the edit it just completed.
    """
    if os.path.splitext(file_path)[1].lower() != ".py":
        return
    try:
        target = worktree_file_key(worktree, file_path)
    except (OSError, RuntimeError, ValueError):
        return
    if os.path.isabs(target):
        path = target
    else:
        path = os.path.join(worktree, target)
    if not os.path.isfile(path):
        return
    ruff = shutil.which("ruff")
    if ruff is None:
        return
    try:
        subprocess.run(
            [ruff, "format", "--", path],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        return


def worktree_file_key(worktree, path):
    root = os.path.abspath(worktree)
    if (
        os.path.isabs(path)
        and os.path.commonpath((root, os.path.abspath(path))) == root
    ):
        return os.path.relpath(path, root)
    return path.lstrip("/")


_PATH_ARG_KEYS = frozenset({"file_path", "path"})


def normalize_tool_args(name, args):
    """Canonicalize tool args before repeat-keying. Never raises.

    Catches dither variants the exact-match key misses: redundant
    separators (a//b.py vs a/b.py), spacing in check commands, and
    CRLF vs LF in edit blocks. Falls back to the raw args on any
    surprise so keying never breaks dispatch.
    """
    try:
        if not isinstance(args, dict):
            return args
        norm = dict(args)
        for key in _PATH_ARG_KEYS:
            value = norm.get(key)
            if isinstance(value, str):
                norm[key] = os.path.normpath(value)
        if name == "run_check":
            command = norm.get("command")
            if isinstance(command, str):
                norm["command"] = " ".join(command.split())
        for key in ("old_string", "new_string"):
            value = norm.get(key)
            if isinstance(value, str):
                norm[key] = value.replace("\r\n", "\n")
        return norm
    except Exception:
        return args


def numbered_lines(lines, start, end):
    return "\n".join(f"{i + 1} | {lines[i]}" for i in range(start, end))


def normalize_newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def updated_region(content, start, count):
    lines = content.splitlines()
    if not lines:
        return "(file is empty)"
    start = min(start, len(lines) - 1)
    return numbered_lines(lines, start, min(start + max(1, count), len(lines)))


def applied_edit(message, region):
    return f"{message} This change is now in the file.\nUpdated region:\n{region}", None


def already_applied(file_path, region):
    return (
        f"Change in {file_path} already applied; don't resend it, move to the next step."
        f"\nCurrent region:\n{region}",
        ALREADY_APPLIED,
    )


def is_applied_replay(call, result):
    return (
        call["name"] in EXISTING_FILE_EDITS
        and getattr(result, "artifact", None) == ALREADY_APPLIED
    )


def is_file_mutation(call, result):
    return (
        call["name"] in MUTATING_TOOLS
        and getattr(result, "status", None) == "success"
        and not is_applied_replay(call, result)
        and (
            call["name"] != queue_audit.RESTORE_TOOL
            or str(getattr(result, "content", "")).startswith("Restored and verified ")
        )
    )


def proposed_syntax_diagnostic(file_path, content):
    indentation = False
    suffix = os.path.splitext(file_path)[1].lower()
    if suffix == ".py":
        try:
            compile(content, file_path, "exec", dont_inherit=True)
        except SyntaxError as exc:
            line, message = exc.lineno, f"SyntaxError: {exc.msg}"
            indentation = isinstance(exc, IndentationError)
        else:
            return None, False
    else:
        return None, False
    line = max(1, line or 1)
    lines = content.splitlines()
    excerpt = numbered_lines(lines, max(0, line - 3), min(line + 2, len(lines)))
    return (
        f"{SYNTAX_REJECTION}: {file_path}:{line}: {message}\n"
        "Proposed content (current file unchanged):\n" + excerpt,
        indentation,
    )


def common_indentation(text):
    return os.path.commonprefix(
        [re.match(r"[ \t]*", line)[0] for line in text.splitlines() if line.strip()]
    )


def python_module_names(tree):
    names, exports = set(), set()

    def assigned_names(target):
        if isinstance(target, ast.Name):
            yield target.id
        elif isinstance(target, (ast.List, ast.Tuple)):
            for element in target.elts:
                yield from assigned_names(element)
        elif isinstance(target, ast.Starred):
            yield from assigned_names(target.value)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(assigned_names(target))
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if not isinstance(node, ast.AugAssign):
                        exports.clear()
                    if isinstance(node.value, (ast.List, ast.Set, ast.Tuple)):
                        exports.update(
                            elt.value
                            for elt in node.value.elts
                            if isinstance(elt, ast.Constant)
                            and isinstance(elt.value, str)
                        )
    return names, exports


def python_method_names(tree):
    return {
        f"{cls.name}.{node.name}"
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef)
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def proposed_method_error(target, content):
    if not target.is_file():
        return None
    try:
        before = python_method_names(ast.parse(target.read_bytes()))
        tree = ast.parse(content)
    except (OSError, SyntaxError):
        return None
    removed = {name.split(".")[1] for name in before - python_method_names(tree)}
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    references = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in removed - defined:
            references.setdefault(node.attr, node.lineno)
    if not references:
        return None
    details = ", ".join(
        f"{name} (line {line})" for name, line in sorted(references.items())
    )
    return (
        f"{SYNTAX_REJECTION}: {target.name}: removed methods still referenced: "
        f"{details}\nKeep these methods or update their callers in the same edit."
    )


def python_import_references(tree, importer, modules, removed):
    package = tuple(importer.split("/")[:-1])
    bindings = {}

    def bind(name, module):
        bindings.setdefault(name, set()).add(module)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = tuple(alias.name.split("."))
                bind(alias.asname or module[0], module if alias.asname else module[:1])
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            parent = package[: len(package) + 1 - node.level] if node.level else ()
            module = parent + tuple(node.module.split(".") if node.module else ())
            for alias in node.names:
                if module in modules and alias.name in removed:
                    yield alias.name, alias.lineno
                bind(alias.asname or alias.name, (*module, alias.name))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or node.attr not in removed:
            continue
        parts = ()
        value = node.value
        while isinstance(value, ast.Attribute):
            parts = (value.attr, *parts)
            value = value.value
        if isinstance(value, ast.Name) and any(
            (*module, *parts) in modules for module in bindings.get(value.id, ())
        ):
            yield node.attr, node.lineno


def tracked_python_file(worktree, path):
    return (
        subprocess.run(
            [
                "git",
                "-C",
                worktree,
                "--literal-pathspecs",
                "ls-files",
                "--error-unmatch",
                "--",
                path,
            ],
            capture_output=True,
        ).returncode
        == 0
    )


def undefined_name_diagnostics(worktree, path, content):
    result = subprocess.run(
        [
            "ruff",
            "check",
            "--isolated",
            "--select",
            "F821",
            "--ignore-noqa",
            "--output-format",
            "json",
            "--stdin-filename",
            path,
            "-",
        ],
        cwd=worktree,
        input=content,
        capture_output=True,
        timeout=5,
    )
    if result.returncode not in (0, 1):
        raise ValueError("ruff could not check undefined names")
    return [
        (row["message"], row["location"]["row"])
        for row in json.loads(result.stdout)
        if row["code"] == "F821"
    ]


def proposed_undefined_name_error(worktree, target, content):
    if not target.is_file():
        return None
    path = target.relative_to(os.path.realpath(worktree)).as_posix()
    if not tracked_python_file(worktree, path):
        return None
    try:
        proposed = undefined_name_diagnostics(worktree, path, content.encode())
        if not proposed:
            return None
        existing = Counter(
            name
            for name, _ in undefined_name_diagnostics(
                worktree, path, target.read_bytes()
            )
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return f"{SYNTAX_REJECTION}: {path}: could not check undefined names with ruff F821."
    added = []
    for name, line in proposed:
        if existing[name]:
            existing[name] -= 1
        else:
            added.append(f"{path}:{line}: {name}")
    if added:
        return f"{SYNTAX_REJECTION}: new F821 diagnostics:\n" + "\n".join(added)
    return None


def proposed_import_error(worktree, target, content):
    if not target.is_file():
        return None
    path = target.relative_to(os.path.realpath(worktree)).as_posix()
    try:
        before, old_exports = python_module_names(ast.parse(target.read_bytes()))
    except (OSError, SyntaxError):
        return None
    after, new_exports = python_module_names(ast.parse(content))
    removed = (before - after) | (old_exports - new_exports)
    if not removed:
        return None
    if not tracked_python_file(worktree, path):
        return None

    parts = tuple(os.path.splitext(path)[0].split("/"))
    is_package = parts[-1] == "__init__"
    module = parts[:-1] if is_package else parts
    if not module:
        return None
    modules = {module}
    if len(module) > 1 and module[0] in {"src", "deep-agent"}:
        modules.add(module[1:])

    terms = {module[-1], *removed} if is_package else {module[-1]}
    candidates = subprocess.run(
        [
            "git",
            "-C",
            worktree,
            "grep",
            "-Flzw",
            "--no-textconv",
            *(arg for term in sorted(terms) for arg in ("-e", term)),
            "--",
            "*.py",
        ],
        capture_output=True,
    )
    if candidates.returncode not in (0, 1):
        return f"{SYNTAX_REJECTION}: {path}: could not check tracked Python importers."
    references = {}
    for raw in candidates.stdout.split(b"\0"):
        importer = os.fsdecode(raw)
        if not importer or importer == path:
            continue
        try:
            resolved = active_checkout_path(worktree, importer)
            with open(resolved, "rb") as file:
                tree = ast.parse(file.read(), filename=importer)
        except (OSError, SyntaxError, ValueError):
            continue
        for name, line in python_import_references(tree, importer, modules, removed):
            references.setdefault(name, set()).add((importer, line))
    if not references:
        return None
    details = "\n".join(
        f"- {name}: " + ", ".join(f"{file}:{line}" for file, line in sorted(locations))
        for name, locations in sorted(references.items())
    )
    return (
        f"{SYNTAX_REJECTION}: {path}: removed names still referenced by tracked files:\n"
        f"{details}\nKeep these names or update the importers in the plan before "
        "removing them."
    )


def build_filesystem_backend(worktree):
    from deepagents.backends import FilesystemBackend

    class CoderFilesystemBackend(FilesystemBackend):
        def _to_virtual_path(self, path):
            active_checkout_path(self.cwd, path)
            return super()._to_virtual_path(path)

        def _resolve_path(self, key):
            try:
                key = worktree_file_key(worktree, key)
                active_checkout_path(self.cwd, key)
            except ValueError as exc:
                raise PermissionError(
                    "outside_worktree_root: use worktree-relative paths "
                    f"under {self.cwd}"
                ) from exc
            return super()._resolve_path(key)

        def delete(self, file_path):
            from deepagents.backends.protocol import DeleteResult

            key = worktree_file_key(worktree, file_path)
            if ".git" in Path(key).parts:
                return DeleteResult(error=f"Not a worktree file: {file_path}")
            try:
                target = self._resolve_path(file_path)
                if ".git" in target.relative_to(self.cwd).parts:
                    return DeleteResult(error=f"Not a worktree file: {file_path}")
                (self.cwd / key).unlink()
            except (OSError, ValueError, RuntimeError) as exc:
                return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
            return DeleteResult(path=file_path)

        def write(self, file_path, content):
            from deepagents.backends.protocol import WriteResult

            error, _ = proposed_syntax_diagnostic(file_path, content)
            if error:
                return WriteResult(error=error)
            return self._write_valid_content(file_path, content)

        def write_replacement(self, file_path, content, old_text, new_text, proposal):
            from deepagents.backends.protocol import WriteResult

            error, indentation = proposed_syntax_diagnostic(file_path, content)
            if old_text is not None and file_path.lower().endswith(".py"):
                expected = common_indentation(old_text)
                actual = common_indentation(new_text)
                if expected != actual and new_text.strip() and not error:
                    # Valid Python can still land in the wrong scope: a block
                    # indented differently from the text it replaces.
                    error = (
                        f"{SYNTAX_REJECTION}: {file_path}: replacement block "
                        f"indentation {actual!r} differs from the replaced block "
                        f"{expected!r} and would change its enclosing scope."
                        f"\nMatch the replaced block's base indentation: {expected!r}."
                    )
            if indentation and old_text is not None:
                expected = common_indentation(old_text)
                actual = common_indentation(new_text)
                if expected != actual and new_text.strip():
                    rebased = "".join(
                        expected + line[len(actual) :] if line.strip() else line
                        for line in new_text.splitlines(keepends=True)
                    )
                    corrected = proposal(rebased)
                    if not proposed_syntax_diagnostic(file_path, corrected)[0]:
                        content, error = corrected, None
                if error:
                    error += (
                        f"\nMatch the replaced block's base indentation: {expected!r}."
                    )
            if error:
                return WriteResult(error=error), content
            return self._write_valid_content(file_path, content), content

        def _write_valid_content(self, file_path, content):
            from deepagents.backends.protocol import WriteResult

            if os.path.splitext(file_path)[1].lower() == ".py":
                try:
                    target = self._resolve_path(file_path)
                except (OSError, RuntimeError) as exc:
                    return WriteResult(error=f"Error writing file '{file_path}': {exc}")
                error = (
                    proposed_method_error(target, content)
                    or proposed_undefined_name_error(worktree, target, content)
                    or proposed_import_error(worktree, target, content)
                )
                if error:
                    return WriteResult(error=error)
            result = super().write(file_path, content)
            if not result.error and os.path.splitext(file_path)[1].lower() == ".py":
                format_written_python(worktree, file_path)
            return result

        def edit(self, file_path, old_string, new_string, replace_all=False):
            from deepagents.backends.protocol import EditResult
            from deepagents.backends.utils import perform_string_replacement

            check_syntax = os.path.splitext(file_path)[1].lower() == ".py"
            if not check_syntax and (replace_all or not old_string):
                return super().edit(file_path, old_string, new_string, replace_all)
            source = edit_source(self, file_path)
            if source is None:
                return EditResult(
                    error=f"Error: Cannot read file '{file_path}' as UTF-8"
                )
            source, old_string, new_string = (
                normalize_newlines(part) for part in (source, old_string, new_string)
            )
            if not replace_all and old_string and source.count(old_string) > 1:
                lines = ", ".join(
                    str(source.count("\n", 0, match.start()) + 1)
                    for match in re.finditer(re.escape(old_string), source)
                )
                return EditResult(
                    error=f"Error: old_string is not unique in '{file_path}'; "
                    f"matching line numbers: {lines}. Use more context or replace_lines."
                )
            if not check_syntax:
                return super().edit(file_path, old_string, new_string, replace_all)
            proposal = perform_string_replacement(
                source, old_string, new_string, replace_all
            )
            if isinstance(proposal, str):
                return EditResult(error=proposal)
            content, occurrences = proposal
            line_matches = len(re.findall(r"(?m)^" + re.escape(old_string), source))
            result, _ = self.write_replacement(
                file_path,
                content,
                old_string if line_matches == occurrences else None,
                new_string,
                lambda text: source.replace(old_string, text, occurrences),
            )
            if result.error:
                return EditResult(error=result.error)
            return EditResult(path=file_path, occurrences=occurrences)

    return CoderFilesystemBackend(root_dir=worktree, virtual_mode=True)


def worktree_file_middleware(
    worktree, written_files, *, repo=None, edit_scope=None, checkout=None
):
    from coder_verification import WriteTracker
    from langchain.agents.middleware import wrap_tool_call
    from langchain_core.messages import ToolMessage

    @wrap_tool_call
    def guard_file_call(request, handler):
        if isinstance(written_files, WriteTracker) and request.tool_call["name"] in (
            MUTATING_TOOLS | {"run_check"}
        ):
            with written_files.verification_lock:
                return file_call(request, handler)
        return file_call(request, handler)

    def file_call(request, handler):
        call = request.tool_call
        historical_read = (
            call["name"] == "read_file" and call["args"].get("ref") is not None
        )
        if not historical_read and call["name"] in MUTATING_TOOLS - {
            queue_audit.RESTORE_TOOL
        } | {
            "ls",
            "read_file",
            "glob",
            "grep",
        }:
            args = dict(call["args"])
            for key in ("path", "file_path"):
                path = call["args"].get(key)
                if path is None:
                    continue
                try:
                    relative = worktree_file_key(worktree, path)
                    if (
                        checkout
                        and call["name"] not in MUTATING_TOOLS
                        and os.path.isabs(path)
                        and relative == path.lstrip("/")
                        and Path(path).is_relative_to(checkout)
                    ):
                        relative = str(Path(path).relative_to(checkout))
                    target = active_checkout_path(worktree, relative)
                    if (
                        os.path.isabs(path)
                        and path != "/"
                        and relative == path.lstrip("/")
                        and not os.path.exists(target)
                    ):
                        raise ValueError("absolute host path")
                except ValueError:
                    return ToolMessage(
                        content="outside_worktree_root: use worktree-relative paths "
                        + f"under {worktree}",
                        tool_call_id=call["id"],
                        name=call["name"],
                        status="error",
                    )
                args[key] = os.path.normpath(relative)
            name = call["name"]
            path = args.get("file_path") or args.get("path")
            if (
                edit_scope is not None
                and name in MUTATING_TOOLS
                and path not in edit_scope
            ):
                return ToolMessage(
                    content=f"Path is not a planned edit: {path}",
                    tool_call_id=call["id"],
                    name=name,
                    status="error",
                )
            if path and name == "read_file":
                if not os.path.isfile(target):
                    return ToolMessage(
                        content=(
                            f"Not a file: {path}"
                            if os.path.exists(target)
                            else missing_file_message(worktree, path)
                        ),
                        tool_call_id=call["id"],
                        name=name,
                        status="error",
                    )
                limit = args.get("limit")
                if limit is None or (type(limit) is int and limit > READ_FILE_LINES):
                    args["limit"] = READ_FILE_LINES
            call = {**call, "args": args}
            request = request.override(tool_call=call)
        result = handler(request)
        if is_file_mutation(call, result):
            target_file = call["args"].get("file_path") or call["args"].get("path")
            if written_files is not None and target_file:
                path = call["args"].get("file_path", target_file)
                written_files.add(path)
                try:
                    written_files.mutations += 1
                except AttributeError:
                    pass

        if call["name"] == "edit_file" and getattr(result, "status", None) == "error":
            return result

        # Enforce deterministic head/tail output truncation across tools
        if call["name"] != "read_file" and isinstance(
            getattr(result, "content", None), str
        ):
            truncated = _truncate_tool_output(result.content)
            if truncated != result.content:
                return result.model_copy(
                    update={"content": truncated, "name": call["name"]}
                )

        return result

    return guard_file_call


def edit_source(backend, file_path):
    result = backend.download_files([file_path])[0]
    if result.content is None:
        return None
    try:
        return result.content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def closest_edit_region(source, old_string):
    lines = source.splitlines()
    wanted = old_string.splitlines()
    width = min(len(lines), len(wanted), 24)
    if not width:
        return ""

    def sample(region):
        return "\n".join(line[:120] for line in region)

    matcher = difflib.SequenceMatcher(None, "", sample(wanted[:width]), autojunk=False)
    best_start, best_score = 0, -1
    for start in range(len(lines) - width + 1):
        matcher.set_seq1(sample(lines[start : start + width]))
        if matcher.quick_ratio() <= best_score:
            continue
        score = matcher.ratio()
        if score > best_score:
            best_start, best_score = start, score
            if score == 1:
                break
    return numbered_lines(lines, best_start, best_start + width)


def build_edit_tool(backend, *, allow_replace_all=False):
    from langchain_core.tools import tool

    def edit(file_path, old_string, new_string, replace_all):
        from langchain_core.tools import ToolException

        old_string, new_string = map(normalize_newlines, (old_string, new_string))
        if not old_string or old_string == new_string:
            raise ToolException(
                "Provide non-empty old_string and different new_string."
            )
        count = len(new_string.splitlines())
        source = edit_source(backend, file_path)
        if source is not None:
            source = normalize_newlines(source)
            if old_string not in source and new_string:
                offset = source.find(new_string)
                if offset >= 0 and source.find(new_string, offset + 1) < 0:
                    return already_applied(
                        file_path,
                        updated_region(
                            source,
                            source.count("\n", 0, offset),
                            count,
                        ),
                    )
        result = backend.edit(file_path, old_string, new_string, replace_all)
        if result.error:
            if result.error.startswith(SYNTAX_REJECTION):
                raise ToolException(result.error)
            if result.error.startswith("Error: String not found in file:"):
                region = closest_edit_region(source, old_string) if source else ""
                message = (
                    f"No exact match in {file_path}. Do not resend the same arguments. "
                    "Copy a smaller block from the file (exclude line-number prefixes) "
                    "to match exactly once, or use replace_lines on the planned file."
                )
                if region:
                    message += "\nClosest region:\n" + region
                raise ToolException(message)
            raise ToolException(
                f"{result.error} Copy one exact block from the file, including "
                "enough surrounding text to match exactly once."
            )
        current = normalize_newlines(edit_source(backend, file_path) or "")
        offset = source.find(old_string) if source is not None else 0
        start = source.count("\n", 0, max(offset, 0)) if source is not None else 0
        message = (
            f"Applied one replacement in {file_path}."
            if result.occurrences == 1
            else f"Applied {result.occurrences} replacements in {file_path}. First replacement shown."
        )
        return applied_edit(message, updated_region(current, start, count))

    if allow_replace_all:

        @tool(response_format="content_and_artifact")
        def edit_file(
            file_path: str, old_string: str, new_string: str, replace_all: bool = False
        ) -> tuple[str, str | None]:
            """Replace one exact text block, or all matches with replace_all."""
            return edit(file_path, old_string, new_string, replace_all)
    else:

        @tool(response_format="content_and_artifact")
        def edit_file(
            file_path: str, old_string: str, new_string: str
        ) -> tuple[str, str | None]:
            """Replace one exact, unique text block. Copy old_string from the file."""
            return edit(file_path, old_string, new_string, False)

    edit_file.handle_tool_error = True
    return edit_file


def build_write_tool(backend):
    from langchain_core.tools import ToolException, tool

    @tool
    def write_file(file_path: str, content: str) -> str:
        """Create or replace a file with its full content."""
        result = backend.write(file_path, content)
        if result.error:
            raise ToolException(result.error)
        return f"Updated file {result.path}"

    write_file.handle_tool_error = True
    return write_file


def build_replace_lines_tool(backend, planned_files):
    from langchain_core.tools import ToolException, tool

    last_shrink = {}

    @tool(response_format="content_and_artifact")
    def replace_lines(
        file_path: str, start_line: int, end_line: int, new_text: str
    ) -> tuple[str, str | None]:
        """Replace whole lines in a planned file, using 1-based inclusive line numbers.

        Use the latest read or closest region to choose the range. Pass empty
        new_text to delete the range; surrounding lines stay separate.
        """
        if planned_files.get(os.path.normpath(file_path)) is not True:
            raise ToolException("replace_lines requires a planned existing file.")
        source = edit_source(backend, file_path)
        if source is None:
            raise ToolException(f"Cannot read {file_path} as UTF-8.")
        lines = source.splitlines(keepends=True)
        start = start_line - 1
        new_lines = new_text.splitlines()
        edit = (start_line, end_line, normalize_newlines(new_text))
        previous = last_shrink.get(file_path)
        if previous is not None and previous == (
            edit,
            hashlib.sha256(source.encode()).digest(),
        ):
            return already_applied(
                file_path, updated_region(source, start, len(new_lines))
            )
        if not 1 <= start_line <= end_line <= len(lines):
            raise ToolException(
                f"Invalid range: expected 1 <= start_line <= end_line <= {len(lines)}."
            )
        ending = re.search(r"(\r\n|\r|\n)$", lines[end_line - 1])
        newline = ending[0] if ending else "\n"
        replacement = re.sub(r"\r\n|\r|\n", lambda _: newline, new_text)
        if replacement and ending and not replacement.endswith(newline):
            replacement += newline
        before, replaced, after = map(
            "".join, (lines[:start], lines[start:end_line], lines[end_line:])
        )
        updated = before + replacement + after
        if updated == source or (
            len(new_lines) >= end_line - start
            and source.splitlines()[start : start + len(new_lines)] == new_lines
        ):
            return already_applied(
                file_path, updated_region(source, start, len(new_lines))
            )
        result, updated = backend.write_replacement(
            file_path,
            updated,
            replaced,
            replacement,
            lambda text: before + text + after,
        )
        if result.error:
            if result.error.startswith(SYNTAX_REJECTION):
                raise ToolException(result.error)
            raise ToolException(f"Cannot replace lines in {file_path}: {result.error}")
        if len(new_lines) < end_line - start:
            last_shrink[file_path] = (edit, hashlib.sha256(updated.encode()).digest())
        return applied_edit(
            f"Replaced lines {start_line}–{end_line} in {file_path}.",
            updated_region(updated, start, len(new_lines)),
        )

    replace_lines.handle_tool_error = True
    return replace_lines


def provider_retry_middleware():
    from backend.shared import twt_receipts
    from langchain.agents.middleware import AgentMiddleware
    from openai import APIStatusError

    class RetryProviderTurn(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return twt_receipts.retry_provider_turn(lambda: handler(request))

        async def awrap_model_call(self, request, handler):
            try:
                return await handler(request)
            except APIStatusError as error:
                if not twt_receipts.retryable_provider_failure(error):
                    raise
                return await handler(request)

    return RetryProviderTurn()


def implementation_tool_middleware(written_files=None, first_edit=None):
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    lock = threading.Lock()

    def first_edit_tools():
        return {"read_file", "grep"} | {
            name
            for exists in first_edit.values()
            for name in (EXISTING_FILE_EDITS if exists else {"write_file"})
        }

    def grounded_request(request):
        with lock:
            if first_edit is not None and not written_files:
                names = first_edit_tools()
                return request.override(
                    tools=[
                        tool
                        for tool in request.tools
                        if getattr(tool, "name", None) in names
                    ],
                    tool_choice="auto"
                    if any(
                        message.type == "tool"
                        and message.name in {"grep", "read_file"}
                        and message.status == "success"
                        for message in request.messages
                    )
                    else "required",
                )
        if request.tools and not any(
            message.type == "tool" and message.status == "success"
            for message in request.messages
        ):
            return request.override(tool_choice="required")
        return request

    class GroundImplementation(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return handler(grounded_request(request))

        async def awrap_model_call(self, request, handler):
            return await handler(grounded_request(request))

        def wrap_tool_call(self, request, handler):
            call = request.tool_call
            name = call["name"]
            path = call["args"].get("file_path") or call["args"].get("path")
            if isinstance(path, str):
                path = os.path.normpath(path)
            with lock:
                if first_edit is not None and not written_files:
                    permitted = name in {"read_file", "grep"} or (
                        path in first_edit
                        and (
                            name in EXISTING_FILE_EDITS | {"read_file", "grep"}
                            if first_edit[path]
                            else name == "write_file"
                        )
                    )
                    if not permitted:
                        action = (
                            "Use grep or read_file on existing planned files, then "
                            "make the first planned edit with edit_file or "
                            "replace_lines for existing files, or write_file for new files: "
                            + ", ".join(first_edit)
                        )
                        return ToolMessage(
                            content=action,
                            tool_call_id=call["id"],
                            status="error",
                        )
            return handler(request)

    return GroundImplementation()


def is_call_cap(error):
    """True for langchain's ModelCallLimitExceededError, without importing it."""
    return any(c.__name__ == "ModelCallLimitExceededError" for c in type(error).__mro__)


class CoderBudgetExceeded(RuntimeError):
    def __init__(self, message, *, recoverable_stall=False):
        super().__init__(message)
        self.recoverable_stall = recoverable_stall


class RepairBudgetExceeded(CoderBudgetExceeded):
    pass


CORRECTION_OUTPUT_LIMIT = 4000


def _omit_tail(text, limit, unit="chars"):
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... ({len(text) - limit} further {unit} omitted)"


def issuing_message(request):
    """The newest model response holding request's tool call, or None."""
    state = getattr(request, "state", None)
    messages = state.get("messages", []) if isinstance(state, dict) else []
    for message in reversed(messages):
        calls = getattr(message, "tool_calls", None) or ()
        if any(c.get("id") == request.tool_call["id"] for c in calls):
            return message
    return None


def coder_tool_middleware(
    *,
    repair=False,
    planning=False,
    first_edit_writes=None,
    correction=False,
    stall_call_limit=INITIAL_STALL_CALL_LIMIT,
    written_files=None,
):
    from langchain.agents.middleware import wrap_tool_call
    from langchain_core.messages import ToolMessage

    seen = {}
    acknowledged = set()
    earlier = {}
    edit_generation = 0
    calls = 0
    explored = 0
    nudged = None
    seen_model_messages = set()
    has_plan_or_edit = bool(written_files)
    bound_exploring = not (repair or planning or correction)
    lock = threading.Lock()
    limit = REPAIR_TOOL_LIMIT if repair else INITIAL_TOOL_LIMIT
    label = "Repair" if repair else "Initial implementation"
    error = RepairBudgetExceeded if repair else CoderBudgetExceeded

    plan_tools = frozenset({"propose_plan", "write_todos"})
    mutating_names = frozenset({"edit_file", "write_file", "replace_lines", "delete"})

    @wrap_tool_call
    def bound_calls(request, handler):
        nonlocal calls, edit_generation, explored, nudged, has_plan_or_edit
        call = request.tool_call
        key = (
            call["name"],
            json.dumps(normalize_tool_args(call["name"], call["args"]), sort_keys=True),
        )
        inspection = call["name"] in INSPECTION_TOOLS
        message = issuing_message(request)
        with lock:
            if message is not None:
                msg_id = getattr(message, "id", None) or id(message)
                if msg_id not in seen_model_messages:
                    seen_model_messages.add(msg_id)
                    if not has_plan_or_edit:
                        state = getattr(request, "state", None) or {}
                        for past_msg in state.get("messages", []) or []:
                            p_calls = getattr(past_msg, "tool_calls", None) or ()
                            if any(c.get("name") in plan_tools for c in p_calls):
                                has_plan_or_edit = True
                                break
                            p_content = getattr(past_msg, "content", "")
                            if isinstance(p_content, str) and marked_plan_files(
                                p_content
                            ):
                                has_plan_or_edit = True
                                break
                            if (
                                getattr(past_msg, "type", None) == "tool"
                                and getattr(past_msg, "name", None) in mutating_names
                                and getattr(past_msg, "status", None) != "error"
                            ):
                                has_plan_or_edit = True
                                break
                    if bound_exploring and (
                        first_edit_writes is None or first_edit_writes
                    ):
                        if (
                            not has_plan_or_edit
                            and len(seen_model_messages) >= stall_call_limit
                        ):
                            m_calls = getattr(message, "tool_calls", None) or ()
                            m_content = getattr(message, "content", "")
                            attempting = any(
                                c.get("name") in (plan_tools | mutating_names)
                                for c in m_calls
                            ) or (
                                isinstance(m_content, str)
                                and marked_plan_files(m_content)
                            )
                            if not attempting:
                                raise error(
                                    f"BLOCKED: {label} stalled after {len(seen_model_messages)} "
                                    "model calls with neither a plan nor an edit",
                                    recoverable_stall=True,
                                )

            generation = edit_generation
            if inspection and key in earlier:
                previous = earlier[key]
                nudge = (
                    "Do not retry this exact path; check for a package __init__.py or different filename."
                    if previous.status == "error"
                    and previous.content.startswith((FILE_NOT_FOUND, "Not a file:"))
                    else "make the planned edit or report DONE/BLOCKED."
                )
                return previous.model_copy(
                    update={
                        "id": None,
                        "tool_call_id": call["id"],
                        "content": (
                            f"Already called with these args. Cached result below; {nudge}\n"
                            + previous.content
                        ),
                    }
                )
            calls += 1
            if calls > limit:
                raise error(
                    f"BLOCKED: {label} tool budget exhausted ({limit} calls)",
                    recoverable_stall=True,
                )
            if (
                bound_exploring
                and (first_edit_writes is None or first_edit_writes)
                and inspection
            ):
                # Calls batched with the nudged one get the nudge too, so the
                # model sees it before the hard stop.
                if nudged is None or message is not nudged:
                    explored += 1
                    if explored >= EXPLORE_LIMIT:
                        raise error(
                            f"BLOCKED: {label} made {explored} inspection calls "
                            "without editing",
                            recoverable_stall=True,
                        )
                if explored == EXPLORE_NUDGE:
                    nudged = nudged or message
                    return ToolMessage(
                        content=(
                            f"{explored} inspection calls without an edit. You have "
                            "enough context: make the planned edit now with "
                            "edit_file or write_file, or explain the blocker and "
                            "end with the BLOCKED #<issue> line."
                        ),
                        tool_call_id=call["id"],
                        status="error",
                    )
            if not inspection and call["name"] != "run_check":
                seen[key] = seen.get(key, int(key in acknowledged)) + 1
                if repair and seen[key] > REPAIR_REPEAT_LIMIT:
                    raise error(
                        f"BLOCKED: {label} repeated identical {call['name']} call "
                        f"{seen[key]}x in repair without progress; stopping instead "
                        f"of burning the budget",
                        recoverable_stall=True,
                    )
                if seen[key] > 1:
                    content = (
                        "Already called with these args without a successful edit. "
                        "Use the earlier result, fix the code, or finish with the blocker."
                    )
                    if key in earlier:
                        if (
                            first_edit_writes is not None
                            and call["name"] == "edit_file"
                        ):
                            content += "\nFor a planned existing file, use replace_lines instead."
                        content += "\nEarlier result:\n" + earlier[key].content
                    return ToolMessage(
                        content=content,
                        tool_call_id=call["id"],
                        status="error",
                    )
        result = handler(request)
        with lock:
            if (
                isinstance(result, ToolMessage)
                and isinstance(result.content, str)
                and (not inspection or generation == edit_generation)
            ):
                earlier[key] = result
            if is_applied_replay(call, result):
                seen.pop(key, None)
                acknowledged.add(key)
            elif is_file_mutation(call, result):
                edit_generation += 1
                seen.clear()
                acknowledged.clear()
                earlier.clear()
                explored = 0
                nudged = None
                has_plan_or_edit = True
                seen_model_messages.clear()
            elif call.get("name") in plan_tools:
                has_plan_or_edit = True
        return result

    return bound_calls


def initial_progress_audit_middleware(
    written_files=None, limit=INITIAL_STALL_CALL_LIMIT
):
    return coder_tool_middleware(
        first_edit_writes=written_files, stall_call_limit=limit
    )


# deep_chat HITL rails, coder-side: propose_plan pauses for
# approve/reject exactly like propose_action; the pause blob,
# resume payload, and verdict mapping reuse deep_chat's helpers
# (imported, not forked — deep_chat itself is untouched).
CODER_INTERRUPT_ON = {
    "propose_plan": {
        "allowed_decisions": ["approve", "reject"],
        "description": "Review the implementation plan before it runs.",
    }
}


def build_plan_tool():
    """propose_plan tool: formats one implementation plan. Venv-only."""
    from langchain_core.tools import tool  # noqa: E402

    @tool
    def propose_plan(plan: str) -> str:
        """Propose the implementation plan for this task (human-approved).

        Call exactly once with the numbered plan (steps + files +
        checks each), then STOP and wait for the human's
        approve/reject decision. Never writes anything.

        Args:
            plan: The full plan text, from PLAN: onward.
        """
        _ok, text = validate_plan(plan)
        return text

    return propose_plan


def assert_inside(worktree_root, path):
    """Real path inside worktree_root, else ValueError (escape blocked)."""
    root = os.path.realpath(worktree_root)
    full = os.path.realpath(os.path.join(root, path))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError(f"path escapes worktree: {path!r}")
    return full
