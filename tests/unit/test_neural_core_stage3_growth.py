"""Unit tests for the additive stage-3 growth/objective plumbing of the own core."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

torch = pytest.importorskip("torch")

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.growth import CoreGrowthBlocked, CoreTrainConfig, train_core
from synapse.neural_core.registry import CoreRegistry

pytestmark = pytest.mark.unit

_STAGE3 = CoreConfig(
    dim=16,
    layers=1,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
    rope=True,
    rope_theta=1_000.0,
    kv_heads=1,
    mtp_steps=1,
    qk_clip_tau=50.0,
    moe_shared_expert=True,
    moe_z_loss_weight=0.01,
)

_OLD_HISTORY_KEYS = {
    "step",
    "loss",
    "lm_loss",
    "value_loss",
    "world_loss",
    "moe_aux_loss",
}
_NEW_HISTORY_KEYS = {
    "preference_loss",
    "mtp_loss",
    "grpo_advantage_abs_mean",
    "attn_max_logit",
}
_NEW_MANIFEST_KEYS = {
    "optimizer",
    "objectives",
    "diagnostics",
    "scaling_law_report",
    "preference_metrics",
    "sae_metrics",
}
_OLD_MANIFEST_KEYS = {
    "checkpoint_format",
    "weight_update",
    "own_weight_access",
    "status",
    "activated",
    "promoted",
    "changes_base_weights",
    "base_checkpoint_sha256",
    "architecture",
    "train_config",
    "corpus",
    "step_history",
    "validation_before",
    "validation_after",
    "validation_loss_improved",
}


def _verified_records(count: int = 8) -> list[ExperienceRecord]:
    records: list[ExperienceRecord] = []
    for index in range(count):
        prompt = f"Explain feature {index}"
        answer = f"Feature {index} uses the single gate."
        records.append(
            ExperienceRecord(
                task_id=f"task-{index}",
                run_id=f"run-{index}",
                objective=prompt,
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={"training_text": f"User: {prompt}\nAssistant: {answer}"},
                provenance={"source": "http_task"},
                created_at=f"2026-12-25T01:0{index}:00+00:00",
            )
        )
    return records


def _rejected_records(count: int = 2) -> list[ExperienceRecord]:
    return [
        ExperienceRecord(
            task_id=f"rejected-{index}",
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
            created_at=f"2026-12-25T02:0{index}:00+00:00",
        )
        for index in range(count)
    ]


def _seed_store(tmp_path: Path, name: str = "workspace") -> tuple[Path, ExperienceStore]:
    workspace = tmp_path / name
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _verified_records(8) + _rejected_records(2):
        store.append(record)
    return workspace, store


def _train_config() -> CoreTrainConfig:
    return CoreTrainConfig(
        steps=3,
        batch_size=4,
        seed=7,
        validation_fraction=0.25,
        max_examples=16,
        max_value_examples=8,
        min_training_examples=2,
        min_validation_examples=1,
        optimizer="muonclip",
        preference_loss_weight=0.1,
        mtp_loss_weight=0.1,
        sae_diagnostic=True,
        sae_steps=2,
        sae_hidden=32,
    )


def test_train_core_stage3_manifest_objectives_and_diagnostics(tmp_path):
    workspace, store = _seed_store(tmp_path)
    try:
        result = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_STAGE3,
            train_config=_train_config(),
        )
        assert result["status"] == "completed", result
        manifest = result["manifest"]
        assert _NEW_MANIFEST_KEYS <= set(manifest)
        assert _OLD_MANIFEST_KEYS <= set(manifest)
        assert manifest["architecture"] == _STAGE3.to_dict()
        assert manifest["optimizer"]["name"] == "muonclip"
        assert manifest["optimizer"]["qk_clip_max_logit"] == _STAGE3.qk_clip_tau

        objectives = manifest["objectives"]
        assert objectives["total_loss_formula"] == (
            "model_loss + preference_weight*bradley_terry + mtp_weight*mtp_loss"
        )
        assert objectives["multi_token_prediction"]["steps"] == _STAGE3.mtp_steps
        assert objectives["moe_aux"]["includes_router_z_loss"] is True
        assert manifest["diagnostics"]["grpo_group_advantage"]["diagnostic_only"] is True
        assert manifest["diagnostics"]["qk_clip_tau"] == _STAGE3.qk_clip_tau

        scaling = manifest["scaling_law_report"]
        assert "empirical" in scaling["note"]
        assert scaling["count"] == 3
        assert len(scaling["observations"]) == 3
        assert all("loss" in item for item in scaling["observations"])

        sae_metrics = manifest["sae_metrics"]
        assert sae_metrics != {"enabled": False}
        assert sae_metrics["latent_dim"] == 32
        assert sae_metrics["num_entries"] > 0
        assert "top_activations" in sae_metrics
        assert result["sae_metrics"] == sae_metrics

        preference_metrics = manifest["preference_metrics"]
        assert isinstance(preference_metrics, dict)
        assert preference_metrics["pairs"] >= 0

        history = manifest["step_history"]
        assert len(history) == 3
        for entry in history:
            assert _OLD_HISTORY_KEYS <= set(entry)
            assert _NEW_HISTORY_KEYS <= set(entry)
            assert isinstance(entry["grpo_advantage_abs_mean"], (int, float))
            assert isinstance(entry["attn_max_logit"], (int, float))
            assert entry["mtp_loss"] is None or isinstance(entry["mtp_loss"], (int, float))
            assert entry["preference_loss"] is None or isinstance(
                entry["preference_loss"], (int, float)
            )

        assert manifest["status"] == "candidate"
        assert manifest["activated"] is False
        assert manifest["promoted"] is False
        assert manifest["changes_base_weights"] is False
        assert manifest["checkpoint_format"] == "int8_quantized_v1"
        assert manifest["weight_update"]["weights_changed"] is True
        assert manifest["own_weight_access"]["in_place_edit_of_parent_or_active_weights"] is False
        registry = CoreRegistry(workspace)
        checkpoint = registry.checkpoint_path(result["version_id"])
        assert checkpoint.is_file()
        assert manifest["checkpoint_sha256"] == hashlib.sha256(checkpoint.read_bytes()).hexdigest()
        assert registry.status()["activation_pointer"] is None
    finally:
        store.close()


def test_train_core_resume_keeps_parent_and_blocks_architecture_mismatch(tmp_path):
    workspace, store = _seed_store(tmp_path)
    try:
        config = _train_config()
        first = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_STAGE3,
            train_config=config,
        )
        assert first["status"] == "completed", first
        registry = CoreRegistry(workspace)
        parent_checkpoint = registry.checkpoint_path(first["version_id"])
        parent_bytes = parent_checkpoint.read_bytes()
        parent_manifest = registry.get_manifest(first["version_id"])
        assert parent_manifest is not None

        second = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_STAGE3,
            train_config=config,
        )
        assert second["status"] == "completed", second
        assert second["version_id"] != first["version_id"]
        assert second["base_version"] == first["version_id"]
        assert second["manifest"]["base_version"] == first["version_id"]
        assert second["manifest"]["base_checkpoint_sha256"] == parent_manifest["checkpoint_sha256"]
        assert parent_checkpoint.read_bytes() == parent_bytes
        assert len(registry.list_versions()) == 2

        different = CoreConfig(
            dim=16,
            layers=1,
            heads=2,
            max_seq_len=32,
            experts=2,
            expert_hidden=24,
            top_k=1,
            kv_heads=1,
            mtp_steps=1,
        )
        assert different != _STAGE3
        mismatch = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=different,
            train_config=config,
        )
        assert mismatch["status"] == "blocked"
        assert mismatch["blockers"] == ["checkpoint_architecture_mismatch"]
        assert len(registry.list_versions()) == 2
    finally:
        store.close()


def test_train_core_owner_gate_and_empty_corpus(tmp_path):
    workspace = tmp_path / "empty_workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    try:
        config = _train_config()
        with pytest.raises(CoreGrowthBlocked, match="owner_approval_required"):
            train_core(
                workspace,
                store,
                owner_approved=False,
                model_config=_STAGE3,
                train_config=config,
            )
        blocked = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_STAGE3,
            train_config=config,
        )
        assert blocked["status"] == "blocked"
        assert "not_enough_verified_training_examples" in blocked["blockers"]
        assert blocked["trained"] is False
        assert blocked["activated"] is False and blocked["promoted"] is False
        assert CoreRegistry(workspace).list_versions() == []
    finally:
        store.close()


def test_train_core_stage3_step_history_is_deterministic_across_workspaces(tmp_path):
    config = _train_config()
    histories: list[list[dict]] = []
    for name in ("left", "right"):
        workspace, store = _seed_store(tmp_path, name)
        try:
            # Model initialisation happens before growth.py reseeds from config.seed,
            # so hold the ambient torch RNG at the same point for both workspaces.
            torch.manual_seed(1234)
            result = train_core(
                workspace,
                store,
                owner_approved=True,
                model_config=_STAGE3,
                train_config=config,
            )
            assert result["status"] == "completed", result
            histories.append(result["manifest"]["step_history"])
        finally:
            store.close()
    assert len(histories) == 2
    assert histories[0] == histories[1]
