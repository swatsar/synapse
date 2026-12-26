"""Unit tests for the additive stage-3 architecture flags of the own hybrid core."""

from __future__ import annotations

import pytest

torch = pytest.importorskip("torch")

from synapse.neural_core.compression import (
    FORMAT_INT8,
    dequantize_state_dict,
    quantize_state_dict,
)
from synapse.neural_core.config import DEFAULT_CORE_CONFIG, CoreConfig
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.tokenizer import BOS_ID

pytestmark = pytest.mark.unit

_TINY = CoreConfig(
    dim=16,
    layers=1,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
)

_FULL = CoreConfig(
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
    mtp_steps=2,
    qk_clip_tau=50.0,
    moe_shared_expert=True,
    moe_z_loss_weight=0.01,
)

_LATENT = CoreConfig(
    dim=16,
    layers=1,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
    rope=True,
    kv_latent_dim=8,
)


def _ids() -> torch.Tensor:
    torch.manual_seed(0)
    ids = torch.randint(0, 256, (2, 6))
    ids[:, 0] = BOS_ID
    return ids


def test_legacy_and_default_cores_keep_their_parameter_contract():
    legacy = SynapseHybridCore(_TINY)
    fresh = SynapseHybridCore(_TINY)
    assert set(legacy.state_dict()) == set(fresh.state_dict())
    assert "blocks.0.attn.qkv.weight" in legacy.state_dict()
    assert not any("q_proj" in key or "kv_proj" in key for key in legacy.state_dict())
    assert not legacy.mtp_heads

    default = SynapseHybridCore(DEFAULT_CORE_CONFIG)
    assert default.parameter_count() == 107073
    assert len(default.state_dict()) == 75
    assert default.own_weight_summary()["parameter_count"] == default.parameter_count()


def test_stage3_flags_reject_invalid_combinations():
    with pytest.raises(ValueError, match="kv_heads must divide heads"):
        CoreConfig(dim=16, heads=2, kv_heads=3)
    with pytest.raises(ValueError, match="mutually exclusive"):
        CoreConfig(dim=16, heads=2, kv_heads=1, kv_latent_dim=8)
    with pytest.raises(ValueError, match="even attention head dimension"):
        CoreConfig(dim=18, heads=2, rope=True)
    with pytest.raises(ValueError, match="mtp_steps cannot exceed 4"):
        CoreConfig(mtp_steps=5)
    with pytest.raises(ValueError, match="qk_clip_tau must be non-negative"):
        CoreConfig(qk_clip_tau=-1.0)
    with pytest.raises(ValueError, match="moe_z_loss_weight must be non-negative"):
        CoreConfig(moe_z_loss_weight=-0.1)


def test_rope_gqa_mtp_shared_expert_and_zloss_forward_backward_and_causality():
    model = SynapseHybridCore(_FULL)
    ids = _ids()
    output = model(
        input_ids=ids,
        labels=ids.clone(),
        value_targets=torch.tensor([1.0, 0.0]),
    )
    assert output["logits"].shape == (2, 6, _FULL.vocab_size)
    assert output["values"].shape == (2,)
    assert isinstance(output["mtp_logits"], tuple)
    assert len(output["mtp_logits"]) == _FULL.mtp_steps
    assert all(item.shape == (2, 6, _FULL.vocab_size) for item in output["mtp_logits"])
    assert isinstance(output["attn_max_logit"], float)
    assert output["attn_max_logit"] > 0.0
    assert "hidden_states" not in output
    assert torch.isfinite(output["moe_aux_loss"])

    diagnostics = model(input_ids=ids, return_diagnostics=True)
    assert diagnostics["hidden_states"].shape == (2, 6, _FULL.dim)
    assert "rope_cos" not in model.state_dict()
    assert "rope_sin" not in model.state_dict()
    assert model.blocks[0].attn.last_max_logit > 0.0

    loss = output["loss"]
    for mtp_logits in output["mtp_logits"]:
        loss = loss + mtp_logits.mean()
    loss.backward()
    attn = model.blocks[0].attn
    moe = model.blocks[0].moe
    assert attn.q_proj.weight.grad is not None
    assert attn.kv_proj.weight.grad is not None
    assert all(head.weight.grad is not None for head in model.mtp_heads)
    assert moe.z_loss_weight > 0.0
    assert moe.shared_expert is not None
    assert moe.shared_expert[0].weight.grad is not None

    model.eval()
    with torch.no_grad():
        first = model(ids)["logits"]
        changed = ids.clone()
        changed[0, -1] = (int(changed[0, -1]) + 1) % 256
        second = model(changed)["logits"]
    assert torch.allclose(first[:, :-1], second[:, :-1], atol=1e-5)
    assert not torch.allclose(first[:, -1], second[:, -1])


def test_latent_kv_forward_and_backward_gradients():
    model = SynapseHybridCore(_LATENT)
    ids = _ids()
    output = model(input_ids=ids, labels=ids.clone())
    assert output["logits"].shape == (2, 6, _LATENT.vocab_size)
    assert output["mtp_logits"] == ()
    output["loss"].backward()
    attn = model.blocks[0].attn
    assert attn.q_proj.weight.grad is not None
    assert attn.kv_down.weight.grad is not None
    assert attn.kv_up.weight.grad is not None
    assert not hasattr(attn, "kv_proj")
    assert not hasattr(attn, "qkv")


def test_int8_roundtrip_loads_strictly_into_flag_on_core():
    model = SynapseHybridCore(_FULL)
    state = model.state_dict()
    payload = quantize_state_dict(state)
    assert payload["format"] == FORMAT_INT8
    assert any(entry["dtype"] == "int8" for entry in payload["entries"].values())
    restored = dequantize_state_dict(payload)
    assert set(restored) == set(state)
    for key, original in state.items():
        assert restored[key].shape == original.shape
        entry = payload["entries"][key]
        if entry["dtype"] == "int8":
            error = (restored[key] - original.cpu()).abs().max().item()
            assert error <= float(entry["scale"]) * 0.5001 + 1e-6

    clone = SynapseHybridCore(_FULL)
    incompatible = clone.load_state_dict(restored, strict=True)
    assert not incompatible.missing_keys
    assert not incompatible.unexpected_keys
    with torch.no_grad():
        logits = clone(_ids())["logits"]
    assert logits.shape == (2, 6, _FULL.vocab_size)
    assert torch.isfinite(logits).all()
