"""Read-only status and gated training surface for the own neural core."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.api.core_development_scope import development_scope
from synapse.cognition.models import CognitionError, CognitionScope
from synapse.neural_core.agents import CoreAgentStore
from synapse.neural_core.config import DEFAULT_CORE_CONFIG
from synapse.neural_core.hardware import hardware_report
from synapse.neural_core.registry import CoreRegistry

router = APIRouter()
PROTOCOL_VERSION = "1.0"


def _service():
    from synapse.api.invocation_service import get_invocation_service

    return get_invocation_service()


def _workspace(service) -> Path:
    return Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()


def _agent_store(service) -> CoreAgentStore:
    return CoreAgentStore(_workspace(service) / ".synapse" / "neural_core" / "agents.sqlite3")


def _read_scope(service) -> CognitionScope:
    from types import SimpleNamespace

    from synapse.security.principal import operator_principal

    principal = operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
        role="operator",
    )
    return development_scope(SimpleNamespace(principal=principal, workspace_id=None), service)


def _idempotency_key(http_request: Request, explicit: str | None = None) -> str | None:
    return http_request.headers.get("Idempotency-Key") or explicit


class CoreAgentCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=2_000)
    allowed_capabilities: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CoreAgentManageRequest(BaseModel):
    action: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=2_000)


class CoreAgentReplicateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    note: str = Field(default="", max_length=2_000)


def _corpus_status(workspace: Path) -> dict[str, Any]:
    path = workspace / ".synapse" / "experience.sqlite3"
    if not path.exists():
        from synapse.neural_core.data import PROTOCOL_VERSION as DATA_VERSION

        return {
            "available": False,
            "training_examples": 0,
            "value_examples": 0,
            "records_total": 0,
            "protocol_version": DATA_VERSION,
        }
    from synapse.experience import ExperienceStore
    from synapse.neural_core.data import corpus_status

    store = ExperienceStore(path)
    try:
        return corpus_status(store)
    finally:
        store.close()


@router.get("/status")
async def neural_core_status() -> dict[str, Any]:
    service = _service()
    workspace = _workspace(service)
    registry = CoreRegistry(workspace)
    return {
        "architecture": DEFAULT_CORE_CONFIG.to_dict(),
        "architecture_components": [
            "byte_tokenizer",
            "causal_self_attention",
            "gated_recurrent_ssm",
            "sparse_moe",
            "value_head",
            "world_state_auxiliary_head",
        ],
        "torch_available": importlib.util.find_spec("torch") is not None,
        "corpus": _corpus_status(workspace),
        "registry": registry.status(),
        "hardware": hardware_report(),
        "activation_enabled": False,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "own_weight_access": {
            "read_summary_endpoints": [
                "/api/v1/neural-core/weights",
                "/api/v1/neural-core/versions/{version_id}/weights",
            ],
            "model_methods": [
                "own_weight_snapshot",
                "own_weight_summary",
            ],
            "controlled_candidate_training_actions": [
                "neural_core/train",
                "neural_core/self_improve",
            ],
            "in_place_weight_edit": False,
            "activation_enabled": False,
        },
        "note": (
            "experimental own miniature hybrid core; candidates are never "
            "activated or promoted automatically; training requires owner "
            "approval through neural_core/train and self-improvement requires "
            "owner approval through neural_core/self_improve"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/versions")
async def neural_core_versions(
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    service = _service()
    registry = CoreRegistry(_workspace(service))
    versions = registry.list_versions()
    return {
        "versions": versions[:limit],
        "count": len(versions),
        "limit": limit,
        "activated": False,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/versions/{version_id}")
async def neural_core_version(version_id: str) -> dict[str, Any]:
    service = _service()
    manifest = CoreRegistry(_workspace(service)).get_manifest(version_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="core candidate not found")
    return manifest


@router.get("/weights")
async def neural_core_weights() -> dict[str, Any]:
    service = _service()
    registry = CoreRegistry(_workspace(service))
    try:
        from synapse.neural_core.growth import CoreGrowthBlocked
        from synapse.neural_core.self_improvement import inspect_latest_weights
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="torch runtime is not installed; own weights are unavailable",
        )
    try:
        return inspect_latest_weights(registry)
    except CoreGrowthBlocked as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/versions/{version_id}/weights")
async def neural_core_version_weights(version_id: str) -> dict[str, Any]:
    service = _service()
    registry = CoreRegistry(_workspace(service))
    try:
        from synapse.neural_core.growth import CoreGrowthBlocked
        from synapse.neural_core.self_improvement import inspect_candidate_weights
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="torch runtime is not installed; own weights are unavailable",
        )
    try:
        return inspect_candidate_weights(registry, version_id)
    except CoreGrowthBlocked as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/self-improve")
async def neural_core_self_improve(
    http_request: Request,
    approval_id: str | None = None,
    steps: int = Query(default=5, ge=1, le=50),
    max_examples: int = Query(default=512, ge=1, le=2000),
    learning_rate: float = Query(default=3e-4, ge=1e-6, le=1e-2),
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "neural_core",
        "self_improve",
        {
            "steps": steps,
            "max_examples": max_examples,
            "learning_rate": learning_rate,
        },
        idempotency_key=(http_request.headers.get("Idempotency-Key") or idempotency_key),
        approval_id=approval_id,
    )


@router.post("/train")
async def neural_core_train(
    http_request: Request,
    approval_id: str | None = None,
    steps: int = Query(default=10, ge=1, le=100),
    max_examples: int = Query(default=512, ge=1, le=2000),
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "neural_core",
        "train",
        {"steps": steps, "max_examples": max_examples},
        idempotency_key=(http_request.headers.get("Idempotency-Key") or idempotency_key),
        approval_id=approval_id,
    )


@router.get("/agents")
async def neural_core_agents(
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service = _service()
    store = _agent_store(service)
    try:
        agents, total = store.list_agents(
            _read_scope(service),
            status=status,
            limit=limit,
            offset=offset,
        )
    except CognitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        store.close()
    return {
        "agents": agents,
        "total": total,
        "limit": limit,
        "offset": offset,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/agents/{agent_id}")
async def neural_core_agent(agent_id: str) -> dict[str, Any]:
    service = _service()
    store = _agent_store(service)
    try:
        agent = store.get_agent(_read_scope(service), agent_id)
    except CognitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        store.close()
    if agent is None:
        raise HTTPException(status_code=404, detail="core agent not found")
    return {"agent": agent, "protocol_version": PROTOCOL_VERSION}


@router.get("/agents/{agent_id}/events")
async def neural_core_agent_events(
    agent_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    service = _service()
    store = _agent_store(service)
    try:
        events = store.list_events(
            _read_scope(service),
            agent_id=agent_id,
            after=after,
            limit=limit,
        )
    except CognitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        store.close()
    return {
        "events": events,
        "count": len(events),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/evolution/report")
async def neural_core_evolution_report(
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    service = _service()
    registry = CoreRegistry(_workspace(service))
    from synapse.neural_core.evolution import (
        architecture_search_report,
        compare_candidates,
    )

    return {
        "comparison": compare_candidates(registry, limit=limit),
        "architecture_search": architecture_search_report(registry),
        "activated": False,
        "promoted": False,
        "note": (
            "read-only diagnostic ranking; no acceptance, activation, "
            "promotion or architecture change"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/agents")
async def neural_core_agent_create(
    http_request: Request, body: CoreAgentCreateRequest
) -> dict[str, Any]:
    return await invoke_gated_action(
        "core_agent",
        "create",
        body.model_dump(),
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/agents/{agent_id}/manage")
async def neural_core_agent_manage(
    http_request: Request, agent_id: str, body: CoreAgentManageRequest
) -> dict[str, Any]:
    return await invoke_gated_action(
        "core_agent",
        "manage",
        {"agent_id": agent_id, **body.model_dump()},
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/agents/{agent_id}/replicate")
async def neural_core_agent_replicate(
    http_request: Request,
    agent_id: str,
    body: CoreAgentReplicateRequest | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "core_agent",
        "replicate",
        {
            "agent_id": agent_id,
            "name": body.name if body else None,
            "note": body.note if body else "",
        },
        idempotency_key=_idempotency_key(http_request),
    )


@router.post("/replicate")
async def neural_core_replicate(
    http_request: Request,
    approval_id: str | None = None,
    version_id: str | None = None,
    note: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "neural_core",
        "replicate",
        {"version_id": version_id, "note": note},
        idempotency_key=(http_request.headers.get("Idempotency-Key") or idempotency_key),
        approval_id=approval_id,
    )


@router.post("/self-develop")
async def neural_core_self_develop(
    http_request: Request,
    approval_id: str | None = None,
    steps: int = Query(default=5, ge=1, le=50),
    max_examples: int = Query(default=512, ge=1, le=2000),
    learning_rate: float = Query(default=3e-4, ge=1e-6, le=1e-2),
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return await invoke_gated_action(
        "neural_core",
        "self_develop",
        {
            "steps": steps,
            "max_examples": max_examples,
            "learning_rate": learning_rate,
        },
        idempotency_key=(http_request.headers.get("Idempotency-Key") or idempotency_key),
        approval_id=approval_id,
    )
