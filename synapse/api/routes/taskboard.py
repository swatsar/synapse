"""HTTP surface for the durable agent task board (tasker)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.api.taskboard_actions import taskboard_scope, taskboard_store
from synapse.security.principal import operator_principal
from synapse.taskboard import (
    TaskBoardError,
    TaskBoardNotFound,
    TaskBoardStatus,
)

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _read_context(board_id: str):
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    principal = operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
        role="operator",
    )
    scope = taskboard_scope(principal, service, board_id=board_id or "default")
    return taskboard_store(service), scope


def _idempotency_key(http_request: Request, explicit: str | None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


class TaskCreateRequest(BaseModel):
    board_id: str = "default"
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(min_length=1, max_length=20_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=32)
    required_capabilities: list[str] = Field(default_factory=list, max_length=32)
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    parent_task_id: str | None = None
    priority: int = Field(default=5, ge=0, le=100)
    source_kind: str = "operator"
    source_id: str = ""
    correlation_id: str | None = None
    external_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ClaimRequest(BaseModel):
    board_id: str = "default"
    agent_id: str = Field(min_length=1, max_length=128)
    lease_seconds: int = Field(default=300, ge=5, le=3600)
    expected_version: int | None = Field(default=None, ge=1)


class HeartbeatRequest(BaseModel):
    board_id: str = "default"
    agent_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=1, max_length=256)
    lease_seconds: int = Field(default=300, ge=5, le=3600)


class ReleaseRequest(BaseModel):
    board_id: str = "default"
    agent_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=1, max_length=256)
    reason: str | None = Field(default=None, max_length=2000)


class SubmitRequest(BaseModel):
    board_id: str = "default"
    agent_id: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=1, max_length=256)
    result_summary: str = Field(min_length=1, max_length=20_000)
    evidence: dict[str, Any] = Field(default_factory=dict)


class MessageRequest(BaseModel):
    board_id: str = "default"
    body: str = Field(min_length=1, max_length=20_000)
    sender_kind: str = "operator"
    sender_id: str = ""
    message_type: str = "comment"
    metadata: dict[str, Any] = Field(default_factory=dict)


class AcceptRequest(BaseModel):
    board_id: str = "default"
    note: str | None = Field(default=None, max_length=2000)
    expected_version: int | None = Field(default=None, ge=1)


class RejectRequest(BaseModel):
    board_id: str = "default"
    reason: str = Field(min_length=1, max_length=2000)
    expected_version: int | None = Field(default=None, ge=1)


class CancelRequest(BaseModel):
    board_id: str = "default"
    reason: str | None = Field(default=None, max_length=2000)
    expected_version: int | None = Field(default=None, ge=1)


@router.get("/tasks")
async def list_tasks(
    board_id: str = "default",
    status: str | None = None,
    claimed_by: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    store, scope = _read_context(board_id)
    try:
        tasks, total = store.list_tasks(
            scope,
            status=status,
            claimed_by=claimed_by,
            limit=limit,
            offset=offset,
        )
    except TaskBoardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        store.close()
    return {
        "tasks": [task.to_dict() for task in tasks],
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(tasks) < total,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/tasks/{task_id}")
async def get_task(task_id: str, board_id: str = "default") -> dict[str, Any]:
    store, scope = _read_context(board_id)
    try:
        task = store.get_task(scope, task_id)
    finally:
        store.close()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}


@router.get("/tasks/{task_id}/messages")
async def list_task_messages(
    task_id: str,
    board_id: str = "default",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    store, scope = _read_context(board_id)
    try:
        messages = store.list_messages(scope, task_id, limit=limit, offset=offset)
    except TaskBoardNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TaskBoardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        store.close()
    return {
        "messages": [message.to_dict() for message in messages],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/tasks/{task_id}/events")
async def list_task_events(
    task_id: str,
    board_id: str = "default",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    store, scope = _read_context(board_id)
    try:
        events = store.list_events(scope, task_id, limit=limit, offset=offset)
    except TaskBoardNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TaskBoardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        store.close()
    return {"events": events, "protocol_version": PROTOCOL_VERSION}


@router.post("/tasks")
async def create_task(
    body: TaskCreateRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "post",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "created": result["created"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/claim")
async def claim_task(
    task_id: str,
    body: ClaimRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "claim",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "lease_token": result["lease_token"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/heartbeat")
async def heartbeat_task(
    task_id: str,
    body: HeartbeatRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "heartbeat",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/release")
async def release_task(
    task_id: str,
    body: ReleaseRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "release",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/submit")
async def submit_task(
    task_id: str,
    body: SubmitRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "submit",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/messages")
async def add_task_message(
    task_id: str,
    body: MessageRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "message",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "message": result["message"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/accept")
async def accept_task(
    task_id: str,
    body: AcceptRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "accept",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/reject")
async def reject_task(
    task_id: str,
    body: RejectRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await invoke_gated_action(
        "taskboard",
        "reject",
        {"task_id": task_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    http_request: Request,
    body: CancelRequest | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    params = {"task_id": task_id}
    if body is not None:
        params.update(body.model_dump())
    result = await invoke_gated_action(
        "taskboard",
        "cancel",
        params,
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )
    return {
        "task": result["task"],
        "invocation_receipt": result["invocation_receipt"],
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = ["router", "PROTOCOL_VERSION", "TaskBoardStatus"]
