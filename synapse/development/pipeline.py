"""Gated bridge from a verified teaching session to a candidate LoRA adapter.

This module is deliberately not an autonomous trainer. It runs only with an
explicit owner approval, an existing user development vector that permits
training, an independent examination that passed, and training usage rights on
the teaching material. The base model is never modified: training writes a new
candidate adapter into an isolated directory and the existing promotion gate
decides whether it is kept.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from synapse.development.integration import (
    record_evaluation_outcome,
    record_training_outcome,
    workspace_id_for,
)
from synapse.development.storage import DevelopmentVectorStore
from synapse.learning.session_to_experience import session_to_experience_records

PROTOCOL_VERSION: str = "1.0"
ALLOWED_TRAINING_STATES = {"promoted", "rejected", "not_promoted"}


@dataclass(frozen=True)
class TeachingTrainingResult:
    """Evidence of one gated teaching-to-candidate run."""

    status: str
    session_id: str
    capability: str
    blockers: tuple[str, ...] = ()
    records_generated: int = 0
    records_accepted: int = 0
    records_skipped: int = 0
    snapshot_id: str = ""
    adapter_path: str = ""
    base_model: str = ""
    promotion_gate: str = "not_evaluated"
    promotion_status: str = "not_promoted"
    holdout_loss_before: float | None = None
    holdout_loss_after: float | None = None
    behavioral_passed_before: int | None = None
    behavioral_passed_after: int | None = None
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["blockers"] = list(self.blockers)
        return data


def _evidence_dict(evidence: Any) -> dict[str, Any]:
    if isinstance(evidence, dict):
        return dict(evidence)
    to_dict = getattr(evidence, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    return {name: getattr(evidence, name) for name in getattr(evidence, "__dataclass_fields__", {})}


class TeachingTrainingPipeline:
    """Run one owner-approved, evidence-gated candidate training."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        trainer: Callable[..., Any] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser()
        self._trainer = trainer

    def _blocked(self, *, session_id: str, capability: str, reasons: list[str]) -> TeachingTrainingResult:
        return TeachingTrainingResult(
            status="blocked",
            session_id=session_id,
            capability=capability,
            blockers=tuple(dict.fromkeys(reasons)),
        )

    def run(
        self,
        session: Any,
        *,
        examination: Any,
        base_model: str | Path = "",
        steps: int = 1,
        require_gpu: bool = True,
        owner_approved: bool = False,
        owner_id: str = "",
        trainer_kwargs: dict[str, Any] | None = None,
    ) -> TeachingTrainingResult:
        """Create a candidate adapter or return a truthful blocked result."""
        from synapse.experience import DatasetSnapshotStore, ExperienceStore

        session_id = str(getattr(session, "session_id", ""))
        capability = str(getattr(session, "target_capability", ""))
        blockers: list[str] = []
        if not owner_approved:
            blockers.append("owner_approval_required")
        if getattr(examination, "passed", False) is not True:
            blockers.append("independent_examination_not_passed")

        workspace_id = workspace_id_for(self.workspace_root)
        store = DevelopmentVectorStore(self.workspace_root / ".synapse" / "development.sqlite3")
        try:
            vector = store.get_latest_for_owner(owner_id, workspace_id)
        finally:
            store.close()
        if vector is None:
            blockers.append("development_vector_not_found")
        else:
            permissions = vector.training_permissions or {}
            if permissions.get("allow_training") is not True:
                blockers.append("training_not_allowed_by_owner")
            if permissions.get("require_explicit_consent", True) and not owner_approved:
                blockers.append("explicit_consent_required")
        if blockers:
            return self._blocked(session_id=session_id, capability=capability, reasons=blockers)

        records = session_to_experience_records(
            session,
            verifier_passed=True,
            verifier_status="passed",
            examination=examination,
        )
        if not records:
            return self._blocked(
                session_id=session_id, capability=capability,
                reasons=["no_verified_experience_with_usage_rights"],
            )

        model_value = str(base_model or os.getenv("SYNAPSE_AUTONOMY_TRAIN_MODEL", "")).strip()
        model_path = Path(model_value).expanduser() if model_value else None
        if model_path is None or not model_path.is_dir():
            return self._blocked(
                session_id=session_id, capability=capability,
                reasons=["frozen_local_base_model_required"],
            )

        experience = ExperienceStore(self.workspace_root / ".synapse" / "experience.sqlite3")
        try:
            accepted, skipped = experience.append_unique(records, verified_only=True)
            if not accepted:
                return TeachingTrainingResult(
                    status="skipped",
                    session_id=session_id,
                    capability=capability,
                    blockers=("no_new_verified_experience",),
                    records_generated=len(records),
                    records_skipped=len(skipped),
                )
            snapshots = DatasetSnapshotStore(self.workspace_root / ".synapse" / "datasets")
            snapshot = snapshots.create(
                experience,
                seed=int.from_bytes(hashlib.sha256(session_id.encode("utf-8")).digest()[:4], "big"),
                metadata={
                    "origin": "teaching_session",
                    "session_id": session_id,
                    "capability": capability,
                    "examination_id": getattr(examination, "examination_id", ""),
                    "privacy_status": getattr(session, "privacy_status", "restricted"),
                    "training_usage_rights": getattr(session, "training_usage_rights", "none"),
                },
            )

            output_dir = (
                self.workspace_root / ".synapse" / "adapters"
                / f"teaching_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{session_id[-8:]}"
            )
            trainer = self._trainer
            if trainer is None:
                from synapse.training import train_lora

                trainer = train_lora
            try:
                call_kwargs = dict(trainer_kwargs or {})
                for reserved in ("experience_store", "snapshot", "base_model", "output_dir", "steps", "require_gpu", "metadata"):
                    call_kwargs.pop(reserved, None)
                call_kwargs.update({
                    "experience_store": experience,
                    "snapshot": snapshot,
                    "base_model": model_path,
                    "output_dir": output_dir,
                    "steps": max(1, int(steps)),
                    "require_gpu": bool(require_gpu),
                    "metadata": {
                        "origin": "teaching_session",
                        "session_id": session_id,
                        "capability": capability,
                        "examination_id": getattr(examination, "examination_id", ""),
                        "user_development_objective": getattr(session, "user_development_objective", ""),
                    },
                })
                evidence = _evidence_dict(trainer(**call_kwargs))
            except Exception as exc:
                return TeachingTrainingResult(
                    status="failed",
                    session_id=session_id,
                    capability=capability,
                    blockers=("trainer_error",),
                    records_generated=len(records),
                    records_accepted=len(accepted),
                    records_skipped=len(skipped),
                    snapshot_id=str(snapshot.snapshot_id),
                    base_model=str(model_path),
                    error=str(exc),
                )
        finally:
            experience.close()

        status = str(evidence.get("status") or "failed")
        promotion_status = str(evidence.get("promotion_status") or "not_promoted")
        outcome = dict(evidence)
        outcome["promotion_status"] = promotion_status
        try:
            record_training_outcome(self.workspace_root, owner_id=owner_id, outcome=outcome)
        except Exception as exc:  # development vector must never break training evidence
            return TeachingTrainingResult(
                status="failed",
                session_id=session_id,
                capability=capability,
                error=f"development_vector_update_failed: {exc}",
                details=evidence,
            )

        probes_total = int(evidence.get("behavioral_probes") or 0)
        before = evidence.get("behavioral_passed_before")
        after = evidence.get("behavioral_passed_after")
        if probes_total and isinstance(before, int) and isinstance(after, int) and before != after:
            try:
                record_evaluation_outcome(
                    self.workspace_root,
                    owner_id=owner_id,
                    capability_name=capability,
                    baseline=before / probes_total,
                    candidate=after / probes_total,
                    passed=promotion_status == "promoted",
                    details={"method": "training_behavioral_probes", "probes": probes_total},
                )
            except Exception:
                pass

        return TeachingTrainingResult(
            status=status,
            session_id=session_id,
            capability=capability,
            records_generated=len(records),
            records_accepted=len(accepted),
            records_skipped=len(skipped),
            snapshot_id=str(snapshot.snapshot_id),
            adapter_path=str(evidence.get("adapter_path") or ""),
            base_model=str(model_path),
            promotion_gate=str(evidence.get("promotion_gate") or "not_evaluated"),
            promotion_status=promotion_status,
            holdout_loss_before=evidence.get("holdout_loss_before"),
            holdout_loss_after=evidence.get("holdout_loss_after"),
            behavioral_passed_before=before if isinstance(before, int) else None,
            behavioral_passed_after=after if isinstance(after, int) else None,
            error=evidence.get("error"),
            details=evidence,
        )


__all__ = ["PROTOCOL_VERSION", "TeachingTrainingPipeline", "TeachingTrainingResult"]
