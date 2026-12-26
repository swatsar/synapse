import math

import pytest
import torch

from synapse.neural_core.config import CoreConfig, TINY_CORE_CONFIG
from synapse.neural_core.growth_experiment import (
    CONFIG_107K,
    CONFIG_1M,
    GrowthProtocol,
    count_parameters,
    expand_expert_width,
    run_growth_experiment,
    transfer_weights_into,
    verify_function_preservation,
)
from synapse.neural_core.model import SynapseHybridCore


def test_phase11_configs_have_expected_parameter_counts():
    source = SynapseHybridCore(CONFIG_107K)
    target = SynapseHybridCore(CONFIG_1M)
    assert count_parameters(source) == 107_073
    assert count_parameters(target) == 1_000_249
    assert CONFIG_1M.expert_hidden == 1215
    assert CONFIG_1M.dim == CONFIG_107K.dim == 48
    assert CONFIG_1M.layers == CONFIG_107K.layers == 2
    assert CONFIG_1M.experts == CONFIG_107K.experts == 4


def test_expert_width_expansion_is_function_preserving_and_audited():
    torch.manual_seed(31)
    source = SynapseHybridCore(CONFIG_107K).eval()
    source_before = {key: value.detach().clone() for key, value in source.state_dict().items()}
    expanded, audit = expand_expert_width(source, CONFIG_1M)
    expanded.eval()
    assert audit["source_parameter_count"] == 107_073
    assert audit["target_parameter_count"] == 1_000_249
    assert audit["weight_tying_preserved"] is True
    assert audit["padded_numel"] == 893_176
    assert audit["zero_padded_numel"] > 0
    assert audit["symmetry_break_numel"] > 0
    assert audit["zero_padded_numel"] + audit["symmetry_break_numel"] == audit["padded_numel"]
    assert audit["symmetry_break"]["method"] == "deterministic_small_random_outgoing_columns"
    assert len(audit["expanded_tensors"]) == 24
    assert expanded.lm_head.weight is expanded.token_embedding.weight
    # Source must not be modified by expansion.
    for key, value in source.state_dict().items():
        assert torch.equal(value, source_before[key])
    # Spot-check a specific expert expansion: copied block + zero incoming rows
    # and small deterministic nonzero outgoing columns (function-preserving
    # at initialization but not trapped at the dead zero-in/zero-out saddle).
    key = "blocks.0.moe.experts.0.0.weight"
    assert expanded.state_dict()[key].shape == (1215, 48)
    assert torch.equal(expanded.state_dict()[key][:64], source.state_dict()[key])
    assert torch.count_nonzero(expanded.state_dict()[key][64:]).item() == 0
    key_out = "blocks.1.moe.experts.3.3.weight"
    assert expanded.state_dict()[key_out].shape == (48, 1215)
    assert torch.equal(expanded.state_dict()[key_out][:, :64], source.state_dict()[key_out])
    outgoing_new = expanded.state_dict()[key_out][:, 64:]
    assert torch.count_nonzero(outgoing_new).item() == outgoing_new.numel()
    assert float(outgoing_new.abs().max()) <= 0.2
    # Deterministic: expanding the same source again yields identical new columns.
    expanded_again, _ = expand_expert_width(source, CONFIG_1M)
    assert torch.equal(expanded.state_dict()[key_out], expanded_again.state_dict()[key_out])
    preservation = verify_function_preservation(
        source, expanded, batch_size=1, seq_len=8, seed=17, device="cpu"
    )
    assert preservation["function_preserved"] is True
    assert preservation["max_abs_logit_diff"] <= 1e-6
    assert preservation["abs_loss_diff"] <= 1e-6


def _new_expert_grad_sums(model):
    incoming = 0.0
    outgoing = 0.0
    for name, parameter in model.named_parameters():
        if parameter.grad is None or ".moe.experts." not in name:
            continue
        if name.endswith(".0.weight") and parameter.grad.shape[0] == 1215:
            incoming += float(parameter.grad[64:].detach().abs().sum())
        if name.endswith(".3.weight") and parameter.grad.shape[1] == 1215:
            outgoing += float(parameter.grad[:, 64:].detach().abs().sum())
    return incoming, outgoing


def _new_expert_abs_sums(model):
    incoming = 0.0
    outgoing = 0.0
    for name, parameter in model.named_parameters():
        if ".moe.experts." not in name:
            continue
        if name.endswith(".0.weight") and parameter.shape[0] == 1215:
            incoming += float(parameter.detach()[64:].abs().sum())
        if name.endswith(".3.weight") and parameter.shape[1] == 1215:
            outgoing += float(parameter.detach()[:, 64:].abs().sum())
    return incoming, outgoing


