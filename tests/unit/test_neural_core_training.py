"""Torch tests for the experimental own hybrid core architecture and lifecycle."""

from __future__ import annotations

import hashlib
import json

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
from synapse.neural_core.tokenizer import BOS_ID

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
        )
        for index in range(count)
    ]


def test_int8_checkpoint_compression_roundtrip():
    import io

    from synapse.neural_core.compression import (
        FORMAT_INT8,
        dequantize_state_dict,
        fp32_tensor_bytes,
        quantize_state_dict,
    )

    model = SynapseHybridCore(_TINY)
    state = model.state_dict()
    payload = quantize_state_dict(state)
    assert payload["format"] == FORMAT_INT8
    restored = dequantize_state_dict(payload)
    assert set(restored) == set(state)
    for key, original in state.items():
        reconstructed = restored[key]
        assert reconstructed.shape == original.shape
        entry = payload["entries"][key]
        if entry["dtype"] == "int8":
            max_error = (reconstructed - original.cpu()).abs().max().item()
            assert max_error <= float(entry["scale"]) * 0.5001 + 1e-6
    fp32_bytes = fp32_tensor_bytes(state)
    buffer = io.BytesIO()
    torch.save(payload, buffer)
    quantized_bytes = buffer.tell()
    assert quantized_bytes < fp32_bytes
    assert fp32_bytes / quantized_bytes > 1.5


def test_hybrid_core_forward_causality_gradients_and_generate():
    model = SynapseHybridCore(_TINY)
    assert model.parameter_count() > 0
    ids = torch.randint(0, 256, (2, 10))
    ids[:, 0] = BOS_ID
    mask = torch.ones((2, 10), dtype=torch.bool)
    mask[1, 8:] = False
    labels = ids.clone()
    labels[~mask] = -100
    output = model(
        input_ids=ids,
        attention_mask=mask,
        labels=labels,
        lm_weight=torch.tensor([1.0, 0.0]),
        value_targets=torch.tensor([1.0, 0.0]),
    )
    assert output["logits"].shape == (2, 10, _TINY.vocab_size)
    assert output["values"].shape == (2,)
    for key in ("loss", "lm_loss", "value_loss", "world_loss", "moe_aux_loss"):
        assert torch.isfinite(output[key]), key
    output["loss"].backward()
    assert model.token_embedding.weight.grad is not None
    assert model.blocks[0].ssm.gate_proj.weight.grad is not None
    assert model.blocks[0].attn.qkv.weight.grad is not None
    assert model.blocks[0].moe.router.weight.grad is not None
    assert model.value_head[-1].weight.grad is not None
    assert model.world_state_head.weight.grad is not None

    model.eval()
    prompt = torch.tensor([[BOS_ID, 97, 98, 99]])
    with torch.no_grad():
        first = model(prompt)["logits"]
        changed = prompt.clone()
        changed[0, -1] = (changed[0, -1] + 1) % 256
        second = model(changed)["logits"]
    assert torch.allclose(first[:, :-1], second[:, :-1], atol=1e-5)
    assert not torch.allclose(first[:, -1], second[:, -1])

    generated = model.generate(prompt, max_new_tokens=3, eos_token_id=-1)
    assert generated.shape == (1, 7)
    assert torch.equal(generated[:, :4], prompt)
    with pytest.raises(ValueError, match="max_new_tokens"):
        model.generate(prompt, max_new_tokens=0)
    with pytest.raises(ValueError, match="sequence length"):
        model(torch.zeros((1, _TINY.max_seq_len + 1), dtype=torch.long))


def test_train_core_requires_owner_and_enough_verified_experience(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    try:
        store.append(_verified_records(1)[0])
        config = CoreTrainConfig(steps=1, batch_size=2, max_examples=8)
        with pytest.raises(CoreGrowthBlocked, match="owner_approval_required"):
            train_core(
                workspace,
                store,
                owner_approved=False,
                model_config=_TINY,
                train_config=config,
            )
        registry = CoreRegistry(workspace)
        assert registry.list_versions() == []
        blocked = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=config,
        )
        assert blocked["status"] == "blocked"
        assert blocked["trained"] is False
        assert "not_enough_verified_training_examples" in blocked["blockers"]
        assert blocked["activated"] is False and blocked["promoted"] is False
        assert registry.list_versions() == []
    finally:
        store.close()


