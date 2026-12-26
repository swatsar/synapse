"""Phase 11 P0 independent mathematical validation tests.

These tests are CPU diagnostics: FP64 reference parity, multi-epsilon
finite-difference gradient checks, gradient-accumulation equivalence, QK-Clip
classification and the uniform-accuracy null for the historical
``next_byte_accuracy = 0.0`` observation.  They do not train a production
model and make no capability claim.
"""

from __future__ import annotations

import math

import pytest

torch = pytest.importorskip("torch")

from synapse.neural_core.config import CoreConfig  # noqa: E402
from synapse.neural_core.math_validation import (  # noqa: E402
    QK_CLIP_CLASSIFICATION,
    accumulation_equivalence,
    fp32_single_element_check,
    fp64_gradient_check,
    reference_parity,
    uniform_accuracy_null,
)
from synapse.neural_core.model import CausalSelfAttention, SynapseHybridCore  # noqa: E402

pytestmark = pytest.mark.unit


def _base_config(**overrides) -> CoreConfig:
    payload: dict[str, object] = {
        "dim": 16,
        "layers": 2,
        "heads": 2,
        "max_seq_len": 16,
        "experts": 2,
        "expert_hidden": 24,
        "top_k": 1,
    }
    payload.update(overrides)
    return CoreConfig(**payload)


def _masked_batch() -> dict[str, torch.Tensor]:
    """Two right-padded sequences with a rejected (lm_weight=0) row."""
    # Sequence 0 length 7, sequence 1 length 5; padding uses PAD_ID-like 256.
    input_ids = torch.tensor(
        [
            [257, 97, 98, 99, 100, 101, 102],
            [257, 104, 105, 106, 107, 256, 256],
        ],
        dtype=torch.long,
    )
    attention_mask = torch.tensor(
        [
            [True, True, True, True, True, True, True],
            [True, True, True, True, True, False, False],
        ]
    )
    labels = input_ids.clone()
    labels[1, 5:] = -100
    lm_weight = torch.tensor([1.0, 0.0], dtype=torch.float32)
    value_targets = torch.tensor([1.0, float("nan")], dtype=torch.float32)
    return {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "labels": labels,
        "lm_weight": lm_weight,
        "value_targets": value_targets,
    }


def test_reference_parity_covers_aux_losses_masks_topk_and_mtp():
    config = _base_config(
        experts=4,
        top_k=2,
        moe_aux_weight=0.05,
        moe_z_loss_weight=0.02,
        value_loss_weight=0.1,
        world_loss_weight=0.1,
        qk_clip_tau=1.5,
        moe_shared_expert=True,
        mtp_steps=2,
    )
    torch.manual_seed(42)
    model = SynapseHybridCore(config)
    # Tied embedding is one shared Parameter, not two copies.
    assert model.lm_head.weight is model.token_embedding.weight
    batch = _masked_batch()
    result = reference_parity(model, batch)
    assert result["dtype"] == "float64"
    assert result["parity_ok"] is True
    assert result["max_overall"] <= 1e-10
    assert result["mtp_logits_compared"] == 2
    for key in (
        "logits",
        "values",
        "loss",
        "lm_loss",
        "value_loss",
        "world_loss",
        "moe_aux_loss",
        "moe_z_loss",
        "mtp_logits.0",
        "mtp_logits.1",
    ):
        assert key in result["max_abs_diff"], key
        assert result["max_abs_diff"][key] <= 1e-10, key
    # A rejected row (lm_weight=0) contributes no LM/world loss tokens but
    # still contributes value supervision when its target is finite.
    assert float(model.eval()(**batch)["lm_weight_sum"].item()) == 6.0
    assert int(model(**batch)["supervised_lm_tokens"]) == 6


def test_fp64_gradient_check_beats_fp32_cancellation_and_checks_aux_objectives():
    config = _base_config(
        experts=4,
        top_k=2,
        moe_aux_weight=0.05,
        moe_z_loss_weight=0.02,
        value_loss_weight=0.1,
        world_loss_weight=0.1,
        moe_shared_expert=True,
    )
    torch.manual_seed(42)
    model = SynapseHybridCore(config)
    batch = _masked_batch()

    lm_check = fp64_gradient_check(
        model,
        batch,
        gradient="lm_loss",
        eps_values=(1e-3, 1e-4, 1e-5),
    )
    assert lm_check["all_ok"] is True, lm_check
    assert lm_check["max_best_relative_error"] <= 1e-6
    names = {entry["name"] for entry in lm_check["parameters"]}
    assert {"token_embedding.weight", "final_norm.weight", "blocks.0.attn.qkv.weight"} <= names
    assert "blocks.0.moe.router.weight" in names
    embedding_check = next(
        entry for entry in lm_check["parameters"] if entry["name"] == "token_embedding.weight"
    )
    by_eps = {row["eps"]: row["relative_error"] for row in embedding_check["eps_checks"]}
    assert by_eps[1e-5] < by_eps[1e-3] / 100.0
    assert embedding_check["best_relative_error"] <= 1e-6

    # Full objective includes detached world targets; the tied embedding also
    # feeds those consumed targets, so finite differences there intentionally
    # differ from autograd's stop-gradient treatment.  Exclude it for the
    # total-loss check; the LM check above already validated it.
    total_check = fp64_gradient_check(
        model,
        batch,
        gradient="loss",
        eps_values=(1e-4, 1e-5),
        exclude_parameters=("token_embedding.weight",),
    )
    assert total_check["all_ok"] is True, total_check
    assert total_check["max_best_relative_error"] <= 1e-6
    total_names = {entry["name"] for entry in total_check["parameters"]}
    assert {
        "final_norm.weight",
        "blocks.0.attn.qkv.weight",
        "blocks.0.moe.router.weight",
        "world_state_head.weight",
    } <= total_names

    fp32 = fp32_single_element_check(model, batch, eps=1e-3)
    assert fp32["dtype"] == "float32"
    assert math.isfinite(fp32["relative_error"])
    assert fp32["relative_error"] > 10.0 * lm_check["max_best_relative_error"]
    assert lm_check["ok_tolerance"] == 1e-6


