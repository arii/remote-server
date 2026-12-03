"""Session coder: implement a task brief inside a worktree (disk writes).

Spawner-compatible executor CLI (replaces pi): the session supervisor
runs ``coder -p --system-prompt <ctx> [--model M] <brief>`` with
cwd=worktree. The agent gets real file tools rooted at the worktree
(FilesystemBackend, virtual_mode) plus a scoped run_check tool for
tests/lint; no shell otherwise. It never commits, pushes, or opens
PRs — the pipeline (submit-pr) does that after the scope gate.

Plan-then-implement (#654): briefs naming 2+ files (or
CODER_PLAN=always) pause after a planning step with the standard
``INTERRUPT:`` blob and exit 3; ``coder --resume approve|reject
--thread T`` continues or aborts the same thread. Single-file
briefs skip planning (CODER_PLAN=never forces the skip).

Safety layers: worktree root enforced by virtual_mode; run_check runs
an allowlisted command set with cwd pinned and output capped; the
planning agent denies all file writes, so zero writes land before
plan approval; scope is enforced at submit, not mid-run.

Stdout contract: progress goes to stderr; stdout carries the final
summary only (or the INTERRUPT blob on a plan pause). Exit 0 on
success, 1 with a Sorry line on failure, 3 on plan pause.
Every run is traced + ledgered (recorder totals, like deep_chat).

Env: CODER_TIMEOUT (wall seconds, default 1800; also the plan
freshness cap on resume), CODER_THINK (enable thinking where supported),
CODER_THINK=1
(Ollama thinking traces), CODER_VERIFY_ROUNDS (verify re-prompts,
default 2, 0 disables), CODER_PLAN (always|never|unset auto),
plus the model_router knobs (ASK_MODEL, OLLAMA_URL, NEBIUS_*).
"""

import argparse
import contextvars
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time

from backend.shared import cli

cli.bootstrap()

from backend.shared.s5tools import (  # noqa: E402
    verification_guidance,
)

from coder_prompts import (  # noqa: E402
    PLAN_LIMIT,
    PLAN_NUDGE,
    PLAN_PROMPT,
    TERMINAL_NUDGE,
    VERIFY_NUDGE,
    _inject_replanner_skills,
    _model_text,
    build_system,
    files_named,
    needs_plan,
    plan_path_hints,
)
from coder_tools import (  # noqa: E402
    CODER_FILE_TOOL_DESCRIPTIONS,
    CODER_INTERRUPT_ON,
    CORRECTION_OUTPUT_LIMIT,
    CoderBudgetExceeded,
    INITIAL_MODEL_LIMIT,
    REPAIR_MODEL_LIMIT,
    REPAIR_TOOL_LIMIT,
    _omit_tail,
    build_edit_tool,
    build_filesystem_backend,
    build_grep_tool,
    build_plan_tool,
    build_replace_lines_tool,
    build_write_tool,
    coder_tool_middleware,
    implementation_tool_middleware,
    is_call_cap,
    provider_retry_middleware,
    symbol_hints,
    worktree_file_middleware,
)
from coder_verification import (  # noqa: E402
    StalledVerificationFailed,
    WriteTracker,
    build_check_tool,
    existing_implementation_files,
    gate_spec_markdown,
    implementation_failure,
    run_configured_verification,
    run_with_verify,
    terminal_contract,
    trace_has_dither,
    trace_verification_evidence,
    verify_rounds,
)

HERE = os.path.dirname(os.path.abspath(__file__))
CODER_DB = os.path.join(HERE, ".coder_threads", "coder.db")

DEFAULT_TIMEOUT = 1800
RECURSION_LIMIT = int(
    os.environ.get(
        "CODER_RECURSION_LIMIT", str(4 * (REPAIR_MODEL_LIMIT + REPAIR_TOOL_LIMIT))
    )
)


def parse_args(argv):
    """Spawner-shaped argv: -p --system-prompt CTX BRIEF.

    --resume approve|reject continues a paused plan thread (brief
    then becomes an optional override for the ledgered brief).
    """
    parser = argparse.ArgumentParser(prog="coder")
    parser.add_argument("-p", action="store_true")
    parser.add_argument("--system-prompt", default="")
    parser.add_argument("--worktree", default=None)
    parser.add_argument("--thread", default=None)
    parser.add_argument("--resume", default=None, choices=["approve", "reject"])
    parser.add_argument("brief", nargs="?")
    args = parser.parse_args(argv)
    if not args.brief and not args.resume:
        parser.error("BRIEF is required")
    return args


def build_model(model_override=None, *, stage="coder"):
    """LLM via model_router (Ollama no-think default). Venv-only."""
    from backend.shared import model_router  # noqa: E402

    spec = model_router.resolve_llm()
    if model_override:
        spec = dict(spec, model=model_override)
    think = os.environ.get("CODER_THINK", "") == "1"
    return model_router.build_chat_model(spec=spec, think=think, stage=stage)


def _default_plan_fn(brief, worktree_root, context):
    """Out-of-the-box planner: model proposes plan + files, parsed
    deterministically. Injectable seam is build_model (monkeypatch in
    tests); the graph signature stays (brief, root, context)."""
    context = dict(context or {})
    model, spec = build_model(stage="plan")
    skills = (context.get("skills") or "").strip()
    skills_block = "\n\n---\n\nSkills:\n" + skills if skills else ""
    generated_spec = context.get("generated_spec_path")
    editable = context.get("allowed_files")
    scope_block = (
        f"\n\nThe pipeline already writes {generated_spec} from the brief below. "
        "It is read-only; do not include any docs/specs/ file in [files: ...]."
        + (
            "\nEditable Allowed Files: " + ", ".join(sorted(editable))
            if editable
            else ""
        )
        if generated_spec
        else ""
    )
    path_hints = (
        plan_path_hints(
            worktree_root,
            brief,
            scope=editable
            if editable is not None
            else files_named(brief.split("### Grounded Code Context (RAG):", 1)[0]),
        )
        if context.get("first_edit_plan")
        else ""
    )
    paths_block = (
        "\n\nName concrete repo-relative implementation files, not symbols or the "
        "already-written spec. Use real paths from context; only name a missing "
        "file if you intend to create it in an existing directory."
        f"\n\nRelevant tracked paths:\n{path_hints}"
        if path_hints
        else ""
    )
    prompt = (
        "Propose an implementation plan for this brief. "
        "Reply with a numbered step list, one step per line, each "
        "naming edit targets like [files: path1, path2]. "
        "Put files used only for verification in [verify_only: path1, path2], "
        "not in [files: ...]. Stay within Allowed Files for edits. "
        "Check whether existing code, including delegated behavior, meets the "
        "criteria; list candidate targets but only edit them if needed. "
        "Use existing verification coverage unless the acceptance criteria "
        "explicitly require a new test within Allowed Files. "
        "Keep it to the brief; no questions."
        f"{skills_block}"
        f"{scope_block}"
        f"{paths_block}"
        f"\n\nBrief:\n{brief}\n\nErrors so far:\n{context.get('errors', [])}"
        f"\n\nRepair notes:\n{context.get('repair_notes', '')}"
    )
    reply = None
    error = ""
    started = time.time()
    recorder = None
    if spec.get("model"):
        from backend.shared import ledger
        import observe

        thread = context.get("thread_id") or f"coder-plan-{time.time_ns()}"
        recorder = observe.TraceRecorder(
            observe.default_trace_path("coder_plan", thread)
        )
        recorder.run_start("coder.py", thread, spec["model"])
        recorder.model_request(1)
    try:
        reply = model.invoke(prompt)
    except Exception as exc:
        error = exc
        raise
    finally:
        if recorder is not None:
            messages = [reply] if reply is not None else []
            usage = ledger._usage_total(messages)
            if error:
                usage = ledger.error_usage(error)
            known = bool(getattr(reply, "usage_metadata", None)) or bool(
                (getattr(reply, "response_metadata", None) or {}).get(
                    "prompt_eval_count"
                )
            )
            recorder.model_response(usage)
            recorder.run_end(ok=reply is not None)
            recorder.close()
            ledger.record(
                "coder.py",
                spec["model"],
                thread,
                messages,
                started,
                usage=usage,
                provider=spec.get("provider"),
                extra={
                    "stage": "code",
                    "phase": "plan",
                    "llm_call": usage.get("not_dispatched") is not True,
                    "usage_missing": not known,
                    "trace": recorder.path,
                    **({"error": type(error).__name__} if error else {}),
                },
            )
    text = _model_text(reply)
    return {
        "plan": text.strip(),
        "allowed_files": files_named(text),
        "verification_commands": [],
        "model_spec": spec,
    }


