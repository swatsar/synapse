"""Unit tests for trajectory-B and modular retention wiring (not learning proof)."""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from synapse.development import (
    RetentionConfig,
    build_divisibility_session,
    divisibility_cases,
    run_trajectory_b_and_retention,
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
            "adapter_path": "candidate-b",
            "holdout_loss_before": 1.0,
            "holdout_loss_after": 0.9,
        }


def test_divisibility_cases_are_balanced_and_unique():
    train = divisibility_cases(seed=88317, n=8)
    exam = divisibility_cases(seed=990017, n=20, disjoint_from={c["number"] for c in train})
    assert sum(c["correct"] for c in train) == 4
    assert len({c["number"] for c in exam}) == 20
    assert not ({c["number"] for c in train} & {c["number"] for c in exam})
    assert all(c["task"] for c in exam)


def test_divisibility_session_has_honest_provenance():
    cases = divisibility_cases(seed=88317, n=3)
    session = build_divisibility_session(cases, RetentionConfig())
    assert session.teacher_id == "deterministic_modular_solver"
    assert all(q["author"] == "deterministic_template" for q in session.student_questions)
    assert all(e["objective"] for e in session.teacher_explanations)


def test_retention_run_reports_cross_domain_and_return_to_a(tmp_path):
    base = tmp_path / "frozen-base"
    adapter_a = tmp_path / "adapter-a"
    base.mkdir()
    adapter_a.mkdir()
    vector = UserDevelopmentVector(owner_id="test", workspace_id=workspace_id_for(tmp_path))
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(tmp_path / ".synapse" / "development.sqlite3")
    store.save(vector)
    store.close()

    def b_eval(cases, *, base_model, adapter_path):
        acc = 0.25 if adapter_path is None else (0.50 if "adapter-a" in str(adapter_path) else 0.80)
        return {
            "n": len(cases),
            "accuracy": acc,
            "rows": [{"case_id": c["case_id"], "correct": bool(c["correct"])} for c in cases],
        }

    def a_eval(cases, *, base_model, adapter_path):
        return {"n": len(cases), "accuracy": 0.60, "rows": []}

    result = run_trajectory_b_and_retention(
        tmp_path,
        base,
        adapter_a=adapter_a,
        a_reference_accuracy=0.65,
        config=RetentionConfig(n_train=3, n_exam=4),
        evaluator=b_eval,
        a_evaluator=a_eval,
        trainer=lambda **kwargs: _Evidence(),
        owner_id="test",
        owner_approved=True,
    )
    assert result.b_base["accuracy"] == 0.25
    assert result.b_with_adapter_a["accuracy"] == 0.50
    assert result.b_with_adapter_b["accuracy"] == 0.80
    assert result.b_delta_accuracy == 0.55
    # Adapter B must not overwrite A's measured competence silently.
    assert result.a_after_b_accuracy == 0.60
    assert result.a_retention_delta == -0.05
    assert result.training["status"] == "completed"
    assert any("modular adapters" in item for item in result.limitations)


def test_retention_requires_owner_approval(tmp_path):
    base = tmp_path / "base"
    adapter_a = tmp_path / "adapter-a"
    base.mkdir()
    adapter_a.mkdir()
    result = run_trajectory_b_and_retention(
        tmp_path,
        base,
        adapter_a=adapter_a,
        a_reference_accuracy=0.65,
        owner_approved=False,
    )
    assert result.training["status"] == "blocked"
    assert "owner_approval_required" in result.training["blockers"]
