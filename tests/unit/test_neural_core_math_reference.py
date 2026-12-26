"""Independent reference and gradient tests for the P0 math fixes.

Each test checks the implementation against an explicit reference formula or
finite difference, not merely against another code path.
"""

from __future__ import annotations

import math

import pytest

torch = pytest.importorskip("torch")

from synapse.experience import ExperienceRecord, ExperienceStore  # noqa: E402
from synapse.neural_core.config import CoreConfig  # noqa: E402
from synapse.neural_core.growth import CoreTrainConfig, train_core  # noqa: E402
from synapse.neural_core.model import (  # noqa: E402
    CausalSelfAttention,
    SparseMixtureOfExperts,
    SynapseHybridCore,
)
from synapse.neural_core.objectives import bradley_terry_preference_loss  # noqa: E402
from synapse.neural_core.optim import (  # noqa: E402
    HybridMuonOptimizer,
    newton_schulz_orthogonalize,
)
from synapse.neural_core.registry import CoreRegistry  # noqa: E402
from synapse.neural_core.tokenizer import BOS_ID, PAD_ID  # noqa: E402

pytestmark = pytest.mark.unit

_TINY = CoreConfig(
    dim=16,
    layers=1,
    heads=2,
    max_seq_len=16,
    experts=2,
    expert_hidden=24,
    top_k=1,
)


def _finite_difference_grad(loss_fn, parameter: torch.Tensor, index, eps: float = 1e-3) -> float:
    original = float(parameter[index].detach().item())
    with torch.no_grad():
        parameter[index] = original + eps
        plus = float(loss_fn().item())
        parameter[index] = original - eps
        minus = float(loss_fn().item())
        parameter[index] = original
    return (plus - minus) / (2.0 * eps)


def test_bradley_terry_reference_and_saturated_gradient():
    positive = torch.tensor([0.75, -0.5], requires_grad=True)
    negative = torch.tensor([0.25, 0.25])
    loss = bradley_terry_preference_loss(positive, negative)
    reference = -torch.log(torch.sigmoid(positive.detach() - negative)).mean()
    assert float(loss.item()) == pytest.approx(float(reference.item()), abs=1e-6)
    loss.backward()
    analytic_grad = positive.grad.detach().clone()

    # Saturated negative margin: softplus stays finite and keeps gradient -1
    # (the old clamp_min(eps) formulation had zero gradient here).
    saturated = torch.tensor([-1000.0], requires_grad=True)
    sat_loss = bradley_terry_preference_loss(saturated, torch.tensor([0.0]))
    sat_loss.backward()
    assert bool(torch.isfinite(sat_loss)) and float(sat_loss.item()) == pytest.approx(
        1000.0, abs=1e-3
    )
    assert float(saturated.grad.item()) == pytest.approx(-1.0, abs=1e-5)

    # Finite-difference check on the analytic gradient at a non-saturated point.
    probe = torch.tensor([0.75], requires_grad=True)
    probe_loss = bradley_terry_preference_loss(probe, torch.tensor([0.25]))
    probe_loss.backward()
    with torch.no_grad():
        numerical = _finite_difference_grad(
            lambda: bradley_terry_preference_loss(probe.detach(), torch.tensor([0.25])),
            probe,
            0,
            eps=1e-3,
        )
    assert float(probe.grad.item()) == pytest.approx(numerical, abs=1e-3)
    assert torch.isfinite(analytic_grad).all()