def _default_implement_fn(brief, plan, worktree_root, errors):
    """Out-of-the-box implementer: model returns notes text."""
    model, _spec = build_model()
    prompt = (
        "Implement this plan in the worktree using the repo tools. "
        "Reply with short implementation notes when done.\n\n"
        f"Brief:\n{brief}\n\nPlan:\n{plan}\n\n"
        f"Worktree: {worktree_root}\nErrors so far: {errors}"
    )
    return _model_text(model.invoke(prompt)).strip()


def build_agent(
    worktree,
    system,
    model=None,
    recorder=None,
    checkpointer=None,
    tools=None,
    interrupt_on=None,
    permissions=None,
    spec=None,
    written_files=None,
    repair=False,
    repo=None,
    planning=False,
    thread_floor=0,
    call_cap=None,
    first_edit=None,
    correction=False,
):
    """create_deep_agent coder: disk backend rooted at worktree. Venv-only.

    thread_floor is the model-call count already checkpointed on this
    thread (a resumed turn); the turn gets the usual limit on top of it,
    clipped to call_cap when the parent budget has less left.

    tools defaults to [run_check]; interrupt_on/permissions pass
    through to create_deep_agent (the plan agent denies writes and
    pauses on propose_plan; the implement agent leaves all three
    defaulted, exactly as before). spec is the model_router spec the
    model was built from: when given, the default general-purpose
    subagent is disabled for it, so the read-only-until-submit
    contract holds for the whole harness (no task hop with ungated
    file tools around the submit scope gate). (#539)
    """
    from deepagents import create_deep_agent  # noqa: E402
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from langchain.agents.middleware import ModelCallLimitMiddleware

    from backend.shared import model_router  # noqa: E402

    if model is None:
        model, _ = build_model()
    if spec is not None:
        model_router.disable_general_purpose(spec)

    backend = build_filesystem_backend(worktree)
    middleware = [
        worktree_file_middleware(
            worktree, written_files, repo=repo, edit_scope=first_edit
        )
    ]
    filesystem = FilesystemMiddleware(
        backend=backend,
        custom_tool_descriptions=CODER_FILE_TOOL_DESCRIPTIONS,
        tools=["read_file"]
        if correction
        else [
            "ls",
            "read_file",
            "write_file",
            *(["edit_file"] if planning else []),
            "delete",
            "glob",
        ],
    )
    middleware.insert(0, filesystem)
    if written_files is not None and not correction:
        middleware.append(
            implementation_tool_middleware(
                written_files, first_edit if not repair else None
            )
        )
    middleware.append(provider_retry_middleware())
    middleware.insert(
        0,
        coder_tool_middleware(
            repair=repair,
            planning=planning,
            first_edit_writes=written_files if first_edit is not None else None,
            written_files=written_files,
            correction=correction,
        ),
    )
    if not planning and os.environ.get("PIPELINE_REQUIRE_RECEIPTS") != "1":
        middleware.insert(
            0,
            ModelCallLimitMiddleware(
                thread_limit=thread_floor
                + min(
                    REPAIR_MODEL_LIMIT if repair or correction else INITIAL_MODEL_LIMIT,
                    INITIAL_MODEL_LIMIT if call_cap is None else call_cap,
                ),
                exit_behavior="error",
            ),
        )
    if recorder is not None:
        import observe  # noqa: E402

        middleware = observe.trace_middleware(recorder) + middleware
    if correction:
        from langchain.agents import create_agent

        existing = dict(first_edit or ())
        existing.update({path: True for path in written_files or ()})
        return create_agent(
            model=model,
            tools=[
                build_grep_tool(worktree),
                build_edit_tool(backend),
                build_replace_lines_tool(backend, existing),
                build_write_tool(backend),
            ],
            system_prompt=system,
            checkpointer=checkpointer,
            middleware=middleware,
        )
    if tools is None:
        default_tools = [build_check_tool(worktree, written_files, repo)]
    else:
        default_tools = list(tools)
    default_tools.append(build_grep_tool(worktree))
    if not planning:
        default_tools.append(
            build_edit_tool(backend, allow_replace_all=first_edit is None)
        )
    if first_edit is not None:
        default_tools.append(build_replace_lines_tool(backend, first_edit))
    return create_deep_agent(
        model=model,
        tools=default_tools,
        system_prompt=system,
        backend=backend,
        interrupt_on=interrupt_on,
        permissions=permissions,
        checkpointer=checkpointer,
        middleware=middleware,
    )


def build_plan_agent(
    worktree, system, model=None, recorder=None, checkpointer=None, spec=None
):
    """Planning agent: propose_plan only, writes denied, pauses on it.

    Same model/backend/threading as the implement agent; the write
    deny (FilesystemPermission, like deep_chat's harness gate) is
    what guarantees zero file writes before approval. spec passes
    through to build_agent for the general-purpose disable. Venv-only.
    """
    from deepagents.middleware.filesystem import (  # noqa: E402
        FilesystemPermission,
    )

    return build_agent(
        worktree,
        system,
        model=model,
        recorder=recorder,
        checkpointer=checkpointer,
        tools=[build_plan_tool()],
        interrupt_on=dict(CODER_INTERRUPT_ON),
        permissions=[
            FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")
        ],
        spec=spec,
        planning=True,
    )


def _timeout():
    try:
        return max(60, int(os.environ.get("CODER_TIMEOUT", DEFAULT_TIMEOUT)))
    except ValueError:
        return DEFAULT_TIMEOUT


