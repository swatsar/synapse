"""Model lineage must record real provenance and never invent own base weights."""
import json

import pytest

from synapse.models.lineage import (
    BASE_ROOT_VERSION,
    LineageRecord,
    ModelLineageStore,
    checkpoint_provenance,
    from_adapter_manifest,
    upstream_base_root,
)

pytestmark = pytest.mark.unit


def test_upstream_root_is_honest_candidate(tmp_path):
    record = upstream_base_root(checkpoint_path=tmp_path / "not-downloaded")
    assert record.family == "synapse_base"
    assert record.origin == "upstream_open_weights"
    assert record.status == "candidate"
    assert record.base_checkpoint == "Qwen/Qwen2.5-0.5B-Instruct"
    assert record.version == BASE_ROOT_VERSION
    assert record.provenance["from_scratch_pretraining"] is False
    assert "No Synapse-trained base weights exist" in record.metadata["note"]


def test_checkpoint_provenance_hashes_metadata_not_tensor_files(tmp_path):
    (tmp_path / "config.json").write_text('{"model_type": "qwen2"}', encoding="utf-8")
    (tmp_path / "model.safetensors").write_bytes(b"x" * 4096)
    evidence = checkpoint_provenance(tmp_path)
    assert "config.json" in evidence["hashes"]
    assert "model.safetensors" not in evidence["hashes"]
    assert evidence["files"]["model.safetensors"] == 4096
    assert evidence["total_bytes"] == 4096 + len(b'{"model_type": "qwen2"}')


def test_store_registers_gets_lists_and_rejects_duplicates(tmp_path):
    store = ModelLineageStore(tmp_path)
    record = upstream_base_root(checkpoint_path=tmp_path / "missing")
    store.register(record)

    assert store.get(record.model_id, record.version) == record
    assert len(store.list(family="synapse_base")) == 1
    assert store.list(family="synapse_personal") == []
    with pytest.raises(ValueError, match="already registered"):
        store.register(record)

    persisted = json.loads((tmp_path / ".synapse" / "models" / "lineage.json").read_text())
    assert persisted["records"][0]["model_id"] == record.model_id


def test_personal_lineage_requires_a_real_promoted_adapter(tmp_path):
    rejected = {"run_id": "fake", "promotion_status": "blocked"}
    with pytest.raises(ValueError, match="promoted"):
        from_adapter_manifest(rejected, owner_id="alice")

    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text("{}", encoding="utf-8")
    manifest = {
        "run_id": "train_real",
        "promotion_status": "promoted",
        "adapter_path": str(adapter),
        "base_model": str(tmp_path / "base"),
        "adapter_hash": "abc123",
        "snapshot_id": "ds_1",
        "mode": "lora",
        "steps": 3,
        "trainable_parameter_count": 540672,
        "promotion_gate": "holdout_loss_and_no_behavioral_regression",
    }
    record = from_adapter_manifest(manifest, owner_id="alice", tenant_id="t1")
    assert record.family == "synapse_personal"
    assert record.owner_id == "alice"
    assert record.tenant_id == "t1"
    assert record.dataset_manifest == "ds_1"
    assert record.artifact_checksums["adapter_model.safetensors"] == "abc123"

    store = ModelLineageStore(tmp_path)
    store.register(record)
    assert store.latest("train_real").owner_id == "alice"


def test_rollback_retains_evidence(tmp_path):
    store = ModelLineageStore(tmp_path)
    record = LineageRecord(
        model_id="adapter-1", family="synapse_personal", version="v1",
        origin="synapse_trained_adapter", owner_id="bob",
    )
    store.register(record)
    assert store.set_status("adapter-1", "v1", "stable").status == "stable"
    rolled = store.rollback("adapter-1", "v1")
    assert rolled.status == "rolled_back"
    assert store.get("adapter-1", "v1").status == "rolled_back"
