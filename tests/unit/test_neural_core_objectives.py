"""Unit tests for the diagnostics-only own-core learning objectives."""

from __future__ import annotations

import json
import math

import pytest

torch = pytest.importorskip("torch")

import torch.nn.functional as F  # noqa: E402

from synapse.neural_core.objectives import (
    PROTOCOL_VERSION,
    SparseAutoencoder,
    bradley_terry_preference_loss,
    fit_power_law,
    group_relative_advantages,
    multi_token_prediction_loss,
    preference_accuracy,
    principle_gate,
    sae_interpretability_report,
    scaling_law_report,
)

pytestmark = pytest.mark.unit


def test_protocol_version_is_stable():
    assert PROTOCOL_VERSION == "1.0"


def test_bradley_terry_closed_form_monotonicity_and_gradient():
    positive = torch.tensor([2.0, -1.0], requires_grad=True)
    negative = torch.tensor([1.0, 0.0])
    loss = bradley_terry_preference_loss(positive, negative)

    assert torch.is_tensor(loss) and loss.ndim == 0
    expected = -torch.log(torch.sigmoid(positive.detach() - negative)).mean()
    assert float(loss.item()) == pytest.approx(float(expected.item()), abs=1e-6)
    loss.backward()
    assert positive.grad is not None
    assert bool(torch.isfinite(positive.grad).all())

    by_margin = [
        float(bradley_terry_preference_loss(torch.tensor([delta]), torch.tensor([0.0])).item())
        for delta in (-3.0, -1.0, 0.0, 1.0, 3.0)
    ]
    assert all(later < earlier for earlier, later in zip(by_margin, by_margin[1:]))
    assert by_margin[2] == pytest.approx(math.log(2.0), abs=1e-6)

    # P0 fix: stable softplus form replaces sigmoid().clamp_min(eps).log(),
    # keeping an exact closed form and a non-zero gradient in the saturated
    # region instead of capping the loss at -log(eps) with zero gradient.
    eps = 1e-4
    saturated_input = torch.tensor([-1000.0], requires_grad=True)
    saturated = bradley_terry_preference_loss(saturated_input, torch.tensor([0.0]), eps=eps)
    assert torch.isfinite(saturated)
    assert float(saturated.item()) == pytest.approx(1000.0, abs=1e-2)
    saturated.backward()
    assert torch.isfinite(saturated_input.grad).all()
    assert float(saturated_input.grad.abs().item()) == pytest.approx(1.0, abs=1e-4)


def test_bradley_terry_rejects_bad_shapes_empty_non_finite_and_invalid_eps():
    with pytest.raises(ValueError, match="same shape"):
        bradley_terry_preference_loss(torch.zeros(2), torch.zeros(3))
    with pytest.raises(ValueError, match="must not be empty"):
        bradley_terry_preference_loss(torch.empty(0), torch.empty(0))
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValueError, match="contains non-finite values"):
            bradley_terry_preference_loss(torch.tensor([bad]), torch.zeros(1))
    with pytest.raises(ValueError, match="floating-point tensor"):
        bradley_terry_preference_loss(torch.zeros(2, dtype=torch.long), torch.zeros(2))
    for eps in (0.0, -1.0, float("nan")):
        with pytest.raises(ValueError, match="eps"):
            bradley_terry_preference_loss(torch.zeros(2), torch.zeros(2), eps=eps)


def test_preference_accuracy_counts_ties_as_incorrect():
    positive = torch.tensor([1.0, 0.0, 0.0, 2.0])
    negative = torch.tensor([0.0, 0.0, 1.0, 1.0])
    value = preference_accuracy(positive, negative)
    assert isinstance(value, float)
    assert value == pytest.approx(0.5)
    assert preference_accuracy(torch.empty(0), torch.empty(0)) == 0.0
    with pytest.raises(ValueError, match="same shape"):
        preference_accuracy(torch.zeros(2), torch.zeros(3))
    with pytest.raises(ValueError, match="contains non-finite values"):
        preference_accuracy(torch.tensor([float("nan")]), torch.zeros(1))


