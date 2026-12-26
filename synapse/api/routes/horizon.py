"""HTTP surface for durable long-horizon coding/computer plans."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.api.horizon_actions import horizon_scope, horizon_store
from synapse.cognition import CognitionError
from synapse.horizon.models import HorizonConflict, HorizonError, HorizonNotFound
from synapse.horizon.planner import action_catalog
from synapse.security.principal import operator_principal

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _read_context():
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    principal = operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
        role="operator",
    )
    return service, principal, horizon_scope(principal, service)


def _raise_http(exc: BaseException) -> None:
    if isinstance(exc, HorizonNotFound):
        code = 404
    elif isinstance(exc, HorizonConflict):
        code = 409
    else:
        code = 400
    raise HTTPException(status_code=code, detail=str(exc)) from exc


def _idempotency_key(http_request: Request, explicit: str | None = None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


class HorizonStepInput(BaseModel):
    step_id: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=200)
    action_type: str = Field(min_length=1, max_length=48)
    action_name: str = Field(min_length=1, max_length=48)
    params: dict[str, Any] = Field(default_factory=dict)
    required_capabilities: list[str] | None = None
    risk_level: int | None = Field(default=None, ge=1, le=5)
    requires_approval: bool | None = None


class HorizonCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=20_000)
    steps: list[HorizonStepInput] | None = None
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=16)
    max_steps: int | None = Field(default=None, ge=1, le=128)
    max_attempts: int = Field(default=3, ge=1, le=10)
    metadata: dict[str, Any] = Field(default_factory=dict)
    url: str | None = Field(default=None, max_length=2_000)
    analysis_id: str | None = Field(default=None, max_length=128)
    task_id: str | None = Field(default=None, max_length=128)
    project_id: str | None = Field(default=None, max_length=128)


class StepRecordRequest(BaseModel):
    status: str = Field(min_length=1, max_length=32)
    result: dict[str, Any] = Field(default_factory=dict)
    invocation_receipt: dict[str, Any] = Field(default_factory=dict)
    error: str | None = Field(default=None, max_length=2_000)
    expected_version: int | None = Field(default=None, ge=1)


class RetryRequest(BaseModel):
    note: str = Field(default="", max_length=2_000)


class SessionActionRequest(BaseModel):
    note: str = Field(default="", max_length=2_000)


class HorizonCheckpointRequest(BaseModel):
    note: str = Field(default="checkpoint", max_length=2_000)
    state: dict[str, Any] = Field(default_factory=dict)


@router.get("/actions")
async def list_horizon_actions() -> dict[str, Any]:
    actions = action_catalog()
    return {
        "actions": actions,
        "count": len(actions),
        "note": (
            "allowed plan step descriptors; actual execution remains in the "
            "existing gated manifests"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/sessions")
async def list_horizon_sessions(
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        sessions, total = store.list_sessions(scope, status=status, limit=limit, offset=offset)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "sessions": sessions,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(sessions) < total,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/sessions/{session_id}")
async def get_horizon_session(session_id: str) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        info = store.get_session(scope, session_id)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    if info is None:
        raise HTTPException(status_code=404, detail="horizon session not found")
    return info


@router.get("/sessions/{session_id}/resume")
async def resume_horizon_session(session_id: str) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        info = store.resume_info(scope, session_id)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    return info


@router.get("/sessions/{session_id}/steps")
async def list_horizon_steps(session_id: str) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        info = store.get_session(scope, session_id)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    if info is None:
        raise HTTPException(status_code=404, detail="horizon session not found")
    return {
        "steps": info["steps"],
        "count": len(info["steps"]),
        "next_step": info["next_step"],
        "progress": info["progress"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/sessions/{session_id}/events")
async def list_horizon_events(
    session_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        events = store.list_events(scope, session_id, after=after, limit=limit)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "events": events,
        "count": len(events),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/sessions/{session_id}/checkpoints")
async def list_horizon_checkpoints(
    session_id: str,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = horizon_store(service)
    try:
        checkpoints = store.list_checkpoints(scope, session_id, limit=limit)
    except (HorizonError, CognitionError) as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "checkpoints": checkpoints,
        "count": len(checkpoints),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/sessions")
async def create_horizon_session(
    http_request: Request, body: HorizonCreateRequest
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "create",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/steps/{step_id}/record")
async def record_horizon_step(
    http_request: Request,
    session_id: str,
    step_id: str,
    body: StepRecordRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "record_step",
        {"session_id": session_id, "step_id": step_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/steps/{step_id}/retry")
async def retry_horizon_step(
    http_request: Request,
    session_id: str,
    step_id: str,
    body: RetryRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "retry_step",
        {
            "session_id": session_id,
            "step_id": step_id,
            "note": body.note if body else "",
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/pause")
async def pause_horizon_session(
    http_request: Request,
    session_id: str,
    body: SessionActionRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "pause",
        {"session_id": session_id, "note": body.note if body else ""},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/resume")
async def resume_horizon_session_action(
    http_request: Request,
    session_id: str,
    body: SessionActionRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "resume",
        {"session_id": session_id, "note": body.note if body else ""},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/cancel")
async def cancel_horizon_session(
    http_request: Request,
    session_id: str,
    body: SessionActionRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "cancel",
        {"session_id": session_id, "note": body.note if body else ""},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/sessions/{session_id}/checkpoint")
async def checkpoint_horizon_session(
    http_request: Request,
    session_id: str,
    body: HorizonCheckpointRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "horizon",
        "checkpoint",
        {
            "session_id": session_id,
            "note": body.note if body else "checkpoint",
            "state": body.state if body else {},
        },
        idempotency_key=_idempotency_key(http_request),
    )
