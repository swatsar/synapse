"""HTTP surface for the mycelial growth network.

The growth network is Synapse's persistent learning substrate: task → skill →
provider/model paths are strengthened by success, inhibited by failure and
decayed during consolidation. These endpoints expose it to the UI and to the
operator without mutating it on read.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from synapse.api.gated_action import invoke_gated_action
from synapse.api.invocation_service import get_invocation_service
from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    action_fingerprint,
)
from synapse.growth import get_autonomy_loop, get_growth_network
from synapse.security.principal import operator_principal

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _workspace() -> Path:
    return Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).expanduser().resolve()


def _network():
    return get_growth_network(_workspace())


def _autonomy():
    return get_autonomy_loop(_workspace(), growth_network=_network())


async def _gated_growth_invoke(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from fastapi import HTTPException

    service = get_invocation_service()
    payload = params or {}
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("growth", action, payload),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=operator_principal(
                service.capability_manager,
                workspace_root=service.workspace_root,
                principal_id="api-operator",
            ),
            action_type="growth",
            action_name=action,
            params=payload,
            idempotency_key=idempotency_key,
            approval=approval,
            resource_scope=("workspace",) if action in {"record", "autonomy_train"} else (),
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
            else 409 if result.status is InvocationStatus.CONFLICT
            else 502
        )
        raise HTTPException(status_code=code, detail=detail)
    return {**(result.result or {}), "invocation_receipt": result.receipt}


def _self_development() -> dict[str, Any]:
    """Evidence that training changed inference, not only files on disk."""
    from synapse.llm.local_model import adapter_status
    from synapse.models import get_model_registry

    manifests = [
        manifest for manifest in get_model_registry().list()
        if manifest.status == "downloaded" and manifest.local_path
    ]
    if not manifests:
        return {
            "status": "no_local_model",
            "adapter_path": None,
            "applied": False,
            "protocol_version": PROTOCOL_VERSION,
        }
    manifest = manifests[0]
    status = adapter_status(manifest.local_path)
    status["base_model"] = manifest.model_id
    status["status"] = (
        "applied" if status.get("applied")
        else ("selected" if status.get("selected") else "none")
    )
    return status


@router.get("/teachers")
async def growth_teachers() -> dict[str, Any]:
    """Models that can teach the local model, including OpenCode models.

    OpenCode is the primary teacher runtime. The endpoint reports the real
    catalog and quota state, so the UI never offers a model that cannot answer.
    """
    from synapse.integrations.external_agents import detect_agents
    from synapse.integrations.opencode_bridge import (
        detect_models,
        quota_status,
    )
    from synapse.models import get_model_registry

    quota = quota_status()
    teachers: list[dict[str, Any]] = [{
        "id": "auto",
        "label": "Авто — лучший доступный учитель",
        "kind": "auto",
        "available": True,
    }]
    # Keep the OpenCode catalog visible even while the free quota is cooling
    # down. Hiding the models made the app look as if OpenCode teachers had
    # disappeared; the honest state is "listed, currently unavailable".
    opencode_models = detect_models()
    opencode_usable = not quota["exhausted"]
    for model in opencode_models:
        teachers.append({
            "id": model.model_id,
            "label": (
                f"OpenCode · {model.display_name}"
                if opencode_usable
                else f"OpenCode · {model.display_name} · лимит, локальный fallback"
            ),
            "kind": "opencode",
            "available": opencode_usable,
        })
    local_models = [
        manifest for manifest in get_model_registry().list()
        if manifest.status == "downloaded" and manifest.local_path
    ]
    for manifest in local_models:
        teachers.append({
            "id": manifest.model_id,
            "label": f"Локальная · {manifest.model_id}",
            "kind": "local",
            "available": True,
        })
    external_agents = [
        agent for agent in detect_agents() if agent.available
    ]
    for agent in external_agents:
        teachers.append({
            "id": agent.agent_id,
            "label": f"Агент · {agent.display_name or agent.agent_id}",
            "kind": "external_agent",
            "available": True,
        })
    return {
        "teachers": teachers,
        "opencode": {
            "quota": quota,
            # `available_models` stays the usable count; `model_count` is the
            # full catalog so the UI can explain a quota cooldown without
            # pretending the runtime has no models.
            "available_models": len(opencode_models) if opencode_usable else 0,
            "model_count": len(opencode_models),
            "usable": opencode_usable,
        },
        "local_models": len(local_models),
        "external_agents": len(external_agents),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/status")
async def growth_status() -> dict[str, Any]:
    """Nodes, edges, hubs, myelinated fast paths and weak paths."""
    payload = _network().status()
    payload["self_development"] = _self_development()
    payload["protocol_version"] = PROTOCOL_VERSION
    return payload


@router.get("/paths")
async def growth_paths(
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """Most recent/strongest learned paths."""
    return {
        "paths": _network().recent_paths(limit=limit),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/graph")
async def growth_graph(
    node_limit: int = Query(default=80, ge=1, le=200),
    edge_limit: int = Query(default=200, ge=1, le=600),
) -> dict[str, Any]:
    """Bounded subgraph for the interface map (nodes ranked by hub score)."""
    return _network().graph(node_limit=node_limit, edge_limit=edge_limit)


@router.get("/suggest")
async def growth_suggest(
    task: str = Query(..., min_length=1, max_length=2000),
    limit: int = Query(default=5, ge=1, le=50),
) -> dict[str, Any]:
    """Mycelial recall: skills that succeeded on a similar task."""
    return {
        "task": task,
        "suggestions": _network().suggest_skill(task, limit=limit),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/consolidate")
async def growth_consolidate() -> dict[str, Any]:
    """Run one sleep-like consolidation pass (decay, prune, summarise)."""
    return await _gated_growth_invoke("consolidate")


@router.post("/record")
async def growth_record(payload: dict[str, Any]) -> dict[str, Any]:
    """Optional manual path recording for integrations outside the orchestrator."""
    task = str(payload.get("task") or "").strip()
    skill = str(payload.get("skill") or "").strip()
    if not task or not skill:
        return {
            "success": False,
            "error": "task and skill are required",
            "protocol_version": PROTOCOL_VERSION,
        }
    params = {
        "task": task,
        "skill": skill,
        "provider": payload.get("provider"),
        "model": payload.get("model"),
        "success": bool(payload.get("success", True)),
        "error": payload.get("error"),
        "latency_ms": payload.get("latency_ms"),
        "session_id": payload.get("session_id"),
    }
    return await _gated_growth_invoke("record", params)


@router.get("/autonomy")
async def growth_autonomy() -> dict[str, Any]:
    """Autonomous maintenance state: consolidation rhythm and self-training."""
    return _autonomy().status()


@router.post("/autonomy/pause")
async def growth_autonomy_pause() -> dict[str, Any]:
    """Stop consolidation and automatic training until explicitly resumed."""
    return await _gated_growth_invoke("autonomy_pause")


@router.post("/autonomy/resume")
async def growth_autonomy_resume() -> dict[str, Any]:
    return await _gated_growth_invoke("autonomy_resume")


@router.post("/autonomy/tick")
async def growth_autonomy_tick() -> dict[str, Any]:
    """Run one self-development cycle immediately (consolidate, maybe train)."""
    return await _gated_growth_invoke("autonomy_tick")


@router.post("/autonomy/train")
async def growth_autonomy_train(
    force: bool = Query(default=False),
) -> dict[str, Any]:
    """Run one gated LoRA training attempt immediately."""
    return await _gated_growth_invoke("autonomy_train", {"force": force})


@router.post("/autonomy/self-study")
async def growth_autonomy_self_study(
    max_records: int = Query(default=8, ge=1, le=64),
) -> dict[str, Any]:
    """Add grounded training experience from project documentation."""
    return await _gated_growth_invoke("autonomy_self_study", {"max_records": max_records})


def _learning_workspace() -> Path:
    service = get_invocation_service()
    root = getattr(service, "workspace_root", None)
    if root:
        return Path(root).expanduser().resolve()
    return _workspace()


def _learning_idempotency_key(http_request: Request) -> str | None:
    return http_request.headers.get("Idempotency-Key")


def _live_experience_records(workspace: Path) -> list[Any]:
    path = workspace / ".synapse" / "experience.sqlite3"
    if not path.exists():
        return []
    from synapse.experience import ExperienceStore

    store = ExperienceStore(path)
    try:
        return store.list_records(limit=10000)
    finally:
        store.close()


@router.get("/learning")
async def growth_learning_overview() -> dict[str, Any]:
    """Comprehensive read-only growth scorecard across task experience."""
    from synapse.experience import ExperienceStore
    from synapse.growth import get_autonomy_loop, get_growth_network
    from synapse.growth.learning_cycle import LearningCycle, summarize_experiences

    workspace = _learning_workspace()
    autonomy = get_autonomy_loop(workspace, growth_network=get_growth_network(workspace))
    loop = LearningCycle(workspace)
    experience = None
    try:
        exp_path = workspace / ".synapse" / "experience.sqlite3"
        if exp_path.exists():
            experience = ExperienceStore(exp_path)
            payload = loop.overview(experience, autonomy=autonomy)
        else:
            payload = {
                "learning": summarize_experiences([]),
                "readiness": autonomy.training_readiness(),
                "ledger": loop.ledger_snapshot(),
                "trained_here": False,
                "changes_weights_here": False,
                "note": ("read-only overview; no verified experience has been stored yet"),
            }
    finally:
        loop.close()
        if experience is not None:
            experience.close()
    payload["self_development"] = _self_development()
    try:
        status = get_growth_network(workspace).status()
        payload["growth_network"] = {
            key: status.get(key)
            for key in (
                "status",
                "events",
                "nodes",
                "edges",
                "nodes_by_kind",
                "myelinated_paths",
                "consolidation_passes",
            )
        }
    except Exception as exc:
        payload["growth_network_error"] = str(exc)
    payload["protocol_version"] = PROTOCOL_VERSION
    return payload


@router.get("/learning/examples")
async def growth_learning_examples(
    status: str | None = None,
    origin: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Live classification of stored task experience by origin and status."""
    from synapse.growth.learning_cycle import (
        ORIGINS,
        STATUSES,
        aggregate_examples,
    )

    if status is not None and status not in STATUSES:
        raise HTTPException(status_code=400, detail=f"unsupported status: {status}")
    if origin is not None and origin not in ORIGINS:
        raise HTTPException(status_code=400, detail=f"unsupported origin: {origin}")
    workspace = _learning_workspace()
    entries = list(aggregate_examples(_live_experience_records(workspace)).values())
    if status is not None:
        entries = [item for item in entries if item["status"] == status]
    if origin is not None:
        entries = [item for item in entries if origin in item["origins"]]
    entries.sort(
        key=lambda item: (
            0 if item["status"] == "verified" else 1,
            item["origin"],
            item["example_key"],
        )
    )
    total = len(entries)
    page = entries[offset : offset + limit]
    for item in page:
        item.pop("sources", None)
    return {
        "examples": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(page) < total,
        "note": (
            "metadata only; raw training texts stay in the canonical "
            "experience store and are not duplicated in this response"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/curricula")
async def growth_learning_curricula(
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    from synapse.growth.learning_cycle import LearningCycle

    loop = LearningCycle(_learning_workspace())
    try:
        curricula = loop.list_curricula(limit=limit)
    finally:
        loop.close()
    return {
        "curricula": curricula,
        "count": len(curricula),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/practice")
async def growth_learning_practice_history(
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    from synapse.growth.learning_cycle import LearningCycle

    loop = LearningCycle(_learning_workspace())
    try:
        practice = loop.list_practice(limit=limit)
    finally:
        loop.close()
    return {
        "practice": practice,
        "count": len(practice),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/learning/sync")
async def growth_learning_sync(http_request: Request) -> dict[str, Any]:
    return await invoke_gated_action(
        "growth",
        "learning_sync",
        {},
        idempotency_key=_learning_idempotency_key(http_request),
    )


@router.post("/learning/curriculum")
async def growth_learning_curriculum(
    http_request: Request,
    max_items: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    return await invoke_gated_action(
        "growth",
        "learning_curriculum",
        {"max_items": max_items},
        idempotency_key=_learning_idempotency_key(http_request),
    )


@router.post("/learning/practice")
async def growth_learning_practice(
    http_request: Request,
    limit: int = Query(default=3, ge=1, le=10),
    max_new_tokens: int = Query(default=256, ge=64, le=2048),
    source_origin: str = Query(default="external_teacher"),
    local_model: str | None = Query(default=None, max_length=200),
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "limit": limit,
        "max_new_tokens": max_new_tokens,
        "source_origin": source_origin,
    }
    if local_model:
        params["local_model"] = local_model
    return await invoke_gated_action(
        "growth",
        "learning_practice",
        params,
        idempotency_key=_learning_idempotency_key(http_request),
    )


@router.post("/learning/cycle")
async def growth_learning_cycle(
    http_request: Request,
    max_items: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    return await invoke_gated_action(
        "growth",
        "learning_cycle",
        {"max_items": max_items},
        idempotency_key=_learning_idempotency_key(http_request),
    )


__all__ = ["router"]
