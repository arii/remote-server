"""Prompt construction and planning guidance for the session coder."""

import os
import re
import subprocess

from backend.shared.s5tools import (
    active_checkout_path,
)


VERIFY_NUDGE = (
    "No passing run_check was recorded for your edits. Run the "
    "checks for your edits with run_check and fix any failures; "
    "do not finish without a passing run. Invoke actual function tools; "
    "printing JSON commands does not execute them."
)

TERMINAL_NUDGE = (
    "Your last reply omitted the required status line. Reply with your summary "
    "and end with DONE #<issue> or BLOCKED #<issue>, using the issue number "
    "from the task. Do not make additional changes in this reply."
)

CODER_RULES = """You are implementing the task below in the checkout at {worktree}. Rules:
- File paths are repo-relative like frontend/src/views/NowView.tsx; never use absolute paths or a leading /.
- Start at the task's named files or find the relevant lines with grep. Never list the parent checkout.
- Only change files the task needs; when a scope list is given, stay inside it.
- Read the specific lines needed for the next edit. Once you identify an in-scope change, make that edit before inspecting unrelated files. Keep diffs minimal and match surrounding style.
- Invoke tools through the function-calling interface. Never print JSON commands or pretend a prose command executed.
- Do NOT commit, push, or open PRs; leave changes in the working tree.
- End with a short summary: files changed + verification run, then a final DONE #<issue> or BLOCKED #<issue> line."""

# Plan-then-implement (#654): deterministic multi-file bar, no LLM
# judge. CODER_PLAN=always forces planning, =never skips it.
PLAN_ENV = "CODER_PLAN"
PLAN_LIMIT = 8000

# File-like tokens: a path with a slash, or a name with a
# letter-led extension (so v1.2 never counts). URLs are stripped
# first; e.g./i.e. are stoplisted. A heuristic: prose with two
# dotted abbreviations still plans (harmless — one approval step),
# and CODER_PLAN=never escapes it.
FILE_TOKEN_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+"
    r"|[A-Za-z0-9_-]+\.[A-Za-z][A-Za-z0-9]{0,4})\b"
)
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
PROSE_ABBREVS = frozenset({"e.g", "i.e"})

PLAN_PROMPT = """Before writing any code, produce an implementation plan for the task below. Call the propose_plan tool exactly once with your plan, then stop. Do not call any other tool. Do not write or edit any file.

Plan shape — numbered steps naming edit files:
PLAN:
1. <step> [files: <paths>]
2. ...

Task:
{brief}"""

# Replan/runbook skill for the plan + validated_replanner loop. The
# registry tolerates a missing skills dir (worktrees), yielding PLAN_PROMPT
# unchanged.
try:
    import skills_registry as _skills_registry

    PLAN_PROMPT = _skills_registry.SkillsRegistry().inject_skills_for_node(
        "validated_replanner_node", PLAN_PROMPT
    )
except Exception:
    pass

PLAN_NUDGE = (
    "Call the propose_plan tool now with your numbered plan "
    "(steps + files + checks each). Do not write code."
)


def files_named(*texts):
    """Distinct file-like tokens across texts (URLs stripped). Pure."""
    found = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        scrubbed = URL_RE.sub(" ", text)
        for match in FILE_TOKEN_RE.findall(scrubbed):
            if match.lower() not in PROSE_ABBREVS:
                found.add(match)
    return sorted(found)


def needs_plan(brief, context=""):
    """True when the brief clears the planning bar. Pure.

    CODER_PLAN=always forces planning, =never skips it; otherwise
    2+ distinct file-like tokens in brief+context trigger a plan, as
    does any investigation verb when files fall short (#1235).
    """
    mode = os.environ.get(PLAN_ENV, "").strip().lower()
    if mode == "always":
        return True
    if mode == "never":
        return False
    if len(files_named(brief, context)) >= 2:
        return True
    text = " ".join(t for t in (brief, context) if isinstance(t, str))
    return bool(
        re.search(
            r"\b(find|locate|search|grep|explore|investigate|trace|audit"
            r"|discover|what|where)\b",
            text,
            re.IGNORECASE,
        )
    )


def validate_plan(plan):
    """Validate a propose_plan payload. Returns (ok, text). Pure."""
    if not isinstance(plan, str) or not plan.strip():
        return False, "REJECTED: plan must be non-empty text"
    if len(plan) > PLAN_LIMIT:
        return False, (f"REJECTED: plan is too long (max {PLAN_LIMIT} chars)")
    return True, "PLAN recorded:\n" + plan.strip()


def marked_plan_files(plan):
    return files_named(*re.findall(r"\[files:\s*([^\]]+)\]", plan, re.I))


def plan_path_hints(worktree, brief, *, scope=None):
    """Show paths that actually exist, without sending a repository-wide listing."""
    subject = brief.split("### Grounded Code Context (RAG):", 1)[0]
    terms = set(re.findall(r"[a-z]{4,}", subject.lower()))
    if scope is not None:
        scope = {(os.path.dirname(path), os.path.splitext(path)[1]) for path in scope}
        if not scope:
            return ""
    listing = subprocess.run(
        ["git", "-C", worktree, "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode:
        return ""
    matches = []
    for path in listing.stdout.split("\0"):
        if (
            scope is not None
            and (os.path.dirname(path), os.path.splitext(path)[1]) not in scope
        ):
            continue
        words = set(re.findall(r"[a-z]{4,}", path.lower()))
        score = len(words & terms)
        if score:
            matches.append((-score, path))
    paths = []
    for _, path in sorted(matches):
        try:
            target = active_checkout_path(worktree, path)
        except ValueError:
            continue
        if os.path.isfile(target):
            paths.append(path)
            if len(paths) == 30:
                break
    return "\n".join(paths)


def build_system(worktree, context):
    """Coder rules plus spawner context, static head first.

    The rules block is identical every turn; per-task context varies,
    so the stable head stays first and the dynamic context trails the
    separator. Any provider-side prefix cache then survives new tasks.
    """
    rules = CODER_RULES.format(worktree=worktree)
    if context and context.strip():
        return rules + "\n\n---\n\n" + context.strip()
    return rules


def _model_text(reply):
    """Text out of a model reply (content str or message object)."""
    if isinstance(reply, str):
        return reply
    return str(getattr(reply, "content", reply) or "")


def _inject_replanner_skills():
    """Node-targeted skills for validated_replanner_node at replan
    time (import-time PLAN_PROMPT injection is static; the replan
    context must re-query the registry). Returns "" when the registry
    is unavailable or has nothing for the node."""
    try:
        import skills_registry as _skills_registry

        injected = _skills_registry.SkillsRegistry().inject_skills_for_node(
            "validated_replanner_node", PLAN_PROMPT
        )
        return injected if injected != PLAN_PROMPT else ""
    except Exception:
        return ""
