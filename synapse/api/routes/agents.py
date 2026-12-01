"""Views and governed lifecycle actions for embedded agent components."""
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    action_fingerprint,
)
from synapse.security.principal import operator_principal

PROTOCOL_VERSION = "1.0"
router = APIRouter()


class AgentConfigUpdate(BaseModel):
    max_retries: int | None = Field(default=None, ge=0, le=100)
    timeout: int | None = Field(default=None, gt=0, le=3600)


def _components(request: Request) -> dict[str, dict]:
    runtime = request.app.state.orchestrator
    components = {
        "planner": ("Planner Agent", getattr(runtime, "planner", None)),
        "critic": ("Critic Agent", getattr(runtime, "critic", None)),
        "developer": (
            "Developer Agent",
            getattr(getattr(runtime, "learning_engine", None), "developer", None),
        ),
        "guardian": ("Security Manager", getattr(runtime, "security_manager", None)),
    }
    controller = getattr(getattr(request.app.state, "container", None), "agent_lifecycle", None)
    states = controller.components() if controller is not None else {}
    return {
        component_id: {
            "id": component_id,
            "name": name,
            "type": component_id,
            "status": states.get(component_id, {}).get(
                "status", "embedded" if implementation is not None else "unavailable"
            ),
            "implementation_present": implementation is not None,
            "protocol_version": PROTOCOL_VERSION,
        }
        for component_id, (name, implementation) in components.items()
    }


def _get_component(request: Request, agent_id: str) -> dict:
    component = _components(request).get(agent_id)
    if component is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return component


def _service(request: Request):
    container = getattr(request.app.state, "container", None)
    service = getattr(container, "invocation_service", None) if container else None
    if service is None:
        service = getattr(request.app.state, "invocation_service", None)
    if service is None:
        from synapse.runtime.container import get_runtime_container

        service = get_runtime_container().invocation_service
    if service is None:
        raise HTTPException(status_code=503, detail="Invocation service is not initialized")
    return service


def _error(inv_res):
    payload = {
        "status": inv_res.status.value,
        "error": inv_res.error,
        "requires_approval": bool(inv_res.requires_approval),
        "invocation_receipt": inv_res.receipt,
    }
    if inv_res.status in (InvocationStatus.DENIED, InvocationStatus.APPROVAL_REQUIRED):
        return HTTPException(status_code=403, detail=payload)
    if inv_res.status is InvocationStatus.CONFLICT:
        return HTTPException(status_code=409, detail=payload)
    if inv_res.status is InvocationStatus.UNAVAILABLE:
        return HTTPException(status_code=503, detail=payload)
    return HTTPException(status_code=502, detail=payload)


async def _invoke(
    service,
    principal,
    operation,
    params,
    key=None,
    approval_id=None,
):
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint("agent", operation, params),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="agent",
            action_name=operation,
            params=params,
            idempotency_key=key,
            approval=approval,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise _error(result)
    return {**(result.result or {}), "invocation_receipt": result.receipt}


def _principal(service):
    return operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
    )


@router.get("")
async def list_agents(request: Request):
    return {"agents": list(_components(request).values()), "protocol_version": PROTOCOL_VERSION}


@router.get("/{agent_id}")
async def get_agent(agent_id: str, request: Request):
    return _get_component(request, agent_id)


@router.get("/{agent_id}/status")
async def get_agent_status(agent_id: str, request: Request):
    return {
        "status": _get_component(request, agent_id)["status"],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/{agent_id}/start")
async def start_agent(
    agent_id: str,
    request: Request,
    approval_id: Optional[str] = Query(default=None),
):
    _get_component(request, agent_id)
    service = _service(request)
    return await _invoke(
        service,
        _principal(service),
        "start",
        {"agent_id": agent_id},
        request.headers.get("Idempotency-Key"),
        approval_id,
    )


@router.post("/{agent_id}/stop")
async def stop_agent(
    agent_id: str,
    request: Request,
    approval_id: Optional[str] = Query(default=None),
):
    _get_component(request, agent_id)
    service = _service(request)
    return await _invoke(
        service,
        _principal(service),
        "stop",
        {"agent_id": agent_id},
        request.headers.get("Idempotency-Key"),
        approval_id,
    )


@router.get("/{agent_id}/logs")
async def get_agent_logs(agent_id: str, request: Request):
    _get_component(request, agent_id)
    # Task-level logs are real; no separate per-component log store exists.
    return {"logs": [], "protocol_version": PROTOCOL_VERSION}


@router.get("/{agent_id}/config")
async def get_agent_config(agent_id: str, request: Request):
    component = _get_component(request, agent_id)
    controller = getattr(getattr(request.app.state, "container", None), "agent_lifecycle", None)
    config = controller.components().get(agent_id, {}).get("config", {}) if controller else {}
    return {"config": config, "status": component["status"], "protocol_version": PROTOCOL_VERSION}


@router.put("/{agent_id}/config")
async def update_agent_config(
    agent_id: str,
    data: AgentConfigUpdate,
    request: Request,
    approval_id: Optional[str] = Query(default=None),
):
    _get_component(request, agent_id)
    service = _service(request)
    config = {key: value for key, value in data.model_dump().items() if value is not None}
    return await _invoke(
        service,
        _principal(service),
        "update_config",
        {"agent_id": agent_id, "config": config},
        request.headers.get("Idempotency-Key"),
        approval_id,
    )
