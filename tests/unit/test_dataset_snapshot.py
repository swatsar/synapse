import pytest

from synapse.experience import DatasetSnapshotStore, ExperienceRecord, ExperienceStore


def _verified(task_id: str) -> ExperienceRecord:
    return ExperienceRecord(
        task_id=task_id,
        run_id=f"run-{task_id}",
        executor="fixture",
        execution_success=True,
        verifier_passed=True,
        verifier_status="passed",
        eligibility="eligible",
    )


def test_snapshot_requires_verified_records_and_is_deterministically_split(tmp_path):
    experiences = ExperienceStore(tmp_path / "experience.sqlite3")
    experiences.append(ExperienceRecord(task_id="unverified", execution_success=True))
    with pytest.raises(ValueError, match="No verified experience"):
        DatasetSnapshotStore(tmp_path / "datasets").create(experiences)

    for index in range(10):
        experiences.append(_verified(f"task-{index}"))
    snapshots = DatasetSnapshotStore(tmp_path / "datasets")
    first = snapshots.create(experiences, seed=42)
    second = snapshots.create(experiences, seed=42)
    assert first.manifest_hash == second.manifest_hash
    assert set(first.train_ids) | set(first.dev_ids) | set(first.holdout_ids) == set(
        first.source_record_ids
    )
    assert not set(first.train_ids) & set(first.dev_ids)
    assert not set(first.train_ids) & set(first.holdout_ids)
    assert not set(first.dev_ids) & set(first.holdout_ids)
    assert snapshots.load(first.snapshot_id).manifest_hash == first.manifest_hash
    experiences.close()


def test_snapshot_deduplicates_identical_training_texts(tmp_path):
    experiences = ExperienceStore(tmp_path / "experience.sqlite3")
    text = "User: What is a list?\nAssistant: An ordered collection."
    for index in range(4):
        experiences.append(
            ExperienceRecord(
                task_id=f"task-dup-{index}",
                run_id=f"run-dup-{index}",
                executor="fixture",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={"training_text": text},
            )
        )
    snapshot = DatasetSnapshotStore(tmp_path / "datasets").create(
        experiences,
        seed=7,
    )
    assert len(snapshot.source_record_ids) == 1
    assert snapshot.metadata["source_record_count"] == 4
    assert snapshot.metadata["verified_record_count"] == 1
    assert snapshot.metadata["duplicate_records_dropped"] == 3
    assert len(snapshot.train_ids) == 1
    assert snapshot.dev_ids == ()
    assert snapshot.holdout_ids == ()
    assert not set(snapshot.train_ids) & (set(snapshot.dev_ids) | set(snapshot.holdout_ids))
    experiences.close()


def test_snapshot_single_verified_record_is_not_repeated_in_holdout(tmp_path):
    experiences = ExperienceStore(tmp_path / "experience.sqlite3")
    experiences.append(_verified("task-single"))
    snapshots = DatasetSnapshotStore(tmp_path / "datasets")
    first = snapshots.create(experiences, seed=0)
    second = snapshots.create(experiences, seed=0)
    assert first.manifest_hash == second.manifest_hash
    assert len(first.train_ids) == 1
    assert first.dev_ids == ()
    assert first.holdout_ids == ()
    assert not set(first.train_ids) & (set(first.dev_ids) | set(first.holdout_ids))
    assert first.metadata["verified_record_count"] == 1
    assert first.metadata["source_record_count"] == 1
    assert first.metadata["duplicate_records_dropped"] == 0
    assert snapshots.load(first.snapshot_id).manifest_hash == first.manifest_hash
    experiences.close()


def test_snapshot_load_rejects_tampered_manifest_and_invalid_split(tmp_path):
    import json

    from synapse.experience.dataset import _hash_payload, _manifest_payload_from_snapshot

    experiences = ExperienceStore(tmp_path / "experience.sqlite3")
    for index in range(4):
        experiences.append(_verified(f"task-{index}"))
    snapshots = DatasetSnapshotStore(tmp_path / "datasets")
    snapshot = snapshots.create(experiences, seed=1)
    path = tmp_path / "datasets" / f"{snapshot.snapshot_id}.json"
    original = json.loads(path.read_text(encoding="utf-8"))

    tampered = dict(original)
    tampered["train_ids"] = [snapshot.train_ids[0], snapshot.holdout_ids[0]]
    tampered["holdout_ids"] = [
        item for item in snapshot.holdout_ids if item != snapshot.holdout_ids[0]
    ]
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest hash mismatch"):
        snapshots.load(snapshot.snapshot_id)

    overlapping = dict(original)
    overlapping["train_ids"] = [overlapping["source_record_ids"][0]]
    overlapping["dev_ids"] = [overlapping["source_record_ids"][0]]
    overlapping["holdout_ids"] = [
        item
        for item in overlapping["source_record_ids"]
        if item != overlapping["source_record_ids"][0]
    ]
    overlapping["manifest_hash"] = _hash_payload(_manifest_payload_from_snapshot(overlapping))
    path.write_text(json.dumps(overlapping), encoding="utf-8")
    with pytest.raises(ValueError, match="overlap"):
        snapshots.load(snapshot.snapshot_id)

    path.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid snapshot id"):
        snapshots.load("../ds_escape")
    experiences.close()


def test_snapshot_atomic_write_leaves_no_temp_file(tmp_path):
    experiences = ExperienceStore(tmp_path / "experience.sqlite3")
    experiences.append(_verified("task-atomic"))
    snapshots = DatasetSnapshotStore(tmp_path / "datasets")
    snapshot = snapshots.create(experiences, seed=0)
    assert (tmp_path / "datasets" / f"{snapshot.snapshot_id}.json").is_file()
    assert list((tmp_path / "datasets").glob("*.tmp")) == []
    experiences.close()


def test_training_route_maps_invalid_snapshot_to_409(monkeypatch):
    from fastapi import HTTPException

    from synapse.api.routes import training

    class _Store:
        def load(self, snapshot_id):
            raise ValueError("Dataset snapshot manifest hash mismatch")

    monkeypatch.setattr(training, "_snapshots", lambda: _Store())
    with pytest.raises(HTTPException) as exc_info:
        training._load_snapshot("ds_bad")
    assert exc_info.value.status_code == 409
    assert "invalid" in exc_info.value.detail.lower()
