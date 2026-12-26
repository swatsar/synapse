"""P1.18 no-training calibration diagnostic for the frozen P1.16 adapter.

Tests the P1.17 hypothesis: the balanced-accuracy gain came from a decision
bias shift (base over-predicts false, adapter over-predicts true), not from
learning to verify. If a threshold on the class-token log-prob margin,
calibrated ONLY on a separate development set, restores both recalls on the
sealed exam, the discriminative signal exists and the problem is calibration.

No training, no adapter modification, no exam-based tuning.
"""
from __future__ import annotations

import math

from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION: str = "p118-calibration-diagnostic-v1"


@dataclass(frozen=True)
class Margin:
    true_logprob: float
    false_logprob: float
    margin: float
    true_token_id: int
    false_token_id: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "true_logprob": round(self.true_logprob, 4),
            "false_logprob": round(self.false_logprob, 4),
            "margin": round(self.margin, 4),
            "true_token_id": self.true_token_id,
            "false_token_id": self.false_token_id,
        }


def minimal_class_token_ids(tokenizer: Any) -> tuple[int, int]:
    """Derive the class token ids from the EXACT minimal target tokenization.

    No hard-coded ids: the boundary is the prefix of the minimal target that
    precedes the boolean literal, and the next token of each alternative is
    the class token.
    """
    from synapse.learning.p116_contract import minimal_target

    prefix = '{"correct":'
    prefix_ids = list(tokenizer.encode(prefix, add_special_tokens=False))
    ids = []
    for value in (True, False):
        target_ids = list(tokenizer.encode(minimal_target(value), add_special_tokens=False))
        if len(target_ids) <= len(prefix_ids) or target_ids[:len(prefix_ids)] != prefix_ids:
            raise ValueError("minimal target does not start with the expected prefix")
        ids.append(int(target_ids[len(prefix_ids)]))
    if ids[0] == ids[1]:
        raise ValueError("class values share a token; margin is undefined")
    return ids[0], ids[1]


def verdict_margin(
    *, model: Any, tokenizer: Any, prompt_text: str, device: str = "cpu"
) -> Margin:
    """Conditional log-prob margin between true/false class tokens.

    Uses the same chat template as generation; the correct label is never
    part of the input prompt.
    """
    import torch

    from synapse.llm.local_model import LocalTransformersProvider

    true_id, false_id = minimal_class_token_ids(tokenizer)
    formatted = LocalTransformersProvider._format_prompt(
        tokenizer, prompt_text, enable_thinking=False
    )
    prompt_ids = list(tokenizer.encode(formatted, add_special_tokens=False))
    prefix_ids = list(tokenizer.encode('{"correct":', add_special_tokens=False))
    input_ids = torch.tensor([prompt_ids + prefix_ids], dtype=torch.long, device=device)
    with torch.no_grad():
        logits = model(input_ids=input_ids).logits[0, -1, :].float()
    log_probs = torch.log_softmax(logits, dim=-1)
    tl = float(log_probs[true_id].item())
    fl = float(log_probs[false_id].item())
    return Margin(tl, fl, tl - fl, true_id, false_id)


def balanced_accuracy_of(predictions: list[bool], labels: list[bool]) -> float:
    if len(predictions) != len(labels):
        raise ValueError("length mismatch")
    pos = [l for l in labels if l]
    neg = [l for l in labels if not l]
    if not pos or not neg:
        raise ValueError("both classes required")
    tp = sum(1 for p, l in zip(predictions, labels) if l and p)
    tn = sum(1 for p, l in zip(predictions, labels) if not l and not p)
    return ((tp / len(pos)) + (tn / len(neg))) / 2


def select_threshold(margins: list[float], labels: list[bool]) -> float:
    """Pick the margin threshold maximizing balanced accuracy on calibration data.

    Deterministic: scans decision boundaries, breaks ties toward the simplest
    (smallest absolute) threshold. Never sees exam labels.
    """
    if len(margins) != len(labels):
        raise ValueError("length mismatch")
    if not margins or not all(map(math.isfinite, margins)):
        raise ValueError("finite margins required")

    observed = sorted(set(margins))
    # With the strict > comparison, every distinct classification changes
    # at an observed margin. Also consider the all-positive interval.
    below_min = math.nextafter(observed[0], -math.inf)
    candidates = set(observed) | {0.0}
    if math.isfinite(below_min):
        candidates.add(below_min)
    return max(
        candidates,
        key=lambda threshold: (
            balanced_accuracy_of(apply_threshold(margins, threshold), labels),
            -abs(threshold),
            -threshold,
        ),
    )


def apply_threshold(margins: list[float], threshold: float) -> list[bool]:
    return [m > threshold for m in margins]


__all__ = [
    "PROTOCOL_VERSION", "Margin", "apply_threshold", "balanced_accuracy_of",
    "minimal_class_token_ids", "select_threshold", "verdict_margin",
]
