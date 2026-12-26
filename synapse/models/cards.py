"""Read-only model and dataset cards (tasks.md sections 61-64 and 66).

Cards are rendered strictly from recorded registry / lineage / dataset-snapshot
evidence. Card generation does not evaluate, train, activate or promote a model,
and it never invents a license, benchmark score or usage right: anything that
was not recorded is shown as ``unknown (not recorded)``.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

from typing import Any, Mapping

from synapse.models.lineage import MODEL_STATUSES

CARD_VERSION: str = "1.0"
UNKNOWN: str = "unknown (not recorded)"
NOT_EVALUATED: str = "not evaluated in this card"
PROMOTION_GATE: str = "holdout_loss_and_no_behavioral_regression"
EXPERIMENTAL: str = "EXPERIMENTAL"


def _md(value: Any) -> str:
    """Render one value for a Markdown table without inventing content."""
    if value is None or value == "":
        return UNKNOWN
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Mapping):
        if not value:
            return UNKNOWN
        return ", ".join(f"{key}={_md(item)}" for key, item in sorted(value.items()))
    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
        return ", ".join(items) if items else "none recorded"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _length(value: Any) -> int:
    if isinstance(value, (list, tuple, set)):
        return len(value)
    return 0


def build_model_card(record: Mapping[str, Any]) -> dict[str, Any]:
    """Build a model card from one registry or lineage record (no I/O)."""
    provenance = dict(record.get("provenance") or {})
    metadata = dict(record.get("metadata") or {})
    origin = str(record.get("origin") or "")
    is_lineage = bool(origin) or bool(record.get("family"))
    evaluation_ids = [str(item) for item in (record.get("evaluation_ids") or [])]

    from_scratch = provenance.get("from_scratch_pretraining")
    if from_scratch is None:
        if origin in {"upstream_open_weights", "synapse_trained_adapter"}:
            from_scratch = False
        else:
            from_scratch = None

    if is_lineage:
        status = str(record.get("status") or "candidate")
        gate: Any = metadata.get("promotion_gate_at_training") or PROMOTION_GATE
    else:
        status = str(record.get("status") or UNKNOWN)
        gate = UNKNOWN

    limitations = [
        "Generated from recorded metadata only; this card is not a new evaluation.",
        "No benchmark score, capability claim or superiority claim is made.",
        "Local checkpoint paths are intentionally omitted from the card.",
        "A recorded license is evidence, not a legal review or redistribution grant.",
    ]
    if not evaluation_ids:
        limitations.append("No evaluation ids are recorded, so capability is not established.")
    if not record.get("license"):
        limitations.append("License is not recorded; use and redistribution remain unverified.")
    if origin not in {"upstream_open_weights", "synapse_trained_adapter"}:
        limitations.append("Model origin is not recorded.")

    return {
        "card_version": CARD_VERSION,
        "kind": "model",
        "status": EXPERIMENTAL,
        "model_id": str(record.get("model_id") or ""),
        "family": str(record.get("family") or UNKNOWN),
        "version": str(record.get("version") or UNKNOWN),
        "parent_version": record.get("parent_version"),
        "origin": origin or UNKNOWN,
        "source": record.get("source"),
        "revision": record.get("revision"),
        "architecture": record.get("architecture") or UNKNOWN,
        "base_checkpoint": record.get("base_checkpoint") or UNKNOWN,
        "tokenizer_id": record.get("tokenizer_id") or UNKNOWN,
        "license": record.get("license") or UNKNOWN,
        "license_recorded": bool(record.get("license")),
        "checkpoint_recorded": bool(record.get("checkpoint_path")),
        "dataset_manifest": record.get("dataset_manifest"),
        "training_recipe_recorded": bool(record.get("training_recipe")),
        "training_config": dict(record.get("training_config") or {}),
        "evaluation_ids": evaluation_ids,
        "evaluated": bool(evaluation_ids),
        "evaluation_status": (
            "recorded evaluation ids only; nothing was re-evaluated here"
            if evaluation_ids
            else NOT_EVALUATED
        ),
        "from_scratch_pretraining": from_scratch,
        "synapse_trained_adapter": origin == "synapse_trained_adapter",
        "lineage_status": status if is_lineage else UNKNOWN,
        "registry_status": status if not is_lineage else UNKNOWN,
        "promotion_gate": gate,
        "promotion_performed": False,
        "activation": "not activated by card generation",
        "artifact_checksum_count": _length(record.get("artifact_checksums")),
        "artifact_file_count": _length(record.get("artifact_sizes")),
        "limitations": limitations,
    }


def render_model_card(card: Mapping[str, Any]) -> str:
    """Render a model card as Markdown (no I/O, no new claims)."""
    rows = [
        ("Model id", card.get("model_id")),
        ("Family", card.get("family")),
        ("Version", card.get("version")),
        ("Parent version", card.get("parent_version")),
        ("Origin", card.get("origin")),
        ("Source", card.get("source")),
        ("Revision", card.get("revision")),
        ("Architecture", card.get("architecture")),
        ("Base checkpoint", card.get("base_checkpoint")),
        ("Tokenizer", card.get("tokenizer_id")),
        ("License", card.get("license")),
        ("From-scratch pretraining by Synapse", card.get("from_scratch_pretraining")),
        ("Synapse-trained adapter", card.get("synapse_trained_adapter")),
        (
            "Lineage status",
            card.get("lineage_status") if card.get("lineage_status") != UNKNOWN else None,
        ),
        (
            "Registry status",
            card.get("registry_status") if card.get("registry_status") != UNKNOWN else None,
        ),
        ("Dataset manifest", card.get("dataset_manifest")),
        ("Training recipe recorded", card.get("training_recipe_recorded")),
        ("Evaluation ids", card.get("evaluation_ids")),
        ("Artifact checksums recorded", card.get("artifact_checksum_count")),
        ("Artifact files recorded", card.get("artifact_file_count")),
        ("Promotion gate", card.get("promotion_gate")),
        ("Promotion performed", card.get("promotion_performed")),
        ("Activation", card.get("activation")),
    ]
    visible = [row for row in rows if row[1] is not None]

    lines: list[str] = []
    version_label = card.get("version")
    if version_label == UNKNOWN and card.get("revision"):
        version_label = f"revision {card.get('revision')}"
    lines.append(f"# Model card: {_md(card.get('model_id'))} @ {_md(version_label)}")
    lines.append("")
    lines.append(
        f"**Status: {EXPERIMENTAL}.** This card documents recorded evidence. "
        "It does not evaluate, activate, promote or deploy a model."
    )
    lines.append("")
    lines.append("## Identity")
    lines.append("")
    lines.append("| field | value |")
    lines.append("|---|---|")
    for label, value in visible:
        lines.append(f"| {label} | {_md(value)} |")
    lines.append("")
    lines.append("## Evaluation")
    lines.append("")
    lines.append(f"- Status: {_md(card.get('evaluation_status'))}")
    lines.append(
        "- Recorded evaluation ids identify prior evidence only; they are not "
        "reproduced or extended by this card."
    )
    lines.append("")
    lines.append("## Training evidence")
    lines.append("")
    training_config = card.get("training_config") or {}
    if training_config:
        lines.append("| field | value |")
        lines.append("|---|---|")
        for key, value in sorted(training_config.items()):
            lines.append(f"| {key} | {_md(value)} |")
    else:
        lines.append("No training configuration was recorded for this record.")
    lines.append("")
    lines.append("## Governance")
    lines.append("")
    lines.append(f"- Promotion gate recorded/applicable: `{_md(card.get('promotion_gate'))}`")
    lines.append("- Promotion performed by card generation: no")
    lines.append("- Activation performed by card generation: no")
    lines.append(
        "- A `stable` lineage status is a registry label, not proof of capability retention."
    )
    lines.append("")
    lines.append("## Limitations")
    lines.append("")
    for item in card.get("limitations") or []:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def build_dataset_card(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build a dataset card from one stored snapshot manifest (no I/O)."""
    metadata = dict(snapshot.get("metadata") or {})
    source_ids = [str(item) for item in (snapshot.get("source_record_ids") or [])]
    train_ids = [str(item) for item in (snapshot.get("train_ids") or [])]
    dev_ids = [str(item) for item in (snapshot.get("dev_ids") or [])]
    holdout_ids = [str(item) for item in (snapshot.get("holdout_ids") or [])]
    split_total = len(train_ids) + len(dev_ids) + len(holdout_ids)

    def recorded(key: str) -> Any:
        return metadata[key] if key in metadata else None

    limitations = [
        "Split counts come from the stored manifest; the underlying records were not re-audited.",
        "The snapshot is built from verified experience records only; unverified experience is excluded.",
        "The holdout split is frozen and must not be used for tuning.",
        "No representativeness, benchmark or generalisation claim is made.",
        "License and usage rights are not inferred when they were not recorded.",
        "Deleting a record does not imply neural unlearning from trained weights.",
    ]
    if split_total != len(source_ids):
        limitations.append(
            "Split counts do not sum to the source-record count; treat the manifest as inconsistent."
        )

    return {
        "card_version": CARD_VERSION,
        "kind": "dataset",
        "status": EXPERIMENTAL,
        "snapshot_id": str(snapshot.get("snapshot_id") or ""),
        "schema_version": snapshot.get("schema_version") or UNKNOWN,
        "manifest_hash": snapshot.get("manifest_hash") or UNKNOWN,
        "created_at": snapshot.get("created_at") or UNKNOWN,
        "source_record_count": len(source_ids),
        "train_count": len(train_ids),
        "dev_count": len(dev_ids),
        "holdout_count": len(holdout_ids),
        "split_count_total": split_total,
        "splits_consistent": split_total == len(source_ids),
        "verified_only": True,
        "verified_record_count": recorded("verified_record_count"),
        "source_records_before_dedup": recorded("source_record_count"),
        "duplicate_records_dropped": recorded("duplicate_records_dropped"),
        "seed": recorded("seed"),
        "license": recorded("license") or UNKNOWN,
        "usage_rights": recorded("usage_rights") or UNKNOWN,
        "owner_scope": recorded("owner_id") or UNKNOWN,
        "contains_personal_data": recorded("contains_personal_data"),
        "privacy_filtered": recorded("privacy_filtered"),
        "holdout_policy": "frozen split; do not tune on holdout",
        "limitations": limitations,
    }


