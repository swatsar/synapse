"""Verified-interaction corpus builder for the experimental own neural core.

The canonical source of verified interactions remains ``ExperienceStore``.
Verified examples supervise causal language modelling and receive a positive
value target; rejected examples with stored candidate text supervise only the
value head (language loss is masked so a wrong answer is never imitated).
Candidates/ineligible/privacy-blocked/secret-like texts are excluded and only
metadata/hashes are persisted in manifests.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from synapse.cognition.validation import contains_secret_text
from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.experience.store import training_text_of
from synapse.growth.learning_cycle import aggregate_examples

PROTOCOL_VERSION = "1.0"
_MAX_TEXT_CHARS = 16_000


@dataclass(frozen=True)
class CoreExample:
    example_key: str
    text: str
    lm_target: bool
    value_target: float | None
    origin: str
    experience_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "example_key": self.example_key,
            "origin": self.origin,
            "experience_id": self.experience_id,
            "lm_target": self.lm_target,
            "value_target": self.value_target,
            "text_chars": len(self.text),
            "text_sha256": hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass(frozen=True)
class CoreCorpus:
    examples: tuple[CoreExample, ...]
    training_examples: int
    value_examples: int
    by_origin: dict[str, int]
    skipped: dict[str, int]
    records_total: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "examples": len(self.examples),
            "training_examples": self.training_examples,
            "value_examples": self.value_examples,
            "by_origin": dict(self.by_origin),
            "skipped": dict(self.skipped),
            "records_total": self.records_total,
            "example_keys_sha256": hashlib.sha256(
                json.dumps(
                    sorted(item.example_key for item in self.examples),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            "protocol_version": PROTOCOL_VERSION,
        }


def _clean_text(value: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > _MAX_TEXT_CHARS or contains_secret_text(text):
        return ""
    return text


def build_corpus(
    experience_store: ExperienceStore,
    *,
    max_examples: int = 512,
    include_rejected_for_value: bool = True,
    max_value_examples: int = 128,
) -> CoreCorpus:
    if not isinstance(max_examples, int) or isinstance(max_examples, bool):
        raise ValueError("max_examples must be an integer")
    if not isinstance(max_value_examples, int) or isinstance(max_value_examples, bool):
        raise ValueError("max_value_examples must be an integer")
    if not 1 <= max_examples <= 5000:
        raise ValueError("max_examples must be between 1 and 5000")
    if not 0 <= max_value_examples <= 1000:
        raise ValueError("max_value_examples must be between 0 and 1000")

    records = experience_store.list_records(limit=10000)
    by_id: dict[str, ExperienceRecord] = {record.experience_id: record for record in records}
    entries = aggregate_examples(records)
    skipped = {
        "candidate": 0,
        "ineligible": 0,
        "privacy_blocked": 0,
        "no_text": 0,
        "secret_like": 0,
        "too_long": 0,
        "over_limit": 0,
    }
    examples: list[CoreExample] = []
    training_count = 0
    value_count = 0
    by_origin: dict[str, int] = {}
    ordered = sorted(
        entries.values(),
        key=lambda item: (
            0 if item["status"] == "verified" else 1,
            item["origin"],
            item["example_key"],
        ),
    )
    for entry in ordered:
        status = entry["status"]
        if status == "verified":
            if training_count >= max_examples:
                skipped["over_limit"] += 1
                continue
            record = by_id.get(str(entry.get("reference_experience_id") or ""))
            if record is None:
                skipped["no_text"] += 1
                continue
            raw = training_text_of(record)
            if not raw.strip():
                skipped["no_text"] += 1
                continue
            text = _clean_text(raw)
            if not text:
                skipped["secret_like" if contains_secret_text(str(raw)) else "too_long"] += 1
                continue
            examples.append(
                CoreExample(
                    example_key=entry["example_key"],
                    text=text,
                    lm_target=True,
                    value_target=1.0,
                    origin=entry["origin"],
                    experience_id=record.experience_id,
                )
            )
            training_count += 1
            value_count += 1
            by_origin[entry["origin"]] = by_origin.get(entry["origin"], 0) + 1
            continue
        if status == "rejected":
            if not include_rejected_for_value or value_count >= max_value_examples:
                skipped["over_limit"] += 1
                continue
            rejected_source = next(
                (
                    source
                    for source in entry.get("sources", [])
                    if source.get("status") == "rejected"
                ),
                None,
            )
            record = by_id.get(str((rejected_source or {}).get("experience_id") or ""))
            if record is None:
                skipped["no_text"] += 1
                continue
            raw = training_text_of(record)
            if not raw.strip():
                skipped["no_text"] += 1
                continue
            text = _clean_text(raw)
            if not text:
                skipped["secret_like" if contains_secret_text(str(raw)) else "too_long"] += 1
                continue
            examples.append(
                CoreExample(
                    example_key=entry["example_key"],
                    text=text,
                    lm_target=False,
                    value_target=0.0,
                    origin=entry["origin"],
                    experience_id=record.experience_id,
                )
            )
            value_count += 1
            continue
        if status in {"candidate", "ineligible", "privacy_blocked"}:
            skipped[status] += 1
    return CoreCorpus(
        examples=tuple(examples),
        training_examples=training_count,
        value_examples=value_count,
        by_origin=by_origin,
        skipped=skipped,
        records_total=len(records),
    )


def split_corpus(
    corpus: CoreCorpus,
    *,
    validation_fraction: float = 0.25,
) -> tuple[list[CoreExample], list[CoreExample]]:
    """Deterministic hash split; train/validation example keys never overlap."""
    if (
        not isinstance(validation_fraction, (int, float))
        or isinstance(validation_fraction, bool)
        or not 0.05 <= float(validation_fraction) <= 0.5
    ):
        raise ValueError("validation_fraction must be between 0.05 and 0.5")
    examples = list(corpus.examples)
    if len(examples) < 2:
        return examples, []
    threshold = int(round(float(validation_fraction) * 100))
    train: list[CoreExample] = []
    validation: list[CoreExample] = []
    for example in examples:
        bucket = (
            int(
                hashlib.sha256(example.example_key.encode("utf-8")).hexdigest()[:8],
                16,
            )
            % 100
        )
        if bucket < threshold:
            validation.append(example)
        else:
            train.append(example)
    if not validation:
        validation.append(train.pop())
    if not train:
        train.append(validation.pop(0))
    train.sort(key=lambda item: item.example_key)
    validation.sort(key=lambda item: item.example_key)
    return train, validation


def corpus_status(experience_store: ExperienceStore | None) -> dict[str, Any]:
    if experience_store is None:
        return {
            "available": False,
            "training_examples": 0,
            "value_examples": 0,
            "records_total": 0,
            "protocol_version": PROTOCOL_VERSION,
        }
    corpus = build_corpus(experience_store)
    payload = corpus.to_dict()
    payload["available"] = True
    return payload


__all__ = [
    "CoreCorpus",
    "CoreExample",
    "PROTOCOL_VERSION",
    "build_corpus",
    "corpus_status",
    "split_corpus",
]