def test_value_head_uses_last_valid_position_with_right_padding():
    torch.manual_seed(1)
    model = SynapseHybridCore(_TINY)
    model.eval()
    short = torch.tensor([[BOS_ID, 65, 66, 67]], dtype=torch.long)
    long = torch.tensor([[BOS_ID, 68, 69, 70, 71, 72]], dtype=torch.long)
    padded = torch.full((2, 6), PAD_ID, dtype=torch.long)
    padded[0, :4] = short[0]
    padded[1, :6] = long[0]
    mask = torch.zeros((2, 6), dtype=torch.bool)
    mask[0, :4] = True
    mask[1, :6] = True
    with torch.no_grad():
        batched = model(padded, attention_mask=mask)["values"]
        short_alone = model(short)["values"]
        long_alone = model(long)["values"]
        changed_pad = padded.clone()
        changed_pad[0, 4:] = 200
        changed_values = model(changed_pad, attention_mask=mask)["values"]
    assert torch.allclose(batched[0], short_alone[0], atol=1e-5)
    assert torch.allclose(batched[1], long_alone[0], atol=1e-5)
    assert torch.allclose(batched, changed_values, atol=1e-6)

    # Gradient check through the padded path: value loss gradient matches a
    # finite difference on one value_head weight element.
    torch.manual_seed(3)
    padded_ids = torch.randint(0, 32, (2, 5))
    pad_mask = torch.ones((2, 5), dtype=torch.bool)
    pad_mask[0, 3:] = False
    targets = torch.tensor([0.5, -0.25])

    def value_loss() -> torch.Tensor:
        values = model(padded_ids, attention_mask=pad_mask)["values"]
        return ((values - targets) ** 2).mean()

    model.zero_grad(set_to_none=True)
    loss = value_loss()
    loss.backward()
    weight = model.value_head[0].weight
    assert weight.grad is not None and torch.isfinite(weight.grad).all()
    numerical = _finite_difference_grad(lambda: value_loss(), weight.data, (0, 1), eps=1e-3)
    assert float(weight.grad[0, 1].item()) == pytest.approx(numerical, abs=2e-3)


def test_moe_aux_and_zloss_reference_weights_and_gradients():
    torch.manual_seed(7)
    dim = 8
    moe = SparseMixtureOfExperts(dim, experts=2, hidden=12, top_k=1, z_loss_weight=0.25)
    x = torch.randn(2, 3, dim, requires_grad=True)
    mask = torch.ones((2, 3), dtype=torch.bool)
    token_weights = torch.tensor([[1.0, 1.0, 1.0], [0.0, 0.0, 0.0]])

    routed, load_balance, z_loss = moe(
        x,
        attention_mask=mask,
        token_weights=token_weights,
        return_components=True,
    )
    flat = x.reshape(-1, dim)
    logits = moe.router(flat)
    probs = torch.softmax(logits, dim=-1)
    _, top_idx = torch.topk(probs, 1, dim=-1)
    active = token_weights.reshape(-1) > 0
    weights = token_weights.reshape(-1)[active]
    weight_sum = weights.sum()
    counts = torch.zeros(2)
    counts.scatter_add_(0, top_idx[:, 0][active], weights)
    fractions = counts / weight_sum
    mean_probs = (probs[active] * weights.unsqueeze(-1)).sum(dim=0) / weight_sum
    reference_lb = 2 * (mean_probs * fractions).sum()
    reference_z = (torch.logsumexp(logits, dim=-1).square()[active] * weights).sum() / weight_sum
    assert float(load_balance.item()) == pytest.approx(float(reference_lb.item()), abs=1e-6)
    assert float(z_loss.item()) == pytest.approx(float(reference_z.item()), abs=1e-6)

    routed_default, aux_default = moe(x, mask, token_weights=token_weights)
    assert torch.allclose(routed, routed_default, atol=1e-6)
    assert float(aux_default.item()) == pytest.approx(
        float((load_balance + 0.25 * z_loss).item()), abs=1e-6
    )
    assert routed.shape == (2, 3, dim)

    # Zero-weight row must not change the auxiliary loss or its router gradient.
    moe.zero_grad(set_to_none=True)
    load_balance.backward(retain_graph=True)
    weighted_grad = moe.router.weight.grad.detach().clone()
    weighted_x_grad = x.grad.detach().clone()
    moe.zero_grad(set_to_none=True)
    single_lb = moe(
        x[:1],
        mask[:1],
        token_weights=token_weights[:1],
        return_components=True,
    )[1]
    single_lb.backward()
    single_grad = moe.router.weight.grad.detach().clone()
    assert torch.allclose(weighted_grad, single_grad, atol=1e-6)

    # Independent reference autograd parity for the weighted router gradient.
    x_ref = x.detach().clone().requires_grad_(True)
    flat_ref = x_ref.reshape(-1, dim)
    logits_ref = flat_ref @ moe.router.weight.detach().T
    probs_ref = torch.softmax(logits_ref, dim=-1)
    _, top_ref = torch.topk(probs_ref, 1, dim=-1)
    counts_ref = torch.zeros(2)
    counts_ref.scatter_add_(0, top_ref[:, 0][active], weights)
    mean_probs_ref = (probs_ref[active] * weights.unsqueeze(-1)).sum(dim=0) / weight_sum
    ref_lb_tensor = 2 * (mean_probs_ref * (counts_ref / weight_sum)).sum()
    ref_lb_tensor.backward()
    assert torch.allclose(
        weighted_x_grad.reshape(-1, dim)[active],
        x_ref.grad.reshape(-1, dim)[active],
        atol=1e-6,
    )
    assert bool(torch.isfinite(weighted_x_grad).all())


