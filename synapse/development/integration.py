"""Integration helpers connecting the User Development Vector to runtime outcomes."""
from __future__ import annotations

PROTOCOL_VERSION = "1.0"

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.development.models import Capability, CapabilityStatus, UserDevelopmentVector
from synapse.development.storage import DevelopmentVectorStore


def _now() -> str:
    return datetime.now(UTC).isoformat()


def workspace_id_for(workspace_root: str | Path) -> str:
    """Stable workspace identity shared by every integration helper.

    Using the resolved path keeps task, training and evaluation outcomes in one
    vector. Looking them up with an empty workspace id silently created a new
    vector on every call and discarded previously recorded capabilities.
    """
    return str(Path(workspace_root).expanduser())


def _store(workspace_root: str | Path) -> DevelopmentVectorStore:
    root = Path(workspace_root).expanduser().resolve()
    return DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")


def _load_vector(
    store: DevelopmentVectorStore, owner_id: str, workspace_id: str
) -> UserDevelopmentVector:
    vector = store.get_latest_for_owner(owner_id, workspace_id)
    if vector is None:
        vector = UserDevelopmentVector(owner_id=owner_id, workspace_id=workspace_id)
    return vector


def record_training_outcome(
    workspace_root: str | Path,
    *,
    owner_id: str = "",
    outcome: dict[str, Any],
) -> None:
    """Reflect a completed (or rejected) training run in the development vector."""
    workspace_id = workspace_id_for(workspace_root)
    store = _store(workspace_root)
    try:
        vector = _load_vector(store, owner_id, workspace_id)
        status = outcome.get("promotion_status") or outcome.get("status")
        cap_name = "model_training"
        existing = next(
            (c for c in vector.capability_graph.nodes.values() if c.name == cap_name),
            None,
        )
        if existing is None:
            cap = Capability(name=cap_name, domain="machine_learning")
            vector.capability_graph.add(cap)
            existing = cap
        if status == "promoted":
            existing.status = CapabilityStatus.ACTIVE
            existing.acquisition_history.append({"event": "training_promoted", "outcome": outcome})
        elif status in {"rejected", "failed", "error", "blocked"}:
            if status == "rejected":
                existing.status = CapabilityStatus.REGRESSION_DETECTED
            existing.known_limitations.append(f"training outcome: {status}")
        store.save(vector)
    finally:
        store.close()


def record_evaluation_outcome(
    workspace_root: str | Path,
    *,
    owner_id: str = "",
    capability_name: str,
    baseline: float | None = None,
    candidate: float | None = None,
    passed: bool = True,
    details: dict[str, Any] | None = None,
) -> None:
    """Reflect an independent evaluation result in the development vector."""
    workspace_id = workspace_id_for(workspace_root)
    store = _store(workspace_root)
    try:
        vector = _load_vector(store, owner_id, workspace_id)
        existing = next(
            (c for c in vector.capability_graph.nodes.values() if c.name == capability_name),
            None,
        )
        if existing is None:
            existing = Capability(name=capability_name, domain="evaluation")
            vector.capability_graph.add(existing)
        if baseline is not None:
            existing.baseline_performance = baseline
        if candidate is not None:
            existing.measured_performance = candidate
            existing.last_evaluation_at = _now()
        existing.retention_history.append({
            "baseline": baseline,
            "candidate": candidate,
            "passed": passed,
            "details": details or {},
        })
        if not passed:
            existing.status = CapabilityStatus.REGRESSION_DETECTED
        elif existing.status == CapabilityStatus.REGRESSION_DETECTED and passed:
            existing.status = CapabilityStatus.ACTIVE
        store.save(vector)
    finally:
        store.close()


def record_task_outcome(
    workspace_root: str | Path,
    *,
    owner_id: str = "",
    task: str,
    success: bool,
    confidence: float = 1.0,
) -> None:
    """Update capability gaps from a task outcome."""
    from synapse.development.gaps import CapabilityGapDetector

    workspace_id = workspace_id_for(workspace_root)
    store = _store(workspace_root)
    try:
        vector = _load_vector(store, owner_id, workspace_id)
        detector = CapabilityGapDetector()
        gaps = detector.detect(vector, [{"task": task, "success": success, "confidence": confidence}])
        for gap in gaps:
            if gap.description not in vector.capability_gaps:
                vector.capability_gaps.append(gap.description)
        store.save(vector)
    finally:
        store.close()