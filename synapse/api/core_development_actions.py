"""Gated manifests for core self-development, agent profiles and replication.

All mutating routes for declarative core agents, candidate self-replication and
the owner-approved self-development cycle go through InvocationService. The
handlers coordinate durable state only; they never spawn processes, grant
capabilities or activate a model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.api.core_development_scope import development_scope
from synapse.cognition import CognitionError
from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.neural_core.development import agent_store_path, self_develop_core
from synapse.neural_core.agents import CoreAgentStore
from synapse.neural_core.growth import CoreTrainConfig
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.replication import replicate_core_candidate

PROTOCOL_VERSION = "1.0"


def _error(status: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "status": status,
        "error": message,
        "protocol_version": PROTOCOL_VERSION,
    }


def _workspace(service: Any) -> Path:
    return Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()


def _store(service: Any) -> CoreAgentStore:
    return CoreAgentStore(agent_store_path(_workspace(service)))


async def _core_agent_create(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = _store(service)
    try:
        agent = store.create_agent(
            development_scope(request, service),
            name=str(params.get("name") or ""),
            role=str(params.get("role") or ""),
            description=str(params.get("description") or ""),
            allowed_capabilities=params.get("allowed_capabilities"),
            config=params.get("config") or {},
            metadata=params.get("metadata") or {},
            created_by_kind="principal",
            created_by_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {"success": True, "agent": agent, "protocol_version": PROTOCOL_VERSION}
    except (CognitionError, ValueError, TypeError, OSError) as exc:
        return _error("failed", str(exc))
    finally:
        store.close()


async def _core_agent_manage(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = _store(service)
    try:
        agent = store.manage_agent(
            development_scope(request, service),
            str(params.get("agent_id") or ""),
            str(params.get("action") or ""),
            note=str(params.get("note") or ""),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {"success": True, "agent": agent, "protocol_version": PROTOCOL_VERSION}
    except (CognitionError, ValueError, TypeError, OSError) as exc:
        return _error("failed", str(exc))
    finally:
        store.close()


async def _core_agent_replicate(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    store = _store(service)
    try:
        agent = store.replicate_agent(
            development_scope(request, service),
            str(params.get("agent_id") or ""),
            name=params.get("name"),
            note=str(params.get("note") or ""),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {"success": True, "agent": agent, "protocol_version": PROTOCOL_VERSION}
    except (CognitionError, ValueError, TypeError, OSError) as exc:
        return _error("failed", str(exc))
    finally:
        store.close()


async def _neural_core_replicate(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    if request.approval is None:
        return _error("denied", "own core replication requires an owner approval reference")
    params = dict(request.params)
    registry = CoreRegistry(_workspace(service))
    try:
        result = replicate_core_candidate(
            registry,
            params.get("version_id"),
            owner_approved=True,
            note=str(params.get("note") or "explicit core candidate replication"),
        )
        return {
            "success": True,
            "result": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        return _error("failed", str(exc))


async def _neural_core_self_develop(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    if request.approval is None:
        return _error("denied", "own core self-development requires an owner approval reference")
    params = dict(request.params)
    workspace = _workspace(service)
    try:
        raw_steps = params.get("steps", 5)
        raw_examples = params.get("max_examples", 512)
        raw_lr = params.get("learning_rate", 3e-4)
        if isinstance(raw_steps, bool) or isinstance(raw_examples, bool):
            raise ValueError("steps and max_examples must be integers")
        steps = int(raw_steps)
        max_examples = int(raw_examples)
        if isinstance(raw_lr, bool) or not isinstance(raw_lr, (int, float)):
            raise ValueError("learning_rate must be a number")
        learning_rate = float(raw_lr)
        if not 1 <= steps <= 50:
            raise ValueError("steps must be between 1 and 50")
        if not 1 <= max_examples <= 2000:
            raise ValueError("max_examples must be between 1 and 2000")
        if not 1e-6 <= learning_rate <= 1e-2:
            raise ValueError("learning_rate must be between 1e-6 and 1e-2")
        config = CoreTrainConfig(
            steps=steps,
            max_examples=max_examples,
            learning_rate=learning_rate,
        )
        from synapse.experience import ExperienceStore

        experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
        try:
            result = self_develop_core(
                workspace,
                experience,
                owner_approved=True,
                scope=development_scope(request, service),
                train_config=config,
            )
        finally:
            experience.close()
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        return _error("failed", str(exc))
    if result.get("status") != "completed":
        return {
            "success": False,
            "status": "failed",
            "error": "; ".join(result.get("blockers") or ["core self-development blocked"]),
            "result": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    return {
        "success": True,
        "result": result,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_core_development_actions(service: Any) -> None:
    async def _bound_create(request: InvocationRequest) -> dict[str, Any]:
        return await _core_agent_create(request, service=service)

    async def _bound_manage(request: InvocationRequest) -> dict[str, Any]:
        return await _core_agent_manage(request, service=service)

    async def _bound_agent_replicate(request: InvocationRequest) -> dict[str, Any]:
        return await _core_agent_replicate(request, service=service)

    async def _bound_core_replicate(request: InvocationRequest) -> dict[str, Any]:
        return await _neural_core_replicate(request, service=service)

    async def _bound_self_develop(request: InvocationRequest) -> dict[str, Any]:
        return await _neural_core_self_develop(request, service=service)

    manifests = (
        (
            "core_agent",
            "create",
            _bound_create,
            "agent:lifecycle",
            2,
            False,
            False,
            "Create a declarative core-managed agent profile (no process spawn).",
        ),
        (
            "core_agent",
            "manage",
            _bound_manage,
            "agent:lifecycle",
            2,
            False,
            False,
            "Enable, disable or archive a declarative core agent profile.",
        ),
        (
            "core_agent",
            "replicate",
            _bound_agent_replicate,
            "agent:lifecycle",
            2,
            False,
            False,
            "Create a declarative replica of a core agent profile.",
        ),
        (
            "neural_core",
            "replicate",
            _bound_core_replicate,
            "replication:export",
            3,
            True,
            True,
            "Replicate an own-core candidate's weights into a new immutable candidate.",
        ),
        (
            "neural_core",
            "self_develop",
            _bound_self_develop,
            "model:train",
            4,
            True,
            True,
            (
                "Owner-approved self-development of the own core: weight introspection, "
                "candidate training, agent profile management and controlled replication."
            ),
        ),
    )
    for (
        action_type,
        action_name,
        handler,
        capability,
        risk,
        approval,
        idempotency,
        description,
    ) in manifests:
        service.register(
            ActionManifest(
                action_type=action_type,
                action_name=action_name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=idempotency,
                resource_scope="none",
                description=description,
            ),
            handler,
        )


__all__ = ["PROTOCOL_VERSION", "register_core_development_actions"]
