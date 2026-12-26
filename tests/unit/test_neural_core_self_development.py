"""Unit tests for controlled own-core replication and self-development."""

from __future__ import annotations

import hashlib

import pytest

torch = pytest.importorskip("torch")

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.agents import CoreAgentStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.development import (
    agent_store_path,
    core_scope,
    self_develop_core,
)
from synapse.neural_core.growth import CoreGrowthBlocked, CoreTrainConfig, train_core
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.replication import replicate_core_candidate

pytestmark = pytest.mark.unit

_TINY = CoreConfig(
    dim=16,
    layers=2,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
)


def _seed(store: ExperienceStore, count: int = 8) -> None:
    for index in range(count):
        store.append(
            ExperienceRecord(
                task_id=f"dev-task-{index}",
                objective=f"Explain feature {index}",
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={
                    "training_text": (
                        f"User: Explain feature {index}\n"
                        f"Assistant: Feature {index} uses the single gate."
                    )
                },
                provenance={"source": "http_task"},
                created_at=f"2026-12-25T03:0{index}:00+00:00",
            )
        )


def _train_config(steps: int = 2) -> CoreTrainConfig:
    return CoreTrainConfig(
        steps=steps,
        batch_size=2,
        learning_rate=5e-3,
        seed=7,
        validation_fraction=0.25,
        max_examples=16,
        max_value_examples=8,
        min_training_examples=2,
        min_validation_examples=1,
    )


def _seed_candidate(workspace, store):
    return train_core(
        workspace,
        store,
        owner_approved=True,
        model_config=_TINY,
        train_config=_train_config(),
    )


def test_replicate_core_candidate_is_exact_owner_approved_and_parent_unchanged(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    registry = CoreRegistry(workspace)
    try:
        with pytest.raises(CoreGrowthBlocked, match="owner_approval_required"):
            replicate_core_candidate(registry, owner_approved=False)
        with pytest.raises(CoreGrowthBlocked, match="core_candidate_not_found"):
            replicate_core_candidate(registry, owner_approved=True)
        first = _seed_candidate(workspace, store)
        assert first["status"] == "completed", first
        first_id = first["version_id"]
        checkpoint = registry.checkpoint_path(first_id)
        parent_hash = hashlib.sha256(checkpoint.read_bytes()).hexdigest()
        replicated = replicate_core_candidate(
            registry,
            first_id,
            owner_approved=True,
            note="explicit replication",
        )
        assert replicated["status"] == "replicated"
        assert replicated["exact_copy"] is True
        assert replicated["replicated_from"] == first_id
        assert replicated["checkpoint_sha256"] == parent_hash
        assert replicated["activated"] is False
        assert replicated["promoted"] is False
        assert hashlib.sha256(checkpoint.read_bytes()).hexdigest() == parent_hash
        assert (
            hashlib.sha256(
                registry.checkpoint_path(replicated["version_id"]).read_bytes()
            ).hexdigest()
            == parent_hash
        )
        manifest = registry.get_manifest(replicated["version_id"])
        assert manifest["replication"]["replicated_from"] == first_id
        assert manifest["replication"]["exact_copy"] is True
        assert manifest["weight_update"]["weights_changed"] is False
        assert manifest["activated"] is False
        assert manifest["promoted"] is False
        assert len(registry.list_versions()) == 2
        assert registry.status()["activation_pointer"] is None
    finally:
        store.close()


def test_self_develop_core_covers_self_improvement_agents_and_replication(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    registry = CoreRegistry(workspace)
    try:
        with pytest.raises(CoreGrowthBlocked, match="owner_approval_required"):
            self_develop_core(
                workspace,
                store,
                owner_approved=False,
                train_config=_train_config(),
                model_config=_TINY,
            )
        first = self_develop_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(),
            model_config=_TINY,
        )
        assert first["status"] == "completed", first
        assert first["self_developed"] is True
        assert first["activated"] is False and first["promoted"] is False
        candidate = first["version_id"]
        replica_version = first["replicated_version"]
        assert replica_version and replica_version != candidate
        details = first["self_development"]
        assert details["mode"] == "owner_approved_core_self_development"
        assert details["status"] == "completed"
        assert details["owner_approved"] is True
        assert details["had_previous_candidate"] is False
        assert details["base_version"] is None
        assert details["candidate_version"] == candidate
        assert details["replicated_version"] == replica_version
        assert details["weight_update"]["weights_changed"] is True
        assert details["weight_summary_before"] is None
        assert details["weight_summary_after"]["parameter_count"] > 0
        assert details["agent_profile_created"] is True
        assert details["agent_profile_replicated"] is True
        assert details["agent_profiles_total"] == 2
        assert details["agent_replica_generation"] == 1
        assert details["core_replication"]["exact_copy"] is True
        assert details["activated"] is False and details["promoted"] is False
        assert details["changes_active_weights"] is False
        assert details["in_place_edit"] is False
        assert len(registry.list_versions()) == 2
        assert registry.get_manifest(replica_version)["replication"]["replicated_from"] == candidate
        agents = CoreAgentStore(agent_store_path(workspace))
        try:
            profiles, total = agents.list_agents(core_scope(workspace))
            assert total == 2
            assert any(item["replicated_from"] == details["agent_profile_id"] for item in profiles)
        finally:
            agents.close()

        second = self_develop_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(steps=3),
            model_config=_TINY,
        )
        assert second["status"] == "completed", second
        details2 = second["self_development"]
        assert details2["had_previous_candidate"] is True
        assert details2["base_version"] == replica_version
        assert details2["candidate_version"] != replica_version
        assert details2["agent_profile_created"] is False
        assert details2["agent_profile_managed"] is True
        assert details2["agent_profiles_total"] == 3
        assert details2["weight_update"]["weights_changed"] is True
        assert details2["parent_checkpoint_unchanged"] is True
        assert details2["activated"] is False
        assert details2["promoted"] is False
        assert len(registry.list_versions()) == 4
    finally:
        store.close()


def test_self_develop_core_blocks_without_verified_experience(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    try:
        blocked = self_develop_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(),
            model_config=_TINY,
        )
        assert blocked["status"] == "blocked"
        assert "not_enough_verified_training_examples" in blocked["blockers"]
        assert blocked["self_development"]["status"] == "blocked"
        assert blocked["activated"] is False
        assert not agent_store_path(workspace).exists()
        assert CoreRegistry(workspace).list_versions() == []
    finally:
        store.close()
