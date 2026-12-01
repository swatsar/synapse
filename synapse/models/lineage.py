"""Durable, honest lineage for the distinct Synapse model lines.

This module does not create weights and does not claim Synapse pretrained a
model from scratch. It records what actually exists on disk:

* ``synapse_base``    - the shared base line. Its first root is a third-party
                        open-weight checkpoint (Qwen2.5-0.5B-Instruct, Apache-2.0)
                        adopted under the Synapse Base strategy. Until a real
                        weight-update run is promoted, this root stays a
                        ``candidate`` and its provenance says so explicitly.
* ``synapse_personal``- owner-scoped LoRA adapters produced by the real PEFT
                        trainer in ``synapse.training``.
* ``synapse_task``    - task-specialised adapters.

Synapse Memory and Synapse Harness are deliberately NOT registered here: they
are external knowledge and algorithms/workflows, not neural weight artifacts.
Registering them would mix distinct model entities, which this contract forbids.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

PROTOCOL_VERSION: str = "1.0"

ModelFamily = Literal["synapse_base", "synapse_personal", "synapse_task"]
ModelStatus = Literal["candidate", "stable", "rejected", "rolled_back"]
CheckpointOrigin = Literal["upstream_open_weights", "synapse_trained_adapter"]

MODEL_FAMILIES: tuple[str, ...] = ("synapse_base", "synapse_personal", "synapse_task")
MODEL_STATUSES: tuple[str, ...] = ("candidate", "stable", "rejected", "rolled_back")
BASE_ROOT_VERSION: str = "0.1.0-upstream-root"

# Metadata files are small; hashing the multi-hundred-MB tensor files on every
# registration would make the registry unusable on CPU-only machines. Large
# files are recorded with their size but are not hashed here. Full artifact
# verification remains the job of ``synapse.models.secure_download``.
_HASHABLE_METADATA_FILES: tuple[str, ...] = (
    "config.json",
    "generation_config.json",
    "tokenizer_config.json",
    "tokenizer.json",
    "special_tokens_map.json",
    "adapter_config.json",
    "training_manifest.json",
    "LICENSE",
    "README.md",
)
_HASH_SIZE_CAP_BYTES: int = 32 * 1024 * 1024


def checkpoint_provenance(path: str | Path) -> dict[str, Any]:
    """Return real on-disk evidence for a checkpoint without loading weights.

    Only metadata files are hashed; tensor files are listed with their byte
    size. This is provenance evidence, not a claim of full artifact integrity.
    """
    root = Path(path).expanduser().resolve()
    result: dict[str, Any] = {
        "path": str(root),
        "exists": root.is_dir(),
        "files": {},
        "hashes": {},
        "total_bytes": 0,
        "protocol_version": PROTOCOL_VERSION,
    }
    if not root.is_dir():
        return result
    for item in sorted(root.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        try:
            size = item.stat().st_size
        except OSError:
            continue
        relative = item.relative_to(root).as_posix()
        result["files"][relative] = size
        result["total_bytes"] += size
        if item.name in _HASHABLE_METADATA_FILES and size <= _HASH_SIZE_CAP_BYTES:
            try:
                result["hashes"][relative] = hashlib.sha256(item.read_bytes()).hexdigest()
            except OSError:
                pass
    return result


class LineageRecord(BaseModel):
    """A single versioned node in one Synapse model line."""

    model_id: str
    family: ModelFamily
    version: str
    parent_version: str | None = None
    architecture: str = ""
    tokenizer_id: str = ""
    tokenizer_fingerprint: str | None = None
    base_checkpoint: str = ""
    checkpoint_path: str | None = None
    origin: CheckpointOrigin
    license: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)
    training_recipe: str | None = None
    dataset_manifest: str | None = None
    training_config: dict[str, Any] = Field(default_factory=dict)
    adapter_lineage: list[str] = Field(default_factory=list)
    evaluation_ids: list[str] = Field(default_factory=list)
    compatibility: dict[str, Any] = Field(default_factory=dict)
    artifact_checksums: dict[str, str] = Field(default_factory=dict)
    artifact_sizes: dict[str, int] = Field(default_factory=dict)
    status: ModelStatus = "candidate"
    owner_id: str = "local"
    tenant_id: str = "local"
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    promoted_at: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION

    @property
    def key(self) -> tuple[str, str]:
        return (self.model_id, self.version)


class ModelLineageStore:
    """Thread-safe, atomic JSON store for model lineage records."""

    def __init__(self, workspace_root: str | Path | None = None):
        root = Path(
            workspace_root
            or os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())
        ).expanduser().resolve()
        self.workspace_root = root
        self.root = root / ".synapse" / "models"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "lineage.json"
        self._lock = threading.Lock()

    def _load(self) -> list[LineageRecord]:
        if not self.path.is_file():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [LineageRecord(**item) for item in payload.get("records", [])]

    def _save(self, records: list[LineageRecord]) -> None:
        payload = {
            "protocol_version": PROTOCOL_VERSION,
            "records": [record.model_dump() for record in records],
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def register(self, record: LineageRecord) -> LineageRecord:
        with self._lock:
            records = self._load()
            if any(existing.key == record.key for existing in records):
                raise ValueError(f"lineage already registered: {record.model_id}@{record.version}")
            records.append(record)
            self._save(records)
        return record

    def get(self, model_id: str, version: str) -> LineageRecord | None:
        for record in self._load():
            if record.key == (model_id, version):
                return record
        return None

    def list(self, *, family: ModelFamily | None = None) -> list[LineageRecord]:
        records = self._load()
        if family is not None:
            records = [record for record in records if record.family == family]
        return sorted(records, key=lambda record: (record.created_at, record.version))

    def latest(self, model_id: str) -> LineageRecord | None:
        matches = [record for record in self._load() if record.model_id == model_id]
        return max(matches, key=lambda record: (record.created_at, record.version)) if matches else None

    def set_status(self, model_id: str, version: str, status: ModelStatus) -> LineageRecord:
        if status not in MODEL_STATUSES:
            raise ValueError(f"unknown lineage status: {status}")
        with self._lock:
            records = self._load()
            for index, record in enumerate(records):
                if record.key == (model_id, version):
                    updated = record.model_copy(update={
                        "status": status,
                        "promoted_at": datetime.now(UTC).isoformat() if status == "stable" else None,
                    })
                    records[index] = updated
                    self._save(records)
                    return updated
        raise KeyError(f"lineage not found: {model_id}@{version}")

    def rollback(self, model_id: str, version: str) -> LineageRecord:
        """Mark one version as rolled back; never deletes evidence."""
        return self.set_status(model_id, version, "rolled_back")


def upstream_base_root(
    *,
    model_id: str = "synapse-base",
    checkpoint_path: str | Path | None = None,
) -> LineageRecord:
    """Build the honest first Synapse Base lineage root.

    The checkpoint is an adopted upstream open-weight model. It is registered
    as a ``candidate``: promotion to ``stable`` requires a regression report
    and an explicit operator authorization through the Regression Guardian.
    """
    path = Path(checkpoint_path or "").expanduser().resolve() if checkpoint_path else None
    evidence = checkpoint_provenance(path) if path is not None else {"exists": False}
    license_file = (path / "LICENSE") if path is not None else None
    license_text = ""
    if license_file is not None and license_file.is_file():
        try:
            license_text = license_file.read_text(encoding="utf-8", errors="replace")[:400]
        except OSError:
            license_text = ""
    return LineageRecord(
        model_id=model_id,
        family="synapse_base",
        version=BASE_ROOT_VERSION,
        architecture="decoder-only causal LM (adopted upstream checkpoint)",
        tokenizer_id="Qwen2.5 tokenizer (upstream)",
        base_checkpoint="Qwen/Qwen2.5-0.5B-Instruct",
        checkpoint_path=str(path) if path else None,
        origin="upstream_open_weights",
        license="Apache-2.0" if "Apache License" in license_text else None,
        provenance={
            "upstream_repo": "Qwen/Qwen2.5-0.5B-Instruct",
            "revision": "main",
            "adopted_by": "Synapse Base strategy section 5.2",
            "from_scratch_pretraining": False,
            "evidence": evidence,
        },
        training_recipe=None,
        compatibility={"inference": "local_transformers", "trainable": True, "quantized": False},
        artifact_checksums=evidence.get("hashes", {}),
        artifact_sizes=evidence.get("files", {}),
        status="candidate",
        metadata={
            "note": (
                "No Synapse-trained base weights exist. This is the adopted "
                "third-party root on which personal/task LoRA adapters are built."
            )
        },
    )


def from_adapter_manifest(
    manifest: dict[str, Any],
    *,
    owner_id: str = "local",
    tenant_id: str = "local",
    model_id: str | None = None,
    version: str | None = None,
) -> LineageRecord:
    """Build a personal-adapter lineage node from a REAL trainer manifest.

    Rejects manifests that do not prove a completed, promoted training run, so
    a fake adapter directory cannot enter the lineage.
    """
    if manifest.get("promotion_status") != "promoted":
        raise ValueError("only a promoted adapter manifest can enter lineage")
    run_id = str(manifest.get("run_id") or "").strip()
    if not run_id:
        raise ValueError("adapter manifest has no run_id")
    path = str(manifest.get("adapter_path") or "").strip() or None
    evidence = checkpoint_provenance(path) if path else {"exists": False}
    return LineageRecord(
        model_id=model_id or run_id,
        family="synapse_personal",
        version=version or run_id,
        parent_version=str(manifest.get("parent_version") or BASE_ROOT_VERSION),
        architecture="PEFT LoRA adapter",
        tokenizer_id=str(manifest.get("base_model") or ""),
        base_checkpoint=str(manifest.get("base_model") or ""),
        checkpoint_path=path,
        origin="synapse_trained_adapter",
        training_recipe=json.dumps({
            "mode": manifest.get("mode"),
            "steps": manifest.get("steps"),
            "micro_batch_size": manifest.get("micro_batch_size"),
            "gradient_accumulation_steps": manifest.get("gradient_accumulation_steps"),
            "learning_rate": manifest.get("learning_rate"),
        }, sort_keys=True),
        dataset_manifest=manifest.get("snapshot_id"),
        training_config={
            "steps": manifest.get("steps"),
            "final_loss": manifest.get("final_loss"),
            "holdout_loss_before": manifest.get("holdout_loss_before"),
            "holdout_loss_after": manifest.get("holdout_loss_after"),
            "trainable_parameter_count": manifest.get("trainable_parameter_count"),
            "device": manifest.get("device"),
        },
        artifact_checksums={
            "adapter_model.safetensors": str(manifest.get("adapter_hash") or ""),
            **evidence.get("hashes", {}),
        },
        artifact_sizes=evidence.get("files", {}),
        status="candidate",
        owner_id=owner_id,
        tenant_id=tenant_id,
        compatibility={
            "base_model": manifest.get("base_model"),
            "base_model_hash": manifest.get("base_model_hash"),
            "reload_forward_pass": True,
        },
        metadata={"promotion_gate_at_training": manifest.get("promotion_gate")},
    )


__all__ = [
    "BASE_ROOT_VERSION",
    "MODEL_FAMILIES",
    "MODEL_STATUSES",
    "PROTOCOL_VERSION",
    "LineageRecord",
    "ModelLineageStore",
    "checkpoint_provenance",
    "from_adapter_manifest",
    "upstream_base_root",
]
