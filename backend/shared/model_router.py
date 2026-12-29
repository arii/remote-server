"""Deterministic-first model routing for S5 agent slices.

Greenfield rule: try deterministic commands first (td/gh/subprocess JSON)
and reach for an LLM only for judgment/explanation/summarization. When an
LLM is needed, this module picks the cheapest feasible one:

  1. S5_LOCAL_ONLY=1 forces local Ollama, otherwise explicit prefer wins,
  2. otherwise the configured TwT gateway owns hosted model selection,
  3. with no gateway configured, prefer a reachable local Ollama.

Explicit OpenRouter/Nebius preferences remain available for diagnostics;
the automatic route never connects directly to either provider.

Stdlib only on purpose: system-python tests import this without the
deep-agent venv. Never touches secrets — no API keys in specs, kwargs, or
logs; the caller passes its own key to ChatOpenAI from the environment.

Env contract:
  ASK_MODEL (optional override), OLLAMA_URL (default http://ollama:11434),
  S5_LOCAL_ONLY=1 (Ollama only; reject cloud models and remote overrides),
  OLLAMA_NUM_CTX (optional Ollama context window; server default when unset),
  TWT_BASE_URL (default http://127.0.0.1:8000/v1); hosted calls only,
  local calls go straight to OLLAMA_URL,
  NEBIUS_MODEL (optional override),
  NEBIUS_BASE_URL (default https://api.tokenfactory.nebius.com/v1),
  NEBIUS_API_KEY (required for the nebius path),
  OPENROUTER_API_KEY (required for OpenRouter), OPENROUTER_MODEL
  (optional override), OPENROUTER_ALLOW_PAID=1 (allow paid models),
  NEBIUS_ONLY=1 (legacy force-remote flag; now selects TwT),
  OLLAMA_STRICT=1 (fail instead of falling back).
  NEBIUS_SPEND_CAP_USD (lifetime metered cap, default $5.00
  when unset; 0 blocks every metered call). TwT over TWT_UDS is limited by
  its own daily budget instead.

Without a model override, hosted provider preferences are resolved from the
TwT catalog. Ollama uses the local adapter's configured model.
"""

import json
import logging
import os
import re
import sys

from backend.shared import twt_transport
import time
import urllib.request
from typing import ClassVar

from backend.shared import ledger
from backend.shared import model_registry
from backend.shared import pricing
from backend.shared import runs
from backend.shared.pricing import PROVIDERS

try:
    from backend.shared import model_registry
except ImportError:
    import importlib.util

    _pyc_name = (
        f"model_registry.cpython-{sys.version_info.major}{sys.version_info.minor}.pyc"
    )
    _pyc_path = os.path.join(os.path.dirname(__file__), "__pycache__", _pyc_name)
    _spec = importlib.util.spec_from_file_location(
        "backend.shared.model_registry", _pyc_path
    )
    if _spec is None or _spec.loader is None:
        raise
    model_registry = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(model_registry)
    sys.modules[_spec.name] = model_registry

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://ollama:11434"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_NEBIUS_BASE_URL = "https://api.tokenfactory.nebius.com/v1"
DEFAULT_TWT_BASE_URL = "http://127.0.0.1:8000/v1"
# The TwT gateway accepts provider_models only on the default route.
TWT_DEFAULT_MODEL = "default"
# TwT sums a session's spend under this header and refuses the next
# call once it reaches TWT_SESSION_CAP_USD.
TWT_SESSION_HEADER = "X-Session-Id"
PIPELINE_MAX_TOKENS = 8192
PIPELINE_HISTORY_CHARS = 64000


