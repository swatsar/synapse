"""Server-owned manifests and handlers for HA node mutations."""

from __future__ import annotations

from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"


async def _ha_drain(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.ha.failover import get_ha_manager

    node_id = str(request.params.get("node_id") or "")
    if not get_ha_manager().drain(node_id):
        return {"success": False, "status": "not_found", "error": "Node not found"}
    return {
        "success": True,
        "node_id": node_id,
        "status": "draining",
        "protocol_version": PROTOCOL_VERSION,
    }


async def _ha_activate(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.ha.failover import get_ha_manager

    node_id = str(request.params.get("node_id") or "")
    if not get_ha_manager().activate(node_id):
        return {"success": False, "status": "not_found", "error": "Node not found"}
    return {
        "success": True,
        "node_id": node_id,
        "status": "healthy",
        "protocol_version": PROTOCOL_VERSION,
    }


async def _ha_quorum(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.ha.failover import get_ha_manager

    params = dict(request.params)
    key = str(params.get("key") or "")
    if not key:
        return {"success": False, "status": "failed", "error": "key is required"}
    result = await get_ha_manager().quorum_update(key, params.get("value"))
    return {
        "success": True,
        **result,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_ha_actions(service: Any) -> None:
    handlers = {
        ("ha", "drain"): _ha_drain,
        ("ha", "activate"): _ha_activate,
        ("ha", "quorum"): _ha_quorum,
    }
    manifests = (
        ("drain", 3, "routing:write", "Drain one HA node so new traffic avoids it."),
        ("activate", 3, "routing:write", "Activate one HA node and clear its failure counter."),
        ("quorum", 4, "routing:write", "Apply a key/value update through the HA quorum gate."),
    )
    for action_name, risk, capability, description in manifests:
        handler = handlers[("ha", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="ha",
                action_name=action_name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=True,
                idempotency_required=True,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = ["register_ha_actions", "PROTOCOL_VERSION"]
