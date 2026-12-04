"""Read historical lane items."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from backend import lane_dispatch

router = APIRouter(prefix="/api/dispatch", tags=["dispatch"])


class DispatchItem(BaseModel):
    repo: str = ""
    issue: int = 0
    state: str = ""
    added_at: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    detail: str = ""
    title: str = ""
    artifact_url: str = ""


class DispatchQueue(BaseModel):
    items: list[DispatchItem] = Field(default_factory=list)


@router.get("/queue", response_model=DispatchQueue)
def queue() -> dict:
    return {"items": lane_dispatch.queue_list()}
