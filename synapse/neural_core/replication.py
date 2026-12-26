"""Controlled self-replication of the experimental own core's own weights.

Replication means creating a new immutable candidate version whose checkpoint is
an exact, verified byte copy of an existing candidate. The parent is loaded with
SHA-256 verification and its own weight summary is recorded as provenance. No
training, activation, serving, process spawning or deployment occurs here; the
gated ``neural_core/replicate`` action requires owner approval.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.neural_core.growth import CoreGrowthBlocked, load_candidate
from synapse.neural_core.registry import CoreRegistry

PROTOCOL_VERSION = "1.0"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _new_version_id() -> str:
    return f"core_{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}" f"_{uuid.uuid4().hex[:6]}"


def replicate_core_candidate(
    registry: CoreRegistry,
    version_id: str | None = None,
    *,
    owner_approved: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """Create a verified exact replica of the core's own candidate weights."""
    if not owner_approved:
        raise CoreGrowthBlocked("owner_approval_required")
    note_text = str(note or "").strip()[:2_000]
    if version_id is None:
        latest = registry.latest_version()
        if latest is None:
            raise CoreGrowthBlocked("core_candidate_not_found")
        version_id = str(latest.get("version_id") or "")
    if not version_id:
        raise CoreGrowthBlocked("core_candidate_not_found")
    parent_manifest = registry.get_manifest(version_id)
    if parent_manifest is None:
        raise CoreGrowthBlocked("core_candidate_not_found")
    # Verifies the parent checkpoint hash and gives access to its own weights.
    parent_model, _, _ = load_candidate(registry, version_id)
    parent_summary = parent_model.own_weight_summary(include_tensors=False)
    parent_checkpoint = registry.checkpoint_path(version_id)
    if not parent_checkpoint.is_file():
        raise CoreGrowthBlocked("core_checkpoint_missing")
    expected_hash = parent_manifest.get("checkpoint_sha256")
    if not expected_hash or _sha256_file(parent_checkpoint) != expected_hash:
        raise CoreGrowthBlocked("core_checkpoint_hash_mismatch")

    new_id = _new_version_id()
    created_at = datetime.now(UTC).isoformat()
    manifest = dict(parent_manifest)
    manifest.update(
        {
            "version_id": new_id,
            "created_at": created_at,
            "status": "candidate",
            "activated": False,
            "promoted": False,
            "changes_base_weights": False,
            "owner_approved": True,
            "replication": {
                "mode": "exact_candidate_weight_replication",
                "replicated_from": version_id,
                "source_checkpoint_sha256": expected_hash,
                "weight_sha256": parent_summary.get("weight_sha256"),
                "parameter_count": parent_summary.get("parameter_count"),
                "exact_copy": True,
                "note": note_text,
                "owner_approved": True,
                "created_at": created_at,
            },
            "weight_update": {
                "weights_changed": False,
                "in_place": False,
                "replicated": True,
                "protocol_version": PROTOCOL_VERSION,
            },
            "note": (
                "exact immutable replica of a previous own-core candidate; "
                "no training, activation, promotion or base-weight edit"
            ),
        }
    )
    registry.versions_dir.mkdir(parents=True, exist_ok=True)
    final_dir = registry.versions_dir / new_id
    temp_dir = registry.versions_dir / f".tmp_{new_id}"
    temp_dir.mkdir(parents=True, exist_ok=False)
    try:
        checkpoint_path = temp_dir / "checkpoint.pt"
        shutil.copyfile(parent_checkpoint, checkpoint_path)
        copied_hash = _sha256_file(checkpoint_path)
        if copied_hash != expected_hash:
            raise CoreGrowthBlocked("core_replication_hash_mismatch")
        manifest["checkpoint_file"] = "checkpoint.pt"
        manifest["checkpoint_sha256"] = copied_hash
        (temp_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temp_dir.rename(final_dir)
        try:
            registry.record_version(manifest)
        except Exception:
            shutil.rmtree(final_dir, ignore_errors=True)
            raise
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return {
        "status": "replicated",
        "version_id": new_id,
        "replicated_from": version_id,
        "exact_copy": True,
        "checkpoint_sha256": copied_hash,
        "weight_sha256": parent_summary.get("weight_sha256"),
        "parameter_count": parent_summary.get("parameter_count"),
        "owner_approved": True,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "manifest": manifest,
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = ["PROTOCOL_VERSION", "replicate_core_candidate"]
