"""Explicit owner-approved self-development loop for the experimental own core.

The loop introspects the core's own weights, trains/self-improves a new candidate
from verified experience, creates and manages declarative core agent profiles,
replicates an agent profile and the new candidate weights, and reports the whole
outcome. It is invoked only through a gated InvocationService action; there is no
hidden background loop, activation, promotion or in-place/active-weight edit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.cognition.models import CognitionScope
from synapse.experience import ExperienceStore
from synapse.neural_core.agents import CoreAgentStore
from synapse.neural_core.growth import (
    CoreGrowthBlocked,
    CoreTrainConfig,
    train_core,
)
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.replication import replicate_core_candidate
from synapse.neural_core.self_improvement import (
    inspect_candidate_weights,
    inspect_latest_weights,
    self_improve_core,
)

PROTOCOL_VERSION = "1.0"


def core_scope(workspace_root: str | Path) -> CognitionScope:
    workspace = Path(workspace_root).expanduser().resolve()
    return CognitionScope(
        tenant_id="local",
        workspace_id=str(workspace),
        user_id="core-self-development",
    )


def agent_store_path(workspace_root: str | Path) -> Path:
    return (
        Path(workspace_root).expanduser().resolve() / ".synapse" / "neural_core" / "agents.sqlite3"
    )


def _blocked_self_development(
    blockers: list[str],
    *,
    before: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": "blocked",
        "blockers": blockers,
        "trained": False,
        "self_developed": False,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "changes_active_weights": False,
        "self_development": {
            "mode": "owner_approved_core_self_development",
            "status": "blocked",
            "blockers": list(blockers),
            "weight_summary_before": before.get("weight_summary") if before else None,
            "activated": False,
            "promoted": False,
            "changes_active_weights": False,
            "in_place_edit": False,
            "protocol_version": PROTOCOL_VERSION,
        },
        "protocol_version": PROTOCOL_VERSION,
    }


def self_develop_core(
    workspace_root: str | Path,
    experience_store: ExperienceStore,
    *,
    owner_approved: bool = False,
    scope: CognitionScope | None = None,
    registry: CoreRegistry | None = None,
    agent_store: CoreAgentStore | None = None,
    train_config: CoreTrainConfig | None = None,
    model_config: Any = None,
    agent_name: str = "core_self_developer",
    replicate: bool = True,
) -> dict[str, Any]:
    """Run one bounded self-development cycle from the core's current state."""
    if not owner_approved:
        raise CoreGrowthBlocked("owner_approval_required")
    workspace = Path(workspace_root).expanduser().resolve()
    core_registry = registry or CoreRegistry(workspace)
    own_store = agent_store is None
    agents = agent_store or CoreAgentStore(agent_store_path(workspace))
    scoped = scope or core_scope(workspace)
    config = train_config or CoreTrainConfig()
    try:
        before = inspect_latest_weights(core_registry, include_tensors=False)
        had_candidate = bool(before.get("available"))
        if had_candidate:
            result = self_improve_core(
                workspace,
                experience_store,
                owner_approved=True,
                train_config=config,
                registry=core_registry,
            )
        else:
            result = train_core(
                workspace,
                experience_store,
                owner_approved=True,
                model_config=model_config,
                train_config=config,
                registry=core_registry,
            )
        if result.get("status") != "completed":
            return _blocked_self_development(
                list(result.get("blockers") or ["core_self_development_blocked"]),
                before=before,
            )
        candidate_version = str(result.get("version_id") or "")
        base_version = result.get("base_version")
        after = inspect_candidate_weights(
            core_registry,
            candidate_version,
            include_tensors=False,
        )
        base_manifest = core_registry.get_manifest(str(base_version)) if base_version else None
        parent_unchanged = bool(
            base_manifest
            and base_manifest.get("checkpoint_sha256") == result.get("base_checkpoint_sha256")
        )

        existing, _ = agents.list_agents(
            scoped,
            status="active",
            limit=50,
        )
        developer = next(
            (item for item in existing if item["role"] == "self_development"),
            None,
        )
        profile_created = False
        profile_managed = False
        if developer is None:
            profile = agents.create_agent(
                scoped,
                name=agent_name,
                role="self_development",
                description="Declarative profile for the own-core self-development loop",
                allowed_capabilities=("model:train", "cognition:write"),
                config={"candidate_version": candidate_version},
                metadata={"provenance": "core_self_development"},
                created_by_kind="core",
                created_by_id=candidate_version,
            )
            profile_created = True
        else:
            profile = agents.manage_agent(
                scoped,
                developer["agent_id"],
                "enable",
                note="self-development cycle",
                actor_kind="core",
                actor_id=candidate_version,
            )
            profile_managed = True
        replica = agents.replicate_agent(
            scoped,
            profile["agent_id"],
            note="self-development agent replication",
            actor_kind="core",
            actor_id=candidate_version,
        )
        profiles, profile_total = agents.list_agents(scoped, limit=50)

        replicated = None
        if replicate:
            replicated = replicate_core_candidate(
                core_registry,
                candidate_version,
                owner_approved=True,
                note="self-development candidate replication",
            )
        improved = bool(result.get("validation_loss_improved"))
        details = {
            "mode": "owner_approved_core_self_development",
            "status": "completed",
            "owner_approved": True,
            "base_version": base_version,
            "candidate_version": candidate_version,
            "replicated_version": replicated["version_id"] if replicated else None,
            "had_previous_candidate": had_candidate,
            "weight_summary_before": before.get("weight_summary"),
            "weight_summary_after": after.get("weight_summary"),
            "weight_update": result.get("weight_update"),
            "validation_before": result.get("validation_before"),
            "validation_after": result.get("validation_after"),
            "validation_loss_improved": improved,
            "improvement_status": "improved" if improved else "not_improved",
            "parent_checkpoint_unchanged": parent_unchanged,
            "agent_profile_id": profile["agent_id"],
            "agent_profile_created": profile_created,
            "agent_profile_managed": profile_managed,
            "agent_profile_replicated": True,
            "agent_replica_id": replica["agent_id"],
            "agent_replica_generation": replica["generation"],
            "agent_profiles": profiles,
            "agent_profiles_total": profile_total,
            "agent_replication": {
                "replicated_from": profile["agent_id"],
                "agent_id": replica["agent_id"],
                "generation": replica["generation"],
            },
            "core_replication": replicated,
            "activated": False,
            "promoted": False,
            "changes_base_weights": False,
            "changes_active_weights": False,
            "in_place_edit": False,
            "note": (
                "explicit owner-approved self-development: own weights inspected, "
                "new candidate trained from verified experience, declarative agents "
                "created/managed/replicated and candidate weights exactly replicated; "
                "no activation, promotion, process spawn or in-place/active-weight edit"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }
        return {
            **result,
            "self_developed": True,
            "self_development": details,
            "replicated_version": replicated["version_id"] if replicated else None,
            "agent_profile_id": profile["agent_id"],
            "agent_replica_id": replica["agent_id"],
            "activated": False,
            "promoted": False,
            "changes_active_weights": False,
            "in_place_edit": False,
        }
    finally:
        if own_store:
            agents.close()


__all__ = [
    "PROTOCOL_VERSION",
    "agent_store_path",
    "core_scope",
    "self_develop_core",
]
