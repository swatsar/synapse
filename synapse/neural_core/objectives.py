"""Diagnostics-only learning objectives for the experimental own neural core.

This module collects small, self-contained implementations of publicly described
ideas used across modern LLM training (OpenAI preference modeling / scaling laws,
Anthropic Constitutional/RLAIF-style data checks and sparse-autoencoder
interpretability, Qwen/DeepSeek multi-token prediction, DeepSeek GRPO-style
group-relative advantages, Kimi-style long-context evaluation practice). It is
**stage-3 own-core research plumbing, not a training or RL loop**: every function
is a pure diagnostic or a loss tensor for the caller to use. Nothing here writes
files, calls the network, edits base weights, activates or promotes a model,
approves its own outputs, or updates a policy by RL. Only torch + stdlib are used
(no scipy), and every report is JSON-safe.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

import torch
import torch.nn.functional as F

PROTOCOL_VERSION = "1.0"

# Deterministic number of non-negative offset candidates used by fit_power_law.
_POWER_LAW_C_GRID_STEPS = 16


def _positive_float(value: float, name: str) -> float:
    """Validate a finite, strictly positive scalar configuration value."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return number


def _finite_tensor(tensor: torch.Tensor, name: str, *, floating: bool = True) -> torch.Tensor:
    """Reject non-tensor, non-float (when requested) and non-finite inputs."""
    if not torch.is_tensor(tensor):
        raise ValueError(f"{name} must be a torch.Tensor")
    if floating and not tensor.is_floating_point():
        raise ValueError(f"{name} must be a floating-point tensor")
    if not bool(torch.isfinite(tensor).all().item()):
        raise ValueError(f"{name} contains non-finite values")
    return tensor


def _finite_scalar(tensor: torch.Tensor, name: str) -> torch.Tensor:
    """Return a scalar loss only when it is finite."""
    if tensor.ndim != 0 or not bool(torch.isfinite(tensor).all().item()):
        raise ValueError(f"{name} produced a non-scalar or non-finite result")
    return tensor


def bradley_terry_preference_loss(
    positive_scores: torch.Tensor,
    negative_scores: torch.Tensor,
    *,
    eps: float = 1e-8,
) -> torch.Tensor:
    """Bradley-Terry preference loss over a pair of reward-model scores.

    The Bradley-Terry model states
    ``P(y1 > y2 | x) = sigma(r(x, y1) - r(x, y2))``; the negative log-likelihood
    of the preferred (``positive_scores``) completion is therefore
    ``-log(sigma(r_pos - r_neg))``, averaged over all pairs in the tensors.

    ``eps`` is retained for API compatibility and validated (positive, finite)
    but no longer clamps the sigmoid: the loss is computed as the numerically
    stable ``softplus(-(r_pos - r_neg))``, which equals ``-log(sigma(delta))``
    analytically while keeping a non-zero gradient in the saturated region.
    ``-log(sigma(delta))`` via ``sigmoid().clamp_min(eps).log()`` killed the
    gradient there (P0 audit finding). Inputs must be finite, floating-point
    tensors of equal, non-empty shape. Returns a scalar, differentiable tensor;
    no reward model is trained or updated here.
    """
    _positive_float(eps, "eps")
    pos = _finite_tensor(positive_scores, "positive_scores")
    neg = _finite_tensor(negative_scores, "negative_scores")
    if pos.shape != neg.shape:
        raise ValueError("positive_scores and negative_scores must have the same shape")
    if pos.numel() == 0:
        raise ValueError("preference scores must not be empty")
    return _finite_scalar(F.softplus(neg - pos).mean(), "preference loss")


def preference_accuracy(positive_scores: torch.Tensor, negative_scores: torch.Tensor) -> float:
    """Fraction of pairs where the preferred score exceeds the dispreferred one.

    Ties count as incorrect. Returns a plain Python float (empty input gives
    ``0.0``), suitable for JSON reports; the inputs are never modified.
    """
    pos = _finite_tensor(positive_scores, "positive_scores")
    neg = _finite_tensor(negative_scores, "negative_scores")
    if pos.shape != neg.shape:
        raise ValueError("positive_scores and negative_scores must have the same shape")
    if pos.numel() == 0:
        return 0.0
    value = float((pos > neg).to(torch.float64).mean().item())
    if not math.isfinite(value):
        raise ValueError("preference accuracy produced a non-finite result")
    return value


