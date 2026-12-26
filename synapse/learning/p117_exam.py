"""P1.17 independent generalization exam (80 tasks, Fraction-verified).

Separate from all P1.14-P1.16 corpora. Fixed seed, sealed manifest, deterministic
generation. Exam-only: never used for training or prompt tuning.

Also provides an additive **extended** generator (``generate_extended_exam``)
for the powered retention factorial: same exact-Fraction label contract, but a
caller-supplied size (multiple of 8) and an exclusion set so the larger exam
stays disjoint from training and from the original 80-case instrument.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from fractions import Fraction
from typing import Any

PROTOCOL_VERSION: str = "p117-independent-exam-v1"
GENERATOR_VERSION: str = "p117-exam-gen-v1"
SEED: int = 20261122

EXTENDED_PROTOCOL_VERSION: str = "p117-extended-exam-v1"
EXTENDED_GENERATOR_VERSION: str = "p117-exam-gen-v2"
EXTENDED_SEED: int = 20261202
_EXTENDED_INDEX_BASE: int = 100_000

OPERATIONS: tuple[str, ...] = ("add", "sub", "mul", "div")
OP_SYMBOL: dict[str, str] = {"add": "+", "sub": "-", "mul": "*", "div": "/"}

ERROR_TYPES: tuple[str, ...] = (
    "wrong_common_denominator",
    "incorrect_numerator_operation",
    "incorrect_simplification",
    "arithmetic_slip",
    "sign_error",
    "incorrect_rule",
    "incorrect_final_answer",
    "reciprocal_error",
)


@dataclass(frozen=True)
class ExamCase:
    case_id: str
    operation: str
    expression: str
    expression_normalized: str
    claimed_result: str
    correct: bool
    error_type: str
    semantic_group_id: str
    provenance: str
    content_hash: str
    difficulty_group: str


def _fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _parse(expr: str) -> tuple[Fraction, str, Fraction]:
    """Parse 'a/b OP c/d' via exact Fraction; no float ever."""
    match = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", expr.strip())
    if not match:
        raise ValueError(f"malformed expression: {expr}")
    a, b, op, c, d = match.groups()
    if int(b) == 0 or int(d) == 0:
        raise ValueError("zero denominator")
    left, right = Fraction(int(a), int(b)), Fraction(int(c), int(d))
    return left, op, right


def _apply(left: Fraction, op: str, right: Fraction) -> Fraction:
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        if right == 0:
            raise ValueError("division by zero")
        return left / right
    raise ValueError(f"unsupported operation: {op}")


def _wrong_result(
    left: Fraction, op: str, right: Fraction, correct: Fraction, error_type: str
) -> Fraction:
    """Construct a genuinely FALSE claimed result using exact Fraction math."""
    if error_type == "wrong_common_denominator" and op in ("+", "-"):
        wrong = Fraction(left.numerator + right.numerator, left.denominator + right.denominator)
    elif error_type == "incorrect_numerator_operation" and op in ("+", "-"):
        wrong = Fraction(
            left.numerator * right.denominator + right.numerator * left.denominator + 1,
            left.denominator * right.denominator,
        )
    elif error_type == "incorrect_simplification":
        wrong = Fraction(correct.numerator * 2, correct.denominator * 2 + 1)
    elif error_type == "arithmetic_slip":
        wrong = correct + Fraction(1, 2)
    elif error_type == "sign_error":
        wrong = -correct if correct != 0 else Fraction(1, 3)
    elif error_type == "incorrect_rule":
        wrong = left + right if op in ("*", "/") else left * right
    elif error_type == "reciprocal_error" and op == "/":
        wrong = left * right  # forgot to take reciprocal
    else:
        wrong = correct + Fraction(1, correct.denominator + 1)
    if wrong == correct:
        wrong = correct + Fraction(1, correct.denominator + 7)
    assert wrong != correct, "error generator produced a correct result"
    return wrong


def _operands(op: str, index: int) -> tuple[int, int, int, int]:
    """Deterministic operand generation with ample range and no zero/division-by-zero."""
    a = 1 + (index * 7 + 3) % 11
    b = 2 + (index * 5 + 7) % 13
    c = 1 + (index * 3 + 5) % 11
    d = 3 + (index * 11 + 2) % 14
    return a, b, c, d


def generate_exam(*, seed: int = SEED) -> list[ExamCase]:
    """80 cases: 10 correct + 10 incorrect per operation, Fraction-verified."""
    cases: list[ExamCase] = []
    seen_hashes: set[str] = set()
    seen_expressions: set[str] = set()
    counter = 0
    for op_i, op in enumerate(OPERATIONS):
        symbol = OP_SYMBOL[op]
        # Error types cycle within each operation group; both labels appear.
        err_cycle = ERROR_TYPES[op_i * 2 :]
        for label_i, correct in enumerate((True, False)):
            produced = 0
            attempt = 0
            while produced < 10:
                a, b, c, d = _operands(op, counter + attempt)
                left = Fraction(a, b)
                right = Fraction(c, d)
                try:
                    actual = _apply(left, symbol, right)
                except ValueError:
                    attempt += 1
                    continue
                expression = f"{a}/{b} {symbol} {c}/{d}"
                if correct:
                    claimed = actual
                    error_type = "no_error"
                else:
                    error_type = err_cycle[produced % len(err_cycle)]
                    claimed = _wrong_result(left, symbol, right, actual, error_type)
                    # Verify the presented equality is actually FALSE.
                    assert _apply(*_parse(expression)) != claimed

                claimed_text = _fraction_text(claimed)
                normalized = re.sub(r"\s+", "", expression)
                if normalized in seen_expressions:
                    attempt += 1
                    continue
                seen_expressions.add(normalized)
                content_hash = hashlib.sha256(
                    f"{seed}|{PROTOCOL_VERSION}|{expression}|{claimed_text}|{correct}".encode(
                        "utf-8"
                    )
                ).hexdigest()
                if content_hash in seen_hashes:
                    attempt += 1
                    continue
                seen_hashes.add(content_hash)
                difficulty = "short" if b + d <= 16 else "long"
                semantic = f"{op}|{'correct' if correct else error_type}"
                cases.append(
                    ExamCase(
                        case_id=f"p117-{op}-{('T' if correct else 'F')}-{produced:02d}",
                        operation=op,
                        expression=expression,
                        expression_normalized=normalized,
                        claimed_result=claimed_text,
                        correct=correct,
                        error_type=error_type,
                        semantic_group_id=semantic,
                        provenance=f"synthetic:{GENERATOR_VERSION}:seed={seed}",
                        content_hash=content_hash,
                        difficulty_group=difficulty,
                    )
                )
                produced += 1
                counter += 1
                attempt += 1
    assert len(cases) == 80
    return cases


def exam_manifest(cases: list[ExamCase], *, seed: int = SEED) -> dict[str, Any]:
    payload = [asdict(c) for c in cases]
    return {
        "protocol": PROTOCOL_VERSION,
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "dataset_sha256": hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        "n": len(cases),
        "balance": {
            "correct": sum(1 for c in cases if c.correct),
            "incorrect": sum(1 for c in cases if not c.correct),
        },
        "operations": {op: sum(1 for c in cases if c.operation == op) for op in OPERATIONS},
        "difficulty": {
            d: sum(1 for c in cases if c.difficulty_group == d) for d in ("short", "long")
        },
        "cases": payload,
    }


def seal_exam_manifest(manifest: dict[str, Any], *, path: str | Path) -> dict[str, Any]:
    """Seal a validated exam manifest before any model inference."""
    from datetime import UTC, datetime

    sealed = dict(manifest)
    sealed["sealed_at"] = datetime.now(UTC).isoformat()
    sealed["status"] = "sealed"
    sealed["seal_sha256"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(sealed, ensure_ascii=False, indent=2), encoding="utf-8")
    return sealed


def verify_sealed_exam(path: str | Path, *, expected_seed: int = SEED) -> dict[str, Any]:
    """Verify a sealed manifest is intact and reproducible from its seed."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("status") != "sealed":
        raise ValueError("exam manifest is not sealed")
    manifest = {k: v for k, v in payload.items() if k not in ("sealed_at", "status", "seal_sha256")}
    recomputed = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if recomputed != payload["seal_sha256"]:
        raise ValueError("exam manifest seal mismatch")
    fresh = exam_manifest(generate_exam(seed=expected_seed), seed=expected_seed)
    if fresh != manifest:
        raise ValueError("exam dataset does not reproduce from seed")
    return payload


