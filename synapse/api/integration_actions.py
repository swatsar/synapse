"""Server-owned manifests and handlers for integration control-plane mutations."""

from __future__ import annotations

from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"


async def _integrations_upsert_mcp(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.control_plane import get_control_plane

    params = dict(request.params)
    server_id = str(params.get("server_id") or "")
    payload = params.get("payload")
    if not isinstance(payload, dict) or str(payload.get("id") or "") != server_id:
        return {"success": False, "status": "failed", "error": "server id does not match path"}
    try:
        record = get_control_plane().upsert_mcp(dict(payload))
    except (TypeError, ValueError) as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    return {
        "success": True,
        "server": record.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _integrations_delete_mcp(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.control_plane import get_control_plane

    server_id = str(request.params.get("server_id") or "")
    return {
        "success": True,
        "deleted": bool(get_control_plane().delete_mcp(server_id)),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _integrations_update_executor(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.control_plane import get_control_plane

    params = dict(request.params)
    executor_id = str(params.get("executor_id") or "")
    if executor_id not in {"codex", "claude_code"}:
        return {"success": False, "status": "not_found", "error": "executor not found"}
    changes = params.get("changes")
    if not isinstance(changes, dict):
        return {"success": False, "status": "failed", "error": "changes must be an object"}
    try:
        config = get_control_plane().update_executor(executor_id, **changes)
    except (TypeError, ValueError) as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    return {
        "success": True,
        "executor": executor_id,
        "config": config,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _integrations_update_plugin_state(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.control_plane import get_control_plane
    from synapse.plugins import PluginLifecycle

    params = dict(request.params)
    plugin_id = str(params.get("plugin_id") or "")
    try:
        state = PluginLifecycle(str(params.get("state") or ""))
    except ValueError as exc:
        return {"success": False, "status": "failed", "error": str(exc)}
    record = get_control_plane().set_plugin_state(plugin_id, state)
    if record is None:
        return {"success": False, "status": "not_found", "error": "plugin not found"}
    return {
        "success": True,
        "plugin": {
            "id": record.id,
            "state": record.state.value,
            "error": record.error,
        },
        "protocol_version": PROTOCOL_VERSION,
    }


async def _integrations_reset_quota(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.opencode_bridge import reset_opencode_health

    state = reset_opencode_health()
    return {
        "success": True,
        "reset": True,
        "quota": state,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _integrations_sync_agents(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.integrations.external_agents import sync_agents_to_control_plane

    synced = sync_agents_to_control_plane()
    if not synced:
        return {
            "success": False,
            "status": "conflict",
            "error": "no external agent CLIs were found on this machine",
        }
    return {
        "success": True,
        "synced": synced,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_integration_actions(service: Any) -> None:
    handlers = {
        ("integrations", "upsert_mcp"): _integrations_upsert_mcp,
        ("integrations", "delete_mcp"): _integrations_delete_mcp,
        ("integrations", "update_executor"): _integrations_update_executor,
        ("integrations", "update_executor_write"): _integrations_update_executor,
        ("integrations", "update_plugin_state"): _integrations_update_plugin_state,
        ("integrations", "reset_quota"): _integrations_reset_quota,
        ("integrations", "sync_agents"): _integrations_sync_agents,
    }
    manifests = (
        ("upsert_mcp", 3, True, True, "Persist a non-secret MCP server declaration."),
        ("delete_mcp", 2, False, False, "Delete a persisted MCP server declaration."),
        (
            "update_executor",
            2,
            False,
            False,
            "Update non-write settings for an external agent executor.",
        ),
        (
            "update_executor_write",
            4,
            True,
            True,
            "Enable write mode for an external agent executor.",
        ),
        ("update_plugin_state", 4, True, True, "Change one plugin lifecycle state."),
        ("reset_quota", 1, False, False, "Clear cached OpenCode quota/error health state."),
        (
            "sync_agents",
            2,
            False,
            False,
            "Discover and persist installed external agent CLI commands.",
        ),
    )
    for action_name, risk, approval, idempotency_required, description in manifests:
        handler = handlers[("integrations", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="integrations",
                action_name=action_name,
                required_capabilities=("integrations:write",),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=idempotency_required,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = ["register_integration_actions", "PROTOCOL_VERSION"]