def group_relative_advantages(
    rewards: torch.Tensor | list[float],
    *,
    eps: float = 1e-8,
) -> list[float]:
    """GRPO-style group-relative advantages over **existing** rewards.

    For a group of rewards ``r`` this computes ``A_i = (r_i - mean(r)) /
    (std(r) + eps)`` with the population standard deviation (``unbiased=False``).
    This is a deterministic *diagnostic* normalization for reporting or offline
    analysis: it is **not** a policy-gradient RL update, does not sample actions,
    does not estimate a baseline from a learned critic, and does not change any
    weights. Returns plain Python floats (empty input gives ``[]``) for JSON.
    """
    _positive_float(eps, "eps")
    if torch.is_tensor(rewards):
        values = rewards.detach().to(torch.float64).reshape(-1)
    else:
        try:
            values = torch.tensor(list(rewards), dtype=torch.float64)
        except (TypeError, ValueError, RuntimeError) as exc:
            raise ValueError(f"rewards must be a tensor or a list of floats: {exc}") from exc
    values = _finite_tensor(values, "rewards")
    if values.numel() == 0:
        return []
    spread = torch.std(values, unbiased=False)
    advantages = (values - values.mean()) / (spread + eps)
    if not bool(torch.isfinite(advantages).all().item()):
        raise ValueError("group-relative advantages produced non-finite values")
    return [float(value) for value in advantages.cpu().tolist()]


def multi_token_prediction_loss(
    logits: torch.Tensor,
    labels: torch.Tensor,
    *,
    offsets: Iterable[int] = (1, 2),
    ignore_index: int = -100,
) -> torch.Tensor:
    """Multi-token-prediction diagnostic loss over shifted next-token targets.

    ``logits`` has shape ``[B, T, V]`` and predicts the next token at every
    position; ``labels`` has shape ``[B, T]`` holding the token ids. For each
    positive ``offset`` (default ``(1, 2)``), the target ``labels[:, offset:]`` is
    compared with ``logits[:, :-offset, :]`` using cross-entropy with
    ``ignore_index`` masked out. The returned value is the token-weighted mean
    cross-entropy over all valid positions of all offsets; if there are no valid
    positions it is a differentiable finite zero. Inputs are checked to be
    finite, integer labels must be in vocabulary range, and the result is
    checked to be finite. This is only a loss tensor: no optimizer step or
    weight change happens here.
    """
    logits = _finite_tensor(logits, "logits")
    if logits.ndim != 3:
        raise ValueError("logits must have shape [B, T, V]")
    if not torch.is_tensor(labels) or labels.ndim != 2:
        raise ValueError("labels must be a tensor of shape [B, T]")
    if labels.is_floating_point() or labels.is_complex():
        raise ValueError("labels must hold integer token ids")
    if logits.shape[0] != labels.shape[0]:
        raise ValueError("logits and labels must share the batch dimension")
    if not isinstance(ignore_index, int) or isinstance(ignore_index, bool):
        raise ValueError("ignore_index must be an integer")

    try:
        candidates = [int(offset) for offset in offsets]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"offsets must be an iterable of positive integers: {exc}") from exc
    if any(isinstance(offset, bool) or offset < 1 for offset in candidates):
        raise ValueError("offsets must be positive integers")
    offsets_tuple = tuple(sorted(set(candidates)))

    vocab = logits.shape[2]
    if vocab < 1:
        raise ValueError("logits vocabulary dimension must be positive")
    seq_len = min(int(logits.shape[1]), int(labels.shape[1]))
    total_loss = logits.reshape(-1)[:1].sum() * 0.0
    valid_count = 0
    for offset in offsets_tuple:
        usable = seq_len - offset
        if usable <= 0:
            continue
        predictions = logits[:, :usable, :].reshape(-1, vocab).float()
        targets = labels[:, offset:seq_len].to(torch.long).reshape(-1)
        active = targets != ignore_index
        if not bool(active.any().item()):
            continue
        out_of_range = (targets[active] < 0) | (targets[active] >= vocab)
        if bool(out_of_range.any().item()):
            raise ValueError("labels contain token ids outside the logits vocabulary")
        total_loss = total_loss + F.cross_entropy(
            predictions,
            targets,
            ignore_index=ignore_index,
            reduction="sum",
        )
        valid_count += int(active.sum().item())
    if valid_count == 0:
        return _finite_scalar(total_loss, "multi-token prediction loss")
    return _finite_scalar(total_loss / valid_count, "multi-token prediction loss")


