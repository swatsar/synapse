"""Unit tests for the extended sealed A exam and its freeze/verify path."""

from __future__ import annotations

import hashlib
import json
import re
from fractions import Fraction

import pytest

import synapse.development.powered_exam as powered_exam
from scripts.freeze_powered_exam import main
from synapse.development.demonstration import training_cases
from synapse.development.powered_exam import (
    DEFAULT_TRAINING_SEEDS,
    build_frozen_exam_a,
    exam_a_summary,
    exclusion_expressions,
    freeze_exam_a,
    verify_frozen_exam_a,
)
from synapse.development.powered_experiment import (
    preflight_powered_experiment,
    target_plan_with_frozen_exam,
)
from synapse.learning.p117_exam import _parse, generate_exam

pytestmark = pytest.mark.unit

SEAL_FIELDS = ("sealed_at", "status", "seal_sha256")


@pytest.fixture(scope="module")
def exam():
    return build_frozen_exam_a(n=800)


def _normalize(expression: str) -> str:
    return re.sub(r"\s+", "", expression)


def _actual(expression: str) -> Fraction:
    left, symbol, right = _parse(expression)
    return {"+": left + right, "-": left - right, "*": left * right, "/": left / right}[symbol]


def test_exam_is_balanced_and_exactly_labeled(exam):
    assert exam.manifest["n"] == 800
    assert len(exam.cases) == 800
    assert exam.manifest["balance"] == {"correct": 400, "incorrect": 400}
    assert set(exam.manifest["operations"].values()) == {200}
    for operation in ("add", "sub", "mul", "div"):
        subset = [case for case in exam.cases if case.operation == operation]
        assert sum(1 for case in subset if case.correct) == 100
        assert sum(1 for case in subset if not case.correct) == 100
    for case in exam.cases:
        assert case.correct == (Fraction(case.claimed_result) == _actual(case.expression))


def test_exam_is_deterministic_and_seed_sensitive():
    first = build_frozen_exam_a(n=80)
    second = build_frozen_exam_a(n=80)
    other_seed = build_frozen_exam_a(n=80, seed=20261203)

    assert first.dataset_sha256 == second.dataset_sha256
    assert first.manifest == second.manifest
    assert first.dataset_sha256 != other_seed.dataset_sha256
    assert len(first.manifest["dataset_sha256"]) == 64
    assert len(first.manifest["exclusion_sha256"]) == 64


def test_exam_is_disjoint_from_training_and_original_exam(exam):
    excluded = exclusion_expressions()
    assert len(excluded) >= 80 + len(DEFAULT_TRAINING_SEEDS) - 1
    assert not excluded.intersection(case.expression_normalized for case in exam.cases)

    original = {case.expression_normalized for case in generate_exam()}
    assert not original.intersection(case.expression_normalized for case in exam.cases)

    for seed in DEFAULT_TRAINING_SEEDS:
        training = {
            _normalize(case["expression_normalized"]) for case in training_cases(seed=seed, n=8)
        }
        assert not training.intersection(case.expression_normalized for case in exam.cases)


def test_invalid_exam_size_is_rejected():
    with pytest.raises(ValueError, match="multiple of 8"):
        build_frozen_exam_a(n=12)
    with pytest.raises(ValueError, match="multiple of 8"):
        build_frozen_exam_a(n=0)
    with pytest.raises(ValueError, match="multiple of 8"):
        build_frozen_exam_a(n=-8)


def test_freeze_verify_round_trip_and_no_silent_overwrite(tmp_path):
    exam = build_frozen_exam_a(n=80)
    target = tmp_path / "exam_a.json"

    sealed = freeze_exam_a(target, exam)
    assert sealed["status"] == "sealed"

    payload = verify_frozen_exam_a(target)
    assert payload["dataset_sha256"] == exam.dataset_sha256
    assert payload["n"] == 80
    assert payload["training_seeds"] == list(DEFAULT_TRAINING_SEEDS)

    with pytest.raises(FileExistsError):
        freeze_exam_a(target, exam)
    assert freeze_exam_a(target, exam, force=True)["status"] == "sealed"


def test_tampering_is_detected(tmp_path):
    exam = build_frozen_exam_a(n=80)
    target = tmp_path / "exam_a.json"
    freeze_exam_a(target, exam)

    payload = json.loads(target.read_text(encoding="utf-8"))
    payload["cases"][0]["correct"] = not payload["cases"][0]["correct"]
    target.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="seal mismatch"):
        verify_frozen_exam_a(target)

    core = {key: value for key, value in payload.items() if key not in SEAL_FIELDS}
    payload["seal_sha256"] = hashlib.sha256(
        json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    target.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="dataset hash mismatch"):
        verify_frozen_exam_a(target)


def test_verify_detects_generator_drift(tmp_path, monkeypatch):
    exam = build_frozen_exam_a(n=80)
    target = tmp_path / "exam_a.json"
    freeze_exam_a(target, exam)

    real = powered_exam.generate_extended_exam

    def shifted(**kwargs):
        kwargs["seed"] = int(kwargs["seed"]) + 1
        return real(**kwargs)

    monkeypatch.setattr(powered_exam, "generate_extended_exam", shifted)
    with pytest.raises(ValueError, match="does not reproduce"):
        verify_frozen_exam_a(target)


def test_cli_builds_verifies_and_reports_errors(tmp_path, capsys):
    target = tmp_path / "exam_a.json"

    assert main(["--output", str(target), "--n", "80"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["n"] == 80
    assert summary["sealed"] is True
    assert len(summary["dataset_sha256"]) == 64

    assert main(["--verify", str(target)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["status"] == "verified"

    target.write_text("{not json", encoding="utf-8")
    assert main(["--verify", str(target)]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_frozen_exam_removes_only_exam_blockers():
    exam = build_frozen_exam_a(n=800)
    plan = target_plan_with_frozen_exam(exam.dataset_sha256)
    result = preflight_powered_experiment(plan)

    assert result["blockers"] == [
        "owner_approval_required",
        "gpu_budget_required",
    ]
    assert plan.exam_a_extended is True
    assert plan.exam_a_manifest_sha256 == exam.dataset_sha256
    assert plan.runner_supports_arms is True

    ready = target_plan_with_frozen_exam(exam.dataset_sha256, runner_supports_arms=True)
    ready = ready.model_copy(update={"owner_approved": True, "gpu_budget_hours": 8.0})
    assert preflight_powered_experiment(ready)["status"] == "ready"

    with pytest.raises(ValueError, match="64-character hex"):
        target_plan_with_frozen_exam("not-a-hash")


def test_summary_makes_no_claim():
    summary = exam_a_summary(build_frozen_exam_a(n=80))
    text = json.dumps(summary).lower()
    assert summary["sealed"] is False
    assert summary["n"] == 80
    for forbidden in ("proven", "activated", "promoted", "compliant"):
        assert forbidden not in text
