"""Unit tests for own-weight introspection and controlled self-improvement."""

from __future__ import annotations

import hashlib

import pytest

torch = pytest.importorskip("torch")

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.growth import (
    CoreGrowthBlocked,
    CoreTrainConfig,
    load_candidate,
    train_core,
)
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.self_improvement import (
    inspect_candidate_weights,
    inspect_latest_weights,
    self_improve_core,
)
from synapse.neural_core.weights import (
    compute_weight_delta,
    state_dict_sha256,
    summarize_state_dict,
)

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


def _seed(store: ExperienceStore) -> None:
    for index in range(8):
        prompt = f"Explain feature {index}"
        answer = f"Feature {index} uses the single gate."
        store.append(
            ExperienceRecord(
                task_id=f"self-task-{index}",
                run_id=f"self-run-{index}",
                objective=prompt,
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={"training_text": f"User: {prompt}\nAssistant: {answer}"},
                provenance={"source": "http_task"},
                created_at=f"2026-12-25T02:0{index}:00+00:00",
            )
        )
    for index in range(2):
        store.append(
            ExperienceRecord(
                task_id=f"self-rejected-{index}",
                objective=f"Wrong answer {index}",
                provider="local_transformers",
                model="local/qwen",
                execution_success=True,
                verifier_passed=False,
                verifier_status="failed",
                eligibility="ineligible",
                feedback={
                    "candidate_training_text": (
                        f"User: Wrong answer {index}\nAssistant: Incorrect {index}."
                    ),
                    "human_feedback": {"passed": False},
                },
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


def test_own_weight_access_is_detached_read_only_and_delta_audited():
    model = SynapseHybridCore(_TINY)
    snapshot = model.own_weight_snapshot()
    summary = model.own_weight_summary()
    assert summary["parameter_count"] == model.parameter_count()
    assert summary["tensor_count"] == len(snapshot)
    assert summary["raw_values_exposed"] is False
    assert summary["weight_sha256"] == state_dict_sha256(snapshot)
    assert len(summary["weight_sha256"]) == 64
    names = {item["name"] for item in summary["tensors"]}
    assert "token_embedding.weight" in names
    assert all("data" not in item for item in summary["tensors"])
    assert "tensors" not in summarize_state_dict(snapshot, include_tensors=False)

    key = "token_embedding.weight"
    original = snapshot[key].clone()
    snapshot[key].add_(5.0)
    assert torch.equal(model.own_weight_snapshot()[key], original)
    changed = model.own_weight_snapshot()
    changed[key] = changed[key] + 1.0
    delta = compute_weight_delta(model.own_weight_snapshot(), changed)
    assert delta["weights_changed"] is True
    assert delta["changed_tensors"] == 1
    assert delta["unchanged_tensors"] == summary["tensor_count"] - 1
    assert delta["relative_l2_delta"] > 0.0
    assert delta["max_abs_delta"] > 0.0
    assert delta["parent_weight_sha256"] != delta["child_weight_sha256"]
    assert delta["in_place"] is False
    with pytest.raises(ValueError, match="keys mismatch"):
        compute_weight_delta({"a": torch.zeros(1)}, {"b": torch.zeros(1)})
    with pytest.raises(ValueError, match="shape mismatch"):
        compute_weight_delta({"a": torch.zeros(1)}, {"a": torch.zeros(2)})


def test_inspect_weights_is_read_only_and_checks_candidate_integrity(tmp_path):
    workspace = tmp_path / "workspace"
    registry = CoreRegistry(workspace)
    empty = inspect_latest_weights(registry)
    assert empty["available"] is False
    assert empty["weight_summary"] is None
    assert empty["activated"] is False
    assert not (workspace / ".synapse" / "neural_core").exists()
    with pytest.raises(CoreGrowthBlocked, match="core_candidate_not_found"):
        inspect_candidate_weights(registry, "core_missing")

    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    try:
        trained = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=_train_config(),
            registry=registry,
        )
        assert trained["status"] == "completed", trained
        version_id = trained["version_id"]
        inspected = inspect_latest_weights(registry)
        assert inspected["available"] is True
        assert inspected["version_id"] == version_id
        assert inspected["activated"] is False
        assert inspected["promoted"] is False
        assert inspected["changes_base_weights"] is False
        assert inspected["weight_summary"]["parameter_count"] == trained["parameter_count"]
        assert len(inspected["weight_summary"]["weight_sha256"]) == 64
        assert inspected["weight_update"]["weights_changed"] is True
        assert "read_only" in inspected["access"]
        compact = inspect_candidate_weights(registry, version_id, include_tensors=False)
        assert "tensors" not in compact["weight_summary"]
        assert (
            compact["weight_summary"]["weight_sha256"]
            == inspected["weight_summary"]["weight_sha256"]
        )
        checkpoint = registry.checkpoint_path(version_id)
        checkpoint.write_bytes(b"tampered")
        with pytest.raises(CoreGrowthBlocked, match="core_checkpoint_hash_mismatch"):
            inspect_candidate_weights(registry, version_id)
    finally:
        store.close()


def test_self_improve_requires_existing_candidate_approval_and_new_version(tmp_path):
    workspace = tmp_path / "workspace"
    registry = CoreRegistry(workspace)
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    try:
        with pytest.raises(CoreGrowthBlocked, match="owner_approval_required"):
            self_improve_core(
                workspace,
                store,
                owner_approved=False,
                train_config=_train_config(),
                registry=registry,
            )
        assert registry.list_versions() == []
        no_candidate = self_improve_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(),
            registry=registry,
        )
        assert no_candidate["status"] == "blocked"
        assert no_candidate["blockers"] == ["core_candidate_not_found"]
        assert no_candidate["improved"] is False
        assert no_candidate["activated"] is False
        assert no_candidate["self_improvement"]["improvement_status"] == "blocked"
        assert registry.list_versions() == []

        first = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=_train_config(),
            registry=registry,
        )
        assert first["status"] == "completed", first
        first_id = first["version_id"]
        first_manifest = registry.get_manifest(first_id)
        assert first_manifest is not None
        first_checkpoint = registry.checkpoint_path(first_id)
        first_hash = hashlib.sha256(first_checkpoint.read_bytes()).hexdigest()
        assert first_hash == first_manifest["checkpoint_sha256"]

        improved = self_improve_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(steps=3),
            registry=registry,
        )
        assert improved["status"] == "completed", improved
        second_id = improved["version_id"]
        assert second_id != first_id
        assert improved["base_version"] == first_id
        assert improved["base_checkpoint_sha256"] == first_manifest["checkpoint_sha256"]
        assert improved["changes_active_weights"] is False
        assert improved["in_place_edit"] is False
        update = improved["weight_update"]
        assert update["weights_changed"] is True
        assert update["changed_tensors"] > 0
        assert update["relative_l2_delta"] > 0.0
        assert update["parent_weight_sha256"] != update["child_weight_sha256"]
        assert update["in_place"] is False
        details = improved["self_improvement"]
        assert details["base_version"] == first_id
        assert details["candidate_version"] == second_id
        assert details["parent_checkpoint_unchanged"] is True
        assert details["improved"] is improved["validation_loss_improved"]
        assert details["improvement_status"] in {"improved", "not_improved"}
        assert details["activated"] is False
        assert details["promoted"] is False
        assert details["changes_active_weights"] is False
        assert details["in_place_edit"] is False
        assert details["base_weight_sha256"] != details["candidate_weight_sha256"]

        second_manifest = registry.get_manifest(second_id)
        assert second_manifest is not None
        assert second_manifest["base_version"] == first_id
        assert second_manifest["base_checkpoint_sha256"] == first_manifest["checkpoint_sha256"]
        assert second_manifest["weight_update"]["weights_changed"] is True
        assert (
            second_manifest["own_weight_access"]["in_place_edit_of_parent_or_active_weights"]
            is False
        )
        assert second_manifest["activated"] is False
        assert second_manifest["promoted"] is False

        assert hashlib.sha256(first_checkpoint.read_bytes()).hexdigest() == first_hash
        parent_model, _, parent_manifest = load_candidate(registry, first_id)
        assert parent_manifest["version_id"] == first_id
        assert parent_manifest["base_version"] is None
        assert parent_model.parameter_count() == first["parameter_count"]
        versions = registry.list_versions()
        assert len(versions) == 2
        assert versions[0]["version_id"] == second_id
        assert registry.status()["activated"] is False
        assert registry.status()["activation_pointer"] is None
        latest = inspect_latest_weights(registry)
        assert latest["version_id"] == second_id
        assert latest["base_version"] == first_id
        assert latest["activated"] is False
    finally:
        store.close()


def test_self_improve_fails_closed_if_latest_candidate_is_unloadable(tmp_path):
    workspace = tmp_path / "workspace"
    registry = CoreRegistry(workspace)
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    try:
        first = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=_train_config(),
            registry=registry,
        )
        assert first["status"] == "completed", first
        first_id = first["version_id"]
        registry.checkpoint_path(first_id).write_bytes(b"corrupted")
        blocked = self_improve_core(
            workspace,
            store,
            owner_approved=True,
            train_config=_train_config(),
            registry=registry,
        )
        assert blocked["status"] == "blocked"
        assert blocked["blockers"] == ["core_candidate_unloadable"]
        assert blocked["activated"] is False
        assert blocked["self_improvement"]["base_version"] == first_id
        assert registry.list_versions() and len(registry.list_versions()) == 1
    finally:
        store.close()
