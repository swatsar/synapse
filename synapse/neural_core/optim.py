"""Optimizer/helper primitives for the stage-3 hybrid own-core training fabric.

This module is inert by construction: it only exposes optimizer primitives. It
never imports, activates, promotes, loads or writes model/base weights, never
registers itself in a lifecycle, and performs no file I/O. It combines three
*publicly described* ideas in an inspectable, dependency-free (torch + stdlib)
form:

* Newton-Schulz orthogonalization of matrix updates (Muon / Kimi MuonClip style);
* an explicit AdamW-like fallback for every non-matrix parameter;
* a QK-Clip-style scalar stability aid for attention logits.

Nothing here reproduces proprietary coefficients: the Newton-Schulz iteration is
the classical idealized fixed-point iteration, the AdamW fallback is the standard
published update, and QK-Clip is a plain max-abs-logit bound. This is EXPERIMENTAL
research code; no retention, stability, convergence or quality claim is made.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from typing import Any

import torch

PROTOCOL_VERSION = "1.0"

# Fail-closed floor so ``qk_clip_scale`` always returns a scale in (0, 1].
_QK_CLIP_FLOOR = 1e-6
_QK_CLIP_DEFAULT_MAX_LOGIT = 100.0
_NS_MAX_STEPS = 10

__all__ = [
    "PROTOCOL_VERSION",
    "HybridMuonOptimizer",
    "newton_schulz_orthogonalize",
    "qk_clip_scale",
]


def _finite_float(value: Any, name: str) -> float:
    """Return ``value`` as a finite Python float or raise ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _positive(value: Any, name: str) -> float:
    result = _finite_float(value, name)
    if result <= 0.0:
        raise ValueError(f"{name} must be positive")
    return result


def _unit_interval(value: Any, name: str, *, strict: bool = True) -> float:
    result = _finite_float(value, name)
    if strict:
        if not 0.0 <= result < 1.0:
            raise ValueError(f"{name} must be in [0, 1)")
    elif not 0.0 <= result <= 1.0:
        raise ValueError(f"{name} must be in [0, 1]")
    return result


def newton_schulz_orthogonalize(
    matrix: torch.Tensor,
    *,
    steps: int = 5,
    eps: float = 1e-7,
) -> torch.Tensor:
    """Approximately orthogonalize a 2D update matrix with Newton-Schulz.

    Applies the classical idealized fixed-point iteration

        X_{k+1} = 0.5 * X_k @ (3I - X_k^T X_k)

    after normalizing ``X_0`` by its spectral norm, so all singular values start
    in [0, 1] and the cubic map ``s -> 0.5 * s * (3 - s**2)`` drives non-zero
    singular values towards 1. For a wide matrix the input is transposed first
    (and the result transposed back), so the smaller Gram matrix is used and the
    rows, rather than the columns, are orthogonalized.

    This is deliberately *not* the proprietary MuonClip coefficient set: no
    tuned ``a``/``b``/``c`` polynomial coefficients, no aspect-ratio scaling
    factor, and no fused kernel are used. It is a plain, inspectable torch
    implementation of the public idealized iteration. With a small fixed step
    count the result is only approximately orthogonal: singular values near
    zero converge slowly, so a near-singular input stays near-singular.

    Args:
        matrix: a real floating-point 2D tensor (float32 recommended).
        steps: number of iterations, bounded to 1..10.
        eps: positive floor used by the spectral normalization.

    Returns:
        A new 2D tensor with the same shape, dtype and device as ``matrix``.
        The input is never mutated. Zero/empty inputs and non-finite iteration
        results return zeros (fail-closed); non-finite inputs raise ValueError.

    Raises:
        ValueError: on a non-tensor, non-2D, non-floating-point or non-finite
            input, or on invalid ``steps``/``eps``.
    """
    if not torch.is_tensor(matrix):
        raise ValueError("matrix must be a torch.Tensor")
    if matrix.ndim != 2:
        raise ValueError(f"matrix must be 2D, got shape {tuple(matrix.shape)}")
    if not matrix.is_floating_point():
        raise ValueError("matrix must be a real floating-point tensor")
    if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= _NS_MAX_STEPS:
        raise ValueError(f"steps must be an integer in 1..{_NS_MAX_STEPS}")
    eps = _positive(eps, "eps")

    zeros = torch.zeros_like(matrix)
    if matrix.numel() == 0:
        return zeros
    if not bool(torch.isfinite(matrix).all().item()):
        raise ValueError("matrix contains non-finite values")

    # Half-precision inputs are computed in float32 for stability, then cast
    # back so the caller's dtype is preserved exactly.
    work_dtype = torch.float32 if matrix.dtype in (torch.float16, torch.bfloat16) else matrix.dtype
    x = matrix.detach().to(work_dtype)
    transposed = x.shape[0] < x.shape[1]
    if transposed:
        x = x.transpose(0, 1)

    try:
        spectral = torch.linalg.matrix_norm(x, ord=2)
    except RuntimeError:
        # An SVD can fail to converge on ill-conditioned inputs; the Frobenius
        # norm is a valid upper bound on the spectral norm, hence still safe.
        spectral = torch.linalg.matrix_norm(x, ord="fro")
    if not bool(torch.isfinite(spectral).item()) or float(spectral.item()) <= eps:
        return zeros
    x = x / spectral.clamp_min(eps)

    eye = torch.eye(x.shape[1], device=x.device, dtype=x.dtype)
    for _ in range(steps):
        gram = x.transpose(0, 1) @ x
        x = 0.5 * x @ (3.0 * eye - gram)
    if not bool(torch.isfinite(x).all().item()):
        return zeros
    if transposed:
        x = x.transpose(0, 1)
    result = x.to(matrix.dtype)
    if result.shape != matrix.shape:
        return zeros
    return result


