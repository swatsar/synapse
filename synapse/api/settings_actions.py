"""Server-owned manifests and handlers for settings and backup mutations."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.api.routes.runtime_config import (
    load_runtime_config_values,
    save_runtime_config_values,
)
from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"

ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SYNAPSE_LOG_LEVEL",
        "SYNAPSE_MAX_AGENTS",
        "SYNAPSE_APPROVAL_RISK_THRESHOLD",
        "SYNAPSE_APPROVAL_TTL_SECONDS",
        "SYNAPSE_RATE_LIMIT_PER_MINUTE",
    }
)


def _workspace(service: Any) -> Path:
    return Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()


def _memory_store(service: Any):
    store = getattr(service, "memory_store", None)
    if store is not None:
        return store
    try:
        from synapse.runtime.container import get_runtime_container

        orchestrator = getattr(get_runtime_container(), "orchestrator", None)
    except Exception:
        orchestrator = None
    return getattr(orchestrator, "memory_store", None)


def _env_overrides() -> dict[str, str]:
    values = load_runtime_config_values()
    raw = values.get("env_overrides")
    return dict(raw) if isinstance(raw, dict) else {}


def _persist_env_overrides(overrides: dict[str, str]) -> None:
    save_runtime_config_values({"env_overrides": overrides})


async def _settings_backup(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.restore import backup_directory, backup_file

    memory = _memory_store(service)
    if memory is None:
        return {
            "success": False,
            "status": "unavailable",
            "error": "Memory runtime is not initialized",
        }
    backup_id = f"backup_{uuid.uuid4().hex}"
    target = backup_file(backup_id)
    if target is None:
        return {"success": False, "status": "failed", "error": "Invalid backup id"}
    backup_directory().mkdir(parents=True, exist_ok=True)
    try:
        await memory.create_backup(target)
    except Exception as exc:
        target.unlink(missing_ok=True)
        return {"success": False, "status": "failed", "error": f"Backup failed: {exc}"}
    stat = target.stat()
    return {
        "success": True,
        "backup_id": backup_id,
        "id": backup_id,
        "created_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
        "size_bytes": stat.st_size,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _settings_set_env(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    key = str(params.get("key") or "")
    value = str(params.get("value") or "")
    if key not in ALLOWED_ENV_KEYS:
        return {
            "success": False,
            "status": "denied",
            "error": f"Key not allowed: {key}",
        }
    overrides = _env_overrides()
    overrides[key] = value
    _persist_env_overrides(overrides)
    return {
        "success": True,
        "key": key,
        "configured": True,
        "pending_restart": True,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _settings_delete_env(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    key = str(params.get("key") or "")
    if key not in ALLOWED_ENV_KEYS:
        return {
            "success": False,
            "status": "denied",
            "error": f"Key not allowed: {key}",
        }
    overrides = _env_overrides()
    removed = overrides.pop(key, None) is not None
    _persist_env_overrides(overrides)
    return {
        "success": True,
        "key": key,
        "removed": removed,
        "pending_restart": True,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _settings_restore(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.restore import backup_file, write_pending_restore

    params = dict(request.params)
    backup_id = str(params.get("backup_id") or "")
    backup = backup_file(backup_id)
    if backup is None or not backup.is_file():
        return {"success": False, "status": "not_found", "error": "Backup not found"}
    marker = write_pending_restore(backup_id, _workspace(service))
    if marker is None:
        return {
            "success": False,
            "status": "failed",
            "error": "Could not write pending restore marker",
        }
    return {
        "success": True,
        "status": "pending_offline",
        "backup_id": backup_id,
        "restore_marker": str(marker),
        "requires_restart": True,
        "offline_command": f"python -m synapse.restore --backup {backup}",
        "protocol_version": PROTOCOL_VERSION,
    }


def register_settings_actions(service: Any) -> None:
    handlers = {
        ("settings", "backup"): _settings_backup,
        ("settings", "set_env"): _settings_set_env,
        ("settings", "delete_env"): _settings_delete_env,
        ("settings", "restore"): _settings_restore,
    }
    manifests = (
        (
            "backup",
            ("fs:write",),
            2,
            False,
            False,
            "Create a consistent SQLite backup of the memory store.",
        ),
        (
            "set_env",
            ("config:write",),
            4,
            True,
            True,
            "Persist one allowed non-secret runtime environment override for next restart.",
        ),
        (
            "delete_env",
            ("config:write",),
            4,
            True,
            True,
            "Remove one persisted runtime environment override.",
        ),
        (
            "restore",
            ("system:restore",),
            5,
            True,
            True,
            "Write a pending offline restore marker for a verified backup.",
        ),
    )
    for action_name, capabilities, risk, approval, idempotency_required, description in manifests:
        handler = handlers[("settings", action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="settings",
                action_name=action_name,
                required_capabilities=capabilities,
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=idempotency_required,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = ["ALLOWED_ENV_KEYS", "register_settings_actions", "PROTOCOL_VERSION"]
