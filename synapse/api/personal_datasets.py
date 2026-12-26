"""Owner-scoped, consent-bound personal training datasets."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from synapse.training.base_training import CuratedSample

PROTOCOL_VERSION: str = "1.0"
DATASET_SCHEMA: str = "personal-dataset-v1"


class DatasetContractError(ValueError):
    """Dataset violates consent, provenance or separation rules."""


@dataclass(frozen=True)
class PersonalExample:
    example_id: str
    objective: str
    response: str
    source: str
    consent: str
    category: str = "personal"
    language: str = "ru"
    split: str = "train"
    verified: bool = False
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def build_personal_manifest(
    *, owner_id: str, tenant_id: str, name: str, examples: list[PersonalExample],
) -> dict[str, Any]:
    """Validate consent/provenance, duplicates and split separation."""
    if not examples:
        raise DatasetContractError("dataset must contain examples")
    bad = [item.example_id for item in examples if item.consent != "explicit_owner_consent"]
    if bad:
        raise DatasetContractError("examples without explicit owner consent: " + ",".join(bad))
    unverified = [item.example_id for item in examples if not item.verified]
    if unverified:
        raise DatasetContractError("unverified examples cannot be used for training: " + ",".join(unverified))
    fingerprints = [_norm(f"{item.objective}|{item.response}") for item in examples]
    if len(set(fingerprints)) != len(fingerprints):
        raise DatasetContractError("duplicate or near-duplicate examples detected")
    train = [item for item in examples if item.split == "train"]
    holdout = [item for item in examples if item.split == "holdout"]
    if not train or not holdout:
        raise DatasetContractError("train and holdout splits are both required")
    if set(fingerprints[i] for i, e in enumerate(examples) if e.split == "train") & set(
        fingerprints[i] for i, e in enumerate(examples) if e.split == "holdout"
    ):
        raise DatasetContractError("train/holdout overlap")
    payload = {
        "schema": DATASET_SCHEMA,
        "name": name,
        "owner_id": owner_id,
        "tenant_id": tenant_id,
        "example_count": len(examples),
        "categories": sorted({item.category for item in examples}),
        "languages": sorted({item.language for item in examples}),
        "sources": sorted({item.source for item in examples}),
        "consent": "explicit_owner_consent",
        "examples": [item.to_dict() for item in examples],
        "split_counts": {
            "train": len(train), "holdout": len(holdout),
            "replay": sum(1 for item in examples if item.split == "replay"),
        },
        "protocol_version": PROTOCOL_VERSION,
    }
    payload["digest"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return payload


def manifest_to_samples(manifest: dict[str, Any]) -> list[CuratedSample]:
    """Convert a validated manifest into the existing trainer's sample type."""
    return [
        CuratedSample(
            objective=item["objective"], response=item["response"],
            category=item.get("category", "personal"), source=item["source"],
            consent=item["consent"], split=item["split"],
        )
        for item in manifest["examples"]
    ]


__all__ = [
    "DATASET_SCHEMA", "DatasetContractError", "PersonalExample",
    "build_personal_manifest", "manifest_to_samples",
]
