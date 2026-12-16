"""Shared human-wheel gate for live driving and skill replay."""

from fastapi import HTTPException

from backend.api.routers import agent_control

GATE_VERSION = "human-wheel-v1"


class BrowserDriverError(Exception):
    """Browser execution failed or was refused."""


class HumanWheelPaused(HTTPException, BrowserDriverError):
    """The human gate refused an action before mutation."""


def require_human_not_driving() -> None:
    try:
        state = agent_control.read_control_state()
    except agent_control.ControlStateError as exc:
        raise HumanWheelPaused(
            status_code=409,
            detail="agent control state unreadable; refusing to drive",
        ) from exc
    if state.state == "PAUSED_BY_USER":
        raise HumanWheelPaused(
            status_code=409,
            detail="you have the wheel: human is driving (agent paused)",
        )