def run_bounded(fn, timeout):
    """Run fn() on a daemon thread with a wall-clock timeout.

    Replaces ThreadPoolExecutor + future.result(timeout) inside a
    `with` block: on timeout that pattern's __exit__ calls
    shutdown(wait=True), which blocks until the stuck worker
    finishes — the TimeoutError handler never runs and the cap is
    unenforceable exactly when it matters (#514). The daemon worker
    here never blocks the caller or interpreter exit: on timeout
    this raises TimeoutError immediately, the caller closes the
    recorder/ledgers the error/Sorry-exits, and the process exits
    even with the worker still stuck. A stuck worker may still race
    the recorder close or the sqlite handle on its way out; those
    errors die with the worker thread, never with the timeout path.
    """
    box = {}

    def _target():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller
            box["error"] = exc

    context = contextvars.copy_context()
    worker = threading.Thread(target=lambda: context.run(_target), daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"timed out after {timeout}s")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def extract_reply(result):
    """Best-effort final-message text from an agent result. Never raises."""
    try:
        out_messages = result.get("messages", []) if result else []
        if out_messages:
            last = out_messages[-1]
            content = getattr(last, "content", last)
            text = content if isinstance(content, str) else json.dumps(content)[:2000]
            return text.strip()
    except Exception:  # noqa: BLE001 - summary best effort
        pass
    return ""


def run_coder(
    worktree,
    brief,
    system,
    thread,
    timeout,
    *,
    repair_files=(),
    repair=False,
    model_tier=None,
    model_override=None,
    catalog=None,
    repo=None,
    call_budget=None,
    meter=None,
    first_edit=None,
    verify_only=(),
    cli_fallback=None,
    issue=None,
    run_id=None,
    stage="code",
    cli_verify_fn=None,
    verify_stalls=False,
    prior_files=(),
):
    """Run one coding turn and surface terminal failures without another model turn."""
    from backend.shared import model_router

    meter = meter if meter is not None else {}
    meter.setdefault("calls", 0)
    kwargs = dict(
        repair_files=repair_files,
        repair=repair,
        model_tier=model_tier,
        model_override=model_override,
        catalog=catalog,
        repo=repo,
        meter=meter,
        first_edit=first_edit,
        verify_only=verify_only,
        prior_files=prior_files,
    )
    issue_ref = re.search(r"#\d+\b", issue or brief)
    if issue_ref:
        kwargs["issue_ref"] = issue_ref[0]
    if verify_stalls:
        kwargs["verify_stalls"] = True
    deadline = time.monotonic() + timeout
    try:
        return _run_coder_attempt(
            worktree,
            brief,
            system,
            thread,
            timeout,
            deadline=deadline,
            call_cap=None if call_budget is None else call_budget - meter["calls"],
            **kwargs,
        )
    except Exception as error:
        if first_edit is not None or not model_router.is_retryable_error(error):
            raise
        result = _try_cli_fallback(
            [error],
            config=cli_fallback,
            issue=issue,
            run_id=run_id,
            stage=stage,
            thread=thread,
            brief=brief,
            worktree=worktree,
            deadline=deadline,
            verify_fn=cli_verify_fn,
        )
        if result is not None:
            return result
        raise


