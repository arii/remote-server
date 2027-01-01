"""Per-turn cost quotes over ledger usage (issue #398). Stdlib-only.

quote(model, usage) -> (cost_usd | None, metered): ollama:* is local.
Model free/paid flags and rates come from the configured registry. The
METERED_RATE_* environment pair is an emergency override for models
without a registry price row. Unrated remote usage has cost None and fails
the shared spend gate closed. Rates are $/1M tokens (input, output).
Never raises.
"""

import os

from backend.shared import model_registry

FREE_PREFIX = "ollama:"
PROVIDERS = ("ollama", "openrouter", "nebius", "twt")


def _model_identifier(model):
    prefix, separator, identifier = model.partition(":")
    if separator and prefix in PROVIDERS:
        return identifier
    return model


# Sorry-sentinel model labels: the harness records these when no
# model was ever resolved, so no model call could have spent
# anything (coder._implement_and_finish pre-resolve crashes file
# model="unknown"; auditor failure rows file "unknown:model";
# routing labels name the route, never a model — a slop-review turn
# that never dispatched files model="default" with zero tokens).
# With an explicit all-zero token triple they quote $0 non-metered
# (#1159: zero-token sorry rows must not fail-close the spend
# gate; #1870: a zero-token "default"-route row halted the queue).
# Anything else with these labels — real tokens, or a
# missing/partial usage that proves nothing — stays fail-closed.
# Bare real-model labels with zeros stay fail-closed: usage may have
# been lost in a crash (#1121).
# "route:strong" is the same kind of routing label as "route:default":
# a verify-fix turn refused by the gateway (502, all providers
# exhausted) records model="route:strong" with an explicit zero
# triple — no provider executed, nothing metered (#1814 halt; 61 such
# rows in queue history).
SORRY_MODELS = frozenset(
    {"unknown", "unknown:model", "default", "route:default", "route:strong"}
)

ZERO_TRIPLE = ("input_tokens", "output_tokens", "total_tokens")

SPEND_CAP_ENV = "NEBIUS_SPEND_CAP_USD"

# Fail-closed default when NEBIUS_SPEND_CAP_USD is unset/blank
# (#885): an Ollama outage must not silently route unlimited paid
# traffic. Explicit-set behavior is unchanged — only the unset
# default moved from uncapped to this conservative cap.
DEFAULT_SPEND_CAP_USD = 5.0


def spend_cap():
    """Configured metered-spend cap in USD. Never None, never raises.

    Unset/blank means the conservative DEFAULT_SPEND_CAP_USD; 0
    blocks every metered call; negatives clamp to 0. Unparseable
    fails closed to 0 (a typo'd cap must block, never silently
    uncap).
    """
    try:
        raw = (os.environ.get(SPEND_CAP_ENV) or "").strip()
        if not raw:
            return DEFAULT_SPEND_CAP_USD
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def _env_rates():
    """Override rate for models without a registry price, or None."""
    try:
        raw_in = os.environ.get("METERED_RATE_IN_PER_1M")
        raw_out = os.environ.get("METERED_RATE_OUT_PER_1M")
        if not raw_in or not raw_out:
            return None
        return (float(raw_in), float(raw_out))
    except (TypeError, ValueError):
        return None


def _tokens(usage):
    """(input, output) ints. Total-only usage bills at the output
    (higher) rate: spend estimates never understate. Never raises."""
    try:
        usage = usage or {}
        n_in = int(usage.get("input_tokens") or 0)
        n_out = int(usage.get("output_tokens") or 0)
        if n_in == 0 and n_out == 0:
            n_out = int(usage.get("total_tokens") or 0)
        return max(n_in, 0), max(n_out, 0)
    except (TypeError, ValueError):
        return 0, 0


def rate_for(model):
    """(in, out) $/1M registry rate for a metered model, else None.

    Registry free/paid flags and current price rows are authoritative. The
    environment pair prices only models without a registry price row. Local
    and TwT route labels have no direct rate here; unrated models yield None
    so the caller fails the spend gate closed. Never raises.
    """
    try:
        if not isinstance(model, str) or not model:
            return None
        if model.startswith(FREE_PREFIX) or model.startswith("twt:"):
            return None
        identifier = _model_identifier(model)
        prefix = model.partition(":")[0]
        registry_row = model_registry.model_row(identifier)
        if (
            prefix in PROVIDERS
            and registry_row is not None
            and registry_row["is_free"] == 1
        ):
            return (0.0, 0.0)
        row = model_registry.pricing_row(identifier)
        if row is not None:
            return (float(row["prompt_per_1m"]), float(row["completion_per_1m"]))
        return _env_rates()
    except Exception:
        return None


def _is_sorry_zero(model, usage):
    """True for a sorry-sentinel label with explicit zero tokens.

    Per-token rates make 0 tokens $0 on every backend, so there is
    no spend to rate — unlike a bare real-model label with zeros
    (#1121: usage may have been lost in a crash, stays
    fail-closed). Never raises."""
    try:
        if model not in SORRY_MODELS:
            return False
        if not isinstance(usage, dict):
            return False
        return all(
            int(usage.get(key) or 0) == 0 and key in usage for key in ZERO_TRIPLE
        )
    except (TypeError, ValueError, AttributeError):
        return False


def model_label(model, provider=None):
    """Normalize `{provider}:{model}` once without double-prefixing."""
    if not isinstance(model, str) or not model or provider not in PROVIDERS:
        return model
    prefix, separator, name = model.partition(":")
    if separator and prefix in PROVIDERS:
        model = name
    return f"{provider}:{model}"


def quote(model, usage, provider=None):
    """(cost_usd | None, metered) for one turn. Never raises."""
    try:
        if _is_sorry_zero(model, usage):
            return 0.0, False
        if not isinstance(model, str) or not model:
            return None, True
        model = model_label(model, provider)
        if model.startswith(FREE_PREFIX):
            return 0.0, False
        rate = rate_for(model)
        if rate is None:
            return None, True
        n_in, n_out = _tokens(usage)
        cost = n_in / 1e6 * rate[0] + n_out / 1e6 * rate[1]
        return round(cost, 6), True
    except Exception:
        return None, True
