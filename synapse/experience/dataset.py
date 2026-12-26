"""Immutable verified-only dataset snapshots built from ExperienceStore."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.experience.store import ExperienceRecord, ExperienceStore, training_identity

PROTOCOL_VERSION = "1.0"
_SNAPSHOT_ID_RE = re.compile(r"^ds_[A-Za-z0-9_-]{1,80}$")
_DERIVED_METADATA_KEYS = (
    "seed",
    "verified_record_count",
    "source_record_count",
    "duplicate_records_dropped",
)


def _hash_payload(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DatasetSnapshot:
    snapshot_id: str
    schema_version: str
    source_record_ids: tuple[str, ...]
    train_ids: tuple[str, ...]
    dev_ids: tuple[str, ...]
    holdout_ids: tuple[str, ...]
    manifest_hash: str
    created_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "schema_version": self.schema_version,
            "source_record_ids": list(self.source_record_ids),
            "train_ids": list(self.train_ids),
            "dev_ids": list(self.dev_ids),
            "holdout_ids": list(self.holdout_ids),
            "manifest_hash": self.manifest_hash,
            "created_at": self.created_at,
            "metadata": self.metadata,
            "protocol_version": PROTOCOL_VERSION,
        }


def _manifest_payload_from_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the exact payload hashed at creation time.

    Snapshots persist derived metadata counters (record counts, seed) for
    operators; those were not part of the original manifest. Remove them
    before recomputing the content address.
    """
    metadata = dict(payload.get("metadata") or {})
    seed = metadata.pop("seed", None)
    for key in _DERIVED_METADATA_KEYS:
        metadata.pop(key, None)
    return {
        "schema_version": payload.get("schema_version", ""),
        "source_record_ids": list(payload.get("source_record_ids") or []),
        "train_ids": list(payload.get("train_ids") or []),
        "dev_ids": list(payload.get("dev_ids") or []),
        "holdout_ids": list(payload.get("holdout_ids") or []),
        "seed": seed if seed is not None else 0,
        "metadata": metadata,
    }


def _validate_splits(payload: dict[str, Any]) -> None:
    source = list(payload.get("source_record_ids") or [])
    train = list(payload.get("train_ids") or [])
    dev = list(payload.get("dev_ids") or [])
    holdout = list(payload.get("holdout_ids") or [])
    if len(source) != len(set(source)):
        raise ValueError("Dataset snapshot has duplicate source record ids")
    if any(len(split) != len(set(split)) for split in (train, dev, holdout)):
        raise ValueError("Dataset snapshot split contains duplicate ids")
    if set(train) & set(dev) or set(train) & set(holdout) or set(dev) & set(holdout):
        raise ValueError("Dataset snapshot splits overlap")
    if set(train) | set(dev) | set(holdout) != set(source):
        raise ValueError("Dataset snapshot splits do not cover source records")


class DatasetSnapshotStore:
    """Create and persist content-addressed snapshots without mutable splits."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def create(
        self,
        experience_store: ExperienceStore,
        *,
        seed: int = 0,
        train_ratio: float = 0.8,
        dev_ratio: float = 0.1,
        metadata: dict[str, Any] | None = None,
    ) -> DatasetSnapshot:
        if not 0 < train_ratio < 1 or not 0 <= dev_ratio < 1 or train_ratio + dev_ratio >= 1:
            raise ValueError("train_ratio and dev_ratio must leave a non-empty holdout split")
        records = experience_store.list_records(verified_only=True, limit=10000)
        if not records:
            raise ValueError("No verified experience records available for dataset snapshot")
        source_count = len(records)
        # A teacher can return the same pair in several cycles. Duplicate
        # training texts add no information and bias the adapter toward one
        # answer, so the snapshot keeps only the first (newest) record per
        # identity.
        unique: dict[str, ExperienceRecord] = {}
        for record in records:
            unique.setdefault(training_identity(record), record)
        records = list(unique.values())
        records = sorted(records, key=lambda record: record.record_hash)
        ids = [record.experience_id for record in records]
        shuffled = list(ids)
        random.Random(seed).shuffle(shuffled)
        train_end = max(1, int(len(shuffled) * train_ratio))
        # A single (or heavily deduplicated) record must not be repeated in
        # holdout: clamp dev_end so it never precedes train_end. With one
        # record this yields train=[one], dev=(), holdout=(), which preflight
        # rejects via non_empty_holdout_required while still allowing the
        # operator to create the snapshot.
        dev_end = max(
            train_end, min(len(shuffled) - 1, train_end + max(1, int(len(shuffled) * dev_ratio)))
        )
        train_ids = tuple(shuffled[:train_end])
        dev_ids = tuple(shuffled[train_end:dev_end])
        holdout_ids = tuple(shuffled[dev_end:])
        manifest = {
            "schema_version": "1.0",
            "source_record_ids": ids,
            "train_ids": list(train_ids),
            "dev_ids": list(dev_ids),
            "holdout_ids": list(holdout_ids),
            "seed": seed,
            "metadata": metadata or {},
        }
        snapshot = DatasetSnapshot(
            snapshot_id=f"ds_{uuid.uuid4().hex}",
            schema_version="1.0",
            source_record_ids=tuple(ids),
            train_ids=train_ids,
            dev_ids=dev_ids,
            holdout_ids=holdout_ids,
            manifest_hash=_hash_payload(manifest),
            created_at=datetime.now(UTC).isoformat(),
            metadata={
                **(metadata or {}),
                "seed": seed,
                "verified_record_count": len(records),
                "source_record_count": source_count,
                "duplicate_records_dropped": source_count - len(records),
            },
        )
        path = self.root / f"{snapshot.snapshot_id}.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, path)
        return snapshot

    def list(self) -> list[dict[str, Any]]:
        """List persisted immutable snapshot manifests."""
        snapshots: list[dict[str, Any]] = []
        for path in sorted(
            self.root.glob("ds_*.json"), key=lambda item: item.stat().st_mtime, reverse=True
        ):
            try:
                snapshots.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return snapshots

    def load(self, snapshot_id: str) -> DatasetSnapshot:
        if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise ValueError("Invalid snapshot id")
        path = (self.root / f"{snapshot_id}.json").resolve()
        if path.parent != self.root:
            raise ValueError("Snapshot path escapes snapshot store")
        if not path.is_file():
            raise FileNotFoundError(snapshot_id)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Dataset snapshot payload must be an object")
        if payload.get("snapshot_id") != snapshot_id:
            raise ValueError("Dataset snapshot id mismatch")
        manifest = _manifest_payload_from_snapshot(payload)
        if _hash_payload(manifest) != payload.get("manifest_hash"):
            raise ValueError("Dataset snapshot manifest hash mismatch")
        _validate_splits(payload)
        return DatasetSnapshot(
            snapshot_id=payload["snapshot_id"],
            schema_version=payload["schema_version"],
            source_record_ids=tuple(payload["source_record_ids"]),
            train_ids=tuple(payload["train_ids"]),
            dev_ids=tuple(payload["dev_ids"]),
            holdout_ids=tuple(payload["holdout_ids"]),
            manifest_hash=payload["manifest_hash"],
            created_at=payload["created_at"],
            metadata=payload.get("metadata", {}),
        )


__all__ = ["DatasetSnapshot", "DatasetSnapshotStore", "PROTOCOL_VERSION"]
