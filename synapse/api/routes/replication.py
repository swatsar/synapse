from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from synapse.api.gated_action import invoke_gated_action
from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    action_fingerprint,
)
from synapse.replication.peer_sync import get_peer_sync_manager

router = APIRouter()


class BundleImportRequest(BaseModel):
    path: str
    overwrite: bool = False
    approval_id: Optional[str] = None
    idempotency_key: Optional[str] = None


def _bundle_dir() -> Path:
    path = Path(os.getenv("SYNAPSE_REPLICA_DIR", Path.home() / ".synapse" / "replicas"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _service():
    from synapse.api.invocation_service import get_invocation_service

    return get_invocation_service()


def _principal(service):
    from synapse.security.principal import operator_principal

    return operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
    )


def _error(result):
    detail = {
        "status": result.status.value,
        "error": result.error,
        "requires_approval": bool(result.requires_approval),
        "invocation_receipt": result.receipt,
    }
    if result.status is InvocationStatus.APPROVAL_REQUIRED:
        detail.update(result.result or {})
        return HTTPException(status_code=403, detail=detail)
    if result.status is InvocationStatus.DENIED:
        return HTTPException(status_code=403, detail=detail)
    if result.status is InvocationStatus.CONFLICT:
        return HTTPException(status_code=409, detail=detail)
    if result.status is InvocationStatus.UNAVAILABLE:
        return HTTPException(status_code=503, detail=detail)
    return HTTPException(status_code=502, detail=detail)


async def _invoke(service, action, params, *, key, approval_id=None):
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("replica", action, params),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=_principal(service),
            action_type="replica",
            action_name=action,
            params=params,
            idempotency_key=key,
            approval=approval,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise _error(result)
    return {**(result.result or {}), "invocation_receipt": result.receipt}


@router.get("/status")
async def replication_status() -> dict[str, Any]:
    manager = get_peer_sync_manager()
    return {
        "status": "experimental_local_peer_sync",
        "description": "Portable bundle export plus in-process live peer sync and version-based conflict resolution (not production peer transport).",
        "directory": str(_bundle_dir()),
        "peers": manager.peers(),
        "conflicts": manager.conflicts(),
        "protocol_version": "1.0",
    }


@router.get("/bundles")
async def list_bundles() -> dict[str, Any]:
    bundles = []
    for path in sorted(
        _bundle_dir().glob("*.zip"), key=lambda item: item.stat().st_mtime, reverse=True
    ):
        bundles.append({"name": path.name, "path": str(path), "size_bytes": path.stat().st_size})
    return {"bundles": bundles, "protocol_version": "1.0"}


@router.post("/export")
async def export_replica(
    idempotency_key: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    return await _invoke(_service(), "export", {}, key=idempotency_key)


class PeerRegisterRequest(BaseModel):
    peer_id: str
    base_url: str


class SyncApplyRequest(BaseModel):
    key: str
    value: Any
    version: int
    peer_id: str


class ConflictResolveRequest(BaseModel):
    key: str
    chosen_version: int
    value: Any | None = None


@router.post("/peers/register")
async def register_peer(
    data: PeerRegisterRequest,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "replica",
        "peer_register",
        data.model_dump(),
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.get("/peers")
async def list_peers() -> dict[str, Any]:
    return {"peers": get_peer_sync_manager().peers(), "protocol_version": "1.0"}


@router.post("/sync/apply")
async def apply_remote_state(
    data: SyncApplyRequest,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "replica",
        "sync_apply",
        data.model_dump(),
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.post("/sync/push")
async def push_state(
    http_request: Request,
    key: str,
    value: Any,
    version: int,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "replica",
        "sync_push",
        {"key": key, "value": value, "version": version},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.post("/sync/resolve")
async def resolve_conflict(
    data: ConflictResolveRequest,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "replica",
        "sync_resolve",
        data.model_dump(),
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@router.post("/import")
async def import_replica(request: BundleImportRequest) -> dict[str, Any]:
    params = {"path": request.path, "overwrite": request.overwrite}
    return await _invoke(
        _service(),
        "import",
        params,
        key=request.idempotency_key,
        approval_id=request.approval_id,
    )


__all__ = ["router"]