def _try_cli_fallback(
    twt_errors,
    *,
    config,
    issue,
    run_id,
    stage,
    thread,
    brief,
    worktree,
    deadline,
    verify_fn,
):
    """Try the opt-in CLI fallback after classified TwT failures.

    Returns the CLI attempt result on success, else None (the caller
    re-raises the original TwT error). Never raises: a blocked or
    failed CLI attempt must not mask the TwT failure that triggered
    it. The attempt id is stable per implement() call (thread) so a
    restart never double-spawns the same attempt.
    """
    if config is None or not config.enabled:
        return None
    if issue is None or run_id is None:
        return None
    import cli_fallback

    trigger = cli_fallback.classify_twt_failure(twt_errors)
    if trigger is None:
        return None
    from backend.shared import model_router

    if model_router.local_only():
        return None
    repo, sep, number = (issue or "").rpartition("#")
    if not sep or not repo or not number.isdigit():
        return None
    try:
        return cli_fallback.run_cli_fallback(
            config=config,
            issue=issue,
            run_id=run_id,
            stage=stage,
            attempt_id=f"{thread}-cli-{trigger}",
            trigger=trigger,
            brief=brief,
            worktree=worktree,
            deadline=deadline,
            repo=repo,
            number=int(number),
            verify_fn=verify_fn,
        )
    except cli_fallback.Blocked as exc:
        print(f"CLI fallback blocked: {exc}", file=sys.stderr, flush=True)
        return None
    except Exception as exc:  # noqa: BLE001 - CLI failure must not mask the TwT error
        print(
            f"CLI fallback failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return None


def _run_coder_attempt(
    worktree,
    brief,
    system,
    thread,
    timeout,
    *,
    repair_files=(),
    repair=False,
    model_tier=None,
    model_override=None,
    catalog=None,
    repo=None,
    prior_files=(),
    deadline=None,
    thread_floor=0,
    call_cap=None,
    meter=None,
    first_edit=None,
    verify_only=(),
    prior_tracker=None,
    issue_ref="",
    verify_stalls=False,
    correction=False,
):
    """Invoke the coder with a verify gate.

    Returns (summary, usage, calls, started, label, trace, verified,
    verify_rounds). Re-prompt for incomplete verification up to the
    configured bound. Ask for a missing status line only after verification
    passes. Venv-only.
    """
    import observe  # noqa: E402
    from langchain_core.messages import HumanMessage  # noqa: E402

    import deep_chat  # noqa: E402
    from backend.shared import ledger  # noqa: E402

    started = time.time()
    deadline = time.monotonic() + timeout if deadline is None else deadline
    system = f"{system}\n\n{verification_guidance(repo)}"
    model, spec = build_model(model_override)
    recorder = observe.TraceRecorder(observe.default_trace_path("coder", thread))
    if meter is not None:
        meter["trace"] = recorder.path
    label = f"{spec['provider']}:{spec['model']}"
    marker = " (tier=strong)" if model_tier == "strong" else ""
    print(f"coder via {label}{marker}", file=sys.stderr, flush=True)
    recorder.run_start("coder.py", thread, label + marker)
    invocation_started = False
    written_files = WriteTracker() if prior_tracker is None else prior_tracker
    written_files.planned_files.update(first_edit or ())
    written_files.verify_only.update(verify_only)
    written_files.update(prior_files)

    def verified_completion(reason):
        if not written_files.verified(worktree, repo):
            return ""
        paths = sorted(written_files)
        reply = f"Auto-completed: verified edits to {', '.join(paths)}."
        if issue_ref:
            reply += f"\nDONE {issue_ref}"
        recorder.event(
            "coder_verdict", ok=True, auto_completed=True, reason=reason, summary=reply
        )
        return reply

    def account_attempt():
        if meter is not None:
            meter["calls"] = meter.get("calls", 0) + recorder.model_calls
            if written_files.checks or meter.get("verification_traces"):
                meter.setdefault("verification_traces", []).append(recorder.path)

    def fail(error, reply=""):
        if not invocation_started:
            error.llm_not_dispatched = True
        error_usage = ledger.error_usage(error)
        if "reported_cost_usd" in error_usage:
            recorder.model_response(error_usage)
        if not recorder.terminated:
            recorder.termination(observe.classify_termination(error))
        recorder.run_end(False)
        recorder.close()
        usage, calls = recorder.totals()
        account_attempt()
        pre_dispatch = (
            not (usage or {}).get("total_tokens")
            and not (usage or {}).get("twt_trace_ids")
            and not error_usage.get("twt_trace_ids")
        )
        if pre_dispatch:
            usage = dict(usage or {}, reported_cost_usd=0.0)
        ledger.record(
            "coder.py",
            spec["model"],
            thread,
            [
                {"role": "user", "content": brief},
                {"role": "assistant", "content": reply},
            ],
            started,
            provider=spec["provider"],
            usage=usage,
            calls=calls,
            extra={
                "error": f"{type(error).__name__}: {error}",
                "worktree": worktree,
                "trace": recorder.path,
                "verified": False,
                "llm_call": (
                    False
                    if pre_dispatch
                    else (
                        invocation_started
                        or error_usage.get("not_dispatched") is not True
                    )
                ),
            },
        )

    try:
        if prior_files:
            brief = (
                "This worktree already has committed changes to these planned files: "
                + ", ".join(sorted(prior_files))
                + ". Inspect and verify them against the brief. Edit only what still "
                "needs changing; if the existing changes satisfy the brief, run the "
                "targeted checks and report DONE without rewriting them.\n\n" + brief
            )
        if (
            first_edit is not None
            and not prior_files
            and not repair
            and not thread_floor
        ):
            if not first_edit:
                raise CoderBudgetExceeded(
                    "BLOCKED: the approved plan names no usable implementation files"
                )
            targets = "\n".join(
                f"- {path} ({'read then edit' if exists else 'new file'})"
                for path, exists in first_edit.items()
            )
            brief = (
                "For files up to 400 lines, read the whole file in pages. "
                "For larger files, grep for the target symbol first and read the region "
                "you would edit with 30 lines on each side. Do not make an unrelated "
                "edit if the requested behavior is already present. To change code, use edit_file (one exact "
                "old_string/new_string replacement), replace_lines (whole "
                "lines, 1-based inclusive) or write_file (new file). A "
                "correct first edit beats a fast one: re-read any region "
                "you are unsure about instead of guessing line numbers or "
                "indentation. If you cannot safely edit, report "
                "the blocker.\n" + targets + "\n\n" + brief
            )
            hints = symbol_hints(worktree, brief, first_edit)
            if hints:
                brief += "\n\nSymbol locations (use grep to confirm):\n" + hints
        if not correction:
            brief = (
                "First check whether the current worktree already satisfies all acceptance "
                "criteria. Follow relevant imports to confirm delegated behavior. "
                "If the criteria are met, do not edit anything. Use grep or read_file to gather "
                "evidence, report specific paths and findings, and "
                f"end with DONE {issue_ref or '#<issue>'}. Targeted verification and audit "
                "will still run. If the criteria are not already met, implement them.\n\n"
                + brief
            )
        saver, _persistent, holder = deep_chat.open_checkpointer(CODER_DB)
        agent = build_agent(
            worktree,
            system,
            model=model,
            recorder=recorder,
            checkpointer=saver,
            spec=spec,
            written_files=written_files,
            repair=repair,
            repo=repo,
            thread_floor=thread_floor,
            call_cap=call_cap,
            first_edit=first_edit,
            correction=correction,
        )
        config = {"configurable": {"thread_id": thread}}

        def _invoke(msgs):
            nonlocal invocation_started
            invocation_started = True
            return agent.invoke(
                {"messages": msgs},
                config={**config, "recursion_limit": RECURSION_LIMIT},
            )

        declared_blocked = False
        already_satisfied = False

        def invoke_bounded(message):
            nonlocal declared_blocked, already_satisfied
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out after {timeout}s")
            result = run_bounded(
                lambda: _invoke([HumanMessage(content=message)]), remaining
            )
            reply = extract_reply(result)
            contract = terminal_contract(reply)
            declared_blocked = contract is not None and contract.group(1) == "BLOCKED"
            already_satisfied = (
                not (correction or written_files.mutations)
                and contract is not None
                and contract.group(1) == "DONE"
            )
            return result

        def latest_failed_check():
            checks = trace_verification_evidence(recorder.path, repo)
            return checks[-1] if checks and not checks[-1]["passed"] else None

        last_progress = None

        def is_stagnant():
            nonlocal last_progress
            try:
                cur_diff = subprocess.run(
                    ["git", "-C", worktree, "diff", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout
            except Exception:
                return False
            failed = latest_failed_check()
            progress = (
                hashlib.sha1(cur_diff.encode("utf-8", "replace")).hexdigest(),
                (
                    failed["command"],
                    hashlib.sha1(
                        failed["output"].encode("utf-8", "replace")
                    ).hexdigest(),
                )
                if failed
                else None,
            )
            stagnant = progress == last_progress
            last_progress = progress
            return stagnant

        rounds = 0

        def retry_verification():
            nonlocal rounds
            rounds += 1
            failed = latest_failed_check()
            prompt = VERIFY_NUDGE
            if failed:
                prompt += (
                    f"\n\nLatest failed run_check: {failed['command']}\n"
                    f"{_omit_tail(failed['output'], CORRECTION_OUTPUT_LIMIT)}"
                )
            return invoke_bounded(prompt)

        max_rounds = 0 if verify_stalls else verify_rounds()
        stall_reason = ""
        reply = ""
        try:
            if correction:
                reply = extract_reply(invoke_bounded(brief))
                verified = False
                contract = terminal_contract(reply)
                if contract is None or contract.group(1) == "DONE":
                    stall_reason = "targeted_verification_fix"
            else:
                result, rounds, verified = run_with_verify(
                    lambda: invoke_bounded(brief),
                    retry_verification,
                    lambda: (
                        declared_blocked
                        or already_satisfied
                        or written_files.verified(worktree, repo)
                    ),
                    max_rounds,
                    dithered=lambda: trace_has_dither(recorder.path),
                    check_stagnant=is_stagnant,
                )
                reply = extract_reply(result)
                verified = verified and not declared_blocked
                if terminal_contract(reply) is None and verified:
                    reply = extract_reply(invoke_bounded(TERMINAL_NUDGE))
                    verified = written_files.verified(worktree, repo)
                if not verified and not declared_blocked and verify_stalls:
                    stall_reason = "incomplete_targeted_verification"
        except Exception as error:
            if is_call_cap(error):
                stall_reason = "model_call_budget_exhausted"
            elif (
                verify_stalls
                and written_files
                and isinstance(error, CoderBudgetExceeded)
                and error.recoverable_stall
            ):
                stall_reason = "coder_tool_stall"
            else:
                raise
            completion = "" if correction else verified_completion(stall_reason)
            if not completion and not (verify_stalls and written_files):
                raise
            if completion:
                reply, verified = completion, True
                stall_reason = ""
        if stall_reason:
            completion = "" if correction else verified_completion(stall_reason)
            if not completion and verify_stalls and written_files:
                run_configured_verification(
                    worktree, written_files, repo, recorder, deadline
                )
                completion = verified_completion(stall_reason)
                if not completion:
                    raise StalledVerificationFailed(
                        "BLOCKED: configured checks did not verify the current edits"
                    )
            if completion:
                reply, verified = completion, True
        # Keep the checkpointer connection alive until the run returns.
        _ = holder
        if verified and repair_files:
            written_files.update(existing_implementation_files(worktree, repair_files))
        reason = implementation_failure(reply, written_files, verified)
        if reason:
            recorder.event("coder_verdict", ok=False, reason=reason)
            recorder.termination(
                "loop_detected" if trace_has_dither(recorder.path) else "gave_up"
            )
            raise RuntimeError(reason)
        recorder.run_end(True)
        recorder.close()
        usage, calls = recorder.totals()
        account_attempt()
        print(f"trace: {recorder.path}", file=sys.stderr)
        return reply, usage, calls, started, label, recorder.path, verified, rounds
    except BaseException as error:
        fail(error)
        error.coder_model_spec = {key: spec.get(key) for key in ("provider", "model")}
        error.coder_written_files = tuple(written_files)
        error.coder_write_tracker = written_files
        if isinstance(error, TimeoutError):
            raise RuntimeError(f"coder timed out after {timeout}s") from error
        raise


def latest_plan(thread):
    """Newest plan_pending ledger row for thread, or None. Never raises."""
    from backend.shared import ledger  # noqa: E402

    try:
        with open(ledger.current_path(), encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return None
    best = None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("script") != "coder.py":
            continue
        if entry.get("thread_id") != thread:
            continue
        if (entry.get("extra") or {}).get("coder_phase") != "plan_pending":
            continue
        best = entry
    if best is None:
        return None
    extra = best.get("extra") or {}
    return {
        "ts": best.get("ts"),
        "model": best.get("model") or "unknown",
        "brief": extra.get("brief") or "",
        "worktree": extra.get("worktree") or "",
        "system": extra.get("system") or "",
        "plan": extra.get("plan") or "",
        "trace": extra.get("trace") or "",
    }


def plan_is_stale(ts, now, cap):
    """True when a plan timestamp is older than cap seconds. Pure.

    Unparseable timestamps read as stale (fail closed: never
    implement from an undated plan).
    """
    try:
        age = float(now) - float(ts)
    except (TypeError, ValueError):
        return True
    return age > cap


def _plan_requests(pending):
    """action_requests of the first pending interrupt (defensive)."""
    try:
        value = pending[0].get("value") or {}
    except (AttributeError, IndexError, TypeError):
        return []
    if not isinstance(value, dict):
        return []
    requests = value.get("action_requests", []) or []
    return requests if isinstance(requests, list) else []


def plan_and_pause(worktree, brief, system, thread, timeout):
    """Planning phase: gated PLAN, then the standard INTERRUPT pause.

    Invokes the plan agent (writes denied); when propose_plan
    pauses, the plan is traced + ledgered as plan_pending and this
    returns deep_chat's exit-3 with the INTERRUPT blob on stdout.
    A model that never calls propose_plan (initial + one nudge)
    fails closed: plan_failed ledgered, Sorry, exit 1. Venv-only.
    """
    import observe  # noqa: E402
    from langchain_core.messages import (  # noqa: E402
        AIMessage,
        HumanMessage,
    )

    import deep_chat  # noqa: E402
    from backend.shared import ledger  # noqa: E402

    started = time.time()
    recorder = observe.TraceRecorder(observe.default_trace_path("coder_plan", thread))
    model, spec = build_model()
    label = f"{spec['provider']}:{spec['model']}"
    print(f"coder plan via {label}", file=sys.stderr, flush=True)
    recorder.run_start("coder.py", thread, label)
    saver, _persistent, holder = deep_chat.open_checkpointer(CODER_DB)
    agent = build_plan_agent(
        worktree, system, model=model, recorder=recorder, checkpointer=saver, spec=spec
    )
    config = {"configurable": {"thread_id": thread}}

    def _invoke(msgs):
        return agent.invoke(
            {"messages": msgs}, config={**config, "recursion_limit": RECURSION_LIMIT}
        )

    try:
        run_bounded(
            lambda: _invoke([HumanMessage(content=PLAN_PROMPT.format(brief=brief))]),
            timeout,
        )
        pending = deep_chat._pending_interrupts(agent, config)
        if not pending:
            run_bounded(lambda: _invoke([HumanMessage(content=PLAN_NUDGE)]), timeout)
            pending = deep_chat._pending_interrupts(agent, config)
    except TimeoutError:
        recorder.termination("infra_error")
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "coder.py",
            label,
            thread,
            [HumanMessage(content=brief)],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_failed",
                "trace": recorder.path,
                "error": f"plan timed out after {timeout}s",
            },
        )
        return cli.sorry(f"Sorry, the coder plan step timed out after {timeout}s.")
    except Exception as exc:  # noqa: BLE001 - sorry contract
        recorder.termination(observe.classify_termination(exc))
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "coder.py",
            label,
            thread,
            [HumanMessage(content=brief)],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_failed",
                "trace": recorder.path,
                "error": str(exc)[:200],
            },
        )
        return cli.sorry(f"Sorry, the coder plan step failed: {exc}")
    _ = holder
    if not pending:
        recorder.termination("gave_up")
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "coder.py",
            label,
            thread,
            [HumanMessage(content=brief)],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_failed",
                "trace": recorder.path,
                "error": "plan step did not call propose_plan",
            },
        )
        return cli.sorry("Sorry, the coder plan step produced no plan for approval.")
    plan_text = ""
    requests = _plan_requests(pending)
    if requests and isinstance(requests[0], dict):
        plan_text = (requests[0].get("args") or {}).get("plan") or ""
    recorder.event(
        "plan", plan_preview=str(plan_text)[:2000], interrupt_id=pending[0].get("id")
    )
    recorder.run_end(True)
    recorder.close()
    usage, calls = recorder.totals()
    print(f"trace: {recorder.path}", file=sys.stderr)
    ledger.record(
        "coder.py",
        label,
        thread,
        [HumanMessage(content=brief), AIMessage(content=plan_text or "(empty plan)")],
        started,
        extra={
            "worktree": worktree,
            "brief": brief,
            "system": system,
            "plan": str(plan_text)[:PLAN_LIMIT],
            "coder_phase": "plan_pending",
            "trace": recorder.path,
        },
        usage=usage,
        calls=calls,
    )
    return deep_chat._emit_interrupt(thread, pending)


