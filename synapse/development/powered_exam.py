"""Freeze and verify the extended sealed A exam for the powered factorial.

The earlier trajectory-A measurements used an 80-case exam, which is too small
to power the pre-registered 0.05 minimum effect. This module builds a larger
exam that is deterministic, balanced, disjoint from the registered training
corpus and from the original sealed exam, and sealed with a SHA256 manifest
before any model inference.

Read-only: no training, no evaluation, no activation, no promotion. Freezing an
exam does not make any scientific claim.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence

from synapse.development.demonstration import training_cases
from synapse.learning.p117_exam import (
    EXTENDED_GENERATOR_VERSION,
    EXTENDED_PROTOCOL_VERSION,
    EXTENDED_SEED,
    ExamCase,
    _parse,
    extended_exam_manifest,
    generate_exam,
    generate_extended_exam,
    seal_exam_manifest,
)

EXAM_A_N: int = 800
DEFAULT_TRAINING_SEEDS: tuple[int, ...] = (77001, 88317, 88318, 88319, 88320)
N_TRAIN_PER_SEED: int = 8
_SEAL_FIELDS: tuple[str, ...] = ("sealed_at", "status", "seal_sha256")


@dataclass(frozen=True)
class FrozenExamA:
    """An extended exam plus the manifest that can be sealed to disk."""

    cases: tuple[ExamCase, ...]
    manifest: dict[str, Any]

    @property
    def dataset_sha256(self) -> str:
        return str(self.manifest["dataset_sha256"])


def _normalize(expression: str) -> str:
    return re.sub(r"\s+", "", expression)


def _sha256_sorted(items: Sequence[str]) -> str:
    payload = json.dumps(sorted(items), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def exclusion_expressions(
    *,
    training_seeds: Sequence[int] = DEFAULT_TRAINING_SEEDS,
    n_train: int = N_TRAIN_PER_SEED,
    exclude_original_exam: bool = True,
) -> set[str]:
    """Expressions the extended exam must not contain.

    Covers the registered training corpora and, by default, the original
    80-case sealed exam so the two instruments stay disjoint.
    """
    excluded: set[str] = set()
    if n_train > 0:
        for seed in training_seeds:
            for case in training_cases(seed=int(seed), n=n_train):
                excluded.add(_normalize(case["expression_normalized"]))
    if exclude_original_exam:
        excluded.update(case.expression_normalized for case in generate_exam())
    return excluded


def _assert_exam_invariants(cases: Sequence[ExamCase], excluded: set[str], *, n: int) -> None:
    if len(cases) != n:
        raise ValueError(f"extended exam has {len(cases)} cases, expected {n}")
    normalized = [case.expression_normalized for case in cases]
    if len(set(normalized)) != len(normalized):
        raise ValueError("extended exam contains duplicate expressions")
    overlap = excluded.intersection(normalized)
    if overlap:
        raise ValueError(f"extended exam overlaps excluded expressions: {sorted(overlap)[:3]}")
    correct = sum(1 for case in cases if case.correct)
    if correct * 2 != n:
        raise ValueError(f"extended exam is not label-balanced: {correct}/{n} correct")
    for case in cases:
        left, symbol, right = _parse(case.expression)
        actual = {
            "+": left + right,
            "-": left - right,
            "*": left * right,
            "/": left / right,
        }[symbol]
        claimed = Fraction(case.claimed_result)
        if case.correct != (claimed == actual):
            raise ValueError(f"extended exam label mismatch for {case.case_id}")


def build_frozen_exam_a(
    *,
    n: int = EXAM_A_N,
    seed: int = EXTENDED_SEED,
    training_seeds: Sequence[int] = DEFAULT_TRAINING_SEEDS,
    exclude_original_exam: bool = True,
) -> FrozenExamA:
    """Build a deterministic extended A exam and its unsigned manifest.

    Sealing is a separate, explicit step (:func:`freeze_exam_a`). Building the
    exam twice with the same arguments must produce the same dataset hash.
    """
    if n <= 0 or n % 8 != 0:
        raise ValueError("n must be a positive multiple of 8")
    excluded = exclusion_expressions(
        training_seeds=training_seeds,
        exclude_original_exam=exclude_original_exam,
    )
    cases = generate_extended_exam(n=n, seed=seed, exclude_expressions=excluded)
    _assert_exam_invariants(cases, excluded, n=n)
    manifest = extended_exam_manifest(cases, seed=seed)
    manifest["training_seeds"] = [int(value) for value in training_seeds]
    manifest["exclude_original_exam"] = bool(exclude_original_exam)
    manifest["exclusion_sha256"] = _sha256_sorted(excluded)
    manifest["exclusion_count"] = len(excluded)
    return FrozenExamA(cases=tuple(cases), manifest=manifest)


def freeze_exam_a(path: str | Path, exam: FrozenExamA, *, force: bool = False) -> dict[str, Any]:
    """Seal an exam manifest to disk; refuse silent replacement by default."""
    target = Path(path)
    if target.exists() and not force:
        raise FileExistsError(
            f"sealed exam already exists: {target}; pass force=True to replace it"
        )
    return seal_exam_manifest(exam.manifest, path=target)


def verify_frozen_exam_a(path: str | Path) -> dict[str, Any]:
    """Verify seal, dataset hash and deterministic regeneration.

    Raises ``ValueError`` on any mismatch. Returns the sealed payload.
    """
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("status") != "sealed":
        raise ValueError("extended exam manifest is not sealed")
    core = {key: value for key, value in payload.items() if key not in _SEAL_FIELDS}
    recomputed_seal = hashlib.sha256(
        json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if recomputed_seal != payload.get("seal_sha256"):
        raise ValueError("extended exam seal mismatch")
    cases = core.get("cases") or []
    recomputed_dataset = hashlib.sha256(
        json.dumps(cases, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if recomputed_dataset != core.get("dataset_sha256"):
        raise ValueError("extended exam dataset hash mismatch")
    fresh = build_frozen_exam_a(
        n=int(core["n"]),
        seed=int(core["seed"]),
        training_seeds=tuple(core["training_seeds"]),
        exclude_original_exam=bool(core["exclude_original_exam"]),
    )
    if fresh.manifest != core:
        raise ValueError("extended exam does not reproduce from its recorded seeds")
    return payload


def exam_a_summary(exam: FrozenExamA) -> dict[str, Any]:
    """Compact, JSON-safe summary for reports and CLI output."""
    return {
        "protocol": EXTENDED_PROTOCOL_VERSION,
        "generator_version": EXTENDED_GENERATOR_VERSION,
        "seed": exam.manifest["seed"],
        "n": exam.manifest["n"],
        "dataset_sha256": exam.dataset_sha256,
        "balance": exam.manifest["balance"],
        "operations": exam.manifest["operations"],
        "training_seeds": exam.manifest["training_seeds"],
        "exclusion_count": exam.manifest["exclusion_count"],
        "sealed": False,
    }