def test_expanded_units_leave_zero_saddle_with_symmetry_break():
    torch.manual_seed(31)
    source = SynapseHybridCore(CONFIG_107K).eval()
    expanded, audit = expand_expert_width(source, CONFIG_1M)
    assert audit["symmetry_break_numel"] > 0
    expanded.train()
    optimizer = torch.optim.SGD(expanded.parameters(), lr=0.1)
    ids = torch.randint(1, 256, (2, 16), generator=torch.Generator().manual_seed(11))
    common = dict(
        input_ids=ids,
        attention_mask=torch.ones_like(ids, dtype=torch.bool),
        labels=ids.clone(),
        lm_weight=torch.ones(2),
        value_targets=torch.full((2,), float("nan")),
    )
    # First backward: outgoing-column gradients are zero (new hidden units are
    # exactly zero) but incoming-row gradients are nonzero because outgoing
    # columns are nonzero.  A pure zero-init (symmetry_break_std=0) has both
    # gradients exactly zero and can never leave the saddle.
    optimizer.zero_grad()
    expanded(**common)["loss"].backward()
    incoming_grad, outgoing_grad = _new_expert_grad_sums(expanded)
    assert incoming_grad > 0.0
    assert outgoing_grad == 0.0
    optimizer.step()
    in_before, _ = _new_expert_abs_sums(expanded)
    assert in_before > 0.0
    # Second backward: the updated incoming rows activate new hidden units, so
    # outgoing-column gradients become nonzero and both new blocks train.
    optimizer.zero_grad()
    expanded(**common)["loss"].backward()
    incoming_grad2, outgoing_grad2 = _new_expert_grad_sums(expanded)
    assert incoming_grad2 > 0.0
    assert outgoing_grad2 > 0.0
    optimizer.step()
    in_after, out_after = _new_expert_abs_sums(expanded)
    assert in_after > in_before
    assert out_after > 0.0
    # Pure zero padding remains available only as an explicit diagnostic.
    torch.manual_seed(31)
    zero_source = SynapseHybridCore(CONFIG_107K).eval()
    zero_target = SynapseHybridCore(CONFIG_1M)
    zero_audit = transfer_weights_into(
        zero_source, zero_target, require_expansion=True, symmetry_break_std=0.0
    )
    assert zero_audit["symmetry_break_numel"] == 0
    zero_target.train()
    zero_target(**common)["loss"].backward()
    zero_in, zero_out = _new_expert_grad_sums(zero_target)
    assert zero_in == 0.0
    assert zero_out == 0.0


def test_expansion_rejects_incompatible_target_configs():
    source = SynapseHybridCore(TINY_CORE_CONFIG)
    changed_dim = CoreConfig(
        dim=32,
        layers=1,
        heads=2,
        max_seq_len=64,
        experts=2,
        expert_hidden=40,
        top_k=1,
    )
    with pytest.raises(ValueError):
        expand_expert_width(source, changed_dim)
    narrower = CoreConfig(
        dim=16,
        layers=1,
        heads=2,
        max_seq_len=64,
        experts=2,
        expert_hidden=12,
        top_k=1,
    )
    with pytest.raises(ValueError):
        expand_expert_width(source, narrower)
    # Transfer requires an actual expansion and matching keys.
    with pytest.raises(ValueError):
        transfer_weights_into(
            SynapseHybridCore(TINY_CORE_CONFIG),
            SynapseHybridCore(TINY_CORE_CONFIG),
            require_expansion=True,
        )


def test_tiny_growth_experiment_runs_end_to_end(tmp_path):
    source_config = TINY_CORE_CONFIG
    target_config = CoreConfig(
        dim=16,
        layers=1,
        heads=2,
        max_seq_len=64,
        experts=2,
        expert_hidden=40,
        top_k=1,
    )
    protocol = GrowthProtocol(
        pretrain_steps=1,
        continuation_steps=1,
        batch_size=2,
        seq_len=32,
        learning_rate=1e-3,
        warmup_steps=1,
        eval_every=1,
        eval_batch_size=2,
        eval_max_chunks=2,
        seed=5,
        device="cpu",
    )
    generator = torch.Generator().manual_seed(3)
    train_chunks = torch.randint(1, 256, (8, 32), generator=generator)
    eval_chunks = torch.randint(1, 256, (4, 32), generator=generator)
    test_chunks = torch.randint(1, 256, (3, 32), generator=generator)
    result = run_growth_experiment(
        protocol,
        train_chunks,
        eval_chunks,
        test_chunks=test_chunks,
        output_dir=tmp_path / "growth",
        metadata={"unit_test": True},
        source_config=source_config,
        target_config=target_config,
    )
    assert result["status"] == "completed"
    assert result["phase"] == "P5"
    assert set(result["arms"]) == {"expand_transfer", "1m_scratch", "107k_continued"}
    assert result["expansion"]["transfer_audit"]["zero_padded_numel"] > 0
    assert result["expansion"]["function_preservation"]["function_preserved"] is True
    assert result["comparisons"]["expansion_immediate_ce_equals_107k_phase1_ce"] is True
    for name, arm in result["arms"].items():
        assert arm["phase1"]["steps"] == 1
        assert arm["phase2"]["steps"] == 1
        assert arm["total_compute"]["steps"] == 2
        assert arm["total_compute"]["supervised_tokens"] > 0
        assert math.isfinite(arm["final_eval"]["mean_cross_entropy"])
        assert arm["final_eval"]["supervised_positions"] == 2 * (32 - 1)
        assert len(arm["phase2_curve"]) == 1
        assert arm["phase2_curve"][0]["step"] == 2
        assert arm["phase2"]["checkpoint"]["sha256"]
    assert set(result["test_metrics"]) == {"expand_transfer", "1m_scratch", "107k_continued"}
    # Equal data tokens across arms; expansion saves phase-1 compute.
    tokens = {arm["total_compute"]["supervised_tokens"] for arm in result["arms"].values()}
    assert len(tokens) == 1
    flops = {
        name: arm["total_compute"]["approx_training_flops_6P_per_token"]
        for name, arm in result["arms"].items()
    }
    assert flops["expand_transfer"] < flops["1m_scratch"]
    assert flops["107k_continued"] < flops["expand_transfer"]
    assert (
        result["models"]["target"]["parameter_count"]
        > result["models"]["source"]["parameter_count"]
    )
    assert (tmp_path / "growth" / "expanded_1m_initial.pt").is_file()
