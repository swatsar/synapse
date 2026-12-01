"""P1.20 threshold-stability analysis for the P1.19 calibration rule.

Repeats threshold selection on several independent calibration splits and
applies each to the SAME sealed exam. No training, no adapter change, no exam
label ever used for threshold selection.
"""
from __future__ import annotations

import hashlib
import statistics
from itertools import combinations
from pathlib import Path
from typing import Any

from synapse.learning.p119_calibration_set import (
    CalibrationCase, audit_independence, build_excluded_operands,
    generate_calibration_set, operands_of,
)

PROTOCOL_VERSION: str = "p120-threshold-stability-v2"
SEEDS = (20261123, 20261124, 20261125, 20261126)


def prepare_calibration_splits(
    sealed_path: Path,
) -> tuple[dict[int, list[CalibrationCase]], dict[int, dict[str, Any]], list[dict[str, int]]]:
    """Prepare and validate the frozen splits before loading or scoring a model."""
    excluded = build_excluded_operands(sealed_path)
    splits = {}
    corpus_audits = {}
    signatures = {}
    for seed in SEEDS:
        cases = generate_calibration_set(seed=seed, excluded_operands=excluded)
        expressions = {case.expression_normalized for case in cases}
        operands = {frozenset(operands_of(case.expression)) for case in cases}
        hashes = {case.content_hash for case in cases}
        if not len(expressions) == len(operands) == len(hashes) == len(cases) == 80:
            raise ValueError(f"invalid calibration split size or duplicate cases for seed {seed}")
        excluded.update(operands_of(case.expression) for case in cases)
        audit = audit_independence(cases, exam_sealed_path=sealed_path)
        prior = audit["prior_corpus"]
        exam_counts = (audit["exam_expression_overlap"], audit["exam_operand_overlap"], audit["exam_hash_overlap"])
        if any(exam_counts) or any(any(counts.values()) for counts in prior.values()):
            raise ValueError(f"calibration seed {seed} overlaps with the exam or prior corpora")
        splits[seed] = cases
        corpus_audits[seed] = audit
        signatures[seed] = (expressions, operands, hashes)

    comparisons = []
    for left, right in combinations(SEEDS, 2):
        counts = [len(a & b) for a, b in zip(signatures[left], signatures[right])]
        if any(counts):
            raise ValueError(f"calibration seeds {left} and {right} overlap: {counts}")
        comparisons.append(dict(zip(
            ("left_seed", "right_seed", "expression_overlap", "operand_overlap", "hash_overlap"),
            (left, right, *counts),
        )))
    return splits, corpus_audits, comparisons


def verify_frozen_files(directory: Path, expected: dict[str, str]) -> None:
    """Require the exact files and digests recorded in the P1.17 freeze manifest."""
    files = {
        path.relative_to(directory).as_posix(): path
        for path in directory.rglob("*") if path.is_file()
    }
    if not expected or files.keys() != expected.keys():
        raise ValueError(f"frozen artifact files differ from manifest: {directory.name}")
    for name, path in files.items():
        if path.is_symlink():
            raise ValueError(f"frozen artifact file is a symlink: {name}")
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected[name]:
            raise ValueError(f"frozen artifact checksum mismatch: {name}")



def summarize_thresholds(values: list[float], *, confidence: str = "range") -> dict[str, Any]:
    """Descriptive summary of thresholds from independent splits."""
    if not values:
        raise ValueError("no thresholds")
    ordered = sorted(values)
    n = len(ordered)
    return {
        "n": n,
        "thresholds": ordered,
        "min": ordered[0],
        "max": ordered[-1],
        "median": statistics.median(ordered),
        "mean": statistics.fmean(ordered),
        "spread": ordered[-1] - ordered[0],
        "method": confidence,
    }


def stability_verdict(
    exam_balanced: list[float], exam_base_balanced: float, generative_balanced: float
) -> dict[str, Any]:
    """Whether every independent split improved on the sealed exam."""
    below_base = sum(1 for v in exam_balanced if v <= exam_base_balanced)
    below_generative = sum(1 for v in exam_balanced if v <= generative_balanced)
    return {
        "n_splits": len(exam_balanced),
        "all_beat_base": below_base == 0,
        "all_beat_generative": below_generative == 0,
        "min_exam_balanced": round(min(exam_balanced), 4),
        "max_exam_balanced": round(max(exam_balanced), 4),
        "median_exam_balanced": round(statistics.median(exam_balanced), 4),
    }


def verified_report(evidence: dict[str, Any]) -> bool:
    """Validate the report contract before exposing it as verified."""
    if evidence.get("protocol") != PROTOCOL_VERSION or evidence.get("seeds") != list(SEEDS):
        return False
    sections = ("baseline", "threshold_summary", "stability", "verification")
    if not all(isinstance(evidence.get(name), dict) and evidence[name] for name in sections):
        return False
    verification = evidence["verification"]
    if not all(verification.get(flag) is True for flag in (
        "base_files_verified", "adapter_files_verified", "frozen_adapter_applied", "activation_unchanged",
    )):
        return False
    if not all(verification.get(name) for name in (
        "base_revision", "base_tree_sha256", "adapter_tree_sha256", "exam_dataset_sha256",
        "exam_seal_sha256", "input_files_sha256",
    )):
        return False
    if verification.get("exam_inference_performed") is not False or not all(
        evidence.get(flag) is False
        for flag in ("training_performed", "adapter_activated", "learning_gain_verified")
    ):
        return False
    splits = evidence.get("splits")
    overlaps = evidence.get("pairwise_overlap")
    pairs = list(combinations(SEEDS, 2))
    return (
        isinstance(splits, list)
        and [row.get("seed") for row in splits if isinstance(row, dict)] == list(SEEDS)
        and len(splits) == len(SEEDS)
        and isinstance(overlaps, list)
        and len(overlaps) == len(pairs)
        and all(
            isinstance(row, dict)
            and (row.get("left_seed"), row.get("right_seed")) == pair
            and all(row.get(key) == 0 for key in ("expression_overlap", "operand_overlap", "hash_overlap"))
            for row, pair in zip(overlaps, pairs)
        )
    )


__all__ = [
    "PROTOCOL_VERSION", "SEEDS", "prepare_calibration_splits", "stability_verdict",
    "summarize_thresholds", "verify_frozen_files", "verified_report",
]
