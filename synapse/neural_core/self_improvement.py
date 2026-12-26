"""Controlled self-improvement of the experimental own neural core.

Self-improvement means: read the latest candidate's own weights, train a new
immutable candidate from those weights on verified experience under explicit
owner approval, record the weight delta and validation outcome, and leave every
parent/base/active weight untouched. There is no in-place weight editing,
activation, promotion, autonomous goal generation or hidden background loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.experience import ExperienceStore
from synapse.neural_core.growth import (
    CoreGrowthBlocked,
    CoreTrainConfig,
    load_candidate,
    train_core,
)
from synapse.neural_core.registry import CoreRegistry

PROTOCOL_VERSION = "1.0"


def _blocked_self_improvement(
    blockers: list[str],
    *,
    base_version: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "blocked",
        "blockers": blockers,
        "trained": False,
        "improved": False,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "changes_active_weights": False,
        "in_place_edit": False,
        "self_improvement": {
            "mode": "owner_approved_candidate_self_improvement",
            "base_version": base_version,
            "candidate_version": None,
            "improvement_status": "blocked",
            "improved": False,
            "activated": False,
            "promoted": False,
            "changes_active_weights": False,
            "in_place_edit": False,
            "blockers": list(blockers),
            "error": error,
            "protocol_version": PROTOCOL_VERSION,
        },
        "protocol_version": PROTOCOL_VERSION,
    }
    if error:
        payload["error"] = error
    return payload


def inspect_candidate_weights(
    registry: CoreRegistry,
    version_id: str | None = None,
    *,
    include_tensors: bool = True,
) -> dict[str, Any]:
    """Read-only view of one candidate's own weights (summary only)."""
    if version_id is None:
        latest = registry.latest_version()
        if latest is None:
            return {
                "available": False,
                "candidate": None,
                "version_id": None,
                "weight_summary": None,
                "weight_update": None,
                "activated": False,
                "promoted": False,
                "changes_base_weights": False,
                "access": "read_only_summary; no candidate exists; nothing was created",
                "protocol_version": PROTOCOL_VERSION,
            }
        version_id = str(latest.get("version_id") or "")
    if not version_id:
        raise CoreGrowthBlocked("core_candidate_not_found")
    manifest = registry.get_manifest(version_id)
    if manifest is None:
        raise CoreGrowthBlocked("core_candidate_not_found")
    model, config, manifest = load_candidate(registry, version_id)
    summary = model.own_weight_summary(include_tensors=include_tensors)
    return {
        "available": True,
        "candidate": {
            "version_id": version_id,
            "base_version": manifest.get("base_version"),
            "checkpoint_sha256": manifest.get("checkpoint_sha256"),
            "status": manifest.get("status", "candidate"),
            "activated": False,
            "promoted": False,
        },
        "version_id": version_id,
        "base_version": manifest.get("base_version"),
        "base_checkpoint_sha256": manifest.get("base_checkpoint_sha256"),
        "weight_summary": summary,
        "weight_update": manifest.get("weight_update"),
        "architecture": config.to_dict(),
        "checkpoint_sha256": manifest.get("checkpoint_sha256"),
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "access": "read_only_summary; raw weight values are not returned",
        "protocol_version": PROTOCOL_VERSION,
    }


def inspect_latest_weights(
    registry: CoreRegistry,
    *,
    include_tensors: bool = True,
) -> dict[str, Any]:
    return inspect_candidate_weights(registry, None, include_tensors=include_tensors)


def self_improve_core(
    workspace_root: str | Path,
    experience_store: ExperienceStore,
    *,
    owner_approved: bool = False,
    train_config: CoreTrainConfig | None = None,
    registry: CoreRegistry | None = None,
) -> dict[str, Any]:
    """Train one new candidate starting from the core's own latest weights.

    The parent candidate is never modified; a new versioned candidate is
    created only under explicit owner approval. No activation or promotion
    occurs, and only verified ExperienceStore data is used by ``train_core``.
    """
    if not owner_approved:
        raise CoreGrowthBlocked("owner_approval_required")
    core_registry = registry or CoreRegistry(workspace_root)
    latest = core_registry.latest_version()
    if latest is None:
        return _blocked_self_improvement(["core_candidate_not_found"])
    base_version = str(latest.get("version_id") or "")
    base_manifest = core_registry.get_manifest(base_version)
    if base_manifest is None:
        return _blocked_self_improvement(
            ["core_candidate_manifest_missing"], base_version=base_version
        )
    try:
        base_model, base_config, _ = load_candidate(core_registry, base_version)
    except CoreGrowthBlocked as exc:
        return _blocked_self_improvement(
            ["core_candidate_unloadable"],
            base_version=base_version,
            error=str(exc),
        )
    base_summary = base_model.own_weight_summary(include_tensors=False)
    result = train_core(
        workspace_root,
        experience_store,
        owner_approved=True,
        model_config=base_config,
        train_config=train_config or CoreTrainConfig(),
        registry=core_registry,
        resume=True,
        resume_required=True,
    )
    if result.get("status") != "completed":
        return {
            **result,
            "improved": False,
            "changes_active_weights": False,
            "in_place_edit": False,
            "self_improvement": {
                "mode": "owner_approved_candidate_self_improvement",
                "base_version": base_version,
                "candidate_version": None,
                "base_weight_sha256": base_summary.get("weight_sha256"),
                "base_parameter_count": base_summary.get("parameter_count"),
                "improvement_status": "blocked",
                "improved": False,
                "activated": False,
                "promoted": False,
                "changes_active_weights": False,
                "in_place_edit": False,
                "blockers": list(result.get("blockers") or []),
                "protocol_version": PROTOCOL_VERSION,
            },
        }
    candidate_version = str(result.get("version_id") or "")
    child_summary: dict[str, Any] | None = None
    if candidate_version:
        try:
            child_model, _, _ = load_candidate(core_registry, candidate_version)
            child_summary = child_model.own_weight_summary(include_tensors=False)
        except CoreGrowthBlocked:
            child_summary = None
    parent_after = core_registry.get_manifest(base_version)
    parent_unchanged = bool(
        parent_after is not None
        and parent_after.get("checkpoint_sha256") == base_manifest.get("checkpoint_sha256")
    )
    improved = bool(result.get("validation_loss_improved"))
    self_info = {
        "mode": "owner_approved_candidate_self_improvement",
        "base_version": base_version,
        "candidate_version": candidate_version,
        "base_weight_sha256": base_summary.get("weight_sha256"),
        "candidate_weight_sha256": (child_summary.get("weight_sha256") if child_summary else None),
        "base_parameter_count": base_summary.get("parameter_count"),
        "candidate_parameter_count": (
            child_summary.get("parameter_count") if child_summary else None
        ),
        "weight_update": result.get("weight_update"),
        "validation_before": result.get("validation_before"),
        "validation_after": result.get("validation_after"),
        "validation_loss_improved": improved,
        "improvement_status": "improved" if improved else "not_improved",
        "improved": improved,
        "parent_checkpoint_unchanged": parent_unchanged,
        "activated": False,
        "promoted": False,
        "changes_active_weights": False,
        "changes_base_weights": False,
        "in_place_edit": False,
        "note": (
            "new immutable candidate trained from the core's own latest weights; "
            "parent/base/active weights are untouched; owner approval required; "
            "no activation or promotion"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }
    return {
        **result,
        "improved": improved,
        "changes_active_weights": False,
        "in_place_edit": False,
        "self_improvement": self_info,
    }


__all__ = [
    "PROTOCOL_VERSION",
    "inspect_candidate_weights",
    "inspect_latest_weights",
    "self_improve_core",
]
