"""Deterministic fingerprints for immutable action plans.

An approval must be bound to the exact plan a human reviewed. The runtime
therefore hashes the canonical JSON representation of the plan and stores that
hash with the approval. Replaying the approved plan recomputes the hash and
refuses to execute if anything changed.

The hash deliberately covers every field of the plan, including the plan id,
steps and capability requirements. Hashing is deterministic across processes
because keys are sorted and no whitespace is emitted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

PROTOCOL_VERSION: str = "1.0"


class PlanIntegrityError(ValueError):
    """Raised when a plan is missing or no longer matches its approved hash."""


def canonical_plan_json(plan: Mapping[str, Any]) -> str:
    """Return a stable JSON encoding of a plan dictionary."""
    return json.dumps(
        plan,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def compute_plan_hash(plan: Mapping[str, Any]) -> str:
    """Return the SHA-256 fingerprint of a plan."""
    return hashlib.sha256(canonical_plan_json(plan).encode("utf-8")).hexdigest()


def verify_plan_hash(plan: Mapping[str, Any] | None, expected: str | None) -> str:
    """Verify a plan against an expected fingerprint and return the hash.

    Raises:
        PlanIntegrityError: when the plan or expected hash is missing, or when
            the recomputed hash differs from the approved one.
    """
    if plan is None:
        raise PlanIntegrityError("Approved plan is missing")
    if not expected:
        raise PlanIntegrityError("Approval is not bound to a plan hash")
    actual = compute_plan_hash(plan)
    if actual != expected:
        raise PlanIntegrityError(
            "Approved plan has changed; request a new approval"
        )
    return actual