def test_group_relative_advantages_are_diagnostic_only_plain_floats():
    """GRPO-style advantages are diagnostic-only here: a deterministic
    normalization of existing rewards reported as plain Python floats, with no
    policy-gradient update, no learned critic and no weight change.
    """
    rewards = torch.tensor([1.0, 2.0, 3.0, 4.0])
    advantages = group_relative_advantages(rewards)

    assert isinstance(advantages, list)
    assert all(type(value) is float for value in advantages)
    assert len(advantages) == 4
    assert sum(advantages) / len(advantages) == pytest.approx(0.0, abs=1e-9)
    assert advantages == pytest.approx(group_relative_advantages([1.0, 2.0, 3.0, 4.0]))
    assert group_relative_advantages([3.0, 3.0, 3.0]) == [0.0, 0.0, 0.0], "std=0 -> zeros"
    assert group_relative_advantages([]) == []
    with pytest.raises(ValueError, match="contains non-finite values"):
        group_relative_advantages([1.0, float("nan")])
    with pytest.raises(ValueError, match="eps"):
        group_relative_advantages([1.0, 2.0], eps=0.0)


def test_multi_token_prediction_uniform_logits_and_ignore_index_zero_weight():
    """Masking is implemented through ``ignore_index`` inside a summed
    cross-entropy (zero weight for ignored positions), so an entirely ignored
    example contributes no loss; there is no explicit per-example weight API.
    """
    vocab = 5
    logits = torch.zeros(2, 4, vocab, requires_grad=True)
    labels = torch.tensor([[1, 2, 3, 4], [4, 3, 2, 1]])
    loss = multi_token_prediction_loss(logits, labels)

    assert loss.ndim == 0
    assert float(loss.item()) == pytest.approx(math.log(vocab), abs=1e-6)
    loss.backward()
    assert bool(torch.isfinite(logits.grad).all())

    masked_labels = labels.clone()
    masked_labels[1] = -100
    masked = multi_token_prediction_loss(
        logits.detach().clone().requires_grad_(True), masked_labels
    )
    assert float(masked.item()) == pytest.approx(math.log(vocab), abs=1e-6)


def test_multi_token_prediction_is_token_weighted_mean_over_offsets():
    torch.manual_seed(3)
    vocab = 5
    logits = torch.randn(2, 4, vocab, requires_grad=True)
    labels = torch.tensor([[1, 2, 3, 4], [4, 3, -100, 1]])

    value = multi_token_prediction_loss(logits, labels)
    per_offset = []
    valid = 0
    for offset in (1, 2):
        predictions = logits[:, : 4 - offset, :].reshape(-1, vocab).float()
        targets = labels[:, offset:4].reshape(-1)
        per_offset.append(F.cross_entropy(predictions, targets, ignore_index=-100, reduction="sum"))
        valid += int((targets != -100).sum().item())
    expected = sum(per_offset) / valid

    assert valid == 8
    assert float(value.item()) == pytest.approx(float(expected.item()), abs=1e-5)
    value.backward()
    assert bool(torch.isfinite(logits.grad).all())


def test_multi_token_prediction_short_sequence_and_all_ignored_are_differentiable_zeros():
    short_logits = torch.randn(1, 1, 5, requires_grad=True)
    short_labels = torch.tensor([[1]])
    short = multi_token_prediction_loss(short_logits, short_labels)
    assert float(short.item()) == 0.0
    assert short.requires_grad and short.grad_fn is not None
    short.backward()
    assert torch.equal(short_logits.grad, torch.zeros_like(short_logits))

    logits = torch.randn(1, 4, 5, requires_grad=True)
    all_ignored = multi_token_prediction_loss(logits, torch.full((1, 4), -100))
    assert float(all_ignored.item()) == 0.0
    assert all_ignored.grad_fn is not None
    all_ignored.backward()
    assert bool(torch.isfinite(logits.grad).all())
    assert (
        float(multi_token_prediction_loss(logits.detach(), short_labels, offsets=(9,)).item())
        == 0.0
    )


