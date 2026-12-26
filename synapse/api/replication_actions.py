"""Server-owned manifests and handlers for replication peer/sync actions."""

from __future__ import annotations

import asyncio
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"


async def _replica_peer_register(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.replication.peer_sync import PeerSyncError, get_peer_sync_manager

    params = dict(request.params)
    try:
        peer = get_peer_sync_manager().register_peer(
            str(params.get("peer_id") or ""), str(params.get("base_url") or "")
        )
    except PeerSyncError as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    return {
        "success": True,
        "peer": {"peer_id": peer.peer_id, "base_url": peer.base_url},
        "protocol_version": PROTOCOL_VERSION,
    }


async def _replica_sync_apply(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.replication.peer_sync import PeerSyncError, get_peer_sync_manager

    params = dict(request.params)
    try:
        result = get_peer_sync_manager().apply_remote(
            params.get("key"),
            params.get("value"),
            params.get("version"),
            str(params.get("peer_id") or ""),
        )
    except PeerSyncError as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    return {"success": True, **result, "protocol_version": PROTOCOL_VERSION}


async def _replica_sync_push(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.replication.peer_sync import PeerSyncError, get_peer_sync_manager

    params = dict(request.params)
    manager = get_peer_sync_manager()
    try:
        results = await asyncio.to_thread(
            manager.push_state,
            params.get("key"),
            params.get("value"),
            params.get("version"),
        )
        local = await asyncio.to_thread(
            manager.apply_remote,
            params.get("key"),
            params.get("value"),
            params.get("version"),
            "local",
        )
    except PeerSyncError as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    return {
        "success": True,
        "results": results,
        "local": local,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _replica_sync_resolve(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.replication.peer_sync import PeerSyncError, get_peer_sync_manager

    params = dict(request.params)
    try:
        result = get_peer_sync_manager().resolve_conflict(
            params.get("key"),
            params.get("chosen_version"),
            params.get("value"),
        )
    except PeerSyncError as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    if result.get("status") in {"not_found", "rejected"}:
        return {
            **result,
            "success": False,
            "status": "conflict",
            "error": str(result.get("reason") or result.get("status")),
        }
    return {"success": True, **result, "protocol_version": PROTOCOL_VERSION}


def register_replication_actions(service: Any) -> None:
    handlers = {
        ("replica", "peer_register"): _replica_peer_register,
        ("replica", "sync_apply"): _replica_sync_apply,
        ("replica", "sync_push"): _replica_sync_push,
        ("replica", "sync_resolve"): _replica_sync_resolve,
    }
    manifests = (
        ("peer_register", 3, "Register or replace one replication peer URL."),
        ("sync_apply", 4, "Apply one remote peer state update locally."),
        ("sync_push", 4, "Push one state update to all registered peers."),
        ("sync_resolve", 3, "Resolve one persisted replication conflict."),
    )
    for action_name, risk, description in manifests:
        handler = handlers[("replica", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="replica",
                action_name=action_name,
                required_capabilities=("replication:sync",),
                risk_level=risk,
                requires_approval=True,
                idempotency_required=True,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = ["register_replication_actions", "PROTOCOL_VERSION"]