def qk_clip_scale(
    logits: torch.Tensor,
    *,
    max_logit: float = _QK_CLIP_DEFAULT_MAX_LOGIT,
) -> torch.Tensor:
    """Return a scalar scale in (0, 1] that bounds attention logits.

    Kimi-style QK-Clip stability aid, simplified: ``scale = min(1, max_logit /
    max(abs(logits)))``, so ``logits * scale`` has magnitude at most
    ``max_logit``. Non-finite logits (the blow-up case this guard exists for)
    fail closed to a small positive floor rather than producing NaN, and an
    empty/all-zero input yields 1.0 (no clipping).

    This is *not* the proprietary QK-Clip implementation: it is a public-style
    max-abs-logit bound with no per-head, per-layer or per-query statistics and
    no weight rewriting. Returns a detached 0-dim float32 tensor on the input's
    device, suitable for direct multiplication or ``float(...)``.

    Args:
        logits: tensor of attention logits (any shape, real floating point).
        max_logit: positive finite magnitude bound.

    Raises:
        ValueError: if ``logits`` is not a real floating-point tensor or
            ``max_logit`` is not positive and finite.
    """
    if not torch.is_tensor(logits) or not logits.is_floating_point():
        raise ValueError("logits must be a real floating-point torch.Tensor")
    max_logit = _positive(max_logit, "max_logit")

    one = torch.ones((), dtype=torch.float32, device=logits.device)
    floor = torch.full((), _QK_CLIP_FLOOR, dtype=torch.float32, device=logits.device)
    values = logits.detach().to(torch.float32)
    if values.numel() == 0:
        return one
    if not bool(torch.isfinite(values).all().item()):
        return floor
    max_abs = values.abs().max()
    scale = torch.clamp(max_logit / max_abs.clamp_min(1e-30), max=1.0)
    return torch.clamp(scale.to(torch.float32), min=_QK_CLIP_FLOOR, max=1.0)


# Forward attention-logit clipping lives in ``model.CausalSelfAttention``: it
# calls ``qk_clip_scale`` on finite causal/key-masked logits when
# ``CoreConfig.qk_clip_tau > 0`` and multiplies the logits by the detached
# scalar, bounding the logits that enter softmax.


