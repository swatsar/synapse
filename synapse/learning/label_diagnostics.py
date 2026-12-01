"""Diagnostics for class-token supervision and adapter preference effects."""
from __future__ import annotations

from typing import Any

PROTOCOL_VERSION: str = "1.0"
# Must match the exact supervised target prefix. Training responses use
# json.dumps(..., separators=(",", ":")), i.e. no space after the colon; with a
# space the next token for `true`/`false` is a different id (830/895), so the
# probe would measure a context the model was never trained on.
CLASS_PREFIX: str = '{"correct":'


def class_token_ids(tokenizer: Any) -> dict[bool, int]:
    """Token ids for the JSON boolean literals true/false."""
    result: dict[bool, int] = {}
    for value, literal in ((True, "true"), (False, "false")):
        ids = tokenizer.encode(literal, add_special_tokens=False)
        if ids:
            result[value] = int(ids[-1])
    return result


def _logits_at(model: Any, input_ids: Any, device: str) -> Any:
    import torch

    with torch.no_grad():
        output = model(input_ids=input_ids.to(device))
    return output.logits[0, -1, :].float()


def class_preference(
    *, model: Any, tokenizer: Any, prompt_text: str, device: str,
) -> dict[str, Any]:
    """Compare log-probability of the `true` vs `false` target token.

    The target prefix is the exact structured-output prefix used at inference;
    only the boolean literal is swapped. No generation or parsing is involved.
    """
    import torch

    ids = class_token_ids(tokenizer)
    if set(ids) != {True, False}:
        return {"status": "unavailable", "reason": "boolean literals are not single tokens"}
    prompt_ids = tokenizer.encode(prompt_text, add_special_tokens=False)
    prefix_ids = tokenizer.encode(CLASS_PREFIX, add_special_tokens=False)
    base = prompt_ids + prefix_ids
    if not base:
        return {"status": "unavailable", "reason": "empty prompt"}
    input_ids = torch.tensor([base], dtype=torch.long)
    logits = _logits_at(model, input_ids, device)
    log_probs = torch.log_softmax(logits, dim=-1)
    true_lp = float(log_probs[ids[True]].item())
    false_lp = float(log_probs[ids[False]].item())
    preferred = True if true_lp > false_lp else False
    return {
        "status": "ok",
        "true_logprob": round(true_lp, 4),
        "false_logprob": round(false_lp, 4),
        "margin": round(true_lp - false_lp, 4),
        "preferred": preferred,
        "tokens": {"true": ids[True], "false": ids[False]},
        "protocol_version": PROTOCOL_VERSION,
    }


def supervised_token_audit(
    *, tokenizer: Any, prompt_text: str, response_text: str,
    input_ids: list[int], labels: list[int],
) -> dict[str, Any]:
    """Show exactly which target tokens contribute to the training loss."""
    supervised = [token for token, label in zip(input_ids, labels) if label != -100]
    decoded = tokenizer.decode(supervised, skip_special_tokens=False)
    low = decoded.casefold()
    return {
        "supervised_count": len(supervised),
        "total_tokens": len(input_ids),
        "decoded_supervised": decoded[:600],
        "contains_true": "true" in low,
        "contains_false": "false" in low,
        "truncated_target": len(supervised) == 0,
        "response_excerpt": response_text[:300],
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "CLASS_PREFIX", "PROTOCOL_VERSION", "class_preference",
    "class_token_ids", "supervised_token_audit",
]
