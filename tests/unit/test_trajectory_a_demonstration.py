"""Unit tests for trajectory-A harness wiring (not a learning proof)."""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from synapse.development import (
    DemonstrationConfig,
    build_teaching_session,
    run_trajectory_a,
    training_cases,
    workspace_id_for,
)
from synapse.development.storage import DevelopmentVectorStore
from synapse.development.models import UserDevelopmentVector

pytestmark = pytest.mark.unit


@dataclass
class _Evidence:
    def to_dict(self):
        return {
            "status": "completed",
            "promotion_status": "promoted",
            "adapter_path": "candidate-adapter",
            "holdout_loss_before": 1.0,
            "holdout_loss_after": 0.5,
        }


def test_training_cases_are_disjoint_from_sealed_exam():
    cases = training_cases(seed=77001, n=8)
    assert len(cases) == 8
    from synapse.learning.p117_exam import generate_exam

    sealed = {c.expression_normalized for c in generate_exam()}
    assert all(c["expression_normalized"] not in sealed for c in cases)
    assert sum(c["correct"] for c in cases) == len(cases) // 2


def test_teaching_session_records_honest_question_authorship():
    cases = training_cases(seed=77001, n=3)
    session = build_teaching_session(cases, DemonstrationConfig())
    assert all(q["author"] == "deterministic_template" for q in session.student_questions)
    assert len(session.teacher_explanations) == 3
    assert all(e["objective"] for e in session.teacher_explanations)


def test_run_trajectory_a_reports_delta_with_injected_parts(tmp_path):
    base = tmp_path / "frozen-base"
    base.mkdir()
    vector = UserDevelopmentVector(owner_id="test", workspace_id=workspace_id_for(tmp_path))
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(tmp_path / ".synapse" / "development.sqlite3")
    store.save(vector)
    store.close()

    config = DemonstrationConfig(n_train=3, n_exam=4)

    def evaluator(cases, *, base_model, adapter_path):
        correct = adapter_path is not None
        return {
            "n": len(cases),
            "accuracy": 0.25 if not correct else 0.75,
            "balanced_accuracy": 0.25 if not correct else 0.75,
            "correct_recall": 1,
            "incorrect_recall": 0,
            "valid_json_rate": 1.0,
            "rows": [{"case_id": c["case_id"], "correct": bool(c["correct"])} for c in cases],
        }

    result = run_trajectory_a(
        tmp_path,
        base,
        config=config,
        evaluator=evaluator,
        trainer=lambda **kwargs: _Evidence(),
        owner_id="test",
    )
    assert result.base["accuracy"] == 0.25
    assert result.candidate["accuracy"] == 0.75
    assert result.delta_accuracy == 0.5
    assert result.training["status"] == "completed"
    assert result.hypothesis.startswith("H3")
    assert "narrow formal task class only" in result.limitations
