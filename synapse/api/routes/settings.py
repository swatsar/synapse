"""Runtime settings reads, gated mutations and SQLite backups."""

import logging
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.api.routes.runtime_config import load_runtime_config_values
from synapse.api.settings_actions import ALLOWED_ENV_KEYS

PROTOCOL_VERSION = "1.0"
router = APIRouter()


class SystemSettingsUpdate(BaseModel):
    log_level: str | None = None
    max_agents: int | None = Field(default=None, ge=1, le=1000)


class SecuritySettingsUpdate(BaseModel):
    require_approval_for_risk: int | None = Field(default=None, ge=1, le=5)
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=100000)


class TelegramSettingsUpdate(BaseModel):
    enabled: bool | None = None
    token: str | None = None


class EnvVarCreate(BaseModel):
    key: str
    value: str


def _not_runtime_configurable() -> None:
    raise HTTPException(
        status_code=501,
        detail="Runtime configuration is read-only; set environment variables and restart the service",
    )


def _memory(request: Request):
    runtime = request.app.state.orchestrator
    memory = getattr(runtime, "memory_store", None)
    if memory is None:
        raise HTTPException(status_code=503, detail="Memory runtime is not initialized")
    return memory


def _backup_directory() -> Path:
    from synapse.restore import backup_directory

    return backup_directory()


def _backup_path(backup_id: str) -> Path:
    from synapse.restore import backup_file

    path = backup_file(backup_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Backup not found")
    return path


def _env_overrides() -> dict[str, str]:
    values = load_runtime_config_values()
    raw = values.get("env_overrides")
    return dict(raw) if isinstance(raw, dict) else {}


def _idempotency_key(http_request: Request, explicit: str | None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


@router.get("/system")
async def get_system_settings():
    return {
        "settings": {"log_level": logging.getLevelName(logging.getLogger().level)},
        "protocol_version": PROTOCOL_VERSION,
    }


@router.put("/system")
async def update_system_settings(data: SystemSettingsUpdate):
    _not_runtime_configurable()


@router.get("/security")
async def get_security_settings():
    return {
        "settings": {"require_approval_for_risk": 3, "rate_limit_per_minute": 60},
        "protocol_version": PROTOCOL_VERSION,
    }


@router.put("/security")
async def update_security_settings(data: SecuritySettingsUpdate):
    _not_runtime_configurable()


@router.get("/memory")
async def get_memory_settings(request: Request):
    memory = _memory(request)
    vector = getattr(memory, "vector_store", None)
    stats = vector.get_stats() if vector is not None else {}
    return {
        "settings": {
            "sql_db": "sqlite",
            "persistent": memory.db_path != ":memory:",
            "vector_db": stats.get("backend"),
            "semantic_retrieval": bool(stats.get("semantic_retrieval")),
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/connectors")
async def get_connector_settings():
    return {
        "settings": {"telegram": {"enabled": False, "token_configured": False}},
        "protocol_version": PROTOCOL_VERSION,
    }


@router.put("/connectors/telegram")
async def update_telegram_settings(data: TelegramSettingsUpdate):
    _not_runtime_configurable()


@router.get("/env")
async def list_env_vars():
    # Never expose persisted secret values through HTTP: only key names and a
    # "pending restart" flag are returned.
    overrides = _env_overrides()
    return {
        "variables": {
            key: {"configured": True, "pending_restart": True} for key in sorted(overrides)
        },
        "allowed_keys": sorted(ALLOWED_ENV_KEYS),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/env")
async def set_env_var(
    data: EnvVarCreate,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    if data.key not in ALLOWED_ENV_KEYS:
        raise HTTPException(status_code=400, detail=f"Key not allowed: {data.key}")
    return await invoke_gated_action(
        "settings",
        "set_env",
        data.model_dump(),
        idempotency_key=_idempotency_key(http_request, idempotency_key),
        approval_id=approval_id,
    )


@router.delete("/env/{key}")
async def delete_env_var(
    key: str,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    if key not in ALLOWED_ENV_KEYS:
        raise HTTPException(status_code=400, detail=f"Key not allowed: {key}")
    return await invoke_gated_action(
        "settings",
        "delete_env",
        {"key": key},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
        approval_id=approval_id,
    )


@router.post("/backup")
async def create_backup(
    http_request: Request,
    idempotency_key: str | None = None,
):
    return await invoke_gated_action(
        "settings",
        "backup",
        {},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
    )


@router.get("/backups")
async def list_backups():
    directory = _backup_directory()
    records = []
    if directory.is_dir():
        for path in sorted(directory.glob("backup_*.sqlite3"), reverse=True):
            stat = path.stat()
            records.append(
                {
                    "backup_id": path.stem,
                    "id": path.stem,
                    "created_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                    "size_bytes": stat.st_size,
                    "protocol_version": PROTOCOL_VERSION,
                }
            )
    return {"backups": records, "protocol_version": PROTOCOL_VERSION}


@router.post("/restore/{backup_id}")
async def restore_backup(
    backup_id: str,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    # Validate the id shape before the gate; no filesystem state is touched.
    _backup_path(backup_id)
    return await invoke_gated_action(
        "settings",
        "restore",
        {"backup_id": backup_id},
        idempotency_key=_idempotency_key(http_request, idempotency_key),
        approval_id=approval_id,
    )
