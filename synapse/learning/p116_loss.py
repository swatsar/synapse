"""P1.16 isolated weighted class-target causal-LM loss.

L = (1 - alpha) * L_nonclass + alpha * L_class

- L_class: mean CE over supervised tokens that encode the boolean `correct` value.
- L_nonclass: mean CE over all OTHER supervised tokens (JSON skeleton + EOS).
- Standard causal shift alignment, ignore_index=-100, padding excluded.
"""
from __future__ import annotations

from typing import Any

ALPHA: float = 0.8
PROTOCOL_VERSION: str = "p116-class-focused-v1"


def class_focused_loss(
    *,
    logits,
    labels,
    class_positions,
    alpha: float = ALPHA,
    reduction: str = "mean",
):
    """Compute the weighted class-focused loss over shifted causal predictions.

    ``logits`` has shape [batch, seq, vocab]; ``labels`` [batch, seq].
    ``class_positions`` are UNShifted indices into labels marking boolean value
    tokens. They are shifted by -1 to align with the causal prediction target.

    Returns a dict with the differentiable ``loss`` and diagnostic scalars.
    """
    import torch
    import torch.nn.functional as F

    if not 0.0 <= alpha <= 1.0:
        raise ValueError("alpha must be in [0, 1]")
    if logits.shape[:2] != labels.shape:
        raise ValueError("logits and labels must share batch and sequence dims")

    # Causal shift: predict token t from positions < t.
    shift_logits = logits[:, :-1, :].float()  # [B, T-1, V]
    shift_labels = labels[:, 1:]              # [B, T-1]

    # Class mask aligned to the SAME shifted label positions. Positions are
    # PER-SAMPLE (padding shifts each response to a different index).
    batch_size = shift_labels.shape[0]
    if class_positions and isinstance(class_positions[0], (list, tuple)):
        per_sample = [list(p) for p in class_positions]
    else:
        per_sample = [list(class_positions) for _ in range(batch_size)]
    if len(per_sample) != batch_size:
        raise ValueError("class_positions must have one entry per sample")
    class_mask = torch.zeros_like(shift_labels, dtype=torch.bool)
    for row, positions in enumerate(per_sample):
        for pos in positions:
            shifted = int(pos) - 1
            if 0 <= shifted < shift_labels.shape[1]:
                class_mask[row, shifted] = True

    # Supervised mask excludes padding and prompt (ignore_index=-100).
    supervised = shift_labels != -100
    class_mask = class_mask & supervised
    nonclass_mask = supervised & ~class_mask

    # Guard against empty masks without dividing by zero.
    class_count = int(class_mask.sum().item())
    nonclass_count = int(nonclass_mask.sum().item())
    if class_count == 0:
        raise ValueError("empty class-token mask")
    if nonclass_count == 0:
        raise ValueError("empty non-class mask")

    flat_logits = shift_logits.reshape(-1, shift_logits.shape[-1])
    flat_labels = shift_labels.reshape(-1)

    # Compute CE per token without reduction so we can weight the two groups.
    per_token = F.cross_entropy(
        flat_logits, flat_labels, reduction="none", ignore_index=-100
    ).reshape(shift_labels.shape)

    loss_class = per_token[class_mask].mean()
    loss_nonclass = per_token[nonclass_mask].mean()
    loss = (1.0 - alpha) * loss_nonclass + alpha * loss_class

    if not torch.isfinite(loss):
        raise RuntimeError("non-finite class-focused loss")

    diagnostics = {
        "loss": loss,
        "loss_class": float(loss_class.detach().cpu().item()),
        "loss_nonclass": float(loss_nonclass.detach().cpu().item()),
        "loss_total": float(loss.detach().cpu().item()),
        "alpha": alpha,
        "class_token_fraction": class_count / max(1, class_count + nonclass_count),
        "weighted_class_contribution": alpha * float(loss_class.detach().cpu().item()),
        "weighted_nonclass_contribution": (1.0 - alpha) * float(loss_nonclass.detach().cpu().item()),
        "class_token_positions_shifted": class_count,
        "nonclass_token_positions": nonclass_count,
    }
    return diagnostics


__all__ = ["ALPHA", "PROTOCOL_VERSION", "class_focused_loss"]
