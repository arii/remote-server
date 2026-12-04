"""Shared CLI entrypoint helpers for deep-agent/ scripts and the backend.

Stdlib-only: safe to import from system python3 (validators, readers)
as well as the venv entrypoints. Only patterns repeated 3+ times
across the entrypoints live here; one-off validation stays local.

Helpers return exit codes instead of exiting, so main() functions
stay plain `-> int` and directly testable.
"""

import base64
import os
import sys


def deep_agent_dir():
    """Absolute path of the checkout's deep-agent/ directory.

    Derived from this file's location (no S5_CHECKOUT override): it
    names the source dir that holds the agent scripts and the default
    run-ledger state.
    """
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "deep-agent",
    )


def bootstrap():
    """Put deep-agent/ on sys.path so its flat sibling modules import.

    Idempotent. The shared modules live in backend/shared and import
    through the `backend` package (repo root on the path); the
    deep-agent scripts still import each other flat. Call it before
    importing those siblings.
    """
    here = deep_agent_dir()
    if here not in sys.path:
        sys.path.insert(0, here)


def repo_root():
    """Checkout root for this install (S5_CHECKOUT override).

    Derived from this file's location so worktree and non-production
    runs resolve their own checkout's .env and chroma_db instead of
    the production paths (#540): dotenv loading and the RAG index
    stay hermetic per checkout. Production behavior unchanged: there
    this file lives under the production checkout's backend/shared dir.
    """
    override = os.environ.get("S5_CHECKOUT", "")
    if isinstance(override, str) and override.strip():
        return override.strip()
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def usage_error(*lines):
    """Print usage lines to stderr. Returns 2 (caller: `return` it)."""
    for line in lines:
        print(line, file=sys.stderr)
    return 2


def sorry(message):
    """Print a Sorry line to stdout. Returns 1 (caller: `return` it).

    Exit-1 contract: the reply goes on stdout so the server's chunk
    readers (SSE/phone) show it; stderr-only output would be
    invisible to them.
    """
    print(message, flush=True)
    return 1


def b64decode(raw):
    """Decode a base64 argv payload to str, or None when invalid.

    Never raises: bad base64, non-UTF-8 bytes, and non-str input all
    yield None so the caller can fall through to its usage error.
    Note: like base64.b64decode, characters outside the alphabet are
    ignored, so "!!!" decodes to "" (callers still reject it downstream
    as an empty payload).
    """
    try:
        if not isinstance(raw, str):
            return None
        return base64.b64decode(raw).decode()
    except Exception:
        return None


DEEP_CODER_RETIRED = "Deep-coder execution is retired. Use the BoomTick issue-coder skill for approved work."


def main(argv=None, *, task_id=None, attempt_id=None, issue_comments=()):
    return usage_error(DEEP_CODER_RETIRED)


def json_dumps(payload):
    """Compact JSON for CLI output (stdlib, testable)."""
    import json as _json

    return _json.dumps(payload, indent=2)


if __name__ == "__main__":
    sys.exit(main())