def test_model_moe_loss_weights_are_independent_and_lm_weight_masked():
    payload = _TINY.to_dict()
    payload.pop("protocol_version", None)
    payload.update(
        {
            "moe_aux_weight": 0.5,
            "moe_z_loss_weight": 0.25,
            "value_loss_weight": 0.0,
            "world_loss_weight": 0.0,
        }
    )
    config = CoreConfig(**payload)
    torch.manual_seed(11)
    model = SynapseHybridCore(config)
    model.eval()
    ids = torch.randint(1, 60, (2, 6))
    labels = ids.clone()
    output = model(ids, labels=labels)
    expected_aux = 0.5 * output["moe_aux_loss"] + 0.25 * output["moe_z_loss"]
    assert float((output["loss"] - output["lm_loss"]).item()) == pytest.approx(
        float(expected_aux.item()), abs=1e-5
    )

    # lm_weight=0 row (rejected example) must not change aux/z loss values.
    with torch.no_grad():
        masked_output = model(ids, labels=labels, lm_weight=torch.tensor([1.0, 0.0]))
        single_output = model(ids[:1], labels=labels[:1], lm_weight=torch.tensor([1.0]))
    assert float(masked_output["moe_aux_loss"].item()) == pytest.approx(
        float(single_output["moe_aux_loss"].item()), abs=1e-6
    )
    assert float(masked_output["moe_z_loss"].item()) == pytest.approx(
        float(single_output["moe_z_loss"].item()), abs=1e-6
    )


def test_qk_clip_bounds_attention_logits_matches_reference_and_gradients():
    torch.manual_seed(19)
    tau = 2.0
    config = CoreConfig(
        dim=16,
        layers=1,
        heads=2,
        max_seq_len=16,
        experts=2,
        expert_hidden=24,
        top_k=1,
        qk_clip_tau=tau,
    )
    attention = CausalSelfAttention(16, 2, 16, dropout=0.0, config=config)
    attention.eval()
    with torch.no_grad():
        attention.qkv.weight.mul_(25.0)
    x = torch.randn(2, 7, 16, requires_grad=True)
    mask = torch.ones((2, 7), dtype=torch.bool)
    mask[0, 5:] = False
    output = attention(x, mask)
    assert attention.last_pre_clip_max_logit > tau
    assert attention.last_max_logit <= tau + 1e-4
    assert bool(torch.isfinite(output).all())

    # Independent reference: manual projections, causal/key mask, scale bound,
    # softmax, value mixing and output projection.
    reference_x = x.detach().clone().requires_grad_(True)
    batch, steps, _ = reference_x.shape
    projected = attention.qkv(reference_x).reshape(batch, steps, 3, 2, 8)
    projected = projected.permute(2, 0, 3, 1, 4)
    query, key, value = projected[0], projected[1], projected[2]
    scores = torch.matmul(query, key.transpose(-2, -1)) / math.sqrt(8.0)
    causal = torch.tril(torch.ones(steps, steps, dtype=torch.bool))
    scores = scores.masked_fill(~causal, float("-inf"))
    scores = scores.masked_fill(~mask[:, None, None, :].bool(), float("-inf"))
    finite_scores = scores[torch.isfinite(scores)]
    max_abs = finite_scores.detach().abs().max()
    scale = torch.clamp(torch.tensor(tau) / max_abs.clamp_min(1e-30), max=1.0)
    scores = scores * scale
    weights = torch.softmax(scores, dim=-1)
    weights = torch.nan_to_num(weights, nan=0.0)
    reference = torch.matmul(weights, value)
    reference = reference.transpose(1, 2).reshape(batch, steps, 16)
    reference = attention.proj(reference)
    assert torch.allclose(output, reference, atol=1e-5)

    output.sum().backward()
    reference.sum().backward()
    assert x.grad is not None and torch.isfinite(x.grad).all()
    assert torch.allclose(x.grad, reference_x.grad, atol=1e-5)
    assert torch.count_nonzero(x.grad) > 0


