"""Canonical, unambiguous mathematical error-detection contract.

`correct=true` means the presented worked solution is mathematically valid.
`correct=false` means it contains an error. Multiple-choice "да/нет" prompts
were ambiguous and produced one-class predictions; this contract fixes the
semantics and verifies labels with exact arithmetic.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from typing import Any

from synapse.models.lineage import PROTOCOL_VERSION

CONTRACT_VERSION: str = "error-detection-v1"
SCORER_VERSION: str = "binary-verdict-v1"

ERROR_TYPES: tuple[str, ...] = (
    "no_error", "wrong_common_denominator", "incorrect_numerator_operation",
    "incorrect_simplification", "arithmetic_slip", "incorrect_rule",
    "incorrect_intermediate_step", "incorrect_final_answer",
)

# Qwen3 naturally emits "incorrect_common_denominator" (observed in real
# P1.15 outputs) while the training contract used "wrong_common_denominator".
# Rejecting that synonym turned correct binary verdicts into `invalid_output`,
# hiding real classification ability. Normalize the alias, keep the boolean
# requirement strict.
ERROR_TYPE_ALIASES: dict[str, str] = {
    "incorrect_common_denominator": "wrong_common_denominator",
}


@dataclass(frozen=True)
class Verdict:
    correct: bool
    predicted_result: str
    error_type: str
    explanation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ErrorSample:
    sample_id: str
    prompt_task: str
    claimed_solution: str
    claimed_result: str
    correct_result: str
    correct: bool
    error_type: str
    explanation: str
    content_hash: str
    split: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canonical_prompt(task: str) -> str:
    return (
        "Проверь представленное математическое решение. Правильно ли выполнено вычисление?\n"
        f"Решение: {task}\n"
        "Верни строго JSON: {\"correct\": true или false, "
        "\"predicted_result\": \"каноническая дробь a/b\", "
        "\"error_type\": \"один из "
        + ", ".join(ERROR_TYPES)
        + "\"}. correct=true означает, что решение верно; correct=false — что в нём есть ошибка."
    )


def parse_verdict(text: str) -> Verdict | None:
    """Strictly parse a structured verdict; no arbitrary-text guessing."""
    raw = str(text or "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(raw[start:end + 1])
    except ValueError:
        return None
    if not isinstance(payload, dict) or "correct" not in payload:
        return None
    value = payload["correct"]
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if lowered in {"true", "да", "верно"}:
            value = True
        elif lowered in {"false", "нет", "ошибка"}:
            value = False
    if not isinstance(value, bool):
        return None
    result = str(payload.get("predicted_result") or "").strip()
    error_type = str(payload.get("error_type") or "").strip() or (
        "no_error" if value else "incorrect_final_answer"
    )
    error_type = ERROR_TYPE_ALIASES.get(error_type, error_type)
    if error_type not in ERROR_TYPES:
        return None
    return Verdict(
        correct=value, predicted_result=result, error_type=error_type,
        explanation=str(payload.get("explanation") or "")[:500],
    )


def _make_sample(index: int, *, seed: int, correct: bool, split: str) -> ErrorSample:
    b = 5 + ((index * 3 + seed) % 7)
    d = 9 + ((index * 5 + seed) % 11)
    a = 1 + ((index + seed) % b)
    c = 1 + ((index * 2 + seed) % d)
    actual = Fraction(a, b) + Fraction(c, d)
    if correct:
        claimed = actual
        error_type = "no_error"
        explanation = (
            f"Общий знаменатель {b*d}; ({a}*{d}+{c}*{b})/{b*d}; результат сокращён."
        )
    else:
        claimed = Fraction(a + c, b + d)
        error_type = "wrong_common_denominator"
        explanation = (
            f"Ошибка: знаменатели {b} и {d} сложены вместо приведения к общему; "
            f"правильный результат {actual.numerator}/{actual.denominator}."
        )
    prompt_task = f"{a}/{b} + {c}/{d} = {claimed.numerator}/{claimed.denominator}"
    digest = hashlib.sha256(f"{seed}|{prompt_task}|{correct}".encode("utf-8")).hexdigest()
    return ErrorSample(
        sample_id=f"err-{seed}-{digest[:12]}", prompt_task=prompt_task,
        claimed_solution=prompt_task,
        claimed_result=f"{claimed.numerator}/{claimed.denominator}",
        correct_result=f"{actual.numerator}/{actual.denominator}",
        correct=correct, error_type=error_type, explanation=explanation,
        content_hash=digest, split=split,
    )


def generate_balanced_corpus(*, count: int = 20, seed: int = 91) -> list[ErrorSample]:
    """Balanced correct/incorrect examples with exact Fraction verification."""
    if count < 4 or count % 2:
        raise ValueError("balanced corpus needs an even count of at least four")
    half = count // 2
    out: list[ErrorSample] = []
    seen: set[str] = set()
    i = 0
    while len(out) < count:
        correct = len([x for x in out if x.correct]) < half
        if len([x for x in out if not x.correct]) >= half:
            correct = True
        sample = _make_sample(
            i, seed=seed, correct=correct,
            split="holdout" if len(out) % 6 == 5 else "train",
        )
        if sample.content_hash in seen:
            i += 1
            continue
        seen.add(sample.content_hash)
        out.append(sample)
        i += 1
    return out


def confusion(pairs: list[tuple[bool, bool | None]]) -> dict[str, Any]:
    """Pairs are (expected_correct, predicted_correct). None = invalid output.

    Invalid outputs count as errors in accuracy and are reported separately so
    a parser failure cannot hide inside the confusion matrix.
    """
    valid = [(e, p) for e, p in pairs if p is not None]
    invalid = sum(1 for _, p in pairs if p is None)
    tp = sum(1 for e, p in valid if e and p)
    fp = sum(1 for e, p in valid if not e and p)
    tn = sum(1 for e, p in valid if not e and not p)
    fn = sum(1 for e, p in valid if e and not p)
    total = max(1, len(pairs))
    # Invalid outputs are misses for their true class. Excluding them from
    # recall denominators inflates balanced accuracy when parser failures are
    # concentrated in one class (observed in P1.15).
    invalid_true = sum(1 for e, p in pairs if p is None and e)
    invalid_false = sum(1 for e, p in pairs if p is None and not e)
    pos = tp + fn + invalid_true or 1
    neg = tn + fp + invalid_false or 1
    return {
        "tp": tp, "fp": fp, "tn": tn, "fn": fn,
        "invalid_true": invalid_true, "invalid_false": invalid_false,
        "invalid": invalid,
        "valid_json_rate": round((total - invalid) / total, 3),
        "accuracy": round((tp + tn) / total, 3),
        "balanced_accuracy": round(((tp / pos) + (tn / neg)) / 2, 3),
        "correct_precision": round(tp / (tp + fp or 1), 3),
        "correct_recall": round(tp / pos, 3),
        "incorrect_precision": round(tn / (tn + fn or 1), 3),
        "incorrect_recall": round(tn / neg, 3),
        "one_class_prediction": (tp + fp) == 0 or (tn + fn) == 0,
        "n": len(pairs),
    }


__all__ = [
    "CONTRACT_VERSION", "ERROR_TYPES", "PROTOCOL_VERSION", "SCORER_VERSION",
    "ErrorSample", "Verdict", "canonical_prompt", "confusion",
    "generate_balanced_corpus", "parse_verdict",
]