class HybridMuonOptimizer(torch.optim.Optimizer):
    """``torch.optim.Optimizer`` splitting matrix and non-matrix parameters.

    * 2D parameters get a Muon-style update: normalized momentum accumulation
      ``buf = momentum * buf + (1 - momentum) * grad``, Newton-Schulz
      orthogonalization (see :func:`newton_schulz_orthogonalize`), scaling by
      ``lr``, decoupled ``weight_decay``, and optional matrix-update and
      ``max_update_norm`` bounds.
    * All other parameters (biases, norms, 1D/3D+ tensors) get an explicitly
      implemented AdamW-like update with ``betas``, ``eps`` and decoupled
      ``weight_decay``. ``torch.optim.AdamW`` is deliberately not used as a base
      or delegate so every operation is inspectable.

    ``qk_clip`` is an optional *matrix-update* norm bound kept for optimizer
    API compatibility; it is **not** attention-logit QK-Clip. It accepts either
    ``None`` (disabled), a positive float ``max_logit`` (the bound is applied to
    each orthogonalized matrix update via :func:`qk_clip_scale`), or a
    zero-argument callable returning a tensor of representative logits (the
    resulting scale, using the default ``max_logit=100.0``, is applied once per
    ``step()`` to matrix updates). Actual attention-logit QK clipping is
    implemented forward in ``CausalSelfAttention`` from
    ``CoreConfig.qk_clip_tau``; ``train_core`` therefore does not pass
    ``qk_clip_tau`` to this optimizer.

    Optional bound: set ``opt.max_update_norm = <positive float>`` after
    construction to cap the norm of each matrix update. It is an attribute
    rather than a constructor argument so the signature stays stable.

    EXPERIMENTAL: no convergence, retention or stability claim is made. This
    class only performs in-memory parameter updates for parameters passed to it;
    it does not touch base weights, lifecycle state or the filesystem.

    Args:
        params: iterable of parameters or param-group dicts (torch convention).
        lr: learning rate, positive.
        momentum: matrix-branch momentum in [0, 1).
        betas: AdamW-branch ``(beta1, beta2)``, both in [0, 1).
        eps: AdamW denominator epsilon, positive.
        weight_decay: decoupled weight decay, non-negative.
        ns_steps: Newton-Schulz iterations, integer in 1..10.
        qk_clip: ``None``, a positive ``max_logit`` float, or a logits provider.

    State (per parameter, inspectable through ``self.state``): ``"step"``,
    ``"momentum_buffer"`` (matrix branch), ``"exp_avg"`` and ``"exp_avg_sq"``
    (AdamW branch). ``state_dict``/``load_state_dict`` work as usual; the
    ``qk_clip`` callable, if any, is deliberately not serialized.
    """

    max_update_norm: float | None = None

    def __init__(
        self,
        params: Iterable[torch.nn.Parameter | dict[str, Any]],
        *,
        lr: float = 3e-4,
        momentum: float = 0.95,
        betas: tuple[float, float] = (0.9, 0.95),
        eps: float = 1e-8,
        weight_decay: float = 0.01,
        ns_steps: int = 5,
        qk_clip: float | Callable[[], torch.Tensor | float] | None = None,
    ) -> None:
        lr = _positive(lr, "lr")
        momentum = _unit_interval(momentum, "momentum")
        if not isinstance(betas, (tuple, list)) or len(betas) != 2:
            raise ValueError("betas must be a 2-tuple of floats in [0, 1)")
        beta1 = _unit_interval(betas[0], "betas[0]")
        beta2 = _unit_interval(betas[1], "betas[1]")
        eps = _positive(eps, "eps")
        weight_decay = _finite_float(weight_decay, "weight_decay")
        if weight_decay < 0.0:
            raise ValueError("weight_decay must be non-negative")
        if isinstance(ns_steps, bool) or not isinstance(ns_steps, int):
            raise ValueError(f"ns_steps must be an integer in 1..{_NS_MAX_STEPS}")
        if not 1 <= ns_steps <= _NS_MAX_STEPS:
            raise ValueError(f"ns_steps must be in 1..{_NS_MAX_STEPS}")

        self._qk_logits_provider: Callable[[], torch.Tensor | float] | None = None
        self._qk_max_logit: float | None = None
        self._qk_on_updates = False
        if callable(qk_clip):
            self._qk_logits_provider = qk_clip
            self._qk_max_logit = _QK_CLIP_DEFAULT_MAX_LOGIT
        elif qk_clip is not None:
            self._qk_max_logit = _positive(qk_clip, "qk_clip")
            self._qk_on_updates = True

        defaults = {
            "lr": lr,
            "momentum": momentum,
            "betas": (beta1, beta2),
            "eps": eps,
            "weight_decay": weight_decay,
            "ns_steps": ns_steps,
        }
        super().__init__(params, defaults)

    def _provider_scale(self) -> float:
        """Compute the QK-Clip scale from the optional logits provider."""
        provider = self._qk_logits_provider
        if provider is None:
            return 1.0
        logits = provider()
        if logits is None:
            return 1.0
        if not torch.is_tensor(logits):
            logits = torch.as_tensor(logits, dtype=torch.float32)
        return float(qk_clip_scale(logits, max_logit=self._qk_max_logit or 100.0).item())

    def _cap_update(self, update: torch.Tensor) -> torch.Tensor:
        """Optionally cap the update norm; fail closed on non-finite values."""
        bound = getattr(self, "max_update_norm", None)
        if bound is None:
            if not bool(torch.isfinite(update).all().item()):
                return torch.zeros_like(update)
            return update
        bound = _positive(bound, "max_update_norm")
        norm = update.norm()
        if not bool(torch.isfinite(norm).item()):
            return torch.zeros_like(update)
        scale = torch.clamp(bound / norm.clamp_min(1e-30), max=1.0)
        return update * scale

    def _step_matrix(
        self,
        param: torch.nn.Parameter,
        grad: torch.Tensor,
        *,
        lr: float,
        momentum: float,
        weight_decay: float,
        ns_steps: int,
        qk_scale: float,
    ) -> None:
        state = self.state[param]
        state["step"] = int(state.get("step", 0)) + 1
        work_grad = grad.detach().to(param.dtype)
        if momentum > 0.0:
            buffer = state.get("momentum_buffer")
            if buffer is None:
                buffer = torch.zeros_like(work_grad)
                state["momentum_buffer"] = buffer
            # Normalized lerp momentum: buf = m * buf + (1 - m) * grad.
            buffer.mul_(momentum).add_(work_grad, alpha=1.0 - momentum)
        else:
            buffer = work_grad
        update = newton_schulz_orthogonalize(buffer, steps=ns_steps) * lr
        if self._qk_on_updates and self._qk_max_logit is not None:
            update = update * float(qk_clip_scale(update, max_logit=self._qk_max_logit).item())
        update = self._cap_update(update * qk_scale)
        if weight_decay != 0.0:
            param.mul_(1.0 - lr * weight_decay)
        param.add_(update.to(param.dtype), alpha=-1.0)

    def _step_adamw(
        self,
        param: torch.nn.Parameter,
        grad: torch.Tensor,
        *,
        lr: float,
        betas: tuple[float, float],
        eps: float,
        weight_decay: float,
    ) -> None:
        beta1, beta2 = betas
        state = self.state[param]
        step = int(state.get("step", 0)) + 1
        state["step"] = step
        exp_avg = state.get("exp_avg")
        if exp_avg is None:
            exp_avg = torch.zeros_like(param, memory_format=torch.preserve_format)
            state["exp_avg"] = exp_avg
        exp_avg_sq = state.get("exp_avg_sq")
        if exp_avg_sq is None:
            exp_avg_sq = torch.zeros_like(param, memory_format=torch.preserve_format)
            state["exp_avg_sq"] = exp_avg_sq
        work_grad = grad.detach().to(param.dtype)
        exp_avg.mul_(beta1).add_(work_grad, alpha=1.0 - beta1)
        exp_avg_sq.mul_(beta2).addcmul_(work_grad, work_grad, value=1.0 - beta2)
        bias_correction1 = 1.0 - beta1**step
        bias_correction2 = 1.0 - beta2**step
        denom = exp_avg_sq.sqrt().div(math.sqrt(bias_correction2)).add_(eps)
        if weight_decay != 0.0:
            param.mul_(1.0 - lr * weight_decay)
        param.addcdiv_(exp_avg, denom, value=-lr / bias_correction1)

    @torch.no_grad()
    def step(self, closure: Callable[[], torch.Tensor] | None = None) -> torch.Tensor | None:
        """Apply one optimizer step; return the closure loss when provided.

        Parameters with ``grad is None`` are skipped. Sparse gradients raise a
        clear ``ValueError``; non-finite gradients are skipped (never written
        into state or parameters), so NaN/Inf grads cannot corrupt the run.
        Zero gradients are safe: the orthogonalizer returns zeros and the AdamW
        denominator is guarded by ``eps``.
        """
        loss: torch.Tensor | None = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()
        qk_scale = self._provider_scale()
        for group in self.param_groups:
            lr = _positive(group["lr"], "lr")
            momentum = _unit_interval(group["momentum"], "momentum")
            beta1 = _unit_interval(group["betas"][0], "betas[0]")
            beta2 = _unit_interval(group["betas"][1], "betas[1]")
            eps = _positive(group["eps"], "eps")
            weight_decay = _finite_float(group["weight_decay"], "weight_decay")
            ns_steps = int(group["ns_steps"])
            for param in group["params"]:
                grad = param.grad
                if grad is None:
                    continue
                if grad.is_sparse:
                    raise ValueError("HybridMuonOptimizer does not support sparse gradients")
                if not bool(torch.isfinite(grad).all().item()):
                    continue
                if param.ndim == 2:
                    self._step_matrix(
                        param,
                        grad,
                        lr=lr,
                        momentum=momentum,
                        weight_decay=weight_decay,
                        ns_steps=ns_steps,
                        qk_scale=qk_scale,
                    )
                else:
                    self._step_adamw(
                        param,
                        grad,
                        lr=lr,
                        betas=(beta1, beta2),
                        eps=eps,
                        weight_decay=weight_decay,
                    )
        return loss