def test_multi_token_prediction_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="outside the logits vocabulary"):
        multi_token_prediction_loss(torch.zeros(1, 3, 2), torch.tensor([[0, 5, 1]]))
    with pytest.raises(ValueError, match="labels must hold integer token ids"):
        multi_token_prediction_loss(torch.zeros(1, 3, 2), torch.ones(1, 3))
    with pytest.raises(ValueError, match="logits must have shape"):
        multi_token_prediction_loss(torch.zeros(2, 3), torch.zeros(1, 3, dtype=torch.long))
    with pytest.raises(ValueError, match="share the batch dimension"):
        multi_token_prediction_loss(torch.zeros(2, 3, 2), torch.zeros(1, 3, dtype=torch.long))
    with pytest.raises(ValueError, match="labels must be a tensor of shape"):
        multi_token_prediction_loss(torch.zeros(1, 3, 2), torch.zeros(1, 3, 1, dtype=torch.long))
    with pytest.raises(ValueError, match="offsets must be positive integers"):
        multi_token_prediction_loss(
            torch.zeros(1, 3, 2), torch.zeros(1, 3, dtype=torch.long), offsets=(0,)
        )
    with pytest.raises(ValueError, match="ignore_index must be an integer"):
        multi_token_prediction_loss(
            torch.zeros(1, 3, 2), torch.zeros(1, 3, dtype=torch.long), ignore_index=1.0
        )
    with pytest.raises(ValueError, match="logits contains non-finite values"):
        multi_token_prediction_loss(
            torch.full((1, 3, 2), float("nan")), torch.zeros(1, 3, dtype=torch.long)
        )
    with pytest.raises(ValueError, match="vocabulary dimension must be positive"):
        multi_token_prediction_loss(torch.empty(1, 3, 0), torch.zeros(1, 3, dtype=torch.long))


def test_sparse_autoencoder_loss_backward_gives_finite_gradients():
    torch.manual_seed(5)
    sae = SparseAutoencoder(4, 6)
    assert sae.PROTOCOL_VERSION == PROTOCOL_VERSION
    x = torch.randn(3, 4)
    reconstruction, latent = sae(x)
    assert reconstruction.shape == x.shape
    assert latent.shape == (3, 6)

    loss = sae.loss(x, l1_weight=0.02)
    assert loss.ndim == 0
    expected = F.mse_loss(reconstruction, x) + 0.02 * latent.abs().mean()
    assert float(loss.item()) == pytest.approx(float(expected.item()), abs=1e-6)
    loss.backward()
    for param in sae.parameters():
        assert param.grad is not None
        assert bool(torch.isfinite(param.grad).all())

    with pytest.raises(ValueError, match="l1_weight"):
        sae.loss(x, l1_weight=-0.1)
    with pytest.raises(ValueError, match="x last dimension"):
        sae.loss(torch.randn(3, 5), l1_weight=0.0)
    with pytest.raises(ValueError, match="features must be a positive integer"):
        SparseAutoencoder(0, 3)


def test_sae_interpretability_report_exposes_aggregates_only():
    torch.manual_seed(9)
    latent = torch.relu(torch.randn(4, 6))
    report = sae_interpretability_report(latent, top_k=3)
    json.dumps(report, sort_keys=True)

    assert set(report) == {
        "protocol_version",
        "latent_dim",
        "num_entries",
        "active_fraction",
        "mean_l1",
        "top_k",
        "top_activations",
    }
    assert report["protocol_version"] == PROTOCOL_VERSION
    assert report["latent_dim"] == 6
    assert report["num_entries"] == 24
    assert report["top_k"] == 3
    assert 0.0 <= report["active_fraction"] <= 1.0
    assert report["mean_l1"] == pytest.approx(float(latent.abs().mean().item()), abs=1e-5)

    top = report["top_activations"]
    assert len(top) == 3
    assert all(set(item) == {"index", "mean_activation"} for item in top)
    assert all(isinstance(item["mean_activation"], float) for item in top)
    means = [item["mean_activation"] for item in top]
    assert means == sorted(means, reverse=True)
    column_means = latent.mean(dim=0).tolist()
    for item in top:
        assert item["mean_activation"] == pytest.approx(column_means[item["index"]], abs=1e-5)

    empty = sae_interpretability_report(torch.empty(0, 6))
    assert empty["num_entries"] == 0
    assert empty["active_fraction"] == 0.0 and empty["mean_l1"] == 0.0
    assert empty["top_activations"] == []
    with pytest.raises(ValueError, match="latent must have at least one dimension"):
        sae_interpretability_report(torch.tensor(1.0))
    with pytest.raises(ValueError, match="top_k"):
        sae_interpretability_report(latent, top_k=0)
    with pytest.raises(ValueError, match="contains non-finite values"):
        sae_interpretability_report(torch.tensor([[float("inf")]]))


