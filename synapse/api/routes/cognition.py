"""HTTP surface for the experimental Adaptive Cognitive Architecture shell."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from synapse.api.cognition_actions import (
    cognition_scope,
    cognition_store,
    project_store,
)
from synapse.api.gated_action import invoke_gated_action
from synapse.cognition import (
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    evolution_policy,
    project_progress,
    role_catalog,
)
from synapse.security.principal import operator_principal
from synapse.taskboard import TaskBoardError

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
    scope = cognition_scope(principal, service)
    return service, principal, scope


def _raise_http(exc: BaseException) -> None:
    if isinstance(exc, CognitionNotFound):
        code = 404
    elif isinstance(exc, CognitionConflict):
        code = 409
    else:
        code = 400
    raise HTTPException(status_code=code, detail=str(exc)) from exc


def _idempotency_key(http_request: Request, explicit: str | None = None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


def _task_context(
    service: Any, principal: Any, project: Any
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    from synapse.api.taskboard_actions import taskboard_scope, taskboard_store

    store = taskboard_store(service)
    try:
        task_scope = taskboard_scope(principal, service, board_id=project.board_id)
        linked = {task_id for phase in project.phases for task_id in phase.task_ids}
        statuses: dict[str, str] = {}
        open_tasks: list[dict[str, Any]] = []
        offset = 0
        while offset < 10_000:
            page, total = store.list_tasks(task_scope, limit=200, offset=offset)
            for task in page:
                statuses[task.task_id] = task.status.value
                if task.task_id in linked and task.status.value not in {"completed", "cancelled"}:
                    open_tasks.append(task.to_dict())
            offset += len(page)
            if not page or offset >= total:
                break
        return statuses, open_tasks
    finally:
        store.close()


class MemoryRetainRequest(BaseModel):
    kind: str = "episodic"
    content: str = Field(min_length=1, max_length=20_000)
    summary: str = Field(default="", max_length=4_000)
    provenance: str | None = Field(default=None, max_length=500)
    source_kind: str = "operator"
    source_id: str = Field(default="", max_length=200)
    tags: list[str] = Field(default_factory=list, max_length=32)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    verification: str = "unverified"
    dedupe_key: str | None = Field(default=None, max_length=200)
    subject: str | None = Field(default=None, max_length=500)
    predicate: str | None = Field(default=None, max_length=200)
    object_value: str | None = Field(default=None, max_length=2_000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: float | None = Field(default=None, gt=0, le=10 * 365 * 24 * 3600)
    expires_at: str | None = Field(default=None, max_length=64)


class ConsolidateRequest(BaseModel):
    promote: bool = False


class ForgetRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=1_000)


class ResolveConflictRequest(BaseModel):
    winner_memory_id: str | None = Field(default=None, max_length=128)
    note: str = Field(default="", max_length=2_000)
    verify_winner: bool = False


class ProjectCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=20_000)
    phases: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    board_id: str = Field(default="default", max_length=64)
    external_ref: str | None = Field(default=None, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PhaseUpdateRequest(BaseModel):
    phase_id: str = Field(min_length=1, max_length=64)
    status: str | None = Field(default=None, max_length=32)
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    name: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=2_000)
    expected_version: int | None = Field(default=None, ge=1)


class ProjectStatusRequest(BaseModel):
    status: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=2_000)
    expected_version: int | None = Field(default=None, ge=1)


class LinkTaskRequest(BaseModel):
    phase_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=128)
    expected_version: int | None = Field(default=None, ge=1)


class CheckpointRequest(BaseModel):
    note: str = Field(min_length=1, max_length=4_000)
    state: dict[str, Any] = Field(default_factory=dict)
    expected_version: int | None = Field(default=None, ge=1)


class TeamComposeRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=20_000)
    max_agents: int = Field(default=6, ge=1, le=11)
    risk_level: int = Field(default=1, ge=1, le=5)


class EvolutionAssessRequest(BaseModel):
    proposal: dict[str, Any]
    isolated_training: bool = False
    evaluation_passed: bool = False
    regression_passed: bool = False
    holdout_passed: bool = False
    rollback_ready: bool = False


# ---------------------------------------------------------------------------
# Read-only routes
# ---------------------------------------------------------------------------


@router.get("/projects")
async def list_projects(
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = project_store(service)
    try:
        projects, total = store.list_projects(scope, status=status, limit=limit, offset=offset)
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "projects": [project.to_dict() for project in projects],
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(projects) < total,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/projects/{project_id}")
async def get_project(project_id: str) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = project_store(service)
    try:
        project = store.get_project(scope, project_id)
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {
        "project": project.to_dict(),
        "progress": project_progress(project),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/projects/{project_id}/resume")
async def resume_project(project_id: str) -> dict[str, Any]:
    service, principal, scope = _read_context()
    store = project_store(service)
    try:
        project = store.get_project(scope, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        try:
            statuses, open_tasks = _task_context(service, principal, project)
        except TaskBoardError as exc:
            _raise_http(
                CognitionNotFound(str(exc))
                if "not found" in str(exc).lower()
                else CognitionError(str(exc))
            )
        result = store.resume(
            scope,
            project_id,
            task_statuses=statuses,
            open_tasks=open_tasks,
        )
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return result


@router.get("/projects/{project_id}/checkpoints")
async def list_project_checkpoints(
    project_id: str,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = project_store(service)
    try:
        checkpoints = store.list_checkpoints(scope, project_id, limit=limit)
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "checkpoints": checkpoints,
        "count": len(checkpoints),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/projects/{project_id}/events")
async def list_project_events(
    project_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = project_store(service)
    try:
        events = store.list_events(scope, project_id, after=after, limit=limit)
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "events": events,
        "count": len(events),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/memory")
async def read_memory(
    q: str | None = None,
    kind: str | None = None,
    verification: str | None = None,
    tag: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = cognition_store(service)
    try:
        if q is not None:
            records = store.recall(
                scope,
                q,
                kinds=[kind] if kind else None,
                tags=[tag] if tag else None,
                verification=verification,
                limit=limit,
            )
            return {
                "mode": "recall",
                "query": q,
                "records": [record.to_dict() for record in records],
                "count": len(records),
                "limit": limit,
                "protocol_version": PROTOCOL_VERSION,
            }
        records, total = store.list_records(
            scope,
            kind=kind,
            verification=verification,
            tag=tag,
            limit=limit,
            offset=offset,
        )
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "mode": "list",
        "records": [record.to_dict() for record in records],
        "count": len(records),
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(records) < total,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/memory/{memory_id}")
async def get_memory(
    memory_id: str,
    include_deleted: bool = False,
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = cognition_store(service)
    try:
        record = store.get(scope, memory_id, include_deleted=include_deleted)
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    if record is None:
        raise HTTPException(status_code=404, detail="memory record not found")
    return {"memory": record.to_dict(), "protocol_version": PROTOCOL_VERSION}


@router.get("/context")
async def pack_context(
    q: str = "",
    max_chars: int = Query(default=1200, ge=64, le=50000),
    kind: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = cognition_store(service)
    try:
        packed = store.context_pack(
            scope,
            q,
            max_chars=max_chars,
            kinds=[kind] if kind else None,
            limit=limit,
        )
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    packed["protocol_version"] = PROTOCOL_VERSION
    return packed


@router.get("/conflicts")
async def list_conflicts(
    status: str | None = "open",
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service, _, scope = _read_context()
    store = cognition_store(service)
    try:
        conflicts, total = store.list_conflicts(
            scope,
            status=None if status in (None, "all") else status,
            limit=limit,
            offset=offset,
        )
    except CognitionError as exc:
        _raise_http(exc)
    finally:
        store.close()
    return {
        "conflicts": conflicts,
        "total": total,
        "limit": limit,
        "offset": offset,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/evolution/levels")
async def list_evolution_levels() -> dict[str, Any]:
    return {
        "levels": evolution_policy(),
        "note": (
            "policy/preflight only; no level auto-applies, and L3+ promotion "
            "requires the existing owner-approved pipeline with its gate unchanged"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/roles")
async def list_agent_roles() -> dict[str, Any]:
    return {
        "roles": role_catalog(),
        "note": ("logical roles over a shared core; composition grants no capability"),
        "protocol_version": PROTOCOL_VERSION,
    }


# ---------------------------------------------------------------------------
# Gated mutations / preflight actions
# ---------------------------------------------------------------------------


@router.post("/memory")
async def retain_memory(http_request: Request, body: MemoryRetainRequest) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "memory_retain",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/memory/consolidate")
async def consolidate_memory(
    http_request: Request, body: ConsolidateRequest | None = None
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "memory_consolidate",
        {"promote": bool(body.promote) if body else False},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/memory/{memory_id}/forget")
async def forget_memory(
    http_request: Request,
    memory_id: str,
    body: ForgetRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "memory_forget",
        {
            "memory_id": memory_id,
            "reason": body.reason if body else None,
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/conflicts/{conflict_id}/resolve")
async def resolve_conflict(
    http_request: Request,
    conflict_id: str,
    body: ResolveConflictRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "conflict_resolve",
        {"conflict_id": conflict_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/projects")
async def create_project(http_request: Request, body: ProjectCreateRequest) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "project_create",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/projects/{project_id}/phase")
async def update_project_phase(
    http_request: Request,
    project_id: str,
    body: PhaseUpdateRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "project_phase",
        {
            "project_id": project_id,
            **body.model_dump(exclude_unset=True),
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/projects/{project_id}/status")
async def update_project_status(
    http_request: Request,
    project_id: str,
    body: ProjectStatusRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "project_status",
        {
            "project_id": project_id,
            **body.model_dump(exclude_unset=True),
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/projects/{project_id}/link-task")
async def link_project_task(
    http_request: Request,
    project_id: str,
    body: LinkTaskRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "link_task",
        {
            "project_id": project_id,
            **body.model_dump(exclude_unset=True),
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/projects/{project_id}/checkpoint")
async def record_project_checkpoint(
    http_request: Request,
    project_id: str,
    body: CheckpointRequest,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "project_checkpoint",
        {
            "project_id": project_id,
            **body.model_dump(exclude_unset=True),
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/team/compose")
async def compose_team_endpoint(http_request: Request, body: TeamComposeRequest) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "team_compose",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/evolution/assess")
async def assess_evolution_endpoint(
    http_request: Request, body: EvolutionAssessRequest
) -> dict[str, Any]:
    return await invoke_gated_action(
        "cognition",
        "evolution_assess",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )
