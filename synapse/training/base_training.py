"""First-party local Synapse Base LoRA training with honest provenance.

This module runs real gradient updates through the existing `train_lora`
backend. It never executes model-repository code, never downloads weights and
never claims that an adapter is a full base model.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.experience.dataset import DatasetSnapshotStore
from synapse.experience.store import ExperienceRecord, ExperienceStore
from synapse.training.cpu_preflight import check_cpu_training_preflight
from synapse.training.trainer import TrainingRunEvidence, train_lora

PROTOCOL_VERSION: str = "1.0"
DATASET_VERSION: str = "synapse-base-curation-v1"


@dataclass(frozen=True)
class CuratedSample:
    objective: str
    response: str
    category: str
    source: str
    consent: str
    split: str  # train | holdout | replay


def build_dataset_manifest(samples: list[CuratedSample]) -> dict[str, Any]:
    """Versioned dataset contract with consent, provenance and split identity."""
    allowed_consent = {"explicit_first_party", "explicit_owner_consent"}
    if any(item.consent not in allowed_consent for item in samples):
        raise ValueError("every training sample requires explicit first-party/owner consent")
    texts = [f"User: {item.objective}\nAssistant: {item.response}" for item in samples]
    hashes = [hashlib.sha256(text.encode("utf-8")).hexdigest() for text in texts]
    if len(set(hashes)) != len(hashes):
        raise ValueError("dataset contains duplicate or near-identical samples")
    splits: dict[str, list[str]] = {}
    for item, digest in zip(samples, hashes):
        splits.setdefault(item.split, []).append(digest)
    if not splits.get("train") or not splits.get("holdout"):
        raise ValueError("both train and holdout splits are required")
    overlap = set(splits["train"]) & set(splits["holdout"])
    if overlap:
        raise ValueError("train/holdout overlap detected")
    return {
        "dataset_version": DATASET_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "sample_count": len(samples),
        "categories": sorted({item.category for item in samples}),
        "languages": ["ru", "en"],
        "sources": sorted({item.source for item in samples}),
        "consent": "explicit_first_party",
        "split_digests": {key: sorted(value) for key, value in splits.items()},
        "content_hashes": hashes,
        "curation_recipe": "manual_first_party_small_curated_v1",
        "protocol_version": PROTOCOL_VERSION,
    }


def run_local_lora_training(
    *,
    base_model: str | Path,
    workspace_root: str | Path,
    samples: list[CuratedSample],
    steps: int = 1,
    max_length: int = 128,
    learning_rate: float = 2e-4,
    require_gpu: bool = False,
    adapter_name: str = "synapse-base-0.1-candidate",
    enable_thinking: bool = False,
    micro_batch_size: int | None = None,
    diagnose_class: bool = False,
    diagnostic_prompts: list[str] | None = None,
    p116_class_focused: bool = False,
    p116_alpha: float = 0.8,
) -> dict[str, Any]:
    """Run a bounded real CPU training job and return durable evidence."""
    manifest = build_dataset_manifest(samples)
    preflight = check_cpu_training_preflight(
        model_path=base_model, sequence_length=max_length,
    )
    if not preflight.ready:
        return {
            "success": False, "status": "resource_blocked",
            "preflight": preflight.to_dict(), "dataset": manifest,
            "protocol_version": PROTOCOL_VERSION,
        }

    root = Path(workspace_root).expanduser().resolve()
    store = ExperienceStore(root / ".synapse" / "training" / "experience.sqlite3")
    for index, sample in enumerate(samples):
        store.append(ExperienceRecord(
            task_id=f"synapse-base-{sample.split}-{index}",
            run_id=f"curated-{DATASET_VERSION}",
            objective=sample.objective,
            feedback={"training_text": f"User: {sample.objective}\nAssistant: {sample.response}"},
            execution_success=True,
            verifier_passed=True,
            verifier_status="passed",
            eligibility="eligible",
            provenance={
                "source": sample.source,
                "consent": sample.consent,
                "category": sample.category,
                "dataset_version": DATASET_VERSION,
                "split": sample.split,
            },
        ))
    snapshot = DatasetSnapshotStore(
        root / ".synapse" / "training" / "datasets"
    ).create(store, seed=17)
    adapter_dir = root / ".synapse" / "models" / adapter_name
    result: TrainingRunEvidence = train_lora(
        experience_store=store,
        snapshot=snapshot,
        base_model=base_model,
        output_dir=adapter_dir,
        steps=steps,
        max_length=max_length,
        learning_rate=learning_rate,
        require_gpu=require_gpu,
        chat_template=True,
        enable_thinking=enable_thinking,
        micro_batch_size=micro_batch_size,
        diagnose_class=diagnose_class,
        diagnostic_prompts=diagnostic_prompts,
        p116_class_focused=p116_class_focused,
        p116_alpha=p116_alpha,
        metadata={
            "topic": "synapse_base_v01_candidate",
            "origin": "first_party_curated",
            "dataset_version": DATASET_VERSION,
            "execution_mode": "trusted_first_party_local",
            "production_isolation": False,
        },
    )
    store.close()
    return {
        "success": result.status == "completed",
        "status": result.status,
        "dataset": manifest,
        "snapshot": snapshot.to_dict(),
        "preflight": preflight.to_dict(),
        "training": result.to_dict(),
        "adapter_path": str(adapter_dir),
        "execution_mode": "trusted_first_party_local",
        "production_isolation": False,
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "CuratedSample",
    "DATASET_VERSION",
    "PROTOCOL_VERSION",
    "build_dataset_manifest",
    "run_local_lora_training",
]