def generate_extended_exam(
    *,
    n: int = 800,
    seed: int = EXTENDED_SEED,
    exclude_expressions: set[str] | None = None,
) -> list[ExamCase]:
    """Generate a balanced sealed-compatible A exam larger than the 80-case form.

    ``n`` must be a positive multiple of 8 so every operation has the same
    number of correct and incorrect claims. Every label is recomputed with exact
    ``Fraction`` arithmetic. Normalized expressions in ``exclude_expressions``
    are skipped, which keeps the exam disjoint from the registered training
    corpus and from the original sealed exam.

    Read-only: no model inference, no adapter access, no training.
    """
    if n <= 0 or n % 8 != 0:
        raise ValueError("n must be a positive multiple of 8 (4 operations x 2 labels)")
    per_group = n // 8
    excluded = {re.sub(r"\s+", "", expression) for expression in (exclude_expressions or ())}
    cases: list[ExamCase] = []
    seen: set[str] = set(excluded)
    for op_i, op in enumerate(OPERATIONS):
        symbol = OP_SYMBOL[op]
        err_cycle = ERROR_TYPES[op_i * 2 :]
        for correct in (True, False):
            produced = 0
            attempt = 0
            while produced < per_group:
                if attempt > per_group * 1000:
                    raise RuntimeError("could not generate enough extended-exam cases")
                a, b, c, d = _operands(op, _EXTENDED_INDEX_BASE + attempt)
                attempt += 1
                left, right = Fraction(a, b), Fraction(c, d)
                try:
                    actual = _apply(left, symbol, right)
                except ValueError:
                    continue
                expression = f"{a}/{b} {symbol} {c}/{d}"
                normalized = re.sub(r"\s+", "", expression)
                if normalized in seen:
                    continue
                if correct:
                    claimed = actual
                    error_type = "no_error"
                else:
                    error_type = err_cycle[produced % len(err_cycle)]
                    claimed = _wrong_result(left, symbol, right, actual, error_type)
                    if claimed == actual:
                        continue
                claimed_text = _fraction_text(claimed)
                content_hash = hashlib.sha256(
                    (
                        f"{EXTENDED_GENERATOR_VERSION}|{seed}|{expression}|"
                        f"{claimed_text}|{correct}"
                    ).encode("utf-8")
                ).hexdigest()
                seen.add(normalized)
                cases.append(
                    ExamCase(
                        case_id=f"p117x-{op}-{('T' if correct else 'F')}-{produced:03d}",
                        operation=op,
                        expression=expression,
                        expression_normalized=normalized,
                        claimed_result=claimed_text,
                        correct=correct,
                        error_type=error_type,
                        semantic_group_id=f"{op}|{'correct' if correct else error_type}",
                        provenance=f"synthetic:{EXTENDED_GENERATOR_VERSION}:seed={seed}",
                        content_hash=content_hash,
                        difficulty_group="short" if b + d <= 16 else "long",
                    )
                )
                produced += 1
    assert len(cases) == n
    return cases


