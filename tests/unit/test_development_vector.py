"""Unit tests for the User Development Vector (Pillar I)."""
from __future__ import annotations

import pytest

from synapse.development import (
    Capability,
    CapabilityGapDetector,
    CapabilityStatus,
    DevelopmentVectorStore,
    UserDevelopmentVector,
    UserGoal,
)
from synapse.development.models import GoalKind, GoalStatus

pytestmark = pytest.mark.unit


def test_vector_roundtrip():
    v = UserDevelopmentVector(owner_id="u1", domains=["software"])
    v.add_goal(UserGoal(statement="learn rust", priority=0.9))
    store = DevelopmentVectorStore(":memory:")
    store.save(v)
    loaded = store.get(v.vector_id)
    assert loaded is not None
    assert loaded.owner_id == "u1"
    assert loaded.domains == ["software"]
    assert len(loaded.goals) == 1
    assert loaded.goals[0].statement == "learn rust"
    assert loaded.version == 2
    store.close()


def test_cancel_goal():
    v = UserDevelopmentVector(owner_id="u1")
    g = v.add_goal(UserGoal(statement="x"))
    assert v.cancel_goal(g.goal_id) is True
    assert v.goals[0].status == GoalStatus.CANCELLED
    assert v.cancel_goal("nope") is False


def test_capability_graph():
    v = UserDevelopmentVector(owner_id="u1")
    cap = Capability(name="rust", domain="software", status=CapabilityStatus.ACTIVE)
    v.capability_graph.add(cap)
    assert v.capability_graph.get(cap.capability_id) is not None
    assert len(v.capability_graph.by_status(CapabilityStatus.ACTIVE)) == 1
    v.capability_graph.remove(cap.capability_id)
    assert v.capability_graph.get(cap.capability_id) is None


def test_latest_for_owner_and_delete():
    store = DevelopmentVectorStore(":memory:")
    v1 = UserDevelopmentVector(owner_id="u1", workspace_id="w1")
    store.save(v1)
    v2 = UserDevelopmentVector(owner_id="u1", workspace_id="w1")
    v2.domains = ["music"]
    store.save(v2)
    latest = store.get_latest_for_owner("u1", "w1")
    assert latest is not None
    assert latest.domains == ["music"]
    assert store.delete(v1.vector_id) is True
    store.close()


def test_gap_detector():
    v = UserDevelopmentVector(owner_id="u1", capability_gaps=["needs practice"])
    detector = CapabilityGapDetector()
    gaps = detector.detect(v, [
        {"task": "solve x", "success": False, "confidence": 0.2},
        {"task": "solve y", "success": True, "confidence": 0.9},
    ])
    descs = [g.description for g in gaps]
    assert any("solve x" in d for d in descs)
    assert any("needs practice" in d for d in descs)
    assert all(g.gap_id.startswith("gap_") for g in gaps)


def test_privacy_defaults():
    v = UserDevelopmentVector(owner_id="u1")
    assert v.privacy_policy["allow_training_on_user_data"] is False
    assert v.training_permissions["require_explicit_consent"] is True