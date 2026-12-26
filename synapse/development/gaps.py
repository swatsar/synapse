"""Capability gap detection for the User Development Vector."""
from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from synapse.development.models import UserDevelopmentVector


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class CapabilityGap:
    gap_id: str = field(default_factory=lambda: f"gap_{uuid.uuid4().hex}")
    description: str = ""
    source: str = ""
    capability_id: str | None = None
    severity: str = "medium"
    detected_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gap_id": self.gap_id,
            "description": self.description,
            "source": self.source,
            "capability_id": self.capability_id,
            "severity": self.severity,
            "detected_at": self.detected_at,
        }


@dataclass
class CapabilityGapDetector:
    """Detect capability gaps from task outcomes and vector state."""

    def detect(
        self,
        vector: UserDevelopmentVector,
        observations: list[dict[str, Any]] | None = None,
    ) -> list[CapabilityGap]:
        gaps: list[CapabilityGap] = []
        seen: set[str] = set()
        for obs in observations or []:
            success = bool(obs.get("success", True))
            confidence = float(obs.get("confidence", 1.0))
            task = str(obs.get("task", "")).strip()
            if success and confidence >= 0.6:
                continue
            key = task.lower() or str(obs.get("capability", ""))
            if key in seen:
                continue
            seen.add(key)
            severity = "high" if (not success) else "medium"
            gaps.append(CapabilityGap(
                description=f"Capability gap detected for task: {task}" if task else "Unspecified capability gap",
                source=str(obs.get("source", "task_outcome")),
                capability_id=obs.get("capability_id"),
                severity=severity,
            ))
        for gap_text in vector.capability_gaps:
            if gap_text not in seen:
                seen.add(gap_text)
                gaps.append(CapabilityGap(
                    description=gap_text,
                    source="declared",
                    severity="medium",
                ))
        return gaps