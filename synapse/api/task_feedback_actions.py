"""Gated human verification of model answers for user tasks.

Human feedback is an independent verifier that can promote a model-backed
answer to eligible training evidence (or reject it). It therefore mutates
training provenance and must go through the unified allow-list gate instead of
being a raw control-plane write.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.experience import ExperienceStore

PROTOCOL_VERSION = "1.0"


def _error(status: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "status": status,
        "error": message,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _task_feedback(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    task_id = str(params.get("task_id") or "").strip()
    passed = bool(params.get("passed", False))
    raw_note = params.get("note")
    note = str(raw_note)[:2000] if raw_note is not None else None
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    approvals = getattr(service, "approvals", None)
    store = getattr(approvals, "store", None)
    if store is None:
        return _error("unavailable", "Workspace store is unavailable")
    task = store.get_task(task_id)
    if task is None:
        return _error("not_found", "Task not found")
    if task.get("status") not in {"completed", "failed"}:
        return _error("conflict", "Feedback is only accepted for finished tasks")
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    try:
        record = experience.apply_human_verification(task_id, passed=passed, note=note)
        if record is None:
            return _error("not_found", "No experience record exists for this task")
        try:
            from synapse.growth import get_growth_network

            get_growth_network(workspace).record_execution(
                task=record.objective or task["task"],
                skill="human_feedback",
                provider=record.provider,
                model=record.model,
                success=passed,
                error=None if passed else "human rejected the answer",
                session_id=task.get("session_id"),
            )
        except Exception:
            pass
        store.add_event(
            task["session_id"],
            task_id,
            "feedback",
            {
                "passed": passed,
                "note": note or "",
                "training_ready": record.verified_for_training,
            },
        )
        return {
            "success": True,
            "task_id": task_id,
            "experience_id": record.experience_id,
            "passed": passed,
            "training_eligible": record.verified_for_training,
            "actor_id": str(getattr(request.principal, "principal_id", "")),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        experience.close()


def register_task_feedback_actions(service: Any) -> None:
    async def _bound(request: InvocationRequest) -> dict[str, Any]:
        return await _task_feedback(request, service=service)

    service.register(
        ActionManifest(
            action_type="task",
            action_name="feedback",
            required_capabilities=("memory:write",),
            risk_level=2,
            requires_approval=False,
            idempotency_required=False,
            resource_scope="none",
            description=(
                "Record independent human verification of a finished task answer; "
                "promotes/rejects its training evidence."
            ),
        ),
        _bound,
    )


__all__ = ["PROTOCOL_VERSION", "register_task_feedback_actions"]