def extended_exam_manifest(cases: list[ExamCase], *, seed: int = EXTENDED_SEED) -> dict[str, Any]:
    """Core manifest for the extended exam; callers add governance fields."""
    payload = [asdict(c) for c in cases]
    return {
        "protocol": EXTENDED_PROTOCOL_VERSION,
        "generator_version": EXTENDED_GENERATOR_VERSION,
        "seed": seed,
        "dataset_sha256": hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        "n": len(cases),
        "balance": {
            "correct": sum(1 for c in cases if c.correct),
            "incorrect": sum(1 for c in cases if not c.correct),
        },
        "operations": {op: sum(1 for c in cases if c.operation == op) for op in OPERATIONS},
        "difficulty": {
            d: sum(1 for c in cases if c.difficulty_group == d) for d in ("short", "long")
        },
        "cases": payload,
    }


__all__ = [
    "ERROR_TYPES",
    "EXTENDED_GENERATOR_VERSION",
    "EXTENDED_PROTOCOL_VERSION",
    "EXTENDED_SEED",
    "GENERATOR_VERSION",
    "OPERATIONS",
    "PROTOCOL_VERSION",
    "SEED",
    "ExamCase",
    "exam_manifest",
    "extended_exam_manifest",
    "generate_exam",
    "generate_extended_exam",
    "seal_exam_manifest",
    "verify_sealed_exam",
]