def render_dataset_card(card: Mapping[str, Any]) -> str:
    """Render a dataset card as Markdown (no I/O, no new claims)."""
    lines: list[str] = []
    lines.append(f"# Dataset card: {_md(card.get('snapshot_id'))}")
    lines.append("")
    lines.append(
        f"**Status: {EXPERIMENTAL}.** This card documents a stored snapshot manifest. "
        "It does not re-audit records or make a benchmark claim."
    )
    lines.append("")
    lines.append("## Identity")
    lines.append("")
    lines.append("| field | value |")
    lines.append("|---|---|")
    for label, value in (
        ("Snapshot id", card.get("snapshot_id")),
        ("Schema version", card.get("schema_version")),
        ("Created at", card.get("created_at")),
        ("Manifest SHA256", card.get("manifest_hash")),
        ("Verified-only", card.get("verified_only")),
        ("License", card.get("license")),
        ("Usage rights", card.get("usage_rights")),
        ("Owner scope", card.get("owner_scope")),
        ("Contains personal data", card.get("contains_personal_data")),
        ("Privacy filtered", card.get("privacy_filtered")),
    ):
        lines.append(f"| {label} | {_md(value)} |")
    lines.append("")
    lines.append("## Splits")
    lines.append("")
    lines.append("| split | records |")
    lines.append("|---|---:|")
    lines.append(f"| train | {card.get('train_count')} |")
    lines.append(f"| dev | {card.get('dev_count')} |")
    lines.append(f"| holdout | {card.get('holdout_count')} |")
    lines.append(f"| total in splits | {card.get('split_count_total')} |")
    lines.append(f"| source records | {card.get('source_record_count')} |")
    lines.append("")
    lines.append(f"- Splits consistent with source count: {_md(card.get('splits_consistent'))}")
    lines.append(f"- Verified record count recorded: {_md(card.get('verified_record_count'))}")
    lines.append(
        f"- Source records before deduplication: {_md(card.get('source_records_before_dedup'))}"
    )
    lines.append(f"- Duplicate records dropped: {_md(card.get('duplicate_records_dropped'))}")
    lines.append(f"- Shuffle seed recorded: {_md(card.get('seed'))}")
    lines.append("")
    lines.append("## Governance")
    lines.append("")
    lines.append(f"- Holdout policy: {_md(card.get('holdout_policy'))}")
    lines.append(
        "- No training, evaluation, activation or promotion happens during card generation."
    )
    lines.append("")
    lines.append("## Limitations")
    lines.append("")
    for item in card.get("limitations") or []:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def card_status_summary(record: Mapping[str, Any]) -> str:
    """Return a one-line honest status for lists and reports."""
    status = str(record.get("status") or UNKNOWN)
    if status not in MODEL_STATUSES:
        status = UNKNOWN
    return f"{EXPERIMENTAL}; lineage status={status}; no capability proven"


__all__ = [
    "CARD_VERSION",
    "EXPERIMENTAL",
    "NOT_EVALUATED",
    "PROMOTION_GATE",
    "UNKNOWN",
    "build_dataset_card",
    "build_model_card",
    "card_status_summary",
    "render_dataset_card",
    "render_model_card",
]
