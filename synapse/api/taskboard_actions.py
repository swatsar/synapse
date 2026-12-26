"""Server-owned manifests and handlers for the agent task board (tasker).

Task-board actions coordinate work; they never execute a task, grant
capabilities, or mutate model/runtime state. Every mutation still goes through
the unified InvocationService allow-list and ledger.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.taskboard import (
    TaskBoardConflict,
    TaskBoardError,
    TaskBoardNotFound,
    TaskBoardStore,
    TaskScope,
)

PROTOCOL_VERSION = "1.0"


def taskboard_store(service: Any) -> TaskBoardStore:
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    return TaskBoardStore(workspace / ".synapse" / "taskboard.sqlite3")


def taskboard_scope(
    principal: Any,
    service: Any,
    *,
    workspace_root: str | Path | None = None,
    board_id: str | None = None,
) -> TaskScope:
    return TaskScope(
        tenant_id=str(getattr(principal, "tenant_id", "local") or "local"),
        workspace_id=str(
            Path(workspace_root or getattr(service, "workspace_root", Path.cwd()))
            .expanduser()
            .resolve()
        ),
        board_id=str(board_id or "default"),
    )


def _error(exc: TaskBoardError) -> dict[str, Any]:
    if isinstance(exc, TaskBoardNotFound):
        status = "not_found"
    elif isinstance(exc, TaskBoardConflict):
        status = "conflict"
    else:
        status = "failed"
    return {"success": False, "status": status, "error": str(exc)}


async def _taskboard_post(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task, created = store.post_task(
            scope,
            title=str(params.get("title") or ""),
            description=str(params.get("description") or ""),
            acceptance_criteria=params.get("acceptance_criteria"),
            required_capabilities=params.get("required_capabilities"),
            depends_on=params.get("depends_on"),
            parent_task_id=params.get("parent_task_id"),
            priority=params.get("priority", 5),
            source_kind=str(params.get("source_kind") or "operator"),
            source_id=str(params.get("source_id") or request.principal.principal_id),
            correlation_id=params.get("correlation_id"),
            external_ref=params.get("external_ref"),
            metadata=params.get("metadata") or {},
            created_by_kind="principal",
            created_by_id=request.principal.principal_id,
        )
        return {
            "success": True,
            "task": task.to_dict(),
            "created": created,
            "protocol_version": PROTOCOL_VERSION,
        }
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_claim(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task, lease_token = store.claim_task(
            scope,
            str(params.get("task_id") or ""),
            agent_id=str(params.get("agent_id") or ""),
            lease_seconds=int(params.get("lease_seconds", 300)),
            expected_version=params.get("expected_version"),
        )
        return {
            "success": True,
            "task": task.to_dict(),
            "lease_token": lease_token,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (TaskBoardError, TypeError, ValueError) as exc:
        return _error(exc if isinstance(exc, TaskBoardError) else TaskBoardError(str(exc)))
    finally:
        store.close()


async def _taskboard_heartbeat(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.heartbeat(
            scope,
            str(params.get("task_id") or ""),
            agent_id=str(params.get("agent_id") or ""),
            lease_token=str(params.get("lease_token") or ""),
            lease_seconds=int(params.get("lease_seconds", 300)),
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except (TaskBoardError, TypeError, ValueError) as exc:
        return _error(exc if isinstance(exc, TaskBoardError) else TaskBoardError(str(exc)))
    finally:
        store.close()


async def _taskboard_release(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.release_task(
            scope,
            str(params.get("task_id") or ""),
            agent_id=str(params.get("agent_id") or ""),
            lease_token=str(params.get("lease_token") or ""),
            reason=params.get("reason"),
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_submit(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.submit_task(
            scope,
            str(params.get("task_id") or ""),
            agent_id=str(params.get("agent_id") or ""),
            lease_token=str(params.get("lease_token") or ""),
            result_summary=str(params.get("result_summary") or ""),
            evidence=params.get("evidence") or {},
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_accept(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.accept_task(
            scope,
            str(params.get("task_id") or ""),
            accepted_by=request.principal.principal_id,
            note=params.get("note"),
            expected_version=params.get("expected_version"),
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_reject(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.reject_task(
            scope,
            str(params.get("task_id") or ""),
            rejected_by=request.principal.principal_id,
            reason=str(params.get("reason") or ""),
            expected_version=params.get("expected_version"),
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_cancel(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        task = store.cancel_task(
            scope,
            str(params.get("task_id") or ""),
            cancelled_by=request.principal.principal_id,
            reason=params.get("reason"),
            expected_version=params.get("expected_version"),
        )
        return {"success": True, "task": task.to_dict(), "protocol_version": PROTOCOL_VERSION}
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


async def _taskboard_message(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = taskboard_store(service)
    try:
        scope = taskboard_scope(
            request.principal,
            service,
            workspace_root=request.workspace_id or None,
            board_id=str(params.get("board_id") or "default"),
        )
        message = store.add_message(
            scope,
            str(params.get("task_id") or ""),
            body=str(params.get("body") or ""),
            sender_kind=str(params.get("sender_kind") or "operator"),
            sender_id=str(params.get("sender_id") or request.principal.principal_id),
            message_type=str(params.get("message_type") or "comment"),
            metadata=params.get("metadata") or {},
        )
        return {
            "success": True,
            "message": message.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    except TaskBoardError as exc:
        return _error(exc)
    finally:
        store.close()


def register_taskboard_actions(service: Any) -> None:
    handlers = {
        ("taskboard", "post"): _taskboard_post,
        ("taskboard", "claim"): _taskboard_claim,
        ("taskboard", "heartbeat"): _taskboard_heartbeat,
        ("taskboard", "release"): _taskboard_release,
        ("taskboard", "submit"): _taskboard_submit,
        ("taskboard", "accept"): _taskboard_accept,
        ("taskboard", "reject"): _taskboard_reject,
        ("taskboard", "cancel"): _taskboard_cancel,
        ("taskboard", "message"): _taskboard_message,
    }
    manifests = (
        (
            "post",
            "taskboard:write",
            1,
            "Post a task to an agent task board (no execution authority).",
        ),
        ("claim", "taskboard:claim", 1, "Claim an open task with a fencing lease."),
        ("heartbeat", "taskboard:claim", 1, "Renew a task claim lease."),
        ("release", "taskboard:claim", 1, "Release a claimed task back to the board."),
        (
            "submit",
            "taskboard:claim",
            2,
            "Submit evidence for a claimed task without auto-accepting it.",
        ),
        ("accept", "taskboard:manage", 2, "Accept submitted task evidence as completed."),
        ("reject", "taskboard:manage", 2, "Reject a submission and return the task to open."),
        ("cancel", "taskboard:manage", 2, "Cancel a task that is not completed."),
        ("message", "taskboard:write", 1, "Append a message to a task thread."),
    )
    for action_name, capability, risk, description in manifests:
        handler = handlers[("taskboard", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="taskboard",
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
    "register_taskboard_actions",
    "taskboard_scope",
    "taskboard_store",
]
