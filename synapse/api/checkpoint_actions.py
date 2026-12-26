"""Server-owned manifest and handler for durable checkpoint restore."""

from __future__ import annotations

import inspect
import uuid
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"


async def _checkpoint_restore(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    manager = getattr(service, "checkpoint_manager", None)
    if manager is None:
        return {
            "success": False,
            "status": "unavailable",
            "error": "No checkpoint manager configured",
        }
    try:
        parsed = uuid.UUID(str(request.params.get("checkpoint_id") or ""))
    except (ValueError, AttributeError, TypeError):
        return {"success": False, "status": "failed", "error": "Invalid checkpoint id"}
    restored = manager.restore(parsed)
    if inspect.isawaitable(restored):
        restored = await restored
    if restored is None:
        return {
            "success": False,
            "status": "not_found",
            "error": "Checkpoint not found or not restorable",
        }
    return {
        "success": True,
        "status": "restored",
        "checkpoint_id": str(parsed),
        "state": restored,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_checkpoint_actions(service: Any) -> None:
    async def _bound(request: InvocationRequest) -> dict[str, Any]:
        return await _checkpoint_restore(request, service=service)

    service.register(
        ActionManifest(
            action_type="checkpoint",
            action_name="restore",
            required_capabilities=("system:restore",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            resource_scope="none",
            description="Restore one durable checkpoint into the control-plane state.",
        ),
        _bound,
    )


__all__ = ["register_checkpoint_actions", "PROTOCOL_VERSION"]
