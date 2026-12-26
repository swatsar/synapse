"""P1.11 teacher policy fail-closed contracts."""
import pytest

from synapse.learning.autonomous import TeacherPolicy
from synapse.learning.teacher import (
    TeacherPolicyStore, execute_teacher_request,
)

pytestmark = pytest.mark.unit


def base_policy(**kwargs):
    values = dict(
        provider_id="cloud", model_id="teacher-1",
        permitted_use=("curriculum_planning",), terms_revision="terms-1",
        approved_by_owner=True, terms_verified_source="provider-terms",
        effective_date="2026-11-20", max_requests=5, max_tokens=1000,
        max_cost_usd=1.0,
    )
    values.update(kwargs)
    return TeacherPolicy(**values)


def test_unapproved_provider_is_fail_closed():
    policy = base_policy(approved_by_owner=False)
    outcome = execute_teacher_request(
        router=object(), policy=policy, use="curriculum_planning",
        prompt="plan", request_id="r1",
    )
    assert outcome.status == "denied"
    assert "approved" in outcome.error


def test_training_use_requires_explicit_terms_permission():
    policy = base_policy()
    outcome = execute_teacher_request(
        router=object(), policy=policy, use="synthetic_training_data",
        prompt="samples", request_id="r2",
    )
    assert outcome.status == "denied"
    assert "not permitted" in outcome.error.lower()


def test_no_router_returns_teacher_unavailable():
    outcome = execute_teacher_request(
        router=None, policy=base_policy(
            permitted_use=("synthetic_training_data",), allow_training_other_model=True
        ),
        use="synthetic_training_data", prompt="samples", request_id="r3",
    )
    assert outcome.status == "teacher_unavailable"


def test_controlled_router_returns_usage_receipt(tmp_path):
    class Router:
        def execute(self, **kwargs):
            return {
                "success": True, "content": "plan text " * 40,
                "usage": {"total_tokens": 120}, "cost_estimated": 0.05,
                "model_used": "teacher-1", "provider_used": "cloud",
            }

    outcome = execute_teacher_request(
        router=Router(), policy=base_policy(), use="curriculum_planning",
        prompt="plan", request_id="r4",
    )
    assert outcome.status == "completed"
    assert outcome.tokens == 120
    assert outcome.response_hash
    assert outcome.receipt["provider_used"] == "cloud"

    store = TeacherPolicyStore(tmp_path)
    store.set("local:alice", base_policy())
    loaded = store.get("local:alice", "cloud", "teacher-1")
    assert loaded is not None and loaded.approved_by_owner is True
