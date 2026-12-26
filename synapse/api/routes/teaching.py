"""HTTP controls for Interactive Teacher-Student sessions (Pillar II).

Every session mutation is authorized and recorded by the unified
InvocationService; the route layer never writes the teaching store directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.learning.sessions import TeachingSessionStore

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _workspace() -> Path:
    from synapse.api.invocation_service import get_invocation_service

    return Path(get_invocation_service().workspace_root).expanduser().resolve()


def _store() -> TeachingSessionStore:
    return TeachingSessionStore(_workspace() / ".synapse" / "teaching.sqlite3")


def _idempotency_key(http_request: Request, explicit: str | None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


class SessionCreateRequest(BaseModel):
    student_model: str = ""
    teacher_id: str = ""
    target_capability: str = ""
    user_development_objective: str = ""
    learning_objective: str = ""
    privacy_status: str = "restricted"
    training_usage_rights: str = "none"


class QuestionRequest(BaseModel):
    question: str
    author: str = "student"


class ExplanationRequest(BaseModel):
    text: str
    source: str = "teacher"


class ExaminationRequest(BaseModel):
    holdout_results: list[dict[str, Any]] = Field(default_factory=list)
    required_score: float = 0.70
    max_regression: float = 0.10
    baseline: float | None = None


@router.post("/sessions")
async def create_session(
    request: SessionCreateRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "teaching",
        "create_session",
        request.model_dump(),
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.get("/sessions")
async def list_sessions(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    store = _store()
    try:
        return {
            "sessions": store.list_sessions(limit=limit, status=status),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


@router.get("/sessions/{session_id}")
async def get_session(session_id: str) -> dict[str, Any]:
    store = _store()
    try:
        session = store.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Teaching session not found")
        return {"session": session.to_dict(), "protocol_version": PROTOCOL_VERSION}
    finally:
        store.close()


@router.post("/sessions/{session_id}/questions")
async def add_question(
    session_id: str,
    request: QuestionRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "teaching",
        "add_question",
        {"session_id": session_id, **request.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.post("/sessions/{session_id}/explanations")
async def add_explanation(
    session_id: str,
    request: ExplanationRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "teaching",
        "add_explanation",
        {"session_id": session_id, **request.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.post("/sessions/{session_id}/examine")
async def examine_session(
    session_id: str,
    request: ExaminationRequest,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Run a teacher-free independent examination on unseen holdout tasks."""
    return await invoke_gated_action(
        "teaching",
        "examine",
        {"session_id": session_id, **request.model_dump()},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.post("/sessions/{session_id}/complete")
async def complete_session(
    session_id: str,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "teaching",
        "complete",
        {"session_id": session_id},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


__all__ = ["router"]
