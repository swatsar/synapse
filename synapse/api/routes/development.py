"""HTTP controls for the User Development Vector (Pillar I).

Every mutating endpoint is authorized and recorded by the unified
InvocationService. Read endpoints never persist state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.development import (
    DevelopmentVectorStore,
    UserDevelopmentVector,
)

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _workspace() -> Path:
    from synapse.api.invocation_service import get_invocation_service

    return Path(get_invocation_service().workspace_root).expanduser().resolve()


def _store() -> DevelopmentVectorStore:
    return DevelopmentVectorStore(_workspace() / ".synapse" / "development.sqlite3")


def _workspace_id(workspace_id: str = "") -> str:
    """Canonical workspace identity matching runtime integration helpers."""
    if workspace_id:
        return workspace_id
    return str(_workspace())


def _idempotency_key(http_request: Request, explicit: str | None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


class GoalRequest(BaseModel):
    statement: str
    kind: str = "explicit"
    horizon: str = "short"
    priority: float = Field(default=0.5, ge=0.0, le=1.0)


class VectorUpdateRequest(BaseModel):
    owner_id: str = ""
    workspace_id: str = ""
    domains: list[str] = Field(default_factory=list)
    interests: list[str] = Field(default_factory=list)
    active_projects: list[str] = Field(default_factory=list)
    recurring_tasks: list[str] = Field(default_factory=list)
    preferred_workflows: list[str] = Field(default_factory=list)
    capability_gaps: list[str] = Field(default_factory=list)
    learning_priorities: list[str] = Field(default_factory=list)
    privacy_policy: dict[str, Any] = Field(default_factory=dict)
    training_permissions: dict[str, Any] = Field(default_factory=dict)


@router.get("/vector")
async def get_vector(owner_id: str = "", workspace_id: str = "") -> dict[str, Any]:
    workspace_id = _workspace_id(workspace_id)
    store = _store()
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            # A GET is read-only: return the default view without persisting it.
            vector = UserDevelopmentVector(owner_id=owner_id, workspace_id=workspace_id)
        return {"vector": vector.to_dict(), "protocol_version": PROTOCOL_VERSION}
    finally:
        store.close()


@router.put("/vector")
async def upsert_vector(request: VectorUpdateRequest, http_request: Request) -> dict[str, Any]:
    return await invoke_gated_action(
        "development",
        "upsert_vector",
        request.model_dump(),
        idempotency_key=http_request.headers.get("Idempotency-Key"),
    )


@router.post("/goals")
async def add_goal(
    owner_id: str,
    request: GoalRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "development",
        "add_goal",
        {"owner_id": owner_id, **request.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.post("/goals/{goal_id}/cancel")
async def cancel_goal(
    owner_id: str,
    goal_id: str,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "development",
        "cancel_goal",
        {"owner_id": owner_id, "goal_id": goal_id},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.get("/curriculum")
async def get_curriculum(owner_id: str = "", workspace_id: str = "") -> dict[str, Any]:
    workspace_id = _workspace_id(workspace_id)
    store = _store()
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            return {"curriculum": None, "protocol_version": PROTOCOL_VERSION}
        from synapse.development import AdaptiveCurriculumEngine

        plan = AdaptiveCurriculumEngine().build(
            vector, owner_id=owner_id, workspace_id=workspace_id
        )
        return {
            "curriculum": plan.to_dict() if plan else None,
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


@router.post("/gaps/detect")
async def detect_gaps(
    owner_id: str,
    http_request: Request,
    observations: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "development",
        "detect_gaps",
        {"owner_id": owner_id, "observations": observations or []},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


__all__ = ["router"]
