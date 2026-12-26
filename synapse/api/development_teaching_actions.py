"""Server-owned manifests and handlers for development and teaching actions.

These handlers are thin adapters around the existing DevelopmentVectorStore
and TeachingSessionStore. They are only executable through the unified
InvocationService allow-list, so capability checks, audit events, ledger
entries and replay semantics are not maintained in a second authorization
system.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.core.invocation import ActionManifest, InvocationRequest

PROTOCOL_VERSION = "1.0"

_VECTOR_LIST_FIELDS = (
    "domains",
    "interests",
    "active_projects",
    "recurring_tasks",
    "preferred_workflows",
    "capability_gaps",
    "learning_priorities",
)


def _workspace(service: Any) -> Path:
    root = getattr(service, "workspace_root", Path.cwd())
    return Path(root).expanduser().resolve()


def _vector_store(service: Any):
    from synapse.development import DevelopmentVectorStore

    return DevelopmentVectorStore(_workspace(service) / ".synapse" / "development.sqlite3")


def _teaching_store(service: Any):
    from synapse.learning.sessions import TeachingSessionStore

    return TeachingSessionStore(_workspace(service) / ".synapse" / "teaching.sqlite3")


def _workspace_id(params: dict[str, Any], service: Any) -> str:
    explicit = str(params.get("workspace_id") or "").strip()
    return explicit or str(_workspace(service))


async def _development_upsert_vector(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.development import UserDevelopmentVector

    params = dict(request.params)
    owner_id = str(params.get("owner_id") or "")
    workspace_id = _workspace_id(params, service)
    store = _vector_store(service)
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            vector = UserDevelopmentVector(owner_id=owner_id, workspace_id=workspace_id)
        for field in _VECTOR_LIST_FIELDS:
            value = params.get(field)
            if value:
                setattr(vector, field, list(value))
        privacy_policy = params.get("privacy_policy")
        if isinstance(privacy_policy, dict) and privacy_policy:
            vector.privacy_policy.update(privacy_policy)
        training_permissions = params.get("training_permissions")
        if isinstance(training_permissions, dict) and training_permissions:
            vector.training_permissions.update(training_permissions)
        store.save(vector)
        return {
            "success": True,
            "vector": vector.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _development_add_goal(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.development import UserDevelopmentVector
    from synapse.development.models import GoalHorizon, GoalKind, UserGoal

    params = dict(request.params)
    owner_id = str(params.get("owner_id") or "")
    workspace_id = _workspace_id(params, service)
    try:
        goal = UserGoal(
            statement=str(params.get("statement") or ""),
            kind=GoalKind(str(params.get("kind") or GoalKind.EXPLICIT.value)),
            horizon=GoalHorizon(str(params.get("horizon") or GoalHorizon.SHORT.value)),
            priority=float(params.get("priority", 0.5)),
        )
    except (TypeError, ValueError) as exc:
        return {
            "success": False,
            "status": "failed",
            "error": f"invalid development goal: {exc}",
        }
    store = _vector_store(service)
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            vector = UserDevelopmentVector(owner_id=owner_id, workspace_id=workspace_id)
        vector.add_goal(goal)
        store.save(vector)
        return {
            "success": True,
            "goal": goal.to_dict(),
            "vector_id": vector.vector_id,
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _development_cancel_goal(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    owner_id = str(params.get("owner_id") or "")
    goal_id = str(params.get("goal_id") or "")
    workspace_id = _workspace_id(params, service)
    store = _vector_store(service)
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            return {
                "success": False,
                "status": "not_found",
                "error": "Development vector not found",
            }
        if not vector.cancel_goal(goal_id):
            return {"success": False, "status": "not_found", "error": "Goal not found"}
        store.save(vector)
        return {
            "success": True,
            "cancelled": True,
            "goal_id": goal_id,
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _development_detect_gaps(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.development import CapabilityGapDetector, UserDevelopmentVector

    params = dict(request.params)
    owner_id = str(params.get("owner_id") or "")
    workspace_id = _workspace_id(params, service)
    observations = params.get("observations")
    if not isinstance(observations, list):
        observations = []
    store = _vector_store(service)
    try:
        vector = store.get_latest_for_owner(owner_id, workspace_id)
        if vector is None:
            # Gap detection is a pure computation; an unknown owner is not
            # turned into a durable empty development vector by a POST read.
            vector = UserDevelopmentVector(owner_id=owner_id, workspace_id=workspace_id)
        gaps = CapabilityGapDetector().detect(vector, observations)
        return {
            "success": True,
            "gaps": [gap.to_dict() for gap in gaps],
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _teaching_create_session(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.learning.sessions import TeachingSession

    params = dict(request.params)
    session = TeachingSession(
        student_model=str(params.get("student_model") or ""),
        teacher_id=str(params.get("teacher_id") or ""),
        target_capability=str(params.get("target_capability") or ""),
        user_development_objective=str(params.get("user_development_objective") or ""),
        learning_objective=str(params.get("learning_objective") or ""),
        privacy_status=str(params.get("privacy_status") or "restricted"),
        training_usage_rights=str(params.get("training_usage_rights") or "none"),
    )
    store = _teaching_store(service)
    try:
        store.save(session)
        return {
            "success": True,
            "session": session.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _teaching_add_question(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = dict(request.params)
    session_id = str(params.get("session_id") or "")
    store = _teaching_store(service)
    try:
        session = store.get(session_id)
        if session is None:
            return {
                "success": False,
                "status": "not_found",
                "error": "Teaching session not found",
            }
        session.add_question(
            str(params.get("question") or ""),
            author=str(params.get("author") or "student"),
        )
        store.save(session)
        return {
            "success": True,
            "session": session.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _teaching_add_explanation(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    params = dict(request.params)
    session_id = str(params.get("session_id") or "")
    store = _teaching_store(service)
    try:
        session = store.get(session_id)
        if session is None:
            return {
                "success": False,
                "status": "not_found",
                "error": "Teaching session not found",
            }
        session.add_explanation(
            str(params.get("text") or ""),
            source=str(params.get("source") or "teacher"),
        )
        store.save(session)
        return {
            "success": True,
            "session": session.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _teaching_examine_session(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.development import independent_examine

    params = dict(request.params)
    session_id = str(params.get("session_id") or "")
    store = _teaching_store(service)
    try:
        session = store.get(session_id)
        if session is None:
            return {
                "success": False,
                "status": "not_found",
                "error": "Teaching session not found",
            }
        holdout_results = params.get("holdout_results")
        if not isinstance(holdout_results, list):
            holdout_results = []
        try:
            baseline = params.get("baseline")
            result = independent_examine(
                session,
                holdout_results=holdout_results,
                required_score=float(params.get("required_score", 0.70)),
                max_regression=float(params.get("max_regression", 0.10)),
                baseline=None if baseline is None else float(baseline),
            )
        except (TypeError, ValueError) as exc:
            return {
                "success": False,
                "status": "failed",
                "error": f"invalid examination parameters: {exc}",
            }
        session.independent_examination = result.to_dict()
        store.save(session)
        return {
            "success": True,
            "examination": result.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


async def _teaching_complete_session(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.learning.sessions import SessionStatus

    params = dict(request.params)
    session_id = str(params.get("session_id") or "")
    store = _teaching_store(service)
    try:
        session = store.get(session_id)
        if session is None:
            return {
                "success": False,
                "status": "not_found",
                "error": "Teaching session not found",
            }
        session.completion_status = SessionStatus.COMPLETED
        store.save(session)
        return {
            "success": True,
            "session": session.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
        }
    finally:
        store.close()


def register_development_teaching_actions(service: Any) -> None:
    """Register Pillar I/II actions on the authoritative invocation service."""
    handlers = {
        ("development", "upsert_vector"): _development_upsert_vector,
        ("development", "add_goal"): _development_add_goal,
        ("development", "cancel_goal"): _development_cancel_goal,
        ("development", "detect_gaps"): _development_detect_gaps,
        ("teaching", "create_session"): _teaching_create_session,
        ("teaching", "add_question"): _teaching_add_question,
        ("teaching", "add_explanation"): _teaching_add_explanation,
        ("teaching", "examine"): _teaching_examine_session,
        ("teaching", "complete"): _teaching_complete_session,
    }
    manifests = (
        (
            "development",
            "upsert_vector",
            ("profile:write",),
            2,
            "Persist the owner's User Development Vector.",
        ),
        ("development", "add_goal", ("goal:manage",), 2, "Add a user-directed development goal."),
        (
            "development",
            "cancel_goal",
            ("goal:manage",),
            2,
            "Cancel one user-directed development goal.",
        ),
        (
            "development",
            "detect_gaps",
            ("goal:read",),
            1,
            "Detect capability gaps without mutating durable state.",
        ),
        (
            "teaching",
            "create_session",
            ("memory:write",),
            2,
            "Create an auditable teacher-student learning session.",
        ),
        (
            "teaching",
            "add_question",
            ("memory:write",),
            2,
            "Record a student question in a teaching session.",
        ),
        (
            "teaching",
            "add_explanation",
            ("memory:write",),
            2,
            "Record a teacher explanation with provenance in a session.",
        ),
        (
            "teaching",
            "examine",
            ("memory:write",),
            2,
            "Run and persist a teacher-free independent examination.",
        ),
        ("teaching", "complete", ("memory:write",), 2, "Mark a teaching session completed."),
    )
    for action_type, action_name, capabilities, risk, description in manifests:
        handler = handlers[(action_type, action_name)]

        async def _bound(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type=action_type,
                action_name=action_name,
                required_capabilities=capabilities,
                risk_level=risk,
                requires_approval=False,
                idempotency_required=False,
                resource_scope="none",
                description=description,
            ),
            _bound,
        )


__all__ = ["register_development_teaching_actions", "PROTOCOL_VERSION"]