def test_train_core_grows_versioned_candidates_without_activation(tmp_path):
    workspace = tmp_path / "workspace"
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _verified_records(8) + _rejected_records(2):
        store.append(record)
    config = CoreTrainConfig(
        steps=3,
        batch_size=2,
        learning_rate=5e-3,
        seed=7,
        validation_fraction=0.25,
        max_examples=16,
        max_value_examples=8,
        min_training_examples=2,
        min_validation_examples=1,
    )
    try:
        result = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=config,
        )
        assert result["status"] == "completed", result
        assert result["trained"] is True
        assert result["activated"] is False
        assert result["promoted"] is False
        assert result["changes_base_weights"] is False
        version_id = result["version_id"]
        assert version_id.startswith("core_")
        assert result["base_version"] is None
        assert result["parameter_count"] == SynapseHybridCore(_TINY).parameter_count()
        assert len(result["manifest"]["step_history"]) == 3
        assert result["validation_before"]["loss"] is not None
        assert result["validation_after"]["loss"] is not None
        assert isinstance(result["validation_loss_improved"], bool)
        assert result["manifest"]["corpus"]["train_lm_examples"] >= 2
        assert result["manifest"]["corpus"]["validation_lm_examples"] >= 1

        registry = CoreRegistry(workspace)
        versions = registry.list_versions()
        assert len(versions) == 1
        assert versions[0]["version_id"] == version_id
        status = registry.status()
        assert status["activated"] is False
        assert status["activation_pointer"] is None
        manifest = registry.get_manifest(version_id)
        assert manifest is not None
        assert manifest["status"] == "candidate"
        assert manifest["activated"] is False
        assert manifest["promoted"] is False
        assert manifest["owner_approved"] is True
        assert manifest["architecture"]["dim"] == _TINY.dim
        assert manifest["checkpoint_format"] == "int8_quantized_v1"
        assert manifest["checkpoint_bytes"] > 0
        assert manifest["checkpoint_fp32_tensor_bytes"] > manifest["checkpoint_bytes"]
        assert manifest["checkpoint_compression_ratio"] > 1.0
        checkpoint = registry.checkpoint_path(version_id)
        assert checkpoint.is_file()
        assert manifest["checkpoint_sha256"] == hashlib.sha256(checkpoint.read_bytes()).hexdigest()
        index = json.loads(registry.index_path.read_text(encoding="utf-8"))
        assert index["activated_pointer"] is None

        loaded, loaded_config, loaded_manifest = load_candidate(registry)
        assert loaded_config == _TINY
        assert loaded_manifest["version_id"] == version_id
        sample = torch.tensor([[BOS_ID, 97, 98, 99]], dtype=torch.long)
        with torch.no_grad():
            logits = loaded(sample)["logits"]
        assert logits.shape == (1, 4, _TINY.vocab_size)
        assert torch.isfinite(logits).all()

        store.append(
            ExperienceRecord(
                task_id="task-extra",
                objective="Explain extra",
                provider="opencode",
                model="opencode/teacher",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={
                    "training_text": ("User: Explain extra\nAssistant: Extra verified answer.")
                },
                provenance={"source": "http_task"},
            )
        )
        second = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=config,
        )
        assert second["status"] == "completed", second
        assert second["version_id"] != version_id
        assert second["base_version"] == version_id
        assert len(registry.list_versions()) == 2
        assert registry.latest_version()["version_id"] == second["version_id"]

        mismatch = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=CoreConfig(dim=32, layers=1, heads=2, experts=2),
            train_config=config,
        )
        assert mismatch["status"] == "blocked"
        assert mismatch["blockers"] == ["checkpoint_architecture_mismatch"]
        assert len(registry.list_versions()) == 2
        assert registry.status()["activated"] is False
    finally:
        store.close()