def test_muon_momentum_lerp_matches_reference_update():
    torch.manual_seed(23)
    param = torch.nn.Parameter(torch.randn(4, 4))
    manual = param.detach().clone()
    optimizer = HybridMuonOptimizer(
        [param],
        lr=0.1,
        momentum=0.9,
        weight_decay=0.0,
        ns_steps=3,
    )
    buffer = torch.zeros_like(manual)
    gradients = [torch.randn(4, 4) for _ in range(3)]
    for step, gradient in enumerate(gradients):
        param.grad = gradient.clone()
        optimizer.step()
        buffer = 0.9 * buffer + 0.1 * gradient
        update = newton_schulz_orthogonalize(buffer, steps=3) * 0.1
        manual = manual - update
        assert torch.allclose(param.detach(), manual, atol=1e-5), step
        state_buffer = optimizer.state[param]["momentum_buffer"]
        assert torch.allclose(state_buffer, buffer, atol=1e-6)


def test_gradient_accumulation_matches_combined_batch_token_mean():
    base_config = CoreConfig(
        dim=16,
        layers=2,
        heads=2,
        max_seq_len=16,
        experts=2,
        expert_hidden=24,
        top_k=1,
        moe_aux_weight=0.0,
        moe_z_loss_weight=0.0,
        value_loss_weight=0.0,
        world_loss_weight=0.0,
    )
    torch.manual_seed(29)
    model = SynapseHybridCore(base_config)
    model.train()

    torch.manual_seed(31)
    micro1 = torch.randint(1, 100, (2, 5))
    micro2 = torch.randint(1, 100, (1, 7))
    # Combined batch with right padding to max length 7.
    combined = torch.full((3, 7), PAD_ID, dtype=torch.long)
    combined[0, :5] = micro1[0]
    combined[1, :5] = micro1[1]
    combined[2, :7] = micro2[0]
    labels = combined.clone()
    labels[0, 5:] = -100
    labels[1, 5:] = -100
    mask = torch.zeros((3, 7), dtype=torch.bool)
    mask[0, :5] = True
    mask[1, :5] = True
    mask[2, :7] = True

    model.zero_grad(set_to_none=True)
    combined_output = model(combined, attention_mask=mask, labels=labels)
    combined_output["loss"].backward()
    combined_grads = {
        name: parameter.grad.detach().clone()
        for name, parameter in model.named_parameters()
        if parameter.grad is not None
    }
    token_counts = (4, 4, 6)
    assert combined_output["supervised_lm_tokens"] == sum(token_counts)
    assert float(combined_output["lm_weight_sum"].item()) == pytest.approx(sum(token_counts))

    model.zero_grad(set_to_none=True)
    out1 = model(micro1, labels=micro1.clone())
    out2 = model(micro2, labels=micro2.clone())
    t1, t2 = out1["supervised_lm_tokens"], out2["supervised_lm_tokens"]
    assert (t1, t2) == (8, 6)
    total = t1 + t2
    (out1["loss"] * (t1 / total) + out2["loss"] * (t2 / total)).backward()
    for name, parameter in model.named_parameters():
        if name in combined_grads:
            assert parameter.grad is not None, name
            assert torch.allclose(parameter.grad, combined_grads[name], atol=1e-5, rtol=1e-4), name


