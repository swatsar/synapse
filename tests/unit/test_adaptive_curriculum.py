"""Unit tests for the deterministic adaptive curriculum engine."""
from __future__ import annotations

import pytest

from synapse.development import (
    AdaptiveCurriculumEngine,
    UserDevelopmentVector,
    UserGoal,
)
from synapse.development.models import GoalKind, GoalHorizon

pytestmark = pytest.mark.unit


def test_curriculum_uses_highest_priority_goal():
    vector = UserDevelopmentVector(owner_id="u1")
    vector.add_goal(UserGoal(
        statement="learn Rust ownership",
        kind=GoalKind.EXPLICIT,
        horizon=GoalHorizon.LONG,
        priority=0.95,
    ))
    vector.capability_gaps.append("debug async cancellation")
    vector.learning_priorities.append("study music theory")

    plan = AdaptiveCurriculumEngine().build(vector)
    assert plan is not None
    assert plan.objective.statement == "learn Rust ownership"
    assert plan.objective.priority == 0.95
    assert plan.objective.source.startswith("goal:")
    assert plan.initial_competence == 0.0
    assert plan.evaluation_criteria["require_independent_exam"] is True
    assert plan.retention_requirements["learn Rust ownership"] == 0.80
    assert any("independent examination" in text for text in plan.completion_conditions)
    assert plan.budget["allow_training"] is False


def test_curriculum_falls_back_to_gap_and_is_deterministic():
    vector = UserDevelopmentVector(owner_id="u1")
    vector.capability_gaps.append("verify structured output")

    engine = AdaptiveCurriculumEngine()
    first = engine.build(vector)
    second = engine.build(vector)
    assert first is not None and second is not None
    assert first.objective.statement == "verify structured output"
    assert first.objective.objective_id == second.objective.objective_id
    assert first.objective.source.startswith("capability_gap:")


def test_explicit_goal_wins_equal_priority_tie():
    vector = UserDevelopmentVector(owner_id="u1")
    vector.add_goal(UserGoal(statement="explicit goal", priority=0.9))
    vector.learning_priorities.append("declared priority")
    vector.capability_gaps.append("detected gap")

    plan = AdaptiveCurriculumEngine().build(vector)
    assert plan is not None
    assert plan.objective.statement == "explicit goal"
    assert plan.objective.source.startswith("goal:")


def test_curriculum_is_none_without_objectives():
    assert AdaptiveCurriculumEngine().build(UserDevelopmentVector()) is None
