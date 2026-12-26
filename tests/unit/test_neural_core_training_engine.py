"""Unit tests for the bounded Training Engine slice (accumulation/checkpointing/stability)."""

from __future__ import annotations

import hashlib

import pytest

torch = pytest.importorskip("torch")

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.growth import CoreTrainConfig, train_core
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.registry import CoreRegistry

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
        store.append(
            ExperienceRecord(
                task_id=f"engine-v-{index}",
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
                created_at=f"2026-12-25T05:0{index}:00+00:00",
            )
        )
    for index in range(2):
        store.append(
            ExperienceRecord(
                task_id=f"engine-r-{index}",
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


def _config(**overrides) -> CoreTrainConfig:
    defaults = dict(
        steps=2,
        batch_size=4,
        learning_rate=5e-3,
        seed=7,
        validation_fraction=0.25,
        max_examples=16,
        max_value_examples=8,
        min_training_examples=2,
        min_validation_examples=1,
    )
    defaults.update(overrides)
    return CoreTrainConfig(**defaults)


def _run(tmp_path, *, name: str, config: CoreTrainConfig):
    workspace = tmp_path / name
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    _seed(store)
    try:
        return train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=config,
        )
    finally:
        store.close()


def test_training_engine_config_validation():
    with pytest.raises(ValueError, match="gradient_accumulation_steps"):
        CoreTrainConfig(gradient_accumulation_steps=0)
    with pytest.raises(ValueError, match="gradient_accumulation_steps"):
        CoreTrainConfig(gradient_accumulation_steps=65)
    with pytest.raises(ValueError, match="gradient_accumulation_steps"):
        CoreTrainConfig(gradient_accumulation_steps=True)
    with pytest.raises(ValueError, match="gradient_checkpointing"):
        CoreTrainConfig(gradient_checkpointing=1)
    with pytest.raises(ValueError, match="stability_checks"):
        CoreTrainConfig(stability_checks="yes")
    assert _config(gradient_accumulation_steps=2).to_dict()["gradient_accumulation_steps"] == 2


def test_train_core_gradient_accumulation_checkpointing_and_stability(tmp_path):
    result = _run(
        tmp_path,
        name="engine-a",
        config=_config(
            gradient_accumulation_steps=2,
            gradient_checkpointing=True,
            stability_checks=True,
        ),
    )
    assert result["status"] == "completed", result
    manifest = result["manifest"]
    engine = manifest["training_engine"]
    assert engine["gradient_accumulation_steps"] == 2
    assert engine["gradient_checkpointing"] is True
    assert engine["stability_checks"] is True
    assert engine["mixed_precision"] == "none"
    assert engine["offloading"] == "none"
    stability = engine["stability"]
    assert stability["steps_completed"] == 2
    assert stability["loss_finite"] is True
    assert stability["non_finite_gradient_events"] == 0
    assert stability["grad_norm_max"] > 0.0
    assert stability["gradient_accumulation_steps"] == 2
    assert "training_engine" in result
    assert len(manifest["step_history"]) == 2
    assert manifest["weight_update"]["weights_changed"] is True
    assert manifest["activated"] is False and manifest["promoted"] is False
    assert manifest["status"] == "candidate"
    assert manifest["checkpoint_format"] == "int8_quantized_v1"
    registry = CoreRegistry(tmp_path / "engine-a")
    checkpoint = registry.checkpoint_path(result["version_id"])
    assert hashlib.sha256(checkpoint.read_bytes()).hexdigest() == manifest["checkpoint_sha256"]


def test_training_engine_determinism_with_fixed_external_seed(tmp_path):
    torch.manual_seed(7)
    first = _run(
        tmp_path,
        name="engine-b",
        config=_config(gradient_accumulation_steps=2),
    )
    torch.manual_seed(7)
    second = _run(
        tmp_path,
        name="engine-c",
        config=_config(gradient_accumulation_steps=2),
    )
    assert first["status"] == second["status"] == "completed"
    assert first["manifest"]["step_history"] == second["manifest"]["step_history"]


def test_gradient_checkpointing_keeps_backward_gradients():
    model = SynapseHybridCore(_TINY)
    model.enable_gradient_checkpointing()
    model.train()
    assert model._gradient_checkpointing is True
    ids = torch.randint(0, 256, (2, 8))
    output = model(ids, labels=ids.clone())
    output["loss"].backward()
    assert model.blocks[0].attn.qkv.weight.grad is not None
    assert torch.isfinite(model.blocks[0].attn.qkv.weight.grad).all()


def test_stability_checks_can_be_disabled_without_changing_candidate_lifecycle(tmp_path):
    result = _run(
        tmp_path,
        name="engine-d",
        config=_config(stability_checks=False),
    )
    assert result["status"] == "completed"
    engine = result["manifest"]["training_engine"]
    assert engine["stability_checks"] is False
    assert engine["stability"]["steps_completed"] == 2
    assert engine["stability"]["grad_norm_max"] == 0.0
    assert result["activated"] is False and result["promoted"] is False