def _seed_store(workspace, count: int = 8) -> ExperienceStore:
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for index in range(count):
        store.append(
            ExperienceRecord(
                task_id=f"p0-{index}",
                objective=f"Explain {index}",
                provider="opencode",
                model="opencode/teacher",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={
                    "training_text": (
                        f"User: Explain {index}\nAssistant: Feature {index} uses the single gate."
                    )
                },
                provenance={"source": "http_task"},
                created_at=f"2026-12-25T06:0{index}:00+00:00",
            )
        )
    return store


def test_token_accounting_includes_accumulation_in_manifest(tmp_path):
    workspace = tmp_path / "tokens"
    store = _seed_store(workspace)
    try:
        result = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=CoreTrainConfig(
                steps=2,
                batch_size=4,
                learning_rate=5e-3,
                seed=7,
                validation_fraction=0.25,
                max_examples=16,
                min_training_examples=2,
                min_validation_examples=1,
                gradient_accumulation_steps=2,
            ),
        )
        assert result["status"] == "completed", result
        engine = result["manifest"]["training_engine"]
        history = result["manifest"]["step_history"]
        tokens = engine["tokens"]
        assert tokens["optimizer_steps"] == 2
        assert tokens["micro_batches"] == 4
        assert tokens["supervised_lm_tokens_total"] == sum(item["lm_tokens"] for item in history)
        assert tokens["supervised_lm_tokens_per_step"] == [item["lm_tokens"] for item in history]
        assert all(item["lm_tokens"] > 0 and item["micro_batches"] == 2 for item in history)
        scaling = result["manifest"]["scaling_law_report"]
        assert [row["tokens"] for row in scaling["observations"]] == [
            max(1, item["cumulative_lm_tokens"]) for item in history
        ]
        assert "gradient_accumulation_steps" not in scaling["compute_proxy"]
    finally:
        store.close()


def test_stability_report_is_preserved_on_blocked_training(tmp_path, monkeypatch):
    # Early corpus block still carries a stability report (steps_completed=0).
    empty_workspace = tmp_path / "empty"
    empty_store = ExperienceStore(empty_workspace / ".synapse" / "experience.sqlite3")
    try:
        blocked = train_core(
            empty_workspace,
            empty_store,
            owner_approved=True,
            model_config=_TINY,
            train_config=CoreTrainConfig(
                steps=1,
                batch_size=2,
                max_examples=8,
                min_training_examples=2,
                min_validation_examples=1,
            ),
        )
        assert blocked["status"] == "blocked"
        stability = blocked["training_engine"]["stability"]
        assert stability["steps_completed"] == 0
        assert stability["blocked"] is True
        assert stability["loss_finite"] is True
        assert "not_enough_verified_training_examples" in blocked["blockers"]
    finally:
        empty_store.close()

    # Non-finite training loss blocks the candidate and keeps the live report.
    workspace = tmp_path / "nan"
    store = _seed_store(workspace)
    original_forward = SynapseHybridCore.forward

    def poisoned_forward(self, *args, **kwargs):
        output = original_forward(self, *args, **kwargs)
        if kwargs.get("labels") is not None:
            output["loss"] = output["loss"] * float("nan")
        return output

    monkeypatch.setattr(SynapseHybridCore, "forward", poisoned_forward)
    try:
        result = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=CoreTrainConfig(
                steps=2,
                batch_size=2,
                validation_fraction=0.25,
                max_examples=16,
                min_training_examples=2,
                min_validation_examples=1,
            ),
        )
        assert result["status"] == "blocked"
        assert result["blockers"] == ["non_finite_training_loss"]
        assert result["trained"] is False
        stability = result["training_engine"]["stability"]
        assert stability["loss_finite"] is False
        assert stability["blocked"] is True
        assert stability["blocked_reason"] == "non_finite_training_loss"
        assert stability["steps_completed"] == 0
        assert CoreRegistry(workspace).list_versions() == []
    finally:
        store.close()
