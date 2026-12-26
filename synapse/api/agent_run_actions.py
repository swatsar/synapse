"""Gated actions for operator-started managed agent tasks.

The HTTP routes for agent tasks used to bypass the unified invocation gate.
These manifests put submission and cancellation back on the server-owned
allow-list: submission is a risk-4, owner-approved, idempotent action and
cancellation is a low-risk lifecycle action. Handlers are thin adapters to the
helpers in :mod:`synapse.api.agent_runs`; they import those helpers lazily so
this module can be registered before the helpers exist, and report an honest
``unavailable`` result when they cannot be imported.

No client-supplied flag is ever treated as approval: the reference on the
``InvocationRequest`` is resolved and validated by ``InvocationService``.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"

# The handler is expected to build the request body from these fields only;
# ``session_id`` travels separately to the submit helper.
_TASK_BODY_FIELDS = ("agent", "task", "model", "acceptance_criteria", "timeout_seconds")


def _error(status: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "status": status,
        "error": message,
        "protocol_version": PROTOCOL_VERSION,
    }


def _manager(service: Any) -> Any | None:
    """Resolve the in-process managed agent run manager.

    Prefer the instance bound to the invocation service. When the service does
    not carry one, fall back to the FastAPI app state that the original HTTP
    routes use. The app import is deferred to keep module import cheap; ``None``
    means the runtime has not initialized (or already shut down) the manager.
    """
    manager = getattr(service, "managed_agent_runs", None)
    if manager is not None:
        return manager
    try:
        from synapse.api.app import app
    except ImportError:
        return None
    return getattr(getattr(app, "state", None), "managed_agent_runs", None)


async def _agent_task_submit(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    if request.approval is None:
        return _error("denied", "agent task submission requires an owner approval reference")
    try:
        from synapse.api.agent_runs import AgentTaskRequest, submit_agent_task_record
    except ImportError as exc:
        return _error("unavailable", f"managed agent task helpers are unavailable: {exc}")
    manager = _manager(service)
    if manager is None:
        return _error("unavailable", "managed agent runs are not initialized")
    params = dict(request.params)
    try:
        body = AgentTaskRequest(**{key: params[key] for key in _TASK_BODY_FIELDS if key in params})
        record = await submit_agent_task_record(
            manager, body, session_id=str(params.get("session_id") or "")
        )
    except (ValidationError, ValueError, TypeError, OSError, RuntimeError) as exc:
        return _error("failed", str(exc))
    return {
        "success": True,
        "record": record,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _agent_task_cancel(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    try:
        from synapse.api.agent_runs import cancel_agent_task_record
    except ImportError as exc:
        return _error("unavailable", f"managed agent task helpers are unavailable: {exc}")
    manager = _manager(service)
    if manager is None:
        return _error("unavailable", "managed agent runs are not initialized")
    params = dict(request.params)
    try:
        record = await cancel_agent_task_record(manager, str(params.get("task_id") or ""))
    except (ValidationError, ValueError, TypeError, OSError, RuntimeError) as exc:
        return _error("failed", str(exc))
    return {
        "success": True,
        "record": record,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_agent_run_actions(service: Any) -> None:
    """Register the two managed agent task manifests and their bound handlers."""

    async def _bound_submit(request: InvocationRequest) -> dict[str, Any]:
        return await _agent_task_submit(request, service=service)

    async def _bound_cancel(request: InvocationRequest) -> dict[str, Any]:
        return await _agent_task_cancel(request, service=service)

    service.register(
        ActionManifest(
            action_type="agent_task",
            action_name="submit",
            required_capabilities=("agent:invoke",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            resource_scope="none",
            description=(
                "Submit an owner-approved managed agent task to the local "
                "workspace task ledger through the unified invocation gate."
            ),
        ),
        _bound_submit,
    )
    service.register(
        ActionManifest(
            action_type="agent_task",
            action_name="cancel",
            required_capabilities=("agent:lifecycle",),
            risk_level=2,
            requires_approval=False,
            idempotency_required=False,
            resource_scope="none",
            description=(
                "Cancel a running or queued managed agent task, stopping its "
                "in-process execution and recording the cancellation."
            ),
        ),
        _bound_cancel,
    )


__all__ = ["PROTOCOL_VERSION", "register_agent_run_actions"]
