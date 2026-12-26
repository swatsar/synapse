"""Server-owned manifests and handlers for the comprehensive learning cycle.

These actions connect the existing verified ``ExperienceStore`` (user tasks
answered by external providers, by the local model and by grounded self-study)
to a durable learning ledger, curriculum snapshots, bounded local practice and
cognitive-memory reflection. They never train or activate weights and never
bypass the existing promotion gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.cognition import CognitiveMemoryStore
from synapse.core.invocation import ActionManifest, InvocationRequest
from synapse.experience import ExperienceStore
from synapse.growth.learning_cycle import LearningCycle, PROTOCOL_VERSION

__all__ = ["PROTOCOL_VERSION", "register_learning_cycle_actions"]


def _workspace(service: Any) -> Path:
    root = getattr(service, "workspace_root", Path.cwd())
    return Path(root).expanduser().resolve()


def _experience_store(workspace: Path) -> ExperienceStore:
    return ExperienceStore(workspace / ".synapse" / "experience.sqlite3")


def _learning_cycle(workspace: Path) -> LearningCycle:
    return LearningCycle(workspace)


def _autonomy(workspace: Path) -> Any:
    from synapse.growth import get_autonomy_loop, get_growth_network

    return get_autonomy_loop(workspace, growth_network=get_growth_network(workspace))


def _error(exc: BaseException) -> dict[str, Any]:
    return {
        "success": False,
        "status": "failed",
        "error": str(exc),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_sync(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    workspace = _workspace(service)
    experience = _experience_store(workspace)
    loop = _learning_cycle(workspace)
    try:
        summary = loop.sync(
            experience,
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "sync": summary,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (ValueError, TypeError, OSError) as exc:
        return _error(exc)
    finally:
        loop.close()
        experience.close()


async def _learning_curriculum(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    workspace = _workspace(service)
    experience = _experience_store(workspace)
    loop = _learning_cycle(workspace)
    try:
        max_items = params.get("max_items", 200)
        if isinstance(max_items, bool):
            raise ValueError("max_items must be an integer")
        curriculum = loop.build_curriculum(
            experience,
            max_items=int(max_items),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
        )
        return {
            "success": True,
            "curriculum": curriculum,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (ValueError, TypeError, OSError) as exc:
        return _error(exc)
    finally:
        loop.close()
        experience.close()


async def _learning_practice(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    workspace = _workspace(service)
    experience = _experience_store(workspace)
    loop = _learning_cycle(workspace)
    try:
        limit = params.get("limit", 3)
        max_new_tokens = params.get("max_new_tokens", 256)
        if isinstance(limit, bool) or isinstance(max_new_tokens, bool):
            raise ValueError("limit and max_new_tokens must be integers")
        report = await loop.practice_local(
            experience,
            limit=int(limit),
            max_new_tokens=int(max_new_tokens),
            source_origin=str(params.get("source_origin") or "external_teacher"),
            actor_kind="principal",
            actor_id=str(getattr(request.principal, "principal_id", "")),
            local_model=(str(params.get("local_model")) if params.get("local_model") else None),
        )
        return {
            "success": True,
            "practice_report": report,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (ValueError, TypeError, OSError) as exc:
        return _error(exc)
    finally:
        loop.close()
        experience.close()


async def _learning_cycle_action(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    workspace = _workspace(service)
    experience = _experience_store(workspace)
    loop = _learning_cycle(workspace)
    memory = CognitiveMemoryStore(workspace / ".synapse" / "cognition.sqlite3")
    try:
        max_items = params.get("max_items", 200)
        if isinstance(max_items, bool):
            raise ValueError("max_items must be an integer")
        tenant_id = str(getattr(request.principal, "tenant_id", "local") or "local")
        principal_id = str(getattr(request.principal, "principal_id", "") or "")
        cycle = loop.run_cycle(
            experience,
            autonomy=_autonomy(workspace),
            memory_store=memory,
            max_items=int(max_items),
            tenant_id=tenant_id,
            actor_kind="principal",
            actor_id=principal_id,
        )
        return {
            "success": True,
            "cycle": cycle,
            "protocol_version": PROTOCOL_VERSION,
        }
    except (ValueError, TypeError, OSError) as exc:
        return _error(exc)
    finally:
        memory.close()
        loop.close()
        experience.close()


def register_learning_cycle_actions(service: Any) -> None:
    handlers = {
        "learning_sync": _learning_sync,
        "learning_curriculum": _learning_curriculum,
        "learning_practice": _learning_practice,
        "learning_cycle": _learning_cycle_action,
    }
    manifests = (
        (
            "learning_sync",
            ("memory:write",),
            "Sync verified task experience (external teachers, local model, "
            "grounded self-study) into the learning ledger.",
        ),
        (
            "learning_curriculum",
            ("memory:write",),
            "Build a deterministic curriculum snapshot from verified experience.",
        ),
        (
            "learning_practice",
            ("llm:route", "memory:write"),
            "Let the local model practise unpractised verified examples "
            "(diagnostics only; never auto-training).",
        ),
        (
            "learning_cycle",
            ("memory:write", "cognition:write"),
            "Run a learning-cycle reflection: sync, curriculum, readiness and "
            "cognitive-memory summary (no training/activation).",
        ),
    )
    for action_name, capabilities, description in manifests:
        handler = handlers[action_name]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="growth",
                action_name=action_name,
                required_capabilities=capabilities,
                risk_level=2,
                requires_approval=False,
                idempotency_required=False,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )
