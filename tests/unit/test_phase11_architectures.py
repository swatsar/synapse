import math

import pytest
import torch

from synapse.neural_core.architectures import (
    ARCHITECTURE_TABLE,
    ArchitectureSpec,
    VariantLM,
    architecture_metadata,
    architecture_parameter_counts,
    architecture_spec,
    build_architecture,
)
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.model import SynapseHybridCore

# Generic full-component variant used only in the parity test.
_GENERIC_FULL = ArchitectureSpec(
    name="generic_full",
    use_ssm=True,
    use_attention=True,
    use_moe=True,
    dense_hidden=0,
    experts=4,
    expert_hidden=64,
    top_k=1,
)


def _batch(rows=2, steps=12):
    generator = torch.Generator().manual_seed(101)
    input_ids = torch.randint(1, 200, (rows, steps), generator=generator)
    labels = input_ids.clone()
    labels[0, 0] = -100
    mask = torch.ones((rows, steps), dtype=torch.bool)
    mask[1, -3:] = False
    lm_weight = torch.ones(rows)
    value_targets = torch.tensor([0.5, float("nan")])
    return {
        "input_ids": input_ids,
        "labels": labels,
        "attention_mask": mask,
        "lm_weight": lm_weight,
        "value_targets": value_targets,
    }


def test_five_architecture_arms_are_real_and_parameter_matched():
    counts = architecture_parameter_counts()
    assert set(counts) == set(ARCHITECTURE_TABLE)
    assert counts["synapse_hybrid"] == 107073
    assert min(counts.values()) < 107073 < max(counts.values()) or len(set(counts.values())) == 5
    metadata = architecture_metadata()
    assert metadata["reference_parameter_count"] == 107073
    assert metadata["max_abs_parameter_deviation"] <= 336
    assert metadata["max_relative_parameter_deviation"] <= 0.00315
    assert set(metadata["arms"]) == set(ARCHITECTURE_TABLE)
    for name in ARCHITECTURE_TABLE:
        model = build_architecture(name, seed=7, device="cpu")
        assert isinstance(model.parameter_count(), int)
        assert model.parameter_count() == counts[name]
        assert model.parameter_count() > 100_000
        # Real trainable layers, no placeholder modules without parameters.
        assert len(list(model.parameters())) > 20


def test_unknown_architecture_and_invalid_hybrid_flags_are_rejected():
    with pytest.raises(ValueError):
        architecture_spec("does_not_exist")
    with pytest.raises(ValueError):
        architecture_spec("synapse_hybrid", use_moe=False)
    with pytest.raises(ValueError):
        build_architecture("does_not_exist")


@pytest.mark.parametrize("name", sorted(ARCHITECTURE_TABLE))
def test_each_arm_forward_backward_is_finite(name):
    torch.manual_seed(3)
    model = build_architecture(name, seed=3, device="cpu")
    model.train()
    batch = _batch()
    output = model(
        input_ids=batch["input_ids"],
        attention_mask=batch["attention_mask"],
        labels=batch["labels"],
        lm_weight=batch["lm_weight"],
        value_targets=batch["value_targets"],
    )
    assert math.isfinite(float(output["loss"].item()))
    assert output["logits"].shape == (2, 12, 259)
    assert math.isfinite(float(output["lm_loss"].item()))
    output["loss"].backward()
    grads = [parameter.grad for parameter in model.parameters()]
    assert all(grad is not None for grad in grads)
    assert all(bool(torch.isfinite(grad).all().item()) for grad in grads)
    assert any(float(grad.abs().max().item()) > 0.0 for grad in grads if grad is not None)


def test_variant_lm_parity_with_hybrid_core_when_all_components_enabled():
    torch.manual_seed(11)
    hybrid = SynapseHybridCore(_GENERIC_FULL.core_config()).eval()
    torch.manual_seed(11)
    variant = VariantLM(_GENERIC_FULL).eval()
    hybrid_state = hybrid.state_dict()
    variant_state = variant.state_dict()
    assert list(hybrid_state) == list(variant_state)
    for key in hybrid_state:
        assert torch.equal(hybrid_state[key], variant_state[key]), key
    batch = _batch()
    with torch.no_grad():
        a = hybrid(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        b = variant(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
    assert torch.equal(a["logits"], b["logits"])
    for key in (
        "loss",
        "lm_loss",
        "value_loss",
        "world_loss",
        "moe_aux_loss",
        "moe_z_loss",
    ):
        assert torch.allclose(a[key], b[key], atol=0.0, rtol=0.0), key


def test_seeded_construction_is_reproducible():
    first = build_architecture("transformer_moe", seed=123, device="cpu")
    second = build_architecture("transformer_moe", seed=123, device="cpu")
    for key, value in first.state_dict().items():
        assert torch.equal(value, second.state_dict()[key]), key
    different = build_architecture("transformer_moe", seed=124, device="cpu")
    assert any(
        not torch.equal(value, different.state_dict()[key])
        for key, value in first.state_dict().items()
    )


def test_component_config_flags_control_real_modules():
    dense = build_architecture("dense_transformer", seed=1, device="cpu")
    moe = build_architecture("transformer_moe", seed=1, device="cpu")
    ssm = build_architecture("ssm", seed=1, device="cpu")
    tssm = build_architecture("transformer_ssm", seed=1, device="cpu")
    for block in dense.blocks:
        assert not hasattr(block, "ssm") and not hasattr(block, "moe")
        assert hasattr(block, "attn") and hasattr(block, "mlp")
    for block in moe.blocks:
        assert not hasattr(block, "ssm")
        assert hasattr(block, "attn") and hasattr(block, "moe")
    for block in ssm.blocks:
        assert hasattr(block, "ssm") and not hasattr(block, "attn")
        assert hasattr(block, "mlp")
    for block in tssm.blocks:
        assert hasattr(block, "ssm") and hasattr(block, "attn")
        assert hasattr(block, "mlp")
    assert isinstance(dense.config, CoreConfig)
    assert ssm.parameter_count() != tssm.parameter_count()
