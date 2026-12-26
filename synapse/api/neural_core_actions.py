"""Gated owner-approved training action for the experimental own neural core.

Manifest ``neural_core/train`` requires ``model:train``, risk 4 and a consumed
owner approval plus idempotency. The handler only trains an isolated candidate
version from verified experience; it never activates or serves it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"


def _error(status: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "status": status,
        "error": message,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _neural_core_train(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    if request.approval is None:
        return _error(
            "denied",
            "own neural core training requires an owner approval reference",
        )
    try:
        from synapse.experience import ExperienceStore
        from synapse.neural_core.growth import CoreTrainConfig, train_core
    except ImportError:
        return _error(
            "unavailable",
            "torch training runtime is not installed; the core remains a toolless candidate",
        )
    params = dict(request.params)
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    try:
        steps = int(params.get("steps", 10))
        max_examples = int(params.get("max_examples", 512))
        if isinstance(params.get("steps"), bool) or isinstance(params.get("max_examples"), bool):
            raise ValueError("steps and max_examples must be integers")
        if not 1 <= steps <= 100:
            raise ValueError("steps must be between 1 and 100 for API training")
        if not 1 <= max_examples <= 2000:
            raise ValueError("max_examples must be between 1 and 2000")
        config = CoreTrainConfig(steps=steps, max_examples=max_examples)
        experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
        try:
            result = train_core(
                workspace,
                experience,
                owner_approved=True,
                train_config=config,
            )
        finally:
            experience.close()
    except (ValueError, TypeError, OSError) as exc:
        return _error("failed", str(exc))
    except Exception as exc:
        return _error("failed", str(exc))
    if result.get("status") != "completed":
        return {
            "success": False,
            "status": "failed",
            "error": "; ".join(result.get("blockers") or ["core training blocked"]),
            "result": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    return {
        "success": True,
        "result": result,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _neural_core_self_improve(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    if request.approval is None:
        return _error(
            "denied",
            "own neural core self-improvement requires an owner approval reference",
        )
    try:
        from synapse.experience import ExperienceStore
        from synapse.neural_core.growth import CoreTrainConfig
        from synapse.neural_core.self_improvement import self_improve_core
    except ImportError:
        return _error(
            "unavailable",
            "torch training runtime is not installed; the core remains a toolless candidate",
        )
    params = dict(request.params)
    workspace = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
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
            raise ValueError("steps must be between 1 and 50 for self-improvement")
        if not 1 <= max_examples <= 2000:
            raise ValueError("max_examples must be between 1 and 2000")
        if not 1e-6 <= learning_rate <= 1e-2:
            raise ValueError("learning_rate must be between 1e-6 and 1e-2")
        config = CoreTrainConfig(
            steps=steps,
            max_examples=max_examples,
            learning_rate=learning_rate,
        )
        experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
        try:
            result = self_improve_core(
                workspace,
                experience,
                owner_approved=True,
                train_config=config,
            )
        finally:
            experience.close()
    except (ValueError, TypeError, OSError) as exc:
        return _error("failed", str(exc))
    except Exception as exc:
        return _error("failed", str(exc))
    if result.get("status") != "completed":
        return {
            "success": False,
            "status": "failed",
            "error": "; ".join(result.get("blockers") or ["core self-improvement blocked"]),
            "result": result,
            "protocol_version": PROTOCOL_VERSION,
        }
    return {
        "success": True,
        "result": result,
        "protocol_version": PROTOCOL_VERSION,
    }


def register_neural_core_actions(service: Any) -> None:
    async def _bound_train(request: InvocationRequest) -> dict[str, Any]:
        return await _neural_core_train(request, service=service)

    async def _bound_self_improve(request: InvocationRequest) -> dict[str, Any]:
        return await _neural_core_self_improve(request, service=service)

    service.register(
        ActionManifest(
            action_type="neural_core",
            action_name="train",
            required_capabilities=("model:train",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            resource_scope="none",
            description=(
                "Train one isolated candidate version of the experimental own "
                "hybrid core from verified experience (never activates/promotes)."
            ),
        ),
        _bound_train,
    )
    service.register(
        ActionManifest(
            action_type="neural_core",
            action_name="self_improve",
            required_capabilities=("model:train",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            resource_scope="none",
            description=(
                "Improve the own core from its latest candidate weights into a "
                "new immutable candidate using verified experience; requires "
                "owner approval, never edits parent/base weights in place and "
                "never activates/promotes."
            ),
        ),
        _bound_self_improve,
    )


__all__ = ["PROTOCOL_VERSION", "register_neural_core_actions"]