def test_accumulation_equivalence_for_one_two_and_four_micro_groups():
    config = _base_config(
        moe_aux_weight=0.0,
        moe_z_loss_weight=0.0,
        value_loss_weight=0.0,
        world_loss_weight=0.0,
    )

    def micro(
        ids: list[list[int]], weights: list[float]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        ids_tensor = torch.tensor(ids, dtype=torch.long)
        labels = ids_tensor.clone()
        # Vary supervised positions per item while keeping at least one token.
        labels[:, 1] = -100
        if len(ids) > 1:
            labels[-1, -1] = -100
        return ids_tensor, labels, torch.tensor(weights, dtype=torch.float32)

    micro_batches = [
        micro([[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]], [1.0, 1.0]),
        micro([[11, 12, 13, 14, 15]], [1.0]),
        micro([[21, 22, 23, 24, 25, 26, 27], [31, 32, 33, 34, 35, 36, 37]], [1.0, 0.0]),
        micro([[41, 42, 43, 44, 45]], [1.0]),
    ]
    for accumulation in (1, 2, 4):
        result = accumulation_equivalence(
            config,
            micro_batches,
            accumulation_steps=accumulation,
            optimizer_steps=2,
            seed=17,
            lr=1e-3,
        )
        assert result["ok"] is True, (accumulation, result)
        assert result["gradient_max_abs_diff"] <= 1e-5
        assert result["parameter_max_abs_diff_after_steps"] <= 1e-5
        assert result["combined_batch"] == 6
        assert result["combined_width"] == 7
    with pytest.raises(ValueError):
        accumulation_equivalence(config, micro_batches, accumulation_steps=3)


def test_qk_clip_is_forward_only_and_classified_as_not_muonclip():
    classification = QK_CLIP_CLASSIFICATION
    assert "forward-only" in classification["classification"]
    assert "NOT a faithful implementation" in classification["classification"]
    assert "do not claim MuonClip parity" in classification["decision"]
    assert len(classification["differences"]) >= 5
    assert "alpha" in classification["reference_algorithm"]

    torch.manual_seed(19)
    config = _base_config(dim=16, layers=1, heads=2, max_seq_len=16, qk_clip_tau=1.5)
    attention = CausalSelfAttention(16, 2, 16, dropout=0.0, config=config)
    attention.eval()
    with torch.no_grad():
        attention.qkv.weight.mul_(25.0)
    before = {k: v.clone() for k, v in attention.state_dict().items()}
    x = torch.randn(2, 7, 16)
    output_one = attention(x)
    assert attention.last_pre_clip_max_logit > 1.5
    assert attention.last_max_logit <= 1.5 + 1e-4
    output_two = attention(x)
    assert torch.allclose(output_one, output_two, atol=1e-7)
    after = attention.state_dict()
    for key, value in before.items():
        assert torch.equal(value, after[key]), key
    # The implementation is explicitly bounded, not an unbounded weight update.
    assert float(attention.last_clip_scale) < 1.0


def test_uniform_accuracy_null_explains_zero_next_byte_accuracy():
    result = uniform_accuracy_null(vocab_size=259, positions=189, correct=0)
    assert result["expected_correct"] == pytest.approx(189 / 259, abs=1e-12)
    manual_zero = (258 / 259) ** 189
    assert result["p_zero_correct"] == pytest.approx(manual_zero, abs=1e-15)
    assert result["p_zero_correct"] > 0.45
    assert result["zero_is_plausible_under_uniform"] is True
    # A perfect score is still possible but vanishingly unlikely under uniform.
    high = uniform_accuracy_null(vocab_size=259, positions=189, correct=189)
    assert high["p_at_least_observed"] <= 1e-100
    with pytest.raises(ValueError):
        uniform_accuracy_null(vocab_size=1, positions=10)
    with pytest.raises(ValueError):
        uniform_accuracy_null(vocab_size=10, positions=10, correct=11)
