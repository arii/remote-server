"""system router: read-only box health + per-container ops (#928)."""

import os
import subprocess
from datetime import UTC, datetime
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.core.containers import (
    CONTAINER_LOGS_TAIL_MAX,
    get_container_logs,
    get_container_stats,
    get_system_health,
    restart_container,
)
from backend.core.validation import require_confirm
from backend.exec.agent_turn import TERMINAL_STACK
from backend.exec.engine import compose_argv
from backend.ledger import append as ledger_append
from backend.shared.model_router import DEFAULT_TWT_BASE_URL
from backend.shared.twt_transport import client_kwargs

router = APIRouter(prefix="/api/system", tags=["system"])


class StackCheck(BaseModel):
    status: Literal["ok", "error", "blocked"]
    diagnostic: str | None = None


class LedgerSheetCheck(StackCheck):
    PENDING: int | None = Field(default=None, ge=0)
    FAILED: int | None = Field(default=None, ge=0)


class StackChecks(BaseModel):
    google_oauth_refresh: StackCheck
    agent_ledger_inbox: StackCheck
    factory_plan_tracker: StackCheck
    form_responses_1: LedgerSheetCheck
    twt_models: StackCheck
    twt_receipts: StackCheck
    # Absent from a terminal checkout older than this check.
    twt_spend_limits: StackCheck | None = None
    terminal_td_mcp_parity: StackCheck


class StackHealth(BaseModel):
    status: Literal["ok", "error"]
    checks: StackChecks


@router.get(
    "/stack-health", response_model=StackHealth, responses={503: {"model": StackHealth}}
)
def stack_health() -> StackHealth | JSONResponse:
    try:
        result = subprocess.run(
            compose_argv(
                "exec",
                "-T",
                "--workdir",
                TERMINAL_STACK,
                "terminal",
                "python3",
                "scripts/s5-stack-health.py",
                "--json",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(503, "S5 stack health probe timed out.") from None
    except OSError:
        raise HTTPException(503, "Could not launch S5 stack health probe.") from None

    try:
        report = StackHealth.model_validate_json(result.stdout)
    except ValueError:
        raise HTTPException(
            503, "S5 terminal did not return a stack health report."
        ) from None
    sheet = report.checks.form_responses_1
    if sheet.status == "ok" and (sheet.PENDING is None or sheet.FAILED is None):
        raise HTTPException(503, "S5 stack health report omitted Ledger counts.")
    healthy = all(
        check.status == "ok" for _, check in report.checks if check is not None
    )
    if (result.returncode == 0) != healthy or (report.status == "ok") != healthy:
        raise HTTPException(503, "S5 stack health report had inconsistent status.")
    if not healthy:
        return JSONResponse(status_code=503, content=report.model_dump())
    return report


class DiskInfo(BaseModel):
    total_gb: float | None = None
    used_gb: float | None = None
    free_gb: float | None = None
    percent: float | None = None
    summary: str | None = None
    error: str | None = None


class MemoryInfo(BaseModel):
    total_gb: float | None = None
    used_gb: float | None = None
    avail_gb: float | None = None
    percent: float | None = None
    summary: str | None = None
    error: str | None = None


class ContainerInfo(BaseModel):
    name: str = ""
    service: str = ""
    state: str = ""
    status: str = ""
    health: str = ""


class SystemHealth(BaseModel):
    disk: DiskInfo = Field(default_factory=DiskInfo)
    memory: MemoryInfo = Field(default_factory=MemoryInfo)
    containers: list[ContainerInfo] = Field(default_factory=list)
    containers_error: str | None = None


@router.get("/health", response_model=SystemHealth)
def health() -> dict:
    return get_system_health()


class TwTSpend(BaseModel):
    provider: str
    settled_cost_usd: float
    unsettled_attempts: int


class TwTRouteOutcome(BaseModel):
    trace_id: str
    timestamp: datetime
    http_status: int
    model: str | None
    provider: str | None


class TwTRoutes(BaseModel):
    coding: TwTRouteOutcome | None = Field(alias="route:coding")
    strong: TwTRouteOutcome | None = Field(alias="route:strong")
    fast: TwTRouteOutcome | None = Field(alias="route:fast")
    default: TwTRouteOutcome | None = Field(alias="route:default")


class TwTRejection(BaseModel):
    trace_id: str
    timestamp: datetime
    route: str
    http_status: int
    reason: str


class TwTObservability(BaseModel):
    since: datetime
    until: datetime
    spend_by_provider: list[TwTSpend]
    routes: TwTRoutes
    rejections: list[TwTRejection]


@router.get("/twt/observability", response_model=TwTObservability)
def twt_observability() -> TwTObservability:
    until = datetime.now(UTC)
    since = until.replace(hour=0, minute=0, second=0, microsecond=0)
    base = os.environ.get("TWT_BASE_URL", DEFAULT_TWT_BASE_URL).rstrip("/")
    params = {"since": since.isoformat(), "until": until.isoformat(), "limit": 5}
    try:
        with httpx.Client(timeout=5, **client_kwargs()) as client:
            response = client.get(f"{base}/observability", params=params)
            response.raise_for_status()
        return TwTObservability.model_validate(response.json())
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            503,
            f"TwT observability unavailable: gateway HTTP {exc.response.status_code}",
        ) from exc
    except (httpx.RequestError, httpx.InvalidURL, ValueError) as exc:
        raise HTTPException(
            503, f"TwT observability unavailable: {type(exc).__name__}"
        ) from exc


class ContainerStats(BaseModel):
    name: str = ""
    service: str = ""
    state: str = ""
    status: str = ""
    health: str = ""
    cpu_pct: float | None = None
    mem_used: str | None = None
    mem_limit: str | None = None


class SystemStats(BaseModel):
    containers: list[ContainerStats] = Field(default_factory=list)


@router.get("/stats", response_model=SystemStats)
def stats() -> dict:
    return get_container_stats()


class ContainerLogs(BaseModel):
    service: str = ""
    name: str = ""
    lines: list[str] = Field(default_factory=list)
    truncated: bool = False


class RestartRequest(BaseModel):
    intent: str = ""
    confirmed: bool = False


class RestartResult(BaseModel):
    ok: bool = True
    service: str = ""


@router.get("/containers/{service}/logs", response_model=ContainerLogs)
def container_logs(
    service: str,
    tail: int = Query(default=100, ge=1, le=CONTAINER_LOGS_TAIL_MAX),
) -> dict:
    try:
        return get_container_logs(service, tail=tail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown container: {service!r}")
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])


@router.post("/containers/{service}/restart", response_model=RestartResult)
def container_restart(service: str, body: RestartRequest) -> dict:
    require_confirm(body, "container-restart")
    try:
        result = restart_container(service)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown container: {service!r}")
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    ledger_append({"kind": "system", "event": f"container {service} restarted"})
    return result