def bounded_history(messages):
    """Bound model input without mutating checkpoint history or splitting tools."""

    def size(items):
        return sum(len(json.dumps(m.model_dump(), default=str)) for m in items)

    def can_trim(message):
        return (
            message.type in ("tool", "ai")
            and getattr(message, "name", None) != "read_file"
        )

    result = list(messages)
    if size(result) <= PIPELINE_HISTORY_CHARS:
        return result
    for index, message in enumerate(result):
        if can_trim(message) and len(str(message.content)) > 4096:
            text = str(message.content)
            result[index] = message.model_copy(
                update={"content": text[:2048] + "\n[history trimmed]\n" + text[-2048:]}
            )
    groups = []
    for message in result:
        if message.type == "tool" and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    while size([m for group in groups for m in group]) > PIPELINE_HISTORY_CHARS:
        removable = next(
            (i for i, group in enumerate(groups[:-1]) if group[0].type == "ai"),
            None,
        )
        if removable is None:
            break
        groups.pop(removable)
    # The live tail group cannot be dropped — its tool results answer
    # tool_calls the model must still see resolved — but it can bust the
    # budget alone when one turn fans out dozens of reads (#1571). Shrink
    # those contents to a stub before failing; instruction messages
    # (system/human) are never touched, so an oversized prompt still raises.
    flat = [message for group in groups for message in group]
    cap = 2048
    while size(flat) > PIPELINE_HISTORY_CHARS and cap >= 256:
        for index, message in enumerate(flat):
            if can_trim(message) and len(str(message.content)) > cap:
                text = str(message.content)
                flat[index] = message.model_copy(
                    update={
                        "content": text[: cap // 2]
                        + "\n[history trimmed]\n"
                        + text[-cap // 2 :]
                    }
                )
        cap //= 2
    if size(flat) > PIPELINE_HISTORY_CHARS:
        for index, message in enumerate(flat):
            if can_trim(message):
                flat[index] = message.model_copy(
                    update={"content": "[history trimmed: oversized result]"}
                )
    if size(flat) > PIPELINE_HISTORY_CHARS:
        raise ValueError("Pipeline history exceeds the instruction/context budget")
    return flat


class _BoundedHistory:
    _trim_history: ClassVar[bool]

    def _bounded_kwargs(self, kwargs):
        kwargs = dict(kwargs)
        if hasattr(self, "num_predict") and "options" in kwargs:
            options = dict(kwargs["options"] or {})
            value = options.get("num_predict", PIPELINE_MAX_TOKENS)
            if type(value) is not int or value <= 0:
                raise ValueError("Pipeline output budget must be positive")
            options["num_predict"] = min(value, PIPELINE_MAX_TOKENS)
            kwargs["options"] = options
        if hasattr(self, "max_tokens"):
            for key in ("max_tokens", "max_completion_tokens"):
                if key in kwargs:
                    value = kwargs[key]
                    if type(value) is not int or value <= 0:
                        raise ValueError("Pipeline output budget must be positive")
                    kwargs[key] = min(value, PIPELINE_MAX_TOKENS)
        return kwargs

    def _generate(self, messages, *args, **kwargs):
        from backend.shared import twt_receipts

        token = twt_receipts.latest.set(None)
        dispatched = False
        try:
            if self._trim_history:
                messages = bounded_history(messages)
            kwargs = self._bounded_kwargs(kwargs)
            dispatched = True
            result = super()._generate(messages, *args, **kwargs)
            return twt_receipts.tag(result)
        except BaseException as error:
            error.twt_trace_id = twt_receipts.latest.get()
            error.llm_not_dispatched = not dispatched
            raise
        finally:
            twt_receipts.latest.reset(token)

    async def _agenerate(self, messages, *args, **kwargs):
        from backend.shared import twt_receipts

        token = twt_receipts.latest.set(None)
        dispatched = False
        try:
            if self._trim_history:
                messages = bounded_history(messages)
            kwargs = self._bounded_kwargs(kwargs)
            dispatched = True
            result = await super()._agenerate(messages, *args, **kwargs)
            return twt_receipts.tag(result)
        except BaseException as error:
            error.twt_trace_id = twt_receipts.latest.get()
            error.llm_not_dispatched = not dispatched
            raise
        finally:
            twt_receipts.latest.reset(token)


def _default_ollama_model():
    """The one default model name (D2): registry-backed with a
    lazy fallback to backend/exec/turn_engine.py so the module stays
    importable where the repo root is not on sys.path."""
    from backend.exec.turn_engine import DEFAULT_MODEL

    return model_registry.pin_for("default") or DEFAULT_MODEL


def _env(name, default=""):
    val = os.environ.get(name, default)
    if not isinstance(val, str) or not val.strip():
        return default
    return val


def _ollama_base(base_url=None):
    """Bare Ollama host: OLLAMA_URL ships with the /api/generate
    path in compose, so strip it (same convention as
    backend/repair_worker.py and the briefing router)."""
    base = (base_url or _env("OLLAMA_URL", DEFAULT_OLLAMA_URL)).strip().rstrip("/")
    if base.lower().endswith("/api/generate"):
        base = base[: -len("/api/generate")]
    return base


def ollama_reachable(base_url=None, timeout=5):
    """True when the Ollama API answers, False on any failure."""
    base = _ollama_base(base_url)
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as res:
            return res.status == 200
    except Exception:
        return False


def _ollama_spec():
    model = _env("ASK_MODEL") or _env("S5_TWT_OLLAMA_MODEL") or _default_ollama_model()
    return {
        "provider": "ollama",
        "model": model,
        "base_url": _ollama_base(),
    }


def local_only():
    return _env("S5_LOCAL_ONLY") == "1"


def validate_local_spec(spec):
    is_ollama = spec.get("provider") == "ollama"
    if local_only() and not is_ollama:
        raise RuntimeError("S5_LOCAL_ONLY=1 requires Ollama")
    if is_ollama and "cloud" in spec.get("model", "").lower():
        raise RuntimeError("Local calls reject Ollama cloud models")
    return spec


def api_key(spec):
    """Credential for the resolved remote backend. Keep out of specs and logs."""
    provider = spec["provider"]
    if provider == "twt":
        return "twt-loopback"
    if provider not in ("nebius", "openrouter"):
        raise ValueError(f"bad remote provider: {provider!r}")
    variable = f"{provider.upper()}_API_KEY"
    key = _env(variable).strip()
    if not key:
        raise RuntimeError(
            f"{provider.title()} fallback needs {variable} in the environment"
        )
    return key


def _remote_spec(provider, model, base_url, *, check_spend=True):
    spec = {"provider": provider, "model": model, "base_url": base_url}
    api_key(spec)
    if not check_spend:
        return spec
    cap = pricing.spend_cap()
    # Effective cap, logged each time the metered path initializes
    # (#885). Info, not warning: the outage signal below stays the
    # one warning per failover.
    logger.info(
        "%s effective spend cap: $%s",
        provider,
        "unlimited" if cap is None else f"{cap:.2f}",
    )
    if cap is not None:
        # Single choke point: every metered path except TwT over its
        # socket flows through here
        # (guarded by tests/test_nebius_choke.py — no direct Nebius
        # ChatOpenAI construction outside router-backed builders).
        # Spend is recorded ledger cost (in-flight turns land at
        # turn end, so one turn may cross the line; the next blocks).
        total = runs.total_metered_spend()
        if total["unknown"] > 0:
            # Fail closed: unrated spend is unbounded spend. Rate
            # the models (card or METERED_RATE_* override) to lift.
            raise RuntimeError(
                f"{provider.title()} spend cap unverifiable: {total['unknown']} "
                "metered run(s) have no rate; a rate card entry or "
                "METERED_RATE_IN_PER_1M/METERED_RATE_OUT_PER_1M prices "
                "direct runs only, not TwT runs"
            )
        spent = total["spent"]
        if spent >= cap:
            raise RuntimeError(
                f"{provider.title()} spend cap hit: ${spent:.4f} of ${cap:.4f} "
                "used; raise NEBIUS_SPEND_CAP_USD to continue"
            )
    return spec


def _live_catalog(provider, *, free_only=False):
    import httpx

    base = _env("TWT_BASE_URL", DEFAULT_TWT_BASE_URL).rstrip("/")
    with httpx.Client(timeout=5, **twt_transport.client_kwargs()) as client:
        response = client.get(f"{base}/models")
        response.raise_for_status()
        catalog = response.json()["data"]
    return [
        row
        for row in catalog
        if row.get("provider") == provider
        and row.get("chat") is True
        and isinstance(row.get("model_id"), str)
        and row["model_id"]
        and (not free_only or row.get("free") is True)
    ]


def _catalog_model(provider, *, free_only=False):
    candidates = _live_catalog(provider, free_only=free_only)
    seeded = model_registry.best_model_for_provider(provider, free_only=free_only)
    if seeded and any(row["model_id"] == seeded for row in candidates):
        return seeded
    if not candidates:
        raise RuntimeError(f"No eligible {provider} model in the TwT catalog")
    return min(
        candidates,
        key=lambda row: (
            row.get("input_price") is None or row.get("output_price") is None,
            (row.get("input_price") or 0) + (row.get("output_price") or 0),
            row.get("context_length") is None,
            -(row.get("context_length") or 0),
            row["model_id"],
        ),
    )["model_id"]


def _nebius_spec():
    return _remote_spec(
        "nebius",
        _env("NEBIUS_MODEL")
        or model_registry.pin_for("triage")
        or _catalog_model("nebius"),
        _env("NEBIUS_BASE_URL", DEFAULT_NEBIUS_BASE_URL),
    )


def _twt_spec():
    # Compose's gateway, reached over the socket, always runs with a daily
    # budget (twt.defaults.env) and refuses a paid attempt it cannot price.
    # Any other gateway may have no budget, so the lifetime cap still applies.
    return _remote_spec(
        "twt",
        TWT_DEFAULT_MODEL,
        _env("TWT_BASE_URL", DEFAULT_TWT_BASE_URL),
        check_spend=twt_transport.uds_path() is None,
    )


def _validate_openrouter_model(model):
    if (
        not pricing.is_free_openrouter(f"openrouter:{model}")
        and _env("OPENROUTER_ALLOW_PAID") != "1"
    ):
        raise RuntimeError(
            "OpenRouter requires a free model unless OPENROUTER_ALLOW_PAID=1"
        )


def _openrouter_spec():
    model = _env("OPENROUTER_MODEL").strip()
    if model:
        _validate_openrouter_model(model)
    else:
        model = _catalog_model(
            "openrouter", free_only=_env("OPENROUTER_ALLOW_PAID") != "1"
        )
    return _remote_spec("openrouter", model, DEFAULT_OPENROUTER_BASE_URL)


def _note_substitution(spec, requested):
    """Mark and warn when the served provider differs from the requested one.

    Which model wins is unchanged; the spec gains requested/served_by/
    substituted so callers and the ledger can audit the swap.
    """
    if not requested or spec["provider"] == requested:
        return spec
    logger.warning(
        "model_router: requested provider %s but serving %s (%s)",
        requested,
        spec["provider"],
        spec.get("model", "?"),
    )
    return dict(spec, requested=requested, served_by=spec["provider"], substituted=True)


def resolve_llm(prefer=None):
    """Pick the cheapest feasible LLM. Returns {"provider","model","base_url"}.

    When the served provider differs from the requested one (``prefer``,
    NEBIUS_ONLY, or S5_ISSUE_PROVIDER), the spec also carries
    ``requested``, ``served_by`` and ``substituted`` and a warning is logged.

    ``prefer`` selects a provider strictly. Default is TwT per-task routing
    from the catalog; TwT owns the free-tier/paid waterfall. Ollama is
    last-resort only with no gateway configured (or forced by
    S5_LOCAL_ONLY=1 / prefer="ollama").
    OLLAMA_STRICT=1 disables the fallback on the default path too.
    """
    requested = (
        (
            prefer
            or ("twt" if _env("NEBIUS_ONLY") == "1" else "")
            or _env("S5_ISSUE_PROVIDER")
        )
        .strip()
        .lower()
    )
    if local_only():
        spec = validate_local_spec(_ollama_spec())
        if not ollama_reachable():
            raise RuntimeError(
                "S5_LOCAL_ONLY=1: Ollama unreachable at " + _ollama_base()
            )
        return _note_substitution(spec, requested)
    only_nebius = _env("NEBIUS_ONLY") == "1"
    strict_ollama = _env("OLLAMA_STRICT") == "1"
    want = (prefer or ("twt" if only_nebius else "")).strip().lower()
    if want and want not in PROVIDERS:
        raise ValueError(f"bad provider {prefer!r}: want {', '.join(PROVIDERS)}")
    if want == "nebius":
        return _nebius_spec()
    if want == "openrouter":
        return _openrouter_spec()
    if want == "twt":
        return _twt_spec()
    if want == "ollama":
        if ollama_reachable():
            return _ollama_spec()
        raise RuntimeError(
            "Ollama unreachable at " + _env("OLLAMA_URL", DEFAULT_OLLAMA_URL)
        )
    if not strict_ollama and _env("TWT_BASE_URL"):
        return _note_substitution(_twt_spec(), requested)
    if ollama_reachable():
        return _note_substitution(_ollama_spec(), requested)
    if strict_ollama:
        raise RuntimeError(
            "Ollama unreachable and OLLAMA_STRICT=1 refuses remote fallback"
        )
    spec = _twt_spec()
    _announce_fallback(spec)
    return spec


def _announce_fallback(spec):
    """Announce default remote selection and record a zero-usage audit marker."""
    url = _env("OLLAMA_URL", DEFAULT_OLLAMA_URL)
    model = spec.get("model", "?")
    provider = spec["provider"]
    label = provider
    logger.warning("ollama unreachable at %s, using %s (%s)", url, label, model)
    print(
        f"model_router: ollama unreachable at {url}, using {label} ({model})",
        file=sys.stderr,
    )
    # Unknown paid model rates still fail closed after the marker.
    ledger.record(
        script="model_router",
        model=provider + ":" + str(model),
        thread_id="",
        messages=[],
        started=time.time(),
        extra={
            "event": "metered-failover",
            "reason": "ollama unreachable",
            "llm_call": False,
        },
        usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        calls=[],
    )


# Mid-turn failover (#649): explicit non-5xx codes worth one local
# retry. 409 is deliberately absent — a conflict is a request/state
# problem, not spare capacity, so failing over would burn local
# inference on a doomed request.
RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

# Message shapes for errors that carry no status code (connection and
# timeout errors rarely do). Positive signals only: auth, validation,
# not-found, and content-policy errors match nothing here and never
# fail over.
_RETRYABLE_MSG = re.compile(
    r"rate[\s_-]*limit|too many requests|overloaded|over capacity"
    r"|timed?\s?out|timeout|temporar\w+ unavailable|service unavailable"
    r"|server error|internal error|bad gateway|gateway timeout"
    r"|connection (reset|refused|aborted|error|failed|timed?\s?out)"
    r"|connectionerror|connecterror|try again",
    re.IGNORECASE,
)

# OpenAI-compat / httpx / stdlib exception names that mean transient.
# Searched over the whole MRO so subclasses with unrelated names
# still match (e.g. a custom error extending ConnectionError).
_RETRYABLE_TYPE = re.compile(
    r"RateLimit|TooManyRequests|Timeout|TimedOut|Connect|Connection"
    r"|Overloaded|Unavailable|ServiceUnavailable|InternalServer"
    r"|ServerError|BadGateway|GatewayTimeout",
)


def _as_code(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _status_code(exc):
    """Best-effort HTTP status from OpenAI-compat error shapes.

    Checks status_code/status on the exception itself, then on a
    nested .response (openai.APIStatusError, httpx.HTTPStatusError).
    Returns None when no code is present (connection/timeout errors).
    """
    seen = (exc, getattr(exc, "response", None))
    for obj in seen:
        if obj is None:
            continue
        for attr in ("status_code", "status"):
            code = _as_code(getattr(obj, attr, None))
            if code is not None:
                return code
    return None


def is_retryable_error(exc):
    """True when a failed cloud call is worth one local retry.

    An explicit status code decides: retryable codes (429/408/425
    plus any 5xx) return True, everything else (400/401/403/404/422,
    content-policy rejections) returns False. Without a code, match
    transient type names and message shapes (overloaded, rate limit,
    timeout, connection). Pure, stdlib-only, heavily unit-tested.
    """
    code = _status_code(exc)
    if code is not None:
        return code in RETRYABLE_STATUS_CODES or 500 <= code <= 599
    names = " ".join(cls.__name__ for cls in type(exc).__mro__)
    if _RETRYABLE_TYPE.search(names):
        return True
    return bool(_RETRYABLE_MSG.search(str(exc)))


def with_local_fallback(primary_fn, make_local_fn, note_fn, *, primary_is_local=False):
    """Run primary_fn(); on a retryable cloud error run one local leg.

    Framework-free: primary_fn is a zero-arg thunk for the cloud
    call, make_local_fn builds the local leg and returns a zero-arg
    thunk that runs it, note_fn(exc) announces the failover. Single
    hop only — local-primary calls and the local leg itself never
    re-enter (no ping-pong).

    Order on a retryable error: build local, emit the note, run the
    fallback. Anything else — non-retryable error, local-primary
    call, local build failure, local leg failure — raises the
    ORIGINAL error; a failed local leg chains as __cause__ so the
    primary traceback stays primary and the local error is context.
    """
    try:
        return primary_fn()
    except Exception as exc:
        if primary_is_local or not is_retryable_error(exc):
            raise
        try:
            fallback_fn = make_local_fn()
        except Exception as build_error:
            raise exc from build_error
        note_fn(exc)
        try:
            return fallback_fn()
        except Exception as fallback_error:
            raise exc from fallback_error


def chat_kwargs(spec):
    """Constructor kwargs for ChatOllama / ChatOpenAI. No secrets inside —
    the caller supplies api_key itself, and specs must never be logged."""
    validate_local_spec(spec)
    if spec.get("provider") == "ollama":
        return {
            "model": spec["model"],
            "base_url": spec["base_url"],
            "temperature": 0,
            "num_predict": PIPELINE_MAX_TOKENS,
            "disable_streaming": True,
        }
    if spec.get("provider") == "twt":
        return {
            "model": spec["model"],
            "base_url": spec["base_url"],
            "temperature": 0,
            "include_response_headers": True,
            "disable_streaming": True,
            "max_retries": 0,
            "max_tokens": PIPELINE_MAX_TOKENS,
            **(twt_transport.openai_clients() if twt_transport.uds_path() else {}),
        }
    if spec.get("provider") in ("nebius", "openrouter"):
        if spec["provider"] == "openrouter":
            _validate_openrouter_model(spec["model"])
        kwargs = {
            "model": spec["model"],
            "base_url": spec["base_url"],
            "temperature": 0,
            # The gateway omits usage from stream chunks unless asked;
            # without this streamed runs lose token usage.
            "stream_usage": True,
        }
        if spec["provider"] == "nebius":
            # #1040: leave output budget for visible answers.
            kwargs.update({"reasoning_effort": "low"})
        return kwargs
    raise ValueError(f"bad spec provider: {spec.get('provider')!r}")


# deepagents resolves harness profiles by the BUILT instance's
# (provider, identifier): ChatOllama -> ollama:<model>, ChatOpenAI
# (our Nebius path) -> openai:<model>. Translate our spec provider
# names; anything else passes through for custom model classes.
# (Mirrors deep_chat.PROFILE_PROVIDERS for the chat gate.)
PROFILE_PROVIDERS = {
    "ollama": "ollama",
    "nebius": "openai",
    "openrouter": "openai",
    "twt": "openai",
}


PIPELINE_STAGES = frozenset(("coder", "spec", "plan", "audit", "done_review"))


def _reasoning_fields(message):
    return {
        key: value
        for key, value in (message or {}).items()
        if key == "reasoning" or key.startswith("reasoning_")
    }


def _pipeline_model_spec(spec, stage):
    spec = dict(spec) if spec else resolve_llm()
    if stage is not None and stage not in PIPELINE_STAGES:
        raise ValueError(f"unknown pipeline model stage: {stage}")
    if stage is not None and spec.get("provider") == "twt":
        spec["model"] = "route:strong"
        spec.pop("provider_models", None)
        spec.pop("provider_reasoning_effort", None)
    return spec


def build_chat_model(
    spec=None, think=False, num_ctx=None, stage=None, max_tokens=None, session_id=None
):
    """Container-correct chat model (Ollama no-think default). Venv-only.

    resolve_llm() picks local or keyed remote through the spend choke;
    chat_kwargs() supplies the
    provider-correct constructor args including the in-container
    Ollama base_url. Returns (model, spec). max_tokens is an optional
    per-caller output budget, clamped to PIPELINE_MAX_TOKENS.
    session_id names the conversation to TwT (X-Session-Id), which
    holds each one to its session spend cap. Other providers ignore it.
    """
    spec = _pipeline_model_spec(spec, stage)
    if spec.get("provider") == "twt":
        spec.pop("provider_models", None)
        spec.pop("provider_reasoning_effort", None)
    kwargs = chat_kwargs(spec)
    catalog_budget = (
        spec.get("provider") == "twt" and stage == "done_review" and max_tokens is None
    )
    if catalog_budget:
        kwargs.pop("max_tokens")
    if max_tokens is not None:
        budget_key = "num_predict" if spec.get("provider") == "ollama" else "max_tokens"
        kwargs[budget_key] = min(max_tokens, PIPELINE_MAX_TOKENS)
    if spec.get("provider") == "ollama":
        from langchain_ollama import ChatOllama  # noqa: E402

        kwargs["reasoning"] = think
        if num_ctx is None and _env("OLLAMA_NUM_CTX"):
            try:
                num_ctx = int(_env("OLLAMA_NUM_CTX"))
            except ValueError as exc:
                raise ValueError("OLLAMA_NUM_CTX must be a positive integer") from exc
            if num_ctx <= 0:
                raise ValueError("OLLAMA_NUM_CTX must be a positive integer")
        if num_ctx is not None:
            kwargs["num_ctx"] = num_ctx

        class PipelineOllama(_BoundedHistory, ChatOllama):
            _trim_history: ClassVar[bool] = stage != "coder"

        return PipelineOllama(**kwargs), spec
    from langchain_openai import ChatOpenAI  # noqa: E402

    if spec.get("provider") == "twt" and "http_client" not in kwargs:
        kwargs.update(twt_transport.openai_clients())
    if spec.get("provider") == "twt" and session_id:
        kwargs["default_headers"] = {TWT_SESSION_HEADER: str(session_id)[:200]}
    preserve_reasoning = stage in ("coder", "done_review")
    if preserve_reasoning:
        kwargs["disable_streaming"] = True

    class PipelineOpenAI(_BoundedHistory, ChatOpenAI):
        _trim_history: ClassVar[bool] = not preserve_reasoning

        def _create_chat_result(self, response, generation_info=None):
            result = super()._create_chat_result(response, generation_info)
            if preserve_reasoning:
                choices = (
                    response["choices"]
                    if isinstance(response, dict)
                    else response.choices
                )
                for generation, choice in zip(result.generations, choices, strict=True):
                    message = (
                        choice["message"]
                        if isinstance(choice, dict)
                        else choice.message.model_extra
                    )
                    generation.message.additional_kwargs.update(
                        _reasoning_fields(message)
                    )
            return result

        def _get_request_payload(self, input_, **kwargs):
            payload = super()._get_request_payload(input_, **kwargs)
            if preserve_reasoning and "messages" in payload:
                for message, wire in zip(
                    self._convert_input(input_).to_messages(),
                    payload["messages"],
                    strict=True,
                ):
                    if wire["role"] == "assistant":
                        wire.update(_reasoning_fields(message.additional_kwargs))
            if (
                catalog_budget
                and not {"max_tokens", "max_completion_tokens"} & payload.keys()
            ):
                return payload
            limit = payload.pop("max_completion_tokens", PIPELINE_MAX_TOKENS)
            payload["max_tokens"] = min(limit, PIPELINE_MAX_TOKENS)
            return payload

    return PipelineOpenAI(api_key=api_key(spec), **kwargs), spec


def build_structured_chat_model(
    spec=None, schema=None, think=False, include_raw=False, stage=None
):
    """Native structured-output chat model (no prompt-hinting).

    Binds the Pydantic schema at the protocol layer: Ollama gets
    format=<json schema> (server-side constrained decoding), Nebius
    gets response_format json_schema strict=True. Drops ~150-300
    prompt/format-repair tokens per verdict turn (Gemini round
    docs/gemini-round-2026-11-09.md). Returns (model, spec).
    """
    model, resolved = build_chat_model(spec, think=think, stage=stage)
    if schema is None:
        return model, resolved
    kwargs = {"method": "json_schema"}
    if include_raw:
        kwargs["include_raw"] = True
    if resolved.get("provider") in ("nebius", "openrouter", "twt"):
        kwargs["strict"] = True
    return model.with_structured_output(schema, **kwargs), resolved


build_structured_model = build_structured_chat_model


def disable_general_purpose(spec):
    """Disable the auto-added general-purpose subagent for one model.

    Venv-only (imports deepagents). Registers an exact
    provider:model harness profile with the default general-purpose
    subagent disabled, so create_deep_agent skips the auto-add: with
    no other sync subagents the task tool is not exposed at all;
    callers passing subagents= (triage scouts) keep task with only
    their own types. No delegation hop, no second model spend, no
    ungated file tools outside the builder's own contract. (#539)
    """
    from deepagents import (  # noqa: E402
        GeneralPurposeSubagentProfile,
        HarnessProfileConfig,
        register_harness_profile,
    )

    provider = PROFILE_PROVIDERS.get(spec["provider"], spec["provider"])
    register_harness_profile(
        f"{provider}:{spec['model']}",
        HarnessProfileConfig(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)
        ),
    )
