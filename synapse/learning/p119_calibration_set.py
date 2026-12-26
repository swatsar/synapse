"""P1.19 independent calibration split for the P1.18 threshold diagnostic.

Same skill and operation taxonomy as the sealed P1.17 exam, but NEW operand
instances from a separate deterministic profile. Never used for training;
never the sealed exam. Only used to select a decision threshold.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from synapse.learning.p117_exam import (
    ERROR_TYPES, OPERATIONS, OP_SYMBOL, _apply, _fraction_text, _wrong_result,
)

PROTOCOL_VERSION: str = "p119-calibration-split-v2"
GENERATOR_VERSION: str = "p119-calib-gen-v2"
SEED: int = 20261123


@dataclass(frozen=True)
class CalibrationCase:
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


def _normalized(expression: str) -> str:
    return re.sub(r"\s+", "", expression)


def _content_hash(expression: str, claimed_result: str) -> str:
    payload = f"{_normalized(expression)}={_normalized(claimed_result)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _pair(left: Fraction, right: Fraction) -> tuple[Fraction, Fraction]:
    return (left, right) if left <= right else (right, left)


def generate_calibration_set(
    *, seed: int = SEED,
    excluded_operands: set[tuple[Fraction, Fraction]] | None = None,
) -> list[CalibrationCase]:
    """Generate 80 seeded cases, with 10 examples per operation and label."""
    rng = random.Random(seed)
    cases: list[CalibrationCase] = []
    seen_ops = {_pair(*pair) for pair in excluded_operands or ()}
    for op_i, op in enumerate(OPERATIONS):
        symbol = OP_SYMBOL[op]
        err_cycle = ERROR_TYPES[op_i * 2:]
        for correct in (True, False):
            produced = 0
            for _ in range(10_000):
                a, b = rng.randint(2, 14), rng.randint(3, 19)
                c, d = rng.randint(2, 14), rng.randint(4, 22)
                left, right = Fraction(a, b), Fraction(c, d)
                op_pair = _pair(left, right)
                if op_pair in seen_ops:
                    continue
                seen_ops.add(op_pair)
                actual = _apply(left, symbol, right)
                error_type = "no_error" if correct else err_cycle[produced % len(err_cycle)]
                claimed = actual if correct else _wrong_result(left, symbol, right, actual, error_type)
                if not correct and claimed == actual:
                    raise ValueError("incorrect calibration case has the correct result")
                expression = f"{a}/{b} {symbol} {c}/{d}"
                claimed_text = _fraction_text(claimed)
                cases.append(CalibrationCase(
                    case_id=f"p119-{op}-{('T' if correct else 'F')}-{produced:02d}",
                    operation=op,
                    expression=expression,
                    expression_normalized=_normalized(expression),
                    claimed_result=claimed_text,
                    correct=correct,
                    error_type=error_type,
                    semantic_group_id=f"{op}|{'correct' if correct else error_type}",
                    provenance=f"synthetic:{GENERATOR_VERSION}:seed={seed}",
                    content_hash=_content_hash(expression, claimed_text),
                ))
                produced += 1
                if produced == 10:
                    break
            else:
                raise ValueError(f"insufficient distinct operands for calibration seed {seed}")
    return cases


def operands_of(expression: str) -> tuple[Fraction, Fraction]:
    expression = expression.split("=")[0].strip()
    m = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", expression)
    if not m:
        raise ValueError("malformed expression")
    return (Fraction(int(m.group(1)), int(m.group(2))),
            Fraction(int(m.group(4)), int(m.group(5))))


def build_excluded_operands(exam_sealed_path: str | Path) -> set[tuple[Fraction, Fraction]]:
    """Operand pairs used by the sealed exam and every P1.14-P1.16 corpus."""
    from synapse.learning.error_detection import generate_balanced_corpus

    sealed = json.loads(Path(exam_sealed_path).read_text(encoding="utf-8"))
    excluded = {operands_of(c["expression"]) for c in sealed["cases"]}
    for seed in (91, 307):
        for sample in generate_balanced_corpus(count=20, seed=seed):
            excluded.add(operands_of(sample.prompt_task))
    return excluded


def audit_independence(cases: list[CalibrationCase], *, exam_sealed_path: str | Path) -> dict[str, Any]:
    """Check no overlap with the sealed exam or earlier train/dev corpora."""
    from synapse.learning.error_detection import generate_balanced_corpus

    sealed = json.loads(Path(exam_sealed_path).read_text(encoding="utf-8"))
    exam_cases = sealed["cases"]
    cal_expr = {c.expression_normalized for c in cases}
    cal_ops = {_pair(*operands_of(c.expression)) for c in cases}
    exam_expr = {re.sub(r"\s+", "", c["expression"]) for c in exam_cases}
    exam_ops = {_pair(*operands_of(c["expression"])) for c in exam_cases}
    result = {
        "exam_expression_overlap": len(cal_expr & exam_expr),
        "exam_operand_overlap": len(cal_ops & exam_ops),
        "exam_hash_overlap": len({c.content_hash for c in cases} & {
            _content_hash(c["expression"], c["claimed_result"]) for c in exam_cases
        }),
        "prior_corpus": {},
    }
    for seed in (91, 307):
        prior = generate_balanced_corpus(count=20, seed=seed)
        prior_expr = {re.sub(r"\s+", "", s.prompt_task.split("=")[0]) for s in prior}
        prior_ops = {_pair(*operands_of(s.prompt_task)) for s in prior}
        result["prior_corpus"][str(seed)] = {
            "expression_overlap": len(cal_expr & prior_expr),
            "operand_overlap": len(cal_ops & prior_ops),
        }
    return result


__all__ = [
    "GENERATOR_VERSION", "PROTOCOL_VERSION", "SEED", "CalibrationCase",
    "audit_independence", "build_excluded_operands", "generate_calibration_set",
    "operands_of",
]
