"""Read-only Cognitive Memory model (tasks.md section 24).

Separates memory kinds logically (not necessarily physically). Records carry
provenance, versioning, temporal relevance, isolation, privacy filtering and
deletion mechanisms. **No model call, no training, no activation.** Distinguishes
deleting a memory record from deleting influence from trained weights; does NOT
promise complete neural forgetting. No cross-user/workspace mixing; no secrets.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

from typing import Any

__all__ = [
    "MEMORY_KINDS",
    "MEMORY_REQUIRED_FIELDS",
    "make_memory_record",
    "memory_manifest",
    "can_delete_record",
]

# §24 memory kinds
MEMORY_KINDS: tuple[str, ...] = (
    "working",
    "episodic",
    "semantic",
    "procedural",
    "research",
    "evolutionary",
    "teacher",
    "development",
)

# §24 ensure list
MEMORY_REQUIRED_FIELDS: tuple[str, ...] = (
    "kind",
    "provenance",
    "version",
    "dedup_key",
    "retrieval",
    "semantic_rank",
    "temporal_relevance",
    "user_id",
    "workspace_id",
    "privacy_filtered",
    "deletable",
    "content_hash",
)


def make_memory_record(
    *,
    kind: str,
    content_ref: str,
    provenance: str,
    user_id: str,
    workspace_id: str,
    version: int = 1,
    source: str | None = None,
    temporal_relevance: float = 1.0,
    privacy_filtered: bool = True,
    contains_secret: bool = False,
    contains_personal_data: bool = False,
    retrieval: bool = True,
    semantic_rank: float | None = None,
    timestamp: str | None = None,
    deletable: bool = True,
    content_hash: str | None = None,
    verified: bool = False,
) -> dict[str, Any]:
    """Build a read-only, isolated, provenance-bearing memory record (no storage)."""
    kind = kind if kind in MEMORY_KINDS else "working"
    # never store secrets; personal data only if necessary + filtered
    safe = privacy_filtered and not contains_secret
    return {
        "kind": kind,
        "content_ref": content_ref,
        "provenance": provenance,
        "source": source,
        "version": version,
        "dedup_key": content_hash or content_ref,
        "retrieval": bool(retrieval),
        "semantic_rank": semantic_rank,
        "temporal_relevance": temporal_relevance,
        "timestamp": timestamp,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "privacy_filtered": privacy_filtered,
        "contains_secret": contains_secret,
        "contains_personal_data": contains_personal_data,
        "stored_safe": safe,
        "deletable": deletable,
        "content_hash": content_hash,
        "verified": verified,
        "read_only": True,
        "note": "isolated per user/workspace; provenance+versioned; secret not stored; no unlearning claim",
    }


def memory_manifest(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Read-only summary; verifies isolation + no secrets + provenance."""
    kinds: dict[str, int] = {}
    users = set()
    workspaces = set()
    secret_violations = []
    missing_provenance = []
    for r in records:
        kinds[r.get("kind", "working")] = kinds.get(r.get("kind", "working"), 0) + 1
        users.add(r.get("user_id"))
        workspaces.add(r.get("workspace_id"))
        if r.get("contains_secret") or not r.get("stored_safe", False):
            secret_violations.append(r.get("content_ref"))
        if not r.get("provenance"):
            missing_provenance.append(r.get("content_ref"))
    return {
        "n": len(records),
        "by_kind": kinds,
        "kinds_present": sorted(kinds),
        "users": len(users),
        "workspaces": len(workspaces),
        "isolated": len(users) <= 1 and len(workspaces) <= 1,  # no cross mixing in this view
        "secret_violations": secret_violations,
        "missing_provenance": missing_provenance,
        "all_deletable": all(r.get("deletable") for r in records) if records else True,
        "read_only": True,
    }


def can_delete_record(record: dict[str, Any]) -> dict[str, Any]:
    """Deletion of a record != deletion of influence from trained weights."""
    return {
        "record_deletable": record.get("deletable") is True,
        "removes_from_memory": record.get("deletable") is True,
        "removes_from_trained_weights": False,  # NOT promised
        "note": "record deletion != neural unlearning; no complete-forgetting claim without a verified method",
    }