def _implement_and_finish(worktree, brief, system, thread, timeout, extra=None):
    """run_coder plus the ledger row + stdout summary. Returns exit code."""
    from backend.shared import ledger  # noqa: E402
    from langchain_core.messages import (  # noqa: E402
        AIMessage,
        HumanMessage,
    )

    label = "unknown"
    try:
        (summary, usage, calls, started, label, trace, verified, rounds) = run_coder(
            worktree, brief, system, thread, timeout
        )
    except Exception as exc:  # noqa: BLE001 - sorry contract
        ledger.record(
            "coder.py",
            label,
            thread,
            [{"role": "user", "content": brief}],
            time.time(),
            extra={"worktree": worktree, "error": str(exc)[:200], **(extra or {})},
        )
        return cli.sorry(f"Sorry, the coder failed: {exc}")
    ledger.record(
        "coder.py",
        label,
        thread,
        [HumanMessage(content=brief), AIMessage(content=summary)],
        started,
        extra={
            "worktree": worktree,
            "trace": trace,
            "verified": verified,
            "verify_rounds": rounds,
            **(extra or {}),
        },
        usage=usage,
        calls=calls,
    )
    print(summary or "(empty summary)")
    return 0


def _cmd_resume(
    worktree_arg, thread, verdict, brief_override=None, system_prompt_override=None
):
    """Resume a paused coder plan. Returns an exit code.

    reject: ledger plan_rejected, no agent touched, no edits,
    exit 0 (a human decision, like deep_chat's resume-reject).
    approve: stale plans (older than CODER_TIMEOUT) abort as
    plan_stale with Sorry exit 1; fresh plans resume the SAME
    thread into the normal implement + verify path.
    """
    import observe  # noqa: E402
    from langchain_core.messages import (  # noqa: E402
        AIMessage,
        HumanMessage,
    )

    import deep_chat  # noqa: E402
    from backend.shared import ledger  # noqa: E402

    if verdict not in ("approve", "reject"):
        return cli.usage_error(f"bad verdict {verdict!r}: want 'approve'/'reject'")
    started = time.time()
    plan = latest_plan(thread)
    if plan is None:
        return cli.sorry(f"Sorry, no pending plan for thread {thread!r}.")
    worktree = os.path.abspath(worktree_arg or plan["worktree"] or os.getcwd())
    if not os.path.isdir(worktree):
        return cli.sorry(f"Sorry, no worktree at {worktree}.")
    if verdict == "reject":
        recorder = observe.TraceRecorder(
            observe.default_trace_path("coder_resume", thread)
        )
        recorder.run_start("coder.py", thread, plan["model"])
        recorder.event("plan_decision", verdict="reject")
        recorder.run_end(True)
        recorder.close()
        ledger.record(
            "coder.py",
            plan["model"],
            thread,
            [
                HumanMessage(content=plan["brief"] or "(brief unavailable)"),
                AIMessage(content="plan rejected"),
            ],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_rejected",
                "trace": recorder.path,
            },
        )
        print("plan rejected, no changes made")
        return 0
    timeout = _timeout()
    if plan_is_stale(plan["ts"], time.time(), timeout):
        ledger.record(
            "coder.py",
            plan["model"],
            thread,
            [HumanMessage(content=plan["brief"] or "(brief unavailable)")],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_stale",
                "error": f"plan older than {timeout}s",
            },
        )
        return cli.sorry(
            f"Sorry, the plan for thread {thread!r} expired "
            f"(older than {timeout}s); re-dispatch the task."
        )
    brief = brief_override or plan["brief"]
    if not brief:
        return cli.sorry(
            f"Sorry, the plan for thread {thread!r} has no brief; re-dispatch the task."
        )
    if system_prompt_override and system_prompt_override.strip():
        system = build_system(worktree, system_prompt_override)
    elif plan["system"]:
        system = plan["system"]
    else:
        system = build_system(worktree, "")
    # Complete the paused planning turn on its own agent first, so
    # the thread carries plan→approve before implementation starts.
    recorder = observe.TraceRecorder(observe.default_trace_path("coder_resume", thread))
    model, spec = build_model()
    label = f"{spec['provider']}:{spec['model']}"
    print(f"coder resume via {label}", file=sys.stderr, flush=True)
    recorder.run_start("coder.py", thread, label)
    saver, persistent, holder = deep_chat.open_checkpointer(CODER_DB)
    agent = build_plan_agent(
        worktree, system, model=model, recorder=recorder, checkpointer=saver, spec=spec
    )
    config = {"configurable": {"thread_id": thread}}
    pending = deep_chat._pending_interrupts(agent, config)
    if not pending and not persistent:
        # Cross-process resume with a memory-only checkpointer: the
        # pause lives in another process, so no interrupt is visible
        # here — but the human-approved plan text is ledgered, and
        # the explicit approve verdict carries the approval. Continue
        # from the ledger plan instead of stranding it (#1160
        # gap 2). A persistent checkpointer with no pending approval
        # still fails closed below (nothing was ever paused).
        _ = holder
        recorder.event(
            "plan_decision", verdict="approve", resume="ledger-plan-cross-process"
        )
        recorder.run_end(True)
        recorder.close()
        resume_usage, resume_calls = recorder.totals()
        ledger.record(
            "coder.py",
            label,
            thread,
            [
                HumanMessage(content=brief),
                AIMessage(content=plan["plan"] or "(plan approved)"),
            ],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "plan_approved",
                "trace": recorder.path,
                "ledger_resume": True,
            },
            usage=resume_usage,
            calls=resume_calls,
        )
        return _implement_and_finish(
            worktree,
            f"{brief}\n\nApproved plan:\n{plan['plan']}",
            system,
            thread,
            timeout,
            extra={
                "coder_phase": "implement",
                "plan_approved": True,
                "ledger_resume": True,
            },
        )
    if not pending:
        recorder.termination("gave_up")
        recorder.run_end(False)
        recorder.close()
        return cli.sorry(f"Sorry, no pending approval for thread {thread!r}.")
    from langgraph.types import Command  # noqa: E402

    count = len(_plan_requests(pending)) or 1

    def _invoke(payload):
        return agent.invoke(
            payload, config={**config, "recursion_limit": RECURSION_LIMIT}
        )

    try:
        run_bounded(
            lambda: _invoke(
                Command(
                    resume=deep_chat.resume_payload(
                        [deep_chat.decision_for_verdict("approve")] * count
                    )
                )
            ),
            timeout,
        )
    except TimeoutError:
        recorder.termination("infra_error")
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "coder.py",
            label,
            thread,
            [HumanMessage(content=brief)],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "resume_failed",
                "trace": recorder.path,
                "error": f"resume timed out after {timeout}s",
            },
        )
        return cli.sorry(f"Sorry, the coder resume timed out after {timeout}s.")
    except Exception as exc:  # noqa: BLE001 - sorry contract
        recorder.termination(observe.classify_termination(exc))
        recorder.run_end(False)
        recorder.close()
        ledger.record(
            "coder.py",
            label,
            thread,
            [HumanMessage(content=brief)],
            started,
            extra={
                "worktree": worktree,
                "coder_phase": "resume_failed",
                "trace": recorder.path,
                "error": str(exc)[:200],
            },
        )
        return cli.sorry(f"Sorry, the coder resume failed: {exc}")
    _ = holder
    recorder.event("plan_decision", verdict="approve")
    recorder.run_end(True)
    recorder.close()
    resume_usage, resume_calls = recorder.totals()
    ledger.record(
        "coder.py",
        label,
        thread,
        [
            HumanMessage(content=brief),
            AIMessage(content=plan["plan"] or "(plan approved)"),
        ],
        started,
        extra={
            "worktree": worktree,
            "coder_phase": "plan_approved",
            "trace": recorder.path,
        },
        usage=resume_usage,
        calls=resume_calls,
    )
    return _implement_and_finish(
        worktree,
        f"{brief}\n\nApproved plan:\n{plan['plan']}",
        system,
        thread,
        timeout,
        extra={"coder_phase": "implement", "plan_approved": True},
    )


