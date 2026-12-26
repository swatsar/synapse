"""Server-owned manifests and handlers for the ACA cognitive shell.

Actions coordinate durable memory, project state, team composition and
L1-L5 evolution preflight checks. They never execute tasks, train or activate
models, or grant capabilities; every mutation passes through the unified
InvocationService allow-list and ledger.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.cognition import (
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    CognitionScope,
    CognitionValidationError,
    CognitiveMemoryStore,
    ProjectStateStore,
    assess_evolution,
    compose_team,
)
from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.taskboard import TaskBoardConflict, TaskBoardError, TaskBoardNotFound

PROTOCOL_VERSION = "1.0"


def cognition_db_path(service: Any) -> Path:
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    return workspace / ".synapse" / "cognition.sqlite3"


def cognition_store(service: Any) -> CognitiveMemoryStore:
    return CognitiveMemoryStore(cognition_db_path(service))


def project_store(service: Any) -> ProjectStateStore:
    return ProjectStateStore(cognition_db_path(service))


def cognition_scope(
    principal: Any,
    service: Any,
    *,
    workspace_root: str | Path | None = None,
) -> CognitionScope:
    return CognitionScope(
        tenant_id=str(getattr(principal, "tenant_id", "local") or "local"),
        workspace_id=str(
            Path(workspace_root or getattr(service, "workspace_root", Path.cwd()))
            .expanduser()
            .resolve()
        ),
        user_id=str(getattr(principal, "principal_id", "local-operator") or "local-operator"),
    )


def _error(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, (CognitionNotFound, TaskBoardNotFound)):
        status = "not_found"
    elif isinstance(exc, (CognitionConflict, TaskBoardConflict)):
        status = "conflict"
    else:
        status = "failed"
    return {"success": False, "status": status, "error": str(exc)}


def _scope_from_request(request: InvocationRequest, service: Any) -> CognitionScope:
    return cognition_scope(
        request.principal,
        service,
        workspace_root=request.workspace_id or None,
    )


async def _cognition_memory_retain(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    principal = request.principal
    store = cognition_store(service)
    try:
        scope = _scope_from_request(request, service)
        record, created = store.remember(
            scope,
            str(params.get("kind") or "episodic"),
            str(params.get("content") or ""),
            summary=str(params.get("summary") or ""),
            provenance=str(
                params.get("provenance")
                or f"principal:{getattr(principal, 'principal_id', 'operator')}"
            ),
            source_kind=str(params.get("source_kind") or "operator"),
            source_id=str(params.get("source_id") or getattr(principal, "principal_id", "")),
            tags=params.get("tags"),
            confidence=params.get("confidence", 0.5),
            verification=str(params.get("verification") or "unverified"),
            dedupe_key=params.get("dedupe_key"),
            subject=params.get("subject"),
            predicate=params.get("predicate"),
            object_value=params.get("object_value"),
            metadata=params.get("metadata") or {},
            ttl_seconds=params.get("ttl_seconds"),
            expires_at=params.get("expires_at"),
            actor_kind="principal",
            actor_id=str(getattr(principal, "principal_id", "")),
        )
        return {
            "success": True,
            "memory": record.to_dict(),
            "created": created,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc if isinstance(exc, CognitionError) else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _cognition_memory_consolidate(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = cognition_store(service)
    try:
        report = store.consolidate(
            _scope_from_request(request, service),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
            promote=bool(params.get("promote", False)),
        )
        return {
            "success": True,
            "consolidation": report,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc if isinstance(exc, CognitionError) else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _cognition_memory_forget(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = cognition_store(service)
    try:
        result = store.forget(
            _scope_from_request(request, service),
            str(params.get("memory_id") or ""),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
            reason=str(params.get("reason") or ""),
        )
        return {
            "success": True,
            "deletion": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_conflict_resolve(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = cognition_store(service)
    try:
        result = store.resolve_conflict(
            _scope_from_request(request, service),
            str(params.get("conflict_id") or ""),
            winner_memory_id=params.get("winner_memory_id"),
            note=str(params.get("note") or ""),
            verify_winner=bool(params.get("verify_winner", False)),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "resolution": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_project_create(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = project_store(service)
    try:
        project, created = store.create_project(
            _scope_from_request(request, service),
            title=str(params.get("title") or ""),
            objective=str(params.get("objective") or ""),
            phases=params.get("phases") or [],
            board_id=str(params.get("board_id") or "default"),
            external_ref=params.get("external_ref"),
            metadata=params.get("metadata") or {},
            created_by_kind="principal",
            created_by_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "project": project.to_dict(),
            "created": created,
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_project_phase(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = project_store(service)
    try:
        project = store.update_phase(
            _scope_from_request(request, service),
            str(params.get("project_id") or ""),
            str(params.get("phase_id") or ""),
            status=params.get("status"),
            progress=params.get("progress"),
            name=params.get("name"),
            note=params.get("note"),
            expected_version=params.get("expected_version"),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "project": project.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_project_status(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = project_store(service)
    try:
        project = store.update_status(
            _scope_from_request(request, service),
            str(params.get("project_id") or ""),
            str(params.get("status") or ""),
            note=str(params.get("note") or ""),
            expected_version=params.get("expected_version"),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "project": project.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_link_task(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.api.taskboard_actions import taskboard_scope, taskboard_store

    params = dict(request.params)
    projects = project_store(service)
    tasks = taskboard_store(service)
    try:
        scope = _scope_from_request(request, service)
        project_id = str(params.get("project_id") or "")
        project = projects.get_project(scope, project_id)
        if project is None:
            return _error(CognitionNotFound("project not found"))
        task_scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=project.board_id,
        )
        task = tasks.get_task(task_scope, str(params.get("task_id") or ""))
        if task is None:
            return _error(CognitionNotFound("task not found on the project's task board"))
        updated = projects.link_task(
            scope,
            project_id,
            str(params.get("phase_id") or ""),
            task.task_id,
            expected_version=params.get("expected_version"),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "project": updated.to_dict(),
            "task_id": task.task_id,
            "task_status": task.status.value,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (CognitionError, TaskBoardError) as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        tasks.close()
        projects.close()


async def _cognition_project_checkpoint(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    store = project_store(service)
    try:
        checkpoint = store.record_checkpoint(
            _scope_from_request(request, service),
            str(params.get("project_id") or ""),
            note=str(params.get("note") or ""),
            state=params.get("state") or {},
            expected_version=params.get("expected_version"),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "checkpoint": checkpoint,
            "protocol_version": PROTOCOL_VERSION,
        }
    except CognitionError as exc:
        return _error(exc)
    except (TypeError, ValueError) as exc:
        return _error(CognitionValidationError(str(exc)))
    finally:
        store.close()


async def _cognition_team_compose(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    try:
        plan = compose_team(
            str(params.get("objective") or ""),
            available_capabilities=tuple(getattr(request.principal, "capabilities", ()) or ()),
            max_agents=int(params.get("max_agents", 6)),
            risk_level=int(params.get("risk_level", 1)),
        )
        return {
            "success": True,
            "team": plan.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    except (CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc if isinstance(exc, CognitionError) else CognitionValidationError(str(exc))
        )


async def _cognition_evolution_assess(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    try:
        # HTTP assessment never verifies owner approval: it is always treated
        # as absent, so L3+ stays blocked at the preflight stage. Promotion is
        # only possible through the existing owner-approved pipeline.
        assessment = assess_evolution(
            params.get("proposal"),
            owner_approved=False,
            isolated_training=bool(params.get("isolated_training", False)),
            evaluation_passed=bool(params.get("evaluation_passed", False)),
            regression_passed=bool(params.get("regression_passed", False)),
            holdout_passed=bool(params.get("holdout_passed", False)),
            rollback_ready=bool(params.get("rollback_ready", False)),
            promotion_gate_unchanged=True,
        )
        assessment["approval_verified_by_server"] = False
        assessment["assessment_context"] = "http_preflight_owner_approval_not_verified"
        return {
            "success": True,
            "assessment": assessment,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc if isinstance(exc, CognitionError) else CognitionValidationError(str(exc))
        )


def register_cognition_actions(service: Any) -> None:
    handlers = {
        ("cognition", "memory_retain"): _cognition_memory_retain,
        ("cognition", "memory_consolidate"): _cognition_memory_consolidate,
        ("cognition", "memory_forget"): _cognition_memory_forget,
        ("cognition", "conflict_resolve"): _cognition_conflict_resolve,
        ("cognition", "project_create"): _cognition_project_create,
        ("cognition", "project_phase"): _cognition_project_phase,
        ("cognition", "project_status"): _cognition_project_status,
        ("cognition", "link_task"): _cognition_link_task,
        ("cognition", "project_checkpoint"): _cognition_project_checkpoint,
        ("cognition", "team_compose"): _cognition_team_compose,
        ("cognition", "evolution_assess"): _cognition_evolution_assess,
    }
    manifests = (
        (
            "memory_retain",
            "cognition:write",
            1,
            "Retain a provenance-bearing six-kind cognitive memory record.",
        ),
        (
            "memory_consolidate",
            "cognition:write",
            2,
            "Expire, deduplicate and flag contradictions in cognitive memory.",
        ),
        (
            "memory_forget",
            "cognition:manage",
            2,
            "Tombstone a cognitive memory record (not neural unlearning).",
        ),
        (
            "conflict_resolve",
            "cognition:manage",
            2,
            "Resolve or dismiss a detected cognitive-memory contradiction.",
        ),
        (
            "project_create",
            "cognition:write",
            1,
            "Create a durable long-horizon project state record.",
        ),
        (
            "project_phase",
            "cognition:write",
            1,
            "Update a project phase status/progress/note.",
        ),
        (
            "project_status",
            "cognition:write",
            1,
            "Change a project lifecycle status.",
        ),
        (
            "link_task",
            "cognition:write",
            1,
            "Link an existing task-board task to a project phase.",
        ),
        (
            "project_checkpoint",
            "cognition:write",
            1,
            "Record a project checkpoint with decisions and evidence.",
        ),
        (
            "team_compose",
            "cognition:read",
            1,
            "Deterministically compose an agent team from granted capabilities "
            "without granting any capability.",
        ),
        (
            "evolution_assess",
            "cognition:read",
            1,
            "Preflight assessment of an L1-L5 evolution proposal (never applies "
            "or promotes anything).",
        ),
    )
    for action_name, capability, risk, description in manifests:
        handler = handlers[("cognition", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="cognition",
                action_name=action_name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=False,
                idempotency_required=False,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = [
    "PROTOCOL_VERSION",
    "cognition_db_path",
    "cognition_scope",
    "cognition_store",
    "project_store",
    "register_cognition_actions",
]