def test_fit_power_law_recovers_synthetic_exponent_and_reports_honest_false():
    compute = [1e-4, 1e-3, 1e-2, 1e-1, 1.0]
    pairs = [(value, 0.5 * value**-0.3 + 0.1) for value in compute]
    result = fit_power_law(pairs)

    assert result["fitted"] is True
    assert result["protocol_version"] == PROTOCOL_VERSION
    assert result["observations"] == 5
    assert result["b"] == pytest.approx(-0.3, abs=0.02)
    assert result["a"] == pytest.approx(0.5, abs=0.02)
    assert result["c"] == pytest.approx(0.1, abs=0.01)
    assert result["r2"] > 0.99
    assert "method" in result

    short = fit_power_law(pairs[:2])
    assert short["fitted"] is False
    assert short["observations"] == 2
    assert "insufficient" in short["reason"]

    for bad in (
        [(1.0, 1.0), (1.0, 2.0), (1.0, 3.0)],
        [(1.0, 1.0), (2.0, float("nan")), (3.0, 1.0)],
        [(0.0, 1.0), (2.0, 1.0), (3.0, 1.0)],
    ):
        honest = fit_power_law(bad)
        assert honest["fitted"] is False
        assert isinstance(honest["reason"], str) and honest["reason"]
    with pytest.raises(ValueError, match="epsilon"):
        fit_power_law(pairs, epsilon=0.0)


def test_scaling_law_report_is_empirical_only_with_honest_fit():
    report = scaling_law_report([10, 20, 30], [100, 200, 300], [2.0, 1.8, 1.7])
    json.dumps(report, sort_keys=True)

    assert report["protocol_version"] == PROTOCOL_VERSION
    assert report["count"] == 3
    assert report["observations"] == [
        {"parameters": 10, "tokens": 100, "loss": 2.0},
        {"parameters": 20, "tokens": 200, "loss": 1.8},
        {"parameters": 30, "tokens": 300, "loss": 1.7},
    ]
    assert report["parameter_range"] == [10, 30]
    assert report["token_range"] == [100, 300]
    assert report["loss_range"] == [1.7, 2.0]
    assert "6*N*D" in report["compute_proxy"]
    assert isinstance(report["power_law_fit"]["fitted"], bool)
    assert isinstance(report["note"], str)
    note = report["note"].lower()
    assert "empirical" in note
    assert "not theorems" in note
    assert "no extrapolation" in note

    short = scaling_law_report([10], [100], [2.0])
    assert short["power_law_fit"]["fitted"] is False
    assert "insufficient" in short["power_law_fit"]["reason"]
    with pytest.raises(ValueError, match="equal length"):
        scaling_law_report([10], [100], [1.0, 2.0])
    with pytest.raises(ValueError, match="finite number"):
        scaling_law_report([10], [100], [float("nan")])


def test_principle_gate_rejects_without_echoing_text_and_is_deterministic():
    secret = "API_KEY=topsecretvalue"
    oversize = "z" * 30
    texts = ["clean one", secret, oversize, 42, "clean two", None]
    result = principle_gate(texts, max_chars=10)

    assert result["protocol_version"] == PROTOCOL_VERSION
    assert result["total"] == 6
    assert result["accepted"] == ["clean one", "clean two"]
    assert result["rejected"] == [1, 2, 3, 5]
    assert result["reasons"] == {"forbidden_substring": 1, "oversize": 1, "not_a_string": 2}
    serialized = json.dumps(result, sort_keys=True)
    assert secret.lower() not in serialized
    assert oversize not in serialized
    assert principle_gate(texts, max_chars=10) == result

    custom = principle_gate(["ok", "BLOCK=me"], forbidden=("block=",), max_chars=100)
    assert custom["accepted"] == ["ok"]
    assert custom["reasons"]["forbidden_substring"] == 1
    with pytest.raises(ValueError, match="texts must be a list"):
        principle_gate("not a list")
    with pytest.raises(ValueError, match="max_chars"):
        principle_gate([], max_chars=0)
    with pytest.raises(ValueError, match="forbidden must be a tuple"):
        principle_gate([], forbidden="api_key=")
    with pytest.raises(ValueError, match="non-empty strings"):
        principle_gate([], forbidden=("",))
