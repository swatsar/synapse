"""Server-side runtime configuration and open-weight model registry API."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from synapse.models import ModelManifest, get_model_registry

PROTOCOL_VERSION = "1.0"
router = APIRouter()


class RuntimeConfigUpdate(BaseModel):
    model_tier: str | None = Field(default=None, pattern="^(balanced|frontier|local|fast)$")
    latency_budget_ms: int | None = Field(default=None, ge=1000, le=120000)
    success_threshold: int | None = Field(default=None, ge=50, le=99)
    failure_trigger: int | None = Field(default=None, ge=1, le=10)
    export_format: str | None = Field(default=None, pattern="^(chatml|alpaca)$")
    sliding_window_days: int | None = Field(default=None, ge=1, le=30)
    # OmniRouter & Computer-Use preferences (persisted, consumed by the router/browser)
    fallback_order: str | None = Field(default=None, max_length=500)
    domain_autoselect: bool | None = None
    allowed_domains: str | None = Field(default=None, max_length=2000)
    approval_risk_level: int | None = Field(default=None, ge=1, le=5)
    sandbox_isolation: str | None = Field(default=None, max_length=200)


def _path() -> Path:
    configured = os.getenv("SYNAPSE_CONFIG_DB_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).resolve() / ".synapse" / "config.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE IF NOT EXISTS runtime_config (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, values_json TEXT NOT NULL)")
    if db.execute("SELECT 1 FROM runtime_config WHERE id=1").fetchone() is None:
        db.execute("INSERT INTO runtime_config VALUES (1, 0, ?)", (json.dumps({}),))
        db.commit()
    return db


def load_runtime_config_values() -> dict[str, Any]:
    """Read persisted runtime-config values for consumers (router, browser, approvals)."""
    try:
        db = _connect()
        try:
            row = db.execute("SELECT values_json FROM runtime_config WHERE id=1").fetchone()
            return json.loads(row["values_json"]) if row else {}
        finally:
            db.close()
    except Exception:  # pragma: no cover - best effort for read paths
        return {}


def save_runtime_config_values(values: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Atomically persist a new revision of runtime preferences."""
    db = _connect()
    try:
        row = db.execute("SELECT revision, values_json FROM runtime_config WHERE id=1").fetchone()
        current = json.loads(row["values_json"])
        current.update(values)
        revision = int(row["revision"]) + 1
        db.execute(
            "UPDATE runtime_config SET revision=?, values_json=? WHERE id=1",
            (revision, json.dumps(current, sort_keys=True)),
        )
        db.commit()
        return revision, current
    finally:
        db.close()


async def _gated_config_update(values: dict[str, Any], idempotency_key, approval_id):
    from synapse.core.invocation import (
        ApprovalReference,
        InvocationRequest,
        InvocationStatus,
        action_fingerprint,
    )
    from synapse.api.invocation_service import get_invocation_service
    from synapse.security.principal import operator_principal

    service = get_invocation_service()
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("routing", "update_policy", {"values": values}),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=operator_principal(
                service.capability_manager,
                workspace_root=service.workspace_root,
                principal_id="api-operator",
            ),
            action_type="routing",
            action_name="update_policy",
            params={"values": values},
            idempotency_key=idempotency_key,
            approval=approval,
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
            else 404 if result.status is InvocationStatus.NOT_FOUND
            else 409 if result.status is InvocationStatus.CONFLICT else 502
        )
        raise HTTPException(status_code=code, detail=detail)
    return result.result or {}


async def _gated_model_invoke(
    action: str,
    params: dict[str, Any],
    *,
    idempotency_key: str | None,
    approval_id: str | None,
    resource_scope: tuple[str, ...],
):
    from synapse.core.invocation import (
        ApprovalReference,
        InvocationRequest,
        InvocationStatus,
        action_fingerprint,
    )
    from synapse.api.invocation_service import get_invocation_service
    from synapse.security.principal import operator_principal

    service = get_invocation_service()
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("model", action, params),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=operator_principal(
                service.capability_manager,
                workspace_root=service.workspace_root,
                principal_id="api-operator",
            ),
            action_type="model",
            action_name=action,
            params=params,
            idempotency_key=idempotency_key,
            approval=approval,
            resource_scope=resource_scope,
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
            if result.status
            in (InvocationStatus.DENIED, InvocationStatus.APPROVAL_REQUIRED)
            else 404 if result.status is InvocationStatus.NOT_FOUND
            else 409 if result.status is InvocationStatus.CONFLICT
            else 504 if result.status is InvocationStatus.TIMEOUT
            else 502
        )
        raise HTTPException(status_code=code, detail=detail)
    return {**(result.result or {}), "invocation_receipt": result.receipt}


@router.get("")
async def get_runtime_config() -> dict[str, Any]:
    db = _connect()
    try:
        row = db.execute("SELECT revision, values_json FROM runtime_config WHERE id=1").fetchone()
        return {"revision": row["revision"], "values": json.loads(row["values_json"]), "restart_required": False, "protocol_version": PROTOCOL_VERSION}
    finally:
        db.close()


@router.put("")
async def update_runtime_config(
    data: RuntimeConfigUpdate,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    values = {key: value for key, value in data.model_dump().items() if value is not None}
    result = await _gated_config_update(values, idempotency_key, approval_id)
    return {
        **result,
        "saved": True,
        "applied": True,
        "restart_required": False,
        "protocol_version": PROTOCOL_VERSION,
    }


class ModelDeclareRequest(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=300)
    revision: str = Field(default="main", min_length=1, max_length=200)
    license: str | None = None


class ModelDownloadRequest(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)


@router.get("/models")
async def list_models() -> dict[str, Any]:
    models = get_model_registry().list()
    return {"models": [model.model_dump() for model in models], "protocol_version": PROTOCOL_VERSION}


@router.post("/models")
async def declare_model(
    data: ModelDeclareRequest,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    result = await _gated_model_invoke(
        "declare",
        data.model_dump(),
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        resource_scope=(),
    )
    return {**result, "protocol_version": PROTOCOL_VERSION}


async def _download_model(
    model_id: str,
    *,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    result = await _gated_model_invoke(
        "download",
        {"model_id": model_id},
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        resource_scope=(str(service.workspace_root),),
    )
    return {**result, "protocol_version": PROTOCOL_VERSION}


@router.post("/models/download")
async def download_model_by_body(
    data: ModelDownloadRequest,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Download by JSON body (gated by an action manifest)."""
    return await _download_model(
        data.model_id, approval_id=approval_id, idempotency_key=idempotency_key
    )


@router.post("/models/{model_id:path}/download")
async def download_model(
    model_id: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Backwards-compatible path endpoint that also accepts repo ids with ``/``."""
    return await _download_model(
        model_id, approval_id=approval_id, idempotency_key=idempotency_key
    )


@router.post("/models/{model_id:path}/activate")
async def activate_model(
    model_id: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    result = await _gated_model_invoke(
        "activate",
        {"model_id": model_id},
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        resource_scope=(str(service.workspace_root),),
    )
    return {**result, "protocol_version": PROTOCOL_VERSION}


@router.delete("/models/{model_id:path}")
async def delete_model(
    model_id: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    result = await _gated_model_invoke(
        "delete",
        {"model_id": model_id},
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        resource_scope=(str(service.workspace_root),),
    )
    return {**result, "protocol_version": PROTOCOL_VERSION}