def main(argv=None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.resume:
        if not args.thread:
            return cli.usage_error("--thread is required with --resume")
        return _cmd_resume(
            args.worktree,
            args.thread,
            args.resume,
            brief_override=args.brief,
            system_prompt_override=args.system_prompt or None,
        )
    worktree = os.path.abspath(args.worktree or os.getcwd())
    if not os.path.isdir(worktree):
        return cli.sorry(f"Sorry, no worktree at {worktree}.")
    thread = args.thread or f"coder-{os.getpid()}-{int(time.time())}"
    system = build_system(worktree, args.system_prompt)
    timeout = _timeout()
    print(
        f"thread: {thread} worktree: {worktree} timeout: {timeout}s",
        file=sys.stderr,
        flush=True,
    )
    if needs_plan(args.brief, args.system_prompt):
        print("brief clears the plan bar: planning first", file=sys.stderr, flush=True)
        return plan_and_pause(worktree, args.brief, system, thread, timeout)
    return _implement_and_finish(worktree, args.brief, system, thread, timeout)


# ---------------------------------------------------------------------------
# InitCoderGraph: worktree-isolated coding loop (deterministic gates).
#
# init -> plan -> plan_review (HITL) -> implement -> deterministic_gate -+
#   gate pass -> persist -> END                                          |
#   gate fail -> fix (implement with errors) or validated_replanner -----+
#   replan -> plan_review (re-validate) -> implement ...
#
# Only stdlib at module top (langgraph lazy). File access outside the
# provisioned worktree is rejected by assert_inside(); provisioning and
# every gate run through `td` (never raw git), injectable for tests.
# ---------------------------------------------------------------------------


class InitCoderGraph:
    """Worktree-isolated implement loop. Inject fakes for tests.

    plan_fn(brief, worktree_root, context) -> {"plan": str,
        "allowed_files": [...], "verification_commands": [...]}
    implement_fn(brief, plan, worktree_root, errors) -> notes str
    td_runner(args, cwd) -> (returncode, stdout-json)
    cmd_runner(checkout, command) -> s5tools.run_repo_command-shaped str
    """

    def __init__(
        self,
        repo,
        issue_id,
        brief,
        plan_fn=None,
        implement_fn=None,
        td_runner=None,
        cmd_runner=None,
        max_fix_loops=3,
        max_replans=1,
        thread_id=None,
        scope_check=None,
    ):
        from backend.shared import s5tools  # noqa: E402  (stdlib-only module)

        self.repo = repo
        self.issue_id = issue_id
        self.brief = brief
        self.plan_fn = plan_fn or _default_plan_fn
        self.implement_fn = implement_fn or _default_implement_fn
        self.td_runner = td_runner if td_runner is not None else self._default_td_runner
        self.cmd_runner = (
            cmd_runner
            if cmd_runner is not None
            else lambda root, command: s5tools.run_repo_command(
                root, command, s5tools.repo_for_checkout(self.repo)
            )
        )
        self.max_fix_loops = max_fix_loops
        self.max_replans = max_replans
        self.thread_id = thread_id or f"coder-{issue_id}-{int(time.time())}"
        self.last_model_spec = {}
        self.scope_check = scope_check

    @staticmethod
    def _default_td_runner(args, cwd):
        from backend.shared import s5tools

        out = s5tools.td(["--json"] + list(args), cwd)
        return 0, out

    # -- deterministic pieces -------------------------------------------

    def provision_worktree(self):
        """td worktree create --issue; returns (root, error-or-None)."""
        try:
            code, out = self.td_runner(
                ["worktree", "create", "--issue", str(self.issue_id)], self.repo
            )
        except Exception as exc:
            return None, f"td worktree create failed: {exc}"
        try:
            payload = json.loads(out) if out else {}
        except ValueError:
            return None, f"td returned non-JSON: {out[:200]}"
        if code != 0 or not isinstance(payload, dict):
            return None, (f"td worktree create exited {code}: {out[:200]}")
        root = payload.get("path")
        if not root or not os.path.isdir(root):
            return None, f"td returned no worktree path: {out[:200]}"
        return root, None

    def run_gate(self, worktree_root, allowed_files, verification_commands):
        """td verify-scope + td audit-code + verify commands in root.

        Returns {"passed": bool, "scope": {...}, "audit": {...},
        "commands": [{command, exit}], "errors": [...]}.
        """
        import tempfile

        errors = []
        commands_out = []
        if self.scope_check is not None:
            scope = self.scope_check(worktree_root, allowed_files)
            errors.extend(f"scope violation: {path}" for path in scope["violations"])
        else:
            spec_text = gate_spec_markdown(self.brief, allowed_files)
            handle = tempfile.NamedTemporaryFile(
                mode="w", suffix=".md", delete=False, encoding="utf-8"
            )
            try:
                handle.write(spec_text)
                handle.close()
                code, out = self.td_runner(
                    [
                        "verify-scope",
                        "--spec-file",
                        handle.name,
                        "--worktree",
                        worktree_root,
                    ],
                    worktree_root,
                )
            except Exception as exc:
                return {
                    "passed": False,
                    "scope": {},
                    "audit": {},
                    "commands": [],
                    "errors": [f"verify-scope failed: {exc}"],
                }
            finally:
                handle.close()
                os.unlink(handle.name)
            try:
                scope = json.loads(out) if out else {}
            except ValueError:
                scope = {}
            if code != 0 or not scope.get("passed", False):
                for violation in scope.get("violations", []):
                    errors.append(f"scope violation: {violation}")
                if not errors:
                    errors.append(f"verify-scope exited {code}")
        try:
            code, out = self.td_runner(
                ["audit-code", "--worktree", worktree_root], worktree_root
            )
        except Exception as exc:
            return {
                "passed": False,
                "scope": scope,
                "audit": {},
                "commands": [],
                "errors": errors + [f"audit-code failed: {exc}"],
            }
        try:
            audit = json.loads(out) if out else {}
        except ValueError:
            audit = {}
        if code != 0 or not audit.get("passed", False):
            for item in audit.get("ast_violations", []):
                errors.append(
                    f"audit: {item.get('file')}:{item.get('line')}: "
                    f"{item.get('rule')}: {item.get('message')}"
                )
            for item in audit.get("slop_findings", []):
                errors.append(
                    f"slop: {item.get('script')}: {str(item.get('summary', ''))[:200]}"
                )
            if code != 0 and not errors:
                errors.append(f"audit-code exited {code}")
        for command in verification_commands or []:
            result = self.cmd_runner(worktree_root, command)
            match = re.match(r"exit=(\d+)", result or "")
            exit_code = int(match.group(1)) if match else -1
            commands_out.append({"command": command, "exit": exit_code})
            if exit_code != 0:
                errors.append(
                    f"command failed (exit={exit_code}): {command} {result[-300:]}"
                )
        return {
            "passed": not errors,
            "scope": scope,
            "audit": audit,
            "commands": commands_out,
            "errors": errors,
        }

    # -- graph ------------------------------------------------------------

    def build_graph(self):
        """Compile the coding loop (needs langgraph)."""
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import interrupt
        from typing_extensions import TypedDict

        if getattr(self, "_checkpointer", None) is None:
            self._checkpointer = InMemorySaver()
        outer = self

        class CoderState(TypedDict, total=False):
            worktree_root: str
            plan: str
            allowed_files: list
            verification_commands: list
            implementation_notes: str
            gate: dict
            errors: list
            fix_attempts: int
            replans: int
            plan_attempts: int
            approved: bool
            valid: bool
            persisted: bool
            fatal: str

        def init_node(state):
            if state.get("worktree_root"):
                return {}
            root, error = outer.provision_worktree()
            if error:
                return {"fatal": error}
            return {
                "worktree_root": root,
                "fix_attempts": 0,
                "replans": 0,
                "plan_attempts": 0,
                "errors": [],
                "valid": False,
            }

        def plan_node(state):
            if state.get("plan") and not state.get("errors"):
                return {}
            if outer.plan_fn is None:
                return {"fatal": "plan_fn is required"}
            result = outer.plan_fn(
                outer.brief,
                state.get("worktree_root", ""),
                {"errors": state.get("errors", []), "thread_id": outer.thread_id},
            )
            outer.last_model_spec = dict(
                result.get("model_spec") or outer.last_model_spec
            )
            allowed = list(result.get("allowed_files", []))
            commands = list(result.get("verification_commands", []))
            return {
                "plan": result.get("plan", ""),
                "allowed_files": allowed,
                "verification_commands": commands,
                "approved": False,
            }

        def plan_review_node(state):
            if state.get("approved"):
                return {}
            if state.get("plan_attempts", 0) >= 3:
                return {"fatal": "plan rejected too many times"}
            reply = interrupt(
                {"plan": state.get("plan", ""), "issue_id": outer.issue_id}
            )
            decision = (reply or {}).get("decision", "approve")
            if decision == "approve":
                return {
                    "approved": True,
                    "plan_attempts": state.get("plan_attempts", 0) + 1,
                }
            notes = (reply or {}).get("notes", "")
            errors = list(state.get("errors", []))
            if notes:
                errors.append(f"plan revision requested: {notes}")
            return {
                "approved": False,
                "errors": errors,
                "plan_attempts": state.get("plan_attempts", 0) + 1,
            }

        def implement_node(state):
            if state.get("implementation_notes") and not state.get("errors"):
                return {}
            if outer.implement_fn is None:
                return {"fatal": "implement_fn is required"}
            notes = outer.implement_fn(
                outer.brief,
                state.get("plan", ""),
                state.get("worktree_root", ""),
                state.get("errors", []),
            )
            return {"implementation_notes": notes}

        def gate_node(state):
            gate = outer.run_gate(
                state.get("worktree_root", ""),
                state.get("allowed_files", []),
                state.get("verification_commands", []),
            )
            update = {"gate": gate, "errors": gate["errors"], "valid": gate["passed"]}
            if gate["passed"]:
                return update
            return update

        def route_after_gate(state):
            if state.get("fatal"):
                return END
            if state.get("valid"):
                return "persist"
            if state.get("fix_attempts", 0) < outer.max_fix_loops:
                return "implement"
            if state.get("replans", 0) < outer.max_replans:
                return "replan"
            return END

        def fix_bookkeeping(state):
            return {"fix_attempts": state.get("fix_attempts", 0) + 1}

        def replan_node(state):
            if outer.plan_fn is None:
                return {"fatal": "plan_fn is required"}
            context = {
                "errors": state.get("errors", []),
                "gate": state.get("gate", {}),
                "replan": True,
            }
            skills_text = _inject_replanner_skills()
            if skills_text:
                context["skills"] = skills_text
            result = outer.plan_fn(outer.brief, state.get("worktree_root", ""), context)
            outer.last_model_spec = dict(
                result.get("model_spec") or outer.last_model_spec
            )
            return {
                "plan": result.get("plan", ""),
                "allowed_files": list(result.get("allowed_files", [])),
                "verification_commands": list(result.get("verification_commands", [])),
                "approved": False,
                "implementation_notes": "",
                "errors": [],
                "replans": state.get("replans", 0) + 1,
                "fix_attempts": 0,
            }

        def persist_node(state):
            import decisions
            from backend.shared import ledger

            calls = [
                {"name": "td worktree create", "args": f"--issue {outer.issue_id}"},
                {
                    "name": (
                        "sub-brief scope + td audit-code"
                        if outer.scope_check is not None
                        else "td verify-scope + td audit-code"
                    ),
                    "args": f"attempts={state.get('fix_attempts', 0)}",
                },
            ]
            lines = decisions.build_decisions(
                calls,
                [f"valid={state.get('valid')}"],
                (state.get("implementation_notes", "") or "")[:500],
                reason="coder loop closed",
            )
            ledger.record(
                "coder.py",
                outer.last_model_spec.get("model") or "none",
                outer.thread_id,
                [],
                time.time(),
                extra={
                    "stage": "code",
                    "phase": "summary",
                    "llm_call": False,
                    "valid": state.get("valid"),
                    "issue_id": outer.issue_id,
                    "worktree_root": state.get("worktree_root", ""),
                    "decisions": lines,
                },
                provider=outer.last_model_spec.get("provider"),
            )
            return {"persisted": True}

        builder = StateGraph(CoderState)
        builder.add_node("init", init_node)
        builder.add_node("plan", plan_node)
        builder.add_node("plan_review", plan_review_node)
        builder.add_node("implement", implement_node)
        builder.add_node("deterministic_gate", gate_node)
        builder.add_node("fix_loop", fix_bookkeeping)
        builder.add_node("validated_replanner", replan_node)
        builder.add_node("persist", persist_node)
        builder.add_edge(START, "init")
        builder.add_conditional_edges(
            "init",
            lambda s: END if s.get("fatal") else "plan",
            {"plan": "plan", END: END},
        )
        builder.add_conditional_edges(
            "plan",
            lambda s: END if s.get("fatal") else "plan_review",
            {"plan_review": "plan_review", END: END},
        )
        builder.add_conditional_edges(
            "plan_review",
            lambda s: (
                END
                if s.get("fatal")
                else ("implement" if s.get("approved") else "plan")
            ),
            {"implement": "implement", "plan": "plan", END: END},
        )
        builder.add_conditional_edges(
            "implement",
            lambda s: END if s.get("fatal") else "deterministic_gate",
            {"deterministic_gate": "deterministic_gate", END: END},
        )
        builder.add_conditional_edges(
            "deterministic_gate",
            route_after_gate,
            {
                "persist": "persist",
                "implement": "fix_loop",
                "replan": "validated_replanner",
                END: END,
            },
        )
        builder.add_edge("fix_loop", "implement")
        builder.add_edge("validated_replanner", "plan_review")
        builder.add_edge("persist", END)
        return builder.compile(checkpointer=self._checkpointer)

    def run(self, resume=None):
        """Invoke to completion (or interrupt); resume via Command."""
        from langgraph.types import Command

        graph = self.build_graph()
        config = {"configurable": {"thread_id": self.thread_id}}
        if resume is None:
            return graph.invoke({}, config)
        return graph.invoke(Command(resume=resume), config)


if __name__ == "__main__":
    sys.exit(main())
