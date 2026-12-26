"""Unit tests for read-only model/dataset cards (sections 61-64, 66)."""

from __future__ import annotations

import json

import pytest

from scripts.generate_cards import main
from synapse.models.cards import (
    EXPERIMENTAL,
    UNKNOWN,
    build_dataset_card,
    build_model_card,
    card_status_summary,
    render_dataset_card,
    render_model_card,
)

pytestmark = pytest.mark.unit


def test_model_card_marks_unknowns_without_inventing_license():
    card = build_model_card({"model_id": "m", "version": "1"})
    assert card["license"] == UNKNOWN
    assert card["license_recorded"] is False
    assert card["evaluated"] is False
    assert card["from_scratch_pretraining"] is None
    text = render_model_card(card)
    assert EXPERIMENTAL in text
    assert UNKNOWN in text
    assert "not evaluated in this card" in text
    assert "License is not recorded" in text


def test_model_card_adapter_origin_and_gate():
    card = build_model_card(
        {
            "model_id": "adapter-1",
            "family": "synapse_personal",
            "version": "run-1",
            "origin": "synapse_trained_adapter",
            "status": "candidate",
            "license": "apache-2.0",
            "evaluation_ids": ["eval-1"],
            "metadata": {"promotion_gate_at_training": "holdout_loss_and_no_behavioral_regression"},
            "training_config": {"steps": 12, "final_loss": 0.5},
        }
    )
    assert card["synapse_trained_adapter"] is True
    assert card["from_scratch_pretraining"] is False
    assert card["promotion_gate"] == "holdout_loss_and_no_behavioral_regression"
    assert card["promotion_performed"] is False
    assert card["evaluated"] is True
    text = render_model_card(card)
    assert "| From-scratch pretraining by Synapse | no |" in text
    assert "Promotion performed by card generation: no" in text
    assert "holdout_loss_and_no_behavioral_regression" in text
    assert "| steps | 12 |" in text


def test_model_card_omits_local_checkpoint_path():
    card = build_model_card({"model_id": "m", "checkpoint_path": r"C:\private\adapters\run-1"})
    text = render_model_card(card)
    assert card["checkpoint_recorded"] is True
    assert "private" not in text
    assert "Local checkpoint paths are intentionally omitted" in text


def test_dataset_card_counts_rights_and_policy():
    snapshot = {
        "snapshot_id": "ds_test",
        "schema_version": "1.0",
        "manifest_hash": "a" * 64,
        "created_at": "2026-12-01T00:00:00+00:00",
        "source_record_ids": ["a", "b", "c", "d", "e"],
        "train_ids": ["a", "b", "c"],
        "dev_ids": ["d"],
        "holdout_ids": ["e"],
        "metadata": {
            "seed": 7,
            "verified_record_count": 5,
            "source_record_count": 6,
            "duplicate_records_dropped": 1,
        },
    }
    card = build_dataset_card(snapshot)
    assert (card["train_count"], card["dev_count"], card["holdout_count"]) == (3, 1, 1)
    assert card["source_record_count"] == 5
    assert card["splits_consistent"] is True
    assert card["verified_only"] is True
    assert card["license"] == UNKNOWN
    assert card["usage_rights"] == UNKNOWN
    assert card["contains_personal_data"] is None
    text = render_dataset_card(card)
    assert "| holdout | 1 |" in text
    assert "unknown (not recorded)" in text
    assert "do not tune on holdout" in text
    assert EXPERIMENTAL in text


def test_dataset_card_flags_inconsistent_split_sum():
    snapshot = {
        "snapshot_id": "ds_bad",
        "source_record_ids": ["a", "b", "c"],
        "train_ids": ["a"],
        "dev_ids": [],
        "holdout_ids": [],
        "metadata": {},
    }
    card = build_dataset_card(snapshot)
    assert card["splits_consistent"] is False
    text = render_dataset_card(card)
    assert "Splits consistent with source count: no" in text
    assert "do not sum to the source-record count" in text


def test_card_status_summary_is_honest():
    summary = card_status_summary({"status": "stable"})
    assert EXPERIMENTAL in summary
    assert "lineage status=stable" in summary
    assert "no capability proven" in summary
    assert UNKNOWN in card_status_summary({"status": "downloaded"})


def test_generate_cards_end_to_end(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "model_id": "Qwen/Qwen3-1.7B",
                        "source": "Qwen/Qwen3-1.7B",
                        "revision": "70d244cc",
                        "status": "downloaded",
                        "license": None,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    lineage = tmp_path / "lineage.json"
    lineage.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "model_id": "adapter-1",
                        "family": "synapse_personal",
                        "version": "run-1",
                        "origin": "synapse_trained_adapter",
                        "status": "candidate",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    dataset = tmp_path / "ds_test.json"
    dataset.write_text(
        json.dumps(
            {
                "snapshot_id": "ds_test",
                "schema_version": "1.0",
                "source_record_ids": ["a", "b"],
                "train_ids": ["a"],
                "dev_ids": [],
                "holdout_ids": ["b"],
                "metadata": {"seed": 0},
            }
        ),
        encoding="utf-8",
    )
    before = {p.name: p.read_bytes() for p in (registry, lineage, dataset)}
    out_dir = tmp_path / "cards"

    code = main(
        [
            "--registry",
            str(registry),
            "--lineage",
            str(lineage),
            "--dataset",
            str(dataset),
            "--out-dir",
            str(out_dir),
        ]
    )

    assert code == 0
    files = sorted(out_dir.glob("*.md"))
    assert len(files) == 3
    text = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "Model card: Qwen/Qwen3-1.7B @ revision 70d244cc" in text
    assert "Model card: adapter-1" in text
    assert "Dataset card: ds_test" in text
    assert EXPERIMENTAL in text
    after = {p.name: p.read_bytes() for p in (registry, lineage, dataset)}
    assert before == after  # inputs are read-only


def test_generate_cards_rejects_bad_registry(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"models": ["not-an-object"]}), encoding="utf-8")
    code = main(["--registry", str(registry), "--out-dir", str(tmp_path / "cards")])
    assert code == 2
