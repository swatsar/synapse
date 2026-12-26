"""Unit tests for development integration helpers."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from synapse.development import (
    DevelopmentVectorStore,
    UserDevelopmentVector,
    record_evaluation_outcome,
    record_task_outcome,
    record_training_outcome,
)

pytestmark = pytest.mark.unit


def test_record_training_outcome_promoted():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        record_training_outcome(root, outcome={"promotion_status": "promoted"})
        store = DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")
        v = store.get_latest_for_owner("", str(root))
        assert v is not None
        cap = next(c for c in v.capability_graph.nodes.values() if c.name == "model_training")
        assert cap.status.value == "active"
        store.close()


def test_record_evaluation_outcome_regression():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        record_evaluation_outcome(root, capability_name="math", baseline=0.8, candidate=0.5, passed=False)
        store = DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")
        v = store.get_latest_for_owner("", str(root))
        cap = next(c for c in v.capability_graph.nodes.values() if c.name == "math")
        assert cap.status.value == "regression_detected"
        assert cap.measured_performance == 0.5
        store.close()


def test_outcomes_accumulate_in_one_vector():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        record_task_outcome(root, task="task one", success=False, confidence=0.1)
        record_training_outcome(root, outcome={"promotion_status": "promoted"})
        record_task_outcome(root, task="task two", success=False, confidence=0.1)
        store = DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")
        vectors = store.list_vectors()
        assert len(vectors) == 1
        v = store.get_latest_for_owner("", str(root))
        assert v is not None
        assert any("task one" in g for g in v.capability_gaps)
        assert any("task two" in g for g in v.capability_gaps)
        assert any(c.name == "model_training" for c in v.capability_graph.nodes.values())
        store.close()


def test_record_task_outcome_gap():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        record_task_outcome(root, task="solve hard problem", success=False, confidence=0.1)
        store = DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")
        v = store.get_latest_for_owner("", str(root))
        assert any("solve hard problem" in g for g in v.capability_gaps)
        store.close()