class SparseAutoencoder(torch.nn.Module):
    """Tiny ReLU sparse autoencoder for interpretability diagnostics.

    Encoder ``Linear(features, hidden)`` -> ReLU latent -> decoder
    ``Linear(hidden, features)``. The module is inert until the caller decides
    what to do with its loss; nothing is registered, activated or persisted.
    """

    PROTOCOL_VERSION = PROTOCOL_VERSION

    def __init__(self, features: int, hidden: int) -> None:
        super().__init__()
        for name, value in (("features", features), ("hidden", hidden)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self.features = features
        self.hidden = hidden
        self.encoder = torch.nn.Linear(features, hidden)
        self.relu = torch.nn.ReLU()
        self.decoder = torch.nn.Linear(hidden, features)

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Return ``(reconstruction, latent)`` for a finite input tensor."""
        x = _finite_tensor(x, "x")
        if x.ndim < 1:
            raise ValueError("x must have at least one dimension")
        if x.shape[-1] != self.features:
            raise ValueError(f"x last dimension must be {self.features}")
        if x.dtype != self.encoder.weight.dtype:
            x = x.to(self.encoder.weight.dtype)
        latent = self.relu(self.encoder(x))
        reconstruction = self.decoder(latent)
        _finite_tensor(latent, "SAE latent")
        _finite_tensor(reconstruction, "SAE reconstruction")
        return reconstruction, latent

    def loss(self, x: torch.Tensor, *, l1_weight: float) -> torch.Tensor:
        """MSE reconstruction loss plus ``l1_weight * mean(|latent|)`` sparsity.

        ``l1_weight`` must be finite and non-negative. Returns a scalar,
        differentiable tensor; the caller owns any optimizer step.
        """
        if isinstance(l1_weight, bool) or not isinstance(l1_weight, (int, float)):
            raise ValueError("l1_weight must be a finite non-negative number")
        weight = float(l1_weight)
        if not math.isfinite(weight) or weight < 0.0:
            raise ValueError("l1_weight must be a finite non-negative number")
        reconstruction, latent = self.forward(x)
        value = F.mse_loss(reconstruction, x) + weight * latent.abs().mean()
        return _finite_scalar(value, "SAE loss")


def sae_interpretability_report(latent: torch.Tensor, *, top_k: int = 5) -> dict[str, Any]:
    """JSON-safe aggregate SAE report; **no raw activation values** are exposed.

    Reports the fraction of latent entries that are active (``> 0``), the mean L1
    norm per entry, and the top-``k`` latent indices by mean activation (each as
    ``(index, mean_activation)``), sorted by descending mean activation with
    index as the deterministic tie-break. Mean activations are aggregates, not
    per-example latents. Empty latents yield zeroed aggregates and an empty top
    list.
    """
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
        raise ValueError("top_k must be a positive integer")
    latent = _finite_tensor(latent, "latent")
    if latent.ndim == 0:
        raise ValueError("latent must have at least one dimension")
    flat = latent.detach().to(torch.float32)
    flat = flat.reshape(1, -1) if flat.ndim == 1 else flat.reshape(-1, flat.shape[-1])
    hidden = int(flat.shape[1])
    entries = int(flat.numel())
    if entries == 0:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "latent_dim": hidden,
            "num_entries": 0,
            "active_fraction": 0.0,
            "mean_l1": 0.0,
            "top_k": top_k,
            "top_activations": [],
        }
    mean_activation = flat.mean(dim=0)
    active_fraction = float((flat > 0).to(torch.float32).mean().item())
    mean_l1 = float(flat.abs().mean().item())
    means = [float(value) for value in mean_activation.cpu().tolist()]
    if not all(math.isfinite(value) for value in (*means, active_fraction, mean_l1)):
        raise ValueError("SAE interpretability aggregates are non-finite")
    ranked = sorted(enumerate(means), key=lambda item: (-item[1], item[0]))[:top_k]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "latent_dim": hidden,
        "num_entries": entries,
        "active_fraction": active_fraction,
        "mean_l1": mean_l1,
        "top_k": top_k,
        "top_activations": [{"index": index, "mean_activation": value} for index, value in ranked],
    }


def fit_power_law(
    observations: list[tuple[float, float]],
    *,
    epsilon: float = 1e-12,
) -> dict[str, Any]:
    """Fit ``L(C) = a * C**b + c`` (``c >= 0``) by pure-stdlib log-log OLS.

    For each candidate offset ``c`` on a deterministic 16-step grid from ``0``
    to ``min(L)/2``, ``log(L - c)`` is regressed on ``log(C)`` and the best
    candidate is chosen by R^2 computed in the original loss space (not
    clamped: a negative R^2 is reported honestly). No scipy, no randomness, no
    extrapolation claims. Returns
    ``{"fitted": True, "a", "b", "c", "r2", "observations", ...}`` or an honest
    ``{"fitted": False, "reason": ...}`` for insufficient, non-positive,
    non-finite, constant or degenerate data.
    """
    _positive_float(epsilon, "epsilon")
    try:
        pairs = [(float(compute), float(loss)) for compute, loss in observations]
    except (TypeError, ValueError) as exc:
        return {"fitted": False, "reason": f"invalid observations: {exc}", "observations": 0}
    count = len(pairs)
    if count < 3:
        return {
            "fitted": False,
            "reason": "insufficient observations: at least 3 (C, L) pairs are required",
            "observations": count,
        }
    if any(
        not math.isfinite(compute) or not math.isfinite(loss) or compute <= 0.0 or loss <= epsilon
        for compute, loss in pairs
    ):
        return {
            "fitted": False,
            "reason": "observations must be finite with C > 0 and L > epsilon",
            "observations": count,
        }
    xs = [math.log(compute) for compute, _ in pairs]
    losses = [loss for _, loss in pairs]
    x_mean = sum(xs) / count
    sxx = sum((x - x_mean) ** 2 for x in xs)
    if sxx <= epsilon:
        return {
            "fitted": False,
            "reason": "compute values are (nearly) constant; the exponent is not identifiable",
            "observations": count,
        }
    loss_mean = sum(losses) / count
    ss_tot = sum((loss - loss_mean) ** 2 for loss in losses)
    grid = (
        (min(losses) / 2.0) * (step / (_POWER_LAW_C_GRID_STEPS - 1))
        for step in range(_POWER_LAW_C_GRID_STEPS)
    )
    best: dict[str, Any] | None = None
    for offset in grid:
        if any(loss - offset <= epsilon for loss in losses):
            continue
        ys = [math.log(loss - offset) for loss in losses]
        y_mean = sum(ys) / count
        slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / sxx
        intercept = y_mean - slope * x_mean
        try:
            amplitude = math.exp(intercept)
            predictions = [offset + math.exp(intercept + slope * x) for x in xs]
        except OverflowError:
            continue
        if not all(math.isfinite(value) for value in (amplitude, slope, *predictions)):
            continue
        ss_res = sum((loss - prediction) ** 2 for loss, prediction in zip(losses, predictions))
        if ss_tot <= epsilon:
            r2 = 1.0 if ss_res <= epsilon else 0.0
        else:
            r2 = 1.0 - ss_res / ss_tot
        if not math.isfinite(r2):
            continue
        candidate = {
            "a": amplitude,
            "b": slope,
            "c": offset,
            "r2": r2,
            "observations": count,
        }
        if best is None or candidate["r2"] > best["r2"]:
            best = candidate
    if best is None:
        return {
            "fitted": False,
            "reason": "no valid non-negative offset c on the deterministic grid",
            "observations": count,
        }
    return {
        "fitted": True,
        "protocol_version": PROTOCOL_VERSION,
        "method": "log-log OLS with a deterministic 16-step grid over c >= 0; R^2 in loss space",
        **best,
    }


def scaling_law_report(
    parameter_counts: list[int],
    token_counts: list[int],
    losses: list[float],
) -> dict[str, Any]:
    """Summarize observed ``(N, D, L)`` triples and an optional empirical fit.

    ``N`` is parameter count, ``D`` is training-token count, ``L`` is observed
    loss. The optional power-law fit uses the rough compute proxy ``C = 6*N*D``
    (Chinchilla-style FLOPs approximation) and inherits the honest
    ``fitted: False`` reason when the data cannot support it. **Scaling laws are
    empirical fits to observed runs, not theorems**; this report makes no
    extrapolation, compute-optimal or capability claim and does not schedule or
    start any training.
    """
    count = len(parameter_counts)
    if len(token_counts) != count or len(losses) != count:
        raise ValueError("parameter_counts, token_counts and losses must have equal length")
    triples: list[dict[str, Any]] = []
    for index, (parameters, tokens, loss) in enumerate(
        zip(parameter_counts, token_counts, losses, strict=True)
    ):
        for name, value in (("parameters", parameters), ("tokens", tokens)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name}[{index}] must be a positive integer")
        if isinstance(loss, bool) or not isinstance(loss, (int, float)):
            raise ValueError(f"losses[{index}] must be a finite number")
        loss_value = float(loss)
        if not math.isfinite(loss_value):
            raise ValueError(f"losses[{index}] must be a finite number")
        triples.append({"parameters": parameters, "tokens": tokens, "loss": loss_value})
    ranges = {
        "parameter_range": [min(parameter_counts), max(parameter_counts)] if count else [],
        "token_range": [min(token_counts), max(token_counts)] if count else [],
        "loss_range": [min(losses), max(losses)] if count else [],
    }
    proxy_observations = [(6 * row["parameters"] * row["tokens"], row["loss"]) for row in triples]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "count": count,
        "observations": triples,
        **ranges,
        "compute_proxy": "C = 6*N*D (approximate training FLOPs, not measured FLOPs)",
        "power_law_fit": fit_power_law(proxy_observations),
        "note": (
            "Scaling laws are empirical fits to observed runs, not theorems; "
            "no extrapolation, compute-optimal or capability claim is made."
        ),
    }


def principle_gate(
    texts: list[str],
    *,
    forbidden: tuple[str, ...] = ("api_key=", "password=", "secret="),
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Deterministic Constitutional/RLAIF-style **data** gate (no model calls).

    Each item is checked with simple case-insensitive substring matching against
    ``forbidden`` (default: secret-bearing assignment patterns) and a length
    cap ``max_chars``. Returns ``accepted`` (clean texts in input order),
    ``rejected`` (input indices, so rejected text is never echoed back) and
    ``reasons`` (counts per reason: ``forbidden_substring``, ``oversize``,
    ``not_a_string``). Exactly one reason is charged per rejection. This is a
    read-only filter over caller-supplied data: no model self-approval, no
    regex engine, no logging, no hidden writes, no training-data promotion.
    """
    if not isinstance(texts, (list, tuple)):
        raise ValueError("texts must be a list of strings")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    if isinstance(forbidden, str) or not isinstance(forbidden, (tuple, list)):
        raise ValueError("forbidden must be a tuple of non-empty strings")
    if any(not isinstance(term, str) or not term for term in forbidden):
        raise ValueError("forbidden must contain only non-empty strings")
    lowered_terms = tuple(term.lower() for term in forbidden)
    accepted: list[str] = []
    rejected: list[int] = []
    reasons = {"forbidden_substring": 0, "oversize": 0, "not_a_string": 0}
    for index, text in enumerate(texts):
        if not isinstance(text, str):
            reasons["not_a_string"] += 1
            rejected.append(index)
            continue
        lowered = text.lower()
        if any(term in lowered for term in lowered_terms):
            reasons["forbidden_substring"] += 1
            rejected.append(index)
            continue
        if len(text) > max_chars:
            reasons["oversize"] += 1
            rejected.append(index)
            continue
        accepted.append(text)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "total": len(texts),
        "accepted": accepted,
        "rejected": rejected,
        "reasons": reasons,
    }


__all__ = [
    "PROTOCOL_VERSION",
    "SparseAutoencoder",
    "bradley_terry_preference_loss",
    "fit_power_law",
    "group_relative_advantages",
    "multi_token_prediction_loss",
    "preference_accuracy",
    "principle_gate",
    "sae_interpretability_report",
    "scaling_law_report",
]
