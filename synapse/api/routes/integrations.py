"""Operator-facing integration inventory and explicit control-plane updates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.harnesses import ClaudeCodeHarness, CodexHarness
from synapse.integrations.control_plane import _assert_non_secret, get_control_plane
from synapse.integrations.external_agents import (
    detect_agents as detect_external_agents,
)
from synapse.integrations.opencode_bridge import opencode_status
from synapse.plugins import PluginLifecycle

router = APIRouter()


def _opencode_payload() -> dict[str, Any]:
    """OpenCode status, models and directly discovered agent CLIs.

    OpenCode is the only model catalog. External coding agents (Codex, Claude
    Code) are discovered from the machine's own PATH/install locations, never
    from another application's configuration.
    """
    data = opencode_status()
    data["agents"] = [agent.to_dict() for agent in detect_external_agents()]
    data["catalog_source"] = "opencode_cli"
    # Compatibility field: older clients read ``opencode_cli``.
    data["opencode_cli"] = data.get("cli")
    return data


class ExecutorUpdate(BaseModel):
    enabled: bool | None = None
    write_enabled: bool | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    command: list[str] | None = None


class McpUpdate(BaseModel):
    id: str
    transport: str
    endpoint: str | None = None
    command: str | None = None
    url: str | None = None
    args: list[str] = []
    display_name: str | None = None
    workspace_id: str | None = None
    tenant_id: str | None = None
    tool_groups: list[str] = []
    permissions: list[str] = []
    enabled: bool = True
    metadata: dict[str, Any] = {}


@router.get("")
async def integration_inventory() -> dict[str, Any]:
    """Expose truthful capabilities and persistent non-secret integration state."""
    control_plane = get_control_plane()
    mcp = control_plane.list_mcp(include_disabled=True)
    plugins = control_plane.list_plugins()
    executor_config = control_plane.executor_config()

    def executor_payload(
        executor_id: str, harness: Any, safe_mode: str, supports: list[str]
    ) -> dict[str, Any]:
        config = executor_config.get(executor_id, {})
        write_enabled = bool(config.get("write_enabled", False))
        return {
            "id": executor_id,
            "status": "opt_in_cli_adapter",
            "configured": harness.enabled,
            "safe_mode": "workspace-write + explicit confirmation" if write_enabled else safe_mode,
            "write_enabled": write_enabled,
            "timeout_seconds": float(config.get("timeout_seconds", harness.timeout_seconds)),
            "supports": supports,
        }

    opencode_payload = _opencode_payload()
    return {
        "mcp": {
            "status": "registry_available",
            "configured_servers": len(mcp),
            "servers": [item.to_dict() for item in mcp],
            "transports": ["stdio", "streamable_http"],
            "note": "Persisted declarations contain no credentials; live SDK connections remain execution-scoped.",
        },
        "plugins": {
            "status": "runtime_available",
            "configured_plugins": len(plugins),
            "plugins": [
                {
                    "id": item.id,
                    "state": item.state.value,
                    "error": item.error,
                    "manifest": item.manifest.to_dict(),
                }
                for item in plugins
            ],
            "note": "Manifest registration is separate from activation; lifecycle remains capability-gated.",
        },
        "executors": [
            executor_payload(
                "codex", CodexHarness(), "read-only", ["jsonl", "timeout", "process_cleanup"]
            ),
            executor_payload(
                "claude_code",
                ClaudeCodeHarness(),
                "dontAsk + Read/Glob/Grep",
                ["stream-json", "timeout", "process_cleanup"],
            ),
        ],
        "opencode": opencode_payload,
        "protocol_version": "1.0",
    }


@router.get("/mcp")
async def list_mcp() -> dict[str, Any]:
    return {
        "servers": [item.to_dict() for item in get_control_plane().list_mcp()],
        "protocol_version": "1.0",
    }


@router.put("/mcp/{server_id}")
async def upsert_mcp(
    server_id: str,
    data: McpUpdate,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if data.id != server_id:
        raise HTTPException(status_code=400, detail="server id does not match path")
    payload = data.model_dump(exclude_none=True)
    try:
        _assert_non_secret(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await invoke_gated_action(
        "integrations",
        "upsert_mcp",
        {"server_id": server_id, "payload": payload},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.delete("/mcp/{server_id}")
async def delete_mcp(
    server_id: str,
    http_request: Request,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "integrations",
        "delete_mcp",
        {"server_id": server_id},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
    )


@router.patch("/executors/{executor_id}")
async def update_executor(
    executor_id: str,
    data: ExecutorUpdate,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if executor_id not in {"codex", "claude_code"}:
        raise HTTPException(status_code=404, detail="executor not found")
    changes = data.model_dump(exclude_none=True)
    if data.command is not None and (
        not data.command or not all(isinstance(item, str) and item.strip() for item in data.command)
    ):
        raise HTTPException(
            status_code=422, detail="command must be a non-empty argv list of strings"
        )
    current = get_control_plane().executor_config().get(executor_id, {})
    effective_write = bool(changes.get("write_enabled", current.get("write_enabled", False)))
    action_name = "update_executor_write" if effective_write else "update_executor"
    return await invoke_gated_action(
        "integrations",
        action_name,
        {"executor_id": executor_id, "changes": changes},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.patch("/plugins/{plugin_id}")
async def update_plugin_state(
    plugin_id: str,
    state: PluginLifecycle,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "integrations",
        "update_plugin_state",
        {"plugin_id": plugin_id, "state": state.value},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.get("/agents")
async def list_agents() -> dict[str, Any]:
    """List external coding-agent CLIs with real availability and persisted config."""
    control_plane = get_control_plane()
    config = control_plane.executor_config()
    opencode = _opencode_payload()
    agents = []
    for executor_id, harness, supports in (
        ("codex", CodexHarness(), ["jsonl", "timeout", "process_cleanup"]),
        ("claude_code", ClaudeCodeHarness(), ["stream-json", "timeout", "process_cleanup"]),
    ):
        persisted = config.get(executor_id, {})
        agents.append(
            {
                "id": executor_id,
                "configured": harness.enabled,
                "enabled": bool(persisted.get("enabled", harness.enabled)),
                "write_enabled": bool(persisted.get("write_enabled", False)),
                "command": persisted.get("command"),
                "resolved_executable": harness.executable,
                "timeout_seconds": float(persisted.get("timeout_seconds", harness.timeout_seconds)),
                "supports": supports,
                "default_model": persisted.get("model"),
            }
        )
    return {
        "agents": agents,
        "opencode": opencode,
        "protocol_version": "1.0",
    }


def _gate_service():
    from synapse.api.invocation_service import get_invocation_service

    return get_invocation_service()


def _gate_principal(service):
    from synapse.security.principal import operator_principal

    return operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
    )


async def _gate_invoke(service, action, params, *, key, approval_id=None, scope=(), deadline=None):
    from synapse.core.invocation import (
        ApprovalReference,
        InvocationRequest,
        InvocationStatus,
        action_fingerprint,
    )

    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("agent", action, params),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=_gate_principal(service),
            action_type="agent",
            action_name=action,
            params=params,
            idempotency_key=key,
            approval=approval,
            resource_scope=tuple(scope),
            deadline=deadline,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        detail = {
            "status": result.status.value,
            "error": result.error,
            "requires_approval": bool(result.requires_approval),
            "invocation_receipt": result.receipt,
        }
        if result.status is InvocationStatus.APPROVAL_REQUIRED:
            detail.update(result.result or {})
        code = (
            403
            if result.status in (InvocationStatus.DENIED, InvocationStatus.APPROVAL_REQUIRED)
            else (
                404
                if result.status is InvocationStatus.NOT_FOUND
                else (
                    409
                    if result.status is InvocationStatus.CONFLICT
                    else 504 if result.status is InvocationStatus.TIMEOUT else 502
                )
            )
        )
        raise HTTPException(status_code=code, detail=detail)
    return {**(result.result or {}), "invocation_receipt": result.receipt}


@router.post("/agents/{agent_id}/connect")
async def connect_agent(
    agent_id: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Persist the discovered CLI command into the control plane (opt-in enable)."""
    return await _gate_invoke(
        _gate_service(),
        "connect",
        {"agent_id": agent_id},
        key=idempotency_key or f"connect:{agent_id}",
        approval_id=approval_id,
    )


class AgentRunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=20000)
    workspace_root: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    write_enabled: bool = False
    model: str | None = None
    delegated_capabilities: list[str] = Field(default_factory=list)
    approval_id: str | None = None
    idempotency_key: str | None = None


@router.post("/agents/{agent_id}/run")
async def run_agent(
    agent_id: str,
    data: AgentRunRequest,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Run one bounded external-agent task through the unified invocation gate."""
    from datetime import UTC, datetime, timedelta

    service = _gate_service()
    workspace_root = Path(data.workspace_root or str(service.workspace_root)).expanduser().resolve()
    params = {
        "agent_id": agent_id,
        "task": data.task,
        "workspace_root": str(workspace_root),
        "timeout_seconds": data.timeout_seconds,
        "write_enabled": data.write_enabled,
        "model": data.model,
        "delegated_capabilities": list(data.delegated_capabilities),
    }
    deadline = (
        datetime.now(UTC) + timedelta(seconds=data.timeout_seconds)
        if data.timeout_seconds is not None
        else None
    )
    return await _gate_invoke(
        service,
        "invoke",
        params,
        key=idempotency_key or data.idempotency_key,
        approval_id=approval_id or data.approval_id,
        scope=(str(workspace_root),),
        deadline=deadline,
    )


@router.get("/velly")
async def get_velly_status() -> dict[str, Any]:
    """Deprecated compatibility alias for the OpenCode status surface.

    Velly has been removed as a data source. The route remains only so older
    clients receive an explicit migration signal instead of a 404.
    """
    opencode = _opencode_payload()
    return {
        "deprecated": True,
        "removed": True,
        "replacement": "opencode",
        "note": "Velly has been replaced by OpenCode; no Velly state is read.",
        "opencode": opencode,
        "status": opencode.get("status"),
        "models": opencode.get("models", []),
        "protocol_version": "1.0",
    }


@router.get("/opencode")
async def get_opencode_status() -> dict[str, Any]:
    """Live OpenCode runtime status, models, quota and legacy agent hints."""
    return _opencode_payload()


@router.get("/opencode/status")
async def get_opencode_status_alt() -> dict[str, Any]:
    return _opencode_payload()


@router.post("/opencode/reset-quota")
async def reset_opencode_quota(http_request: Request) -> dict[str, Any]:
    """Clear the cached quota/error circuit so the next request retries."""
    return await invoke_gated_action(
        "integrations",
        "reset_quota",
        {},
        idempotency_key=http_request.headers.get("Idempotency-Key"),
    )


@router.post("/velly/sync")
async def sync_velly_agents(http_request: Request) -> dict[str, Any]:
    """Deprecated alias for OpenCode agent synchronization."""
    body = await invoke_gated_action(
        "integrations",
        "sync_agents",
        {},
        idempotency_key=http_request.headers.get("Idempotency-Key"),
    )
    return {**body, "deprecated": True, "replacement": "opencode/sync"}


@router.post("/opencode/sync")
async def sync_opencode_agents(http_request: Request) -> dict[str, Any]:
    return await invoke_gated_action(
        "integrations",
        "sync_agents",
        {},
        idempotency_key=http_request.headers.get("Idempotency-Key"),
    )


__all__ = ["router"]
