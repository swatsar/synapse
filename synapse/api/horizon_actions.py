"""Server-owned gated manifests for durable long-horizon coding/computer plans.

Handlers only coordinate durable state (plan/steps/evidence/checkpoints). They
never execute a planned action: actual computer/browser/coding calls remain in
the existing gated manifests (`computer/*`, `browser/*`, `code/*`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.cognition import CognitionError, CognitionScope, CognitionValidationError
from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.horizon.models import (
    HorizonConflict,
    HorizonError,
    HorizonNotFound,
    PROTOCOL_VERSION,
)
from synapse.horizon.planner import suggest_steps
from synapse.horizon.store import HorizonStore

__all__ = [
    "PROTOCOL_VERSION",
    "horizon_scope",
    "horizon_store",
    "register_horizon_actions",
]


def horizon_store(service: Any) -> HorizonStore:
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    return HorizonStore(workspace / ".synapse" / "horizon.sqlite3")


def horizon_scope(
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
    if isinstance(exc, HorizonNotFound):
        status = "not_found"
    elif isinstance(exc, HorizonConflict):
        status = "conflict"
    else:
        status = "failed"
    return {
        "success": False,
        "status": status,
        "error": str(exc),
        "protocol_version": PROTOCOL_VERSION,
    }


def _scope(request: InvocationRequest, service: Any) -> CognitionScope:
    return horizon_scope(
        request.principal,
        service,
        workspace_root=request.workspace_id or None,
    )


async def _horizon_create(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = horizon_store(service)
    try:
        objective = str(params.get("objective") or "")
        raw_steps = params.get("steps")
        if raw_steps is None:
            raw_steps = suggest_steps(
                objective,
                url=params.get("url"),
                analysis_id=params.get("analysis_id"),
                task_id=params.get("task_id"),
                project_id=params.get("project_id"),
            )
        result = store.create_session(
            _scope(request, service),
            title=str(params.get("title") or "Coding task"),
            objective=objective,
            steps=raw_steps,
            acceptance_criteria=params.get("acceptance_criteria"),
            max_steps=params.get("max_steps"),
            max_attempts=int(params.get("max_attempts", 3)),
            metadata=params.get("metadata") or {},
            created_by_kind="principal",
            created_by_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            **result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (HorizonError, CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc
            if isinstance(exc, (HorizonError, CognitionError))
            else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _horizon_record_step(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = horizon_store(service)
    try:
        result = store.record_step(
            _scope(request, service),
            str(params.get("session_id") or ""),
            str(params.get("step_id") or ""),
            status=str(params.get("status") or ""),
            result=params.get("result") or {},
            error=params.get("error"),
            invocation_receipt=params.get("invocation_receipt") or {},
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
            expected_version=params.get("expected_version"),
        )
        return {
            "success": True,
            **result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (HorizonError, CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc
            if isinstance(exc, (HorizonError, CognitionError))
            else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _horizon_retry_step(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = horizon_store(service)
    try:
        result = store.retry_step(
            _scope(request, service),
            str(params.get("session_id") or ""),
            str(params.get("step_id") or ""),
            note=str(params.get("note") or ""),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            **result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (HorizonError, CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc
            if isinstance(exc, (HorizonError, CognitionError))
            else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _horizon_session_action(
    request: InvocationRequest, service: Any = None, action: str = ""
) -> dict[str, Any]:
    params = dict(request.params)
    store = horizon_store(service)
    try:
        result = store.update_session_status(
            _scope(request, service),
            str(params.get("session_id") or ""),
            action,
            note=str(params.get("note") or ""),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            **result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (HorizonError, CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc
            if isinstance(exc, (HorizonError, CognitionError))
            else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


async def _horizon_checkpoint(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = horizon_store(service)
    try:
        checkpoint = store.record_checkpoint(
            _scope(request, service),
            str(params.get("session_id") or ""),
            note=str(params.get("note") or "checkpoint"),
            state=params.get("state") or {},
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "checkpoint": checkpoint,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (HorizonError, CognitionError, TypeError, ValueError) as exc:
        return _error(
            exc
            if isinstance(exc, (HorizonError, CognitionError))
            else CognitionValidationError(str(exc))
        )
    finally:
        store.close()


def register_horizon_actions(service: Any) -> None:
    async def _bound_create(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_create(request, service=service)

    async def _bound_record(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_record_step(request, service=service)

    async def _bound_retry(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_retry_step(request, service=service)

    async def _bound_pause(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_session_action(request, service=service, action="pause")

    async def _bound_resume(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_session_action(request, service=service, action="resume")

    async def _bound_cancel(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_session_action(request, service=service, action="cancel")

    async def _bound_checkpoint(request: InvocationRequest) -> dict[str, Any]:
        return await _horizon_checkpoint(request, service=service)

    manifests = (
        (
            "create",
            _bound_create,
            "horizon:write",
            2,
            "Create a durable long-horizon coding/computer plan.",
        ),
        (
            "record_step",
            _bound_record,
            "horizon:write",
            2,
            "Record the result/receipt of one executed gated plan step.",
        ),
        (
            "retry_step",
            _bound_retry,
            "horizon:write",
            2,
            "Return a failed/blocked plan step to pending for retry.",
        ),
        (
            "pause",
            _bound_pause,
            "horizon:write",
            1,
            "Pause a durable horizon session.",
        ),
        (
            "resume",
            _bound_resume,
            "horizon:write",
            1,
            "Resume a paused/blocked durable horizon session.",
        ),
        (
            "cancel",
            _bound_cancel,
            "horizon:manage",
            2,
            "Cancel a durable horizon session.",
        ),
        (
            "checkpoint",
            _bound_checkpoint,
            "horizon:write",
            1,
            "Record a durable checkpoint of horizon plan state/evidence.",
        ),
    )
    for action_name, handler, capability, risk, description in manifests:
        service.register(
            ActionManifest(
                action_type="horizon",
                action_name=action_name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=False,
                idempotency_required=False,
                resource_scope="none",
                description=description,
            ),
            handler,
        )
