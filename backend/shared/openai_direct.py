"""Run the issue-scoped Codex pilot and derive ledger rows from its receipts."""

from contextlib import ExitStack
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

from backend.shared import ledger, twt_provenance
from scripts.openai_pilot_forwarder import Budget, PILOT_CAP as PILOT_CAP, tokens


NODE = "node@sha256:e273cf2a19c7334c03f52e2ca933ecdfc3fbfaad49db7b8bc8c3edd9ac34e9c7"
PYTHON = (
    "python@sha256:db20d8506e2f15b6db39b40b6015ca46bae855dec6dd326d462cfe79ae972893"
)
USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")


def key_from_env_file(path):
    for line in Path(path).read_text().splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "OPENAI_API_KEY" and value.strip():
            return value.strip().strip("\"'")
    raise RuntimeError("OPENAI_API_KEY is absent from the factory .env")


def live_pricing(key, catalog_prices):
    request = urllib.request.Request(
        "https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        available = {row["id"] for row in json.load(response)["data"]}
    models = twt_provenance.query_gateway_models(
        os.environ["TWT_BASE_URL"], uds=os.environ.get("TWT_UDS")
    )
    candidates = [
        (row["model_id"], row["max_output_tokens"])
        for row in models
        if row.get("provider") == "openai"
        and row.get("tools")
        and row["model_id"] in available & catalog_prices.keys()
        and not row["model_id"].startswith("gpt-5-mini")
        and type(row.get("max_output_tokens")) is int
        and row["max_output_tokens"] > 0
    ]
    if not candidates:
        raise RuntimeError(
            "no eligible live direct model with verified direct catalog pricing"
        )
    model, limit = min(candidates, key=lambda item: Decimal(catalog_prices[item[0]][2]))
    return {"model": model, "max_output": limit, "rates": catalog_prices[model]}


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def receipt_rows(directory):
    rows = {}
    for pricing_file in sorted(directory.glob("direct-*-pricing.json")):
        stem = pricing_file.name.removesuffix("-pricing.json")
        pricing = json.loads(pricing_file.read_text())
        budget = Budget(
            pricing["model"],
            pricing["max_output"],
            *pricing["rates"],
            spent=pricing["prior_spend_usd"],
        )
        waiting = None
        for event in events(directory / f"{stem}-requests.jsonl"):
            kind = event["event"]
            if kind == "admitted":
                if waiting is not None:
                    raise ValueError("overlapping direct reservations")
                waiting = event
            elif kind == "receipt":
                rid = event["response_id"]
                usage = {field: tokens(event["usage"][field]) for field in USAGE_KEYS}
                cost = budget.cost(*usage.values())
                window = event["time_window"]
                if (
                    waiting is None
                    or window["started"] != waiting["started"]
                    or not window["started"] <= window["ended"]
                    or not isinstance(rid, str)
                    or not rid
                    or rid in rows
                    or event["model"] != budget.model
                    or cost != Decimal(event["cost_usd"])
                    or cost > Decimal(waiting["reservation_usd"])
                    or budget.spent + Decimal(waiting["reservation_usd"]) > PILOT_CAP
                ):
                    raise ValueError("invalid direct receipt")
                budget.spent += cost
                rows[rid] = {
                    "source": "openai-direct",
                    "provider": "openai-direct",
                    "model": budget.model,
                    "thread_id": rid,
                    "response_ids": [rid],
                    "ts": window["ended"],
                    "time_window": window,
                    "usage": usage,
                    "cost_usd": float(cost),
                    "costs_api_unverified": True,
                    "cost_basis": "reported",
                    "metered": True,
                    "extra": {"llm_call": True, "audit": f"{stem}-codex.jsonl"},
                }
                waiting = None
        if waiting is not None:
            raise ValueError("an admitted direct OpenAI request has no receipt")
    return rows


def materialize(directory):
    rows = receipt_rows(directory)
    with ledger.locked():
        path = Path(ledger.current_path())
        existing = set()
        for row in events(path) if path.is_file() else ():
            if row.get("source") != "openai-direct":
                continue
            rid = row["thread_id"]
            if not ledger.owns_row(row) and rid not in rows:
                continue
            if rid in existing or rid not in rows or ledger.owned_row(rows[rid]) != row:
                raise ReceiptOwnershipError(
                    "direct ledger receipt disagrees with the audit"
                )
            existing.add(rid)
        ledger.append_rows_locked(
            path,
            (ledger.owned_row(row) for rid, row in rows.items() if rid not in existing),
        )
    return rows


class ReceiptOwnershipError(ValueError):
    pass


def saved_run(directory):
    paths = list(directory.glob("direct-*-pricing.json"))
    if not paths:
        return None
    if len(paths) != 1:
        raise ValueError("expected exactly one saved Codex run")
    pricing_file = paths[0]
    artifact = pricing_file.with_name(
        pricing_file.name.removesuffix("-pricing.json") + "-codex.jsonl"
    )
    turns = [row for row in events(artifact) if row.get("type") == "turn.completed"]
    receipts = receipt_rows(directory)
    if (
        len(turns) != 1
        or not receipts
        or any(
            tokens(turns[0]["usage"][key])
            != sum(row["usage"][key] for row in receipts.values())
            for key in USAGE_KEYS
        )
    ):
        raise ValueError("saved Codex turn and OpenAI receipts do not match")
    return 0, artifact, json.loads(pricing_file.read_text())


def run(worktree, directory, attempt, prompt, config, factory_checkout, *, spent):
    if any(directory.glob("direct-*-pricing.json")):
        raise RuntimeError(
            "a direct pilot already started; reconcile its saved run before another attempt"
        )
    factory = Path(factory_checkout)
    key = key_from_env_file(factory / ".env")
    pricing = live_pricing(key, config["direct_catalog_prices"])
    pricing["prior_spend_usd"] = str(spent)
    stem = f"direct-{attempt}"
    pricing_path = directory / f"{stem}-pricing.json"
    requests = directory / f"{stem}-requests.jsonl"
    codex = directory / f"{stem}-codex.jsonl"
    forwarder = factory / "scripts/openai_pilot_forwarder.py"
    network, sidecar = f"pilot-{attempt}", f"budget-{attempt}"
    env = os.environ | {
        "OPENAI_API_KEY": key,
        "PILOT_MODEL": pricing["model"],
        "PILOT_MAX_OUTPUT": str(pricing["max_output"]),
        "PILOT_PRIOR_SPEND": pricing["prior_spend_usd"],
        **dict(
            zip(
                ("PILOT_INPUT_RATE", "PILOT_CACHED_RATE", "PILOT_OUTPUT_RATE"),
                pricing["rates"],
            )
        ),
    }
    host_path = str(Path("/home/ari/repos") / Path(worktree).relative_to("/srv/repos"))
    with ExitStack() as stack:

        def docker(*args, **kwargs):
            return subprocess.run(["docker", *args], check=True, **kwargs)

        def cleanup(*args):
            subprocess.run(
                ["docker", *args],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )

        docker("network", "create", network, stdout=subprocess.DEVNULL)
        stack.callback(cleanup, "network", "rm", network)
        with pricing_path.open("x", encoding="utf-8") as handle:
            json.dump(pricing, handle)
        request_log = stack.enter_context(requests.open("xb"))
        sidecar_process = subprocess.Popen(
            [
                "docker",
                "run",
                "-i",
                "--rm",
                "--name",
                sidecar,
                "--network",
                network,
                *(
                    argument
                    for name in (
                        "OPENAI_API_KEY",
                        "PILOT_MODEL",
                        "PILOT_MAX_OUTPUT",
                        "PILOT_INPUT_RATE",
                        "PILOT_CACHED_RATE",
                        "PILOT_OUTPUT_RATE",
                        "PILOT_PRIOR_SPEND",
                    )
                    for argument in ("-e", name)
                ),
                PYTHON,
                "python",
                "-u",
                "-c",
                forwarder.read_text(),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=request_log,
        )
        stack.callback(cleanup, "stop", sidecar)
        for _ in range(100):
            if requests.stat().st_size:
                break
            if sidecar_process.poll() is not None:
                raise RuntimeError("pilot forwarder failed to start")
            time.sleep(0.1)
        else:
            raise RuntimeError("pilot forwarder did not become ready")
        with codex.open("xb") as audit:
            stack.callback(cleanup, "stop", f"codex-{attempt}")
            result = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--name",
                    f"codex-{attempt}",
                    "--network",
                    network,
                    "--mount",
                    f"type=bind,source={host_path},target=/work",
                    "--workdir",
                    "/work",
                    "--user",
                    f"{os.getuid()}:{os.getgid()}",
                    "-e",
                    "HOME=/tmp",
                    "-e",
                    "PILOT_AUTH=local-only",
                    NODE,
                    "npx",
                    "--yes",
                    "@openai/codex@0.173.0",
                    "exec",
                    "--json",
                    "--skip-git-repo-check",
                    "--sandbox",
                    "danger-full-access",
                    "-m",
                    pricing["model"],
                    "-c",
                    'model_provider="pilot"',
                    "-c",
                    'web_search="disabled"',
                    "-c",
                    'model_providers.pilot.name="Pilot"',
                    "-c",
                    f'model_providers.pilot.base_url="http://{sidecar}:8080/v1"',
                    "-c",
                    'model_providers.pilot.wire_api="responses"',
                    "-c",
                    'model_providers.pilot.env_key="PILOT_AUTH"',
                    "-",
                ],
                input=prompt.encode(),
                stdout=audit,
                timeout=1800,
            )
    return result.returncode, codex, pricing
