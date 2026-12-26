"""Read-only Epistemic Engine (tasks.md section 23).

Distinguishes claim kinds and tracks provenance/verification/uncertainty.
**No model call, no training, no activation.** No absolute truth from user,
teacher, or internal model; priority of verification is domain-specific; nothing
unverified may become training knowledge. Correlation != causation.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

from typing import Any

__all__ = ["CLAIM_STATES", "PROVENANCE_FIELDS", "classify_claim", "can_become_training_knowledge"]

# §23 states
CLAIM_STATES: tuple[str, ...] = (
    "idea",
    "hypothesis",
    "observation",
    "opinion",
    "claim",
    "evidence",
    "verified_knowledge",
    "contradictory_evidence",
    "rejected_hypothesis",
    "uncertainty",
)

# §23 required fields for a significant claim
PROVENANCE_FIELDS: tuple[str, ...] = (
    "identity",
    "source",
    "provenance",
    "evidence",
    "verification_method",
    "verification_status",
    "time",
    "scope",
    "contradictions",
    "limitations",
    "revision_history",
)


def classify_claim(
    *,
    text: str,
    kind: str | None = None,
    evidence: list[str] | None = None,
    verification_status: str | None = None,
    source: str | None = None,
    contradicted_by: list[str] | None = None,
    domain_verified: bool = False,
    reproducible: bool = False,
) -> dict[str, Any]:
    """Classify a claim read-only with honest uncertainty. No truth asserted."""
    kind = kind or "claim"
    if kind not in CLAIM_STATES:
        kind = "uncertainty"
    evidence = list(evidence or [])
    contradicted_by = list(contradicted_by or [])

    if contradicted_by:
        state = "contradictory_evidence"
    elif kind == "rejected_hypothesis":
        state = "rejected_hypothesis"
    elif domain_verified and reproducible and evidence and verification_status == "verified":
        state = "verified_knowledge"
    elif evidence and verification_status in ("evidence", "verified"):
        state = "evidence"
    elif kind in CLAIM_STATES:
        state = kind
    else:
        state = "uncertainty"

    has_evidence = bool(evidence) and not contradicted_by
    return {
        "text": text,
        "state": state,
        "kind": kind,
        "source": source,
        "evidence_count": len(evidence),
        "contradictions": contradicted_by,
        "verification_status": verification_status or "unverified",
        "domain_verified": domain_verified,
        "reproducible": reproducible,
        "has_evidence": has_evidence,
        "uncertain": state
        in ("uncertainty", "contradictory_evidence", "hypothesis", "opinion", "claim"),
        "absolute_truth": False,  # no source is absolutely true
        "note": "read-only; domain-specific verification; not training-ready unless verified",
    }


def can_become_training_knowledge(classified: dict[str, Any]) -> bool:
    """Only independently verified, reproducible, non-contradicted knowledge.

    A user/teacher/model assertion alone is not enough; rejected hypotheses and
    uncertainty are kept as research memory but NOT used as training knowledge.
    """
    return (
        classified.get("state") == "verified_knowledge"
        and classified.get("has_evidence") is True
        and not classified.get("contradictions")
        and classified.get("reproducible") is True
        and classified.get("domain_verified") is True
    )
