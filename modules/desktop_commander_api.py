"""HTTP surface for the R22 Desktop Commander gateway.

Mounted on the existing Core application next to the control, internet and
memory routers. Authentication and authorisation reuse ``control_api.guard``:
there is one operator boundary, not a second one for desktop operations.

Every mutating request must carry ``approve: true`` and is refused with a
policy decision otherwise. The response always distinguishes:

* ``ok`` — executed, with the verified result and audit id;
* ``requires_approval`` — nothing was executed;
* ``refused`` — the policy denied the request (path, boundary, sensitivity);
* ``error`` — a handler failed; the audit record names the defect.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from modules import desktop_commander
from modules.control_api import guard

router = APIRouter(prefix="/desktop-commander", tags=["desktop-commander"])


class ExecuteIn(BaseModel):
    tool: str = Field(min_length=3, max_length=80)
    arguments: dict[str, Any] = Field(default_factory=dict)
    approve: bool = False


@router.get("/status")
def status(request: Request) -> dict[str, Any]:
    guard(request)
    return desktop_commander.status()


@router.get("/tools")
def tools(request: Request) -> dict[str, Any]:
    guard(request)
    return {"contract": desktop_commander.CONTRACT,
            "tools": desktop_commander.catalogue()}


@router.get("/workspace")
def workspace(request: Request) -> dict[str, Any]:
    guard(request)
    return desktop_commander.execute("desktop.get_overview", actor=_actor(request))


@router.post("/execute")
def execute(payload: ExecuteIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    return desktop_commander.execute(payload.tool, payload.arguments,
                                     approved=payload.approve,
                                     actor=_actor(request))


@router.get("/audit")
def audit(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    guard(request)
    return desktop_commander.recent_audit(limit)


def _actor(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    return f"operator@{host}"
