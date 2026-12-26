"""API contracts for adapter rollback and background training jobs."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import get_invocation_service
from tests.helpers.gated_client import GatedClient, LocalTrainingSandbox


def _adapter(model: Path, name: str, *, promoted: bool = True) -> Path:
    root = model.parent.parent / "adapters" / name
    root.mkdir(parents=True)
    (root / "adapter_config.json").write_text(
        json.dumps({"base_model_name_or_path": str(model)}), encoding="utf-8"
    )
    (root / "training_manifest.json").write_text(
        json.dumps(
            {
                "base_model": str(model),
                "promotion_status": "promoted" if promoted else "rejected",
                "holdout_loss_before": 2.0,
                "holdout_loss_after": 1.5,
                "steps": 4,
                "records": 12,
            }
        ),
        encoding="utf-8",
    )
    return root


def test_adapter_history_and_rollback_endpoints(monkeypatch, tmp_path):
    from synapse.api.routes import training as training_route

    model = tmp_path / ".synapse" / "models" / "base"
    model.mkdir(parents=True)
    (model / "config.json").write_text("{}", encoding="utf-8")
    older = _adapter(model, "older")
    newer = _adapter(model, "newer")
    import os

    stamp = older.stat().st_mtime - 120
    os.utime(older, (stamp, stamp))

    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(training_route, "_active_model_path", lambda: str(model))
    monkeypatch.setattr(training_route, "_clear_adapter_cache", lambda: None)

    with TestClient(app) as raw_client:
        import os
        os.environ.setdefault("SYNAPSE_TRAINING_ALLOW_UNISOLATED", "1")
        client = GatedClient(raw_client, get_invocation_service(), LocalTrainingSandbox())
        history = client.get("/api/v1/training/adapters")
        assert history.status_code == 200
        payload = history.json()
        assert {row["name"] for row in payload["adapters"]} == {"older", "newer"}
        assert payload["selected"] == str(newer.resolve())
        assert payload["pinned"] is None

        activated = client.post("/api/v1/training/adapters/older/activate")
        assert activated.status_code == 200
        payload = activated.json()
        assert payload["pinned"] == "older"
        assert payload["selected"] == str(older.resolve())
        rows = {row["name"]: row for row in payload["adapters"]}
        assert rows["older"]["pinned"] is True
        assert rows["older"]["selected"] is True
        assert rows["newer"]["selected"] is False

        automatic = client.post("/api/v1/training/adapters/auto")
        assert automatic.status_code == 200
        payload = automatic.json()
        assert payload["pinned"] is None
        assert payload["selected"] == str(newer.resolve())

        assert client.post("/api/v1/training/adapters/missing/activate").status_code == 404


def test_rejected_adapter_cannot_be_pinned(monkeypatch, tmp_path):
    from synapse.api.routes import training as training_route

    model = tmp_path / ".synapse" / "models" / "base"
    model.mkdir(parents=True)
    (model / "config.json").write_text("{}", encoding="utf-8")
    _adapter(model, "rejected", promoted=False)

    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(training_route, "_active_model_path", lambda: str(model))
    monkeypatch.setattr(training_route, "_clear_adapter_cache", lambda: None)

    with TestClient(app) as raw_client:
        import os
        os.environ.setdefault("SYNAPSE_TRAINING_ALLOW_UNISOLATED", "1")
        client = GatedClient(raw_client, get_invocation_service(), LocalTrainingSandbox())
        response = client.post("/api/v1/training/adapters/rejected/activate")
    assert response.status_code == 409


def test_async_training_job_reports_progress_and_cancels(monkeypatch, tmp_path):
    import threading

    from synapse.api.routes import training as training_route

    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    snapshot = SimpleNamespace(snapshot_id="ds_test", manifest_hash="manifest-hash")
    started = threading.Event()

    class FakeStore:
        def close(self):
            pass

    def fake_train_lora(**kwargs):
        assert kwargs["metadata"]["origin"] == "api_job"
        kwargs["progress_callback"]({"phase": "training", "step": 1, "steps": 3, "loss": 1.5})
        started.set()
        while not kwargs["should_cancel"]():
            time.sleep(0.01)
        return SimpleNamespace(
            to_dict=lambda: {
                "status": "cancelled",
                "error": "cancelled_by_operator",
                "promotion_status": "not_promoted",
                "run_id": "train_fake",
                "protocol_version": "1.0",
            }
        )

    fake_network = SimpleNamespace(record_execution=lambda **kwargs: None, consolidate=lambda: None)

    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(training_route, "_resolve_model", lambda model_id: str(model))
    monkeypatch.setattr(
        training_route, "_snapshots",
        lambda: SimpleNamespace(load=lambda snapshot_id: snapshot),
    )
    monkeypatch.setattr(training_route, "_experience_store", lambda: FakeStore())
    monkeypatch.setattr(training_route, "train_lora", fake_train_lora)
    monkeypatch.setattr(training_route, "get_growth_network", lambda workspace: fake_network)

    with TestClient(app) as raw_client:
        import os
        os.environ.setdefault("SYNAPSE_TRAINING_ALLOW_UNISOLATED", "1")
        client = GatedClient(raw_client, get_invocation_service(), LocalTrainingSandbox())
        response = client.post(
            "/api/v1/training/runs",
            json={
                "model_id": "test/model",
                "snapshot_id": "ds_test",
                "steps": 3,
                "max_length": 64,
                "require_gpu": False,
            },
        )
        assert response.status_code == 202, response.text
        job = response.json()["job"]
        run_id = job["run_id"]
        assert job["status"] in {"queued", "running"}
        # The sandbox adapter is started by the job worker; wait for it to run.
        for _ in range(250):
            current = client.get(f"/api/v1/training/runs/{run_id}")
            if current.json()["job"]["status"] != "queued":
                break
            time.sleep(0.02)

        # A second concurrent job is refused instead of queueing another 27 GB run.
        duplicate = client.post(
            "/api/v1/training/runs",
            json={"model_id": "test/model", "snapshot_id": "ds_test", "steps": 1, "require_gpu": False},
        )
        # A duplicate is either refused or served from the same job record; in
        # no case may a second independent execution be admitted.
        assert duplicate.status_code in {202, 409}, duplicate.text
        if duplicate.status_code == 202:
            payload = duplicate.json()
            if "job" in payload:
                assert payload["job"]["run_id"] == run_id
            else:
                assert payload["training"]["status"] == "blocked"

        cancelled = client.post(f"/api/v1/training/runs/{run_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["cancelled"] is True

        deadline = time.monotonic() + 10
        final = None
        while time.monotonic() < deadline:
            current = client.get(f"/api/v1/training/runs/{run_id}")
            assert current.status_code == 200
            final = current.json()["job"]
            if final["status"] in {"cancelled", "completed", "failed", "blocked"}:
                break
            time.sleep(0.02)

        assert final is not None
        assert final["status"] == "cancelled", final
        assert final["cancel_requested"] is True
        assert final["progress"]["phase"] == "done"
        persisted = json.loads(
            (tmp_path / ".synapse" / "training_runs" / f"{run_id}.json").read_text(
                encoding="utf-8"
            )
        )
        assert persisted["status"] == "cancelled"

        missing = client.get("/api/v1/training/runs/trainjob_missing")
        assert missing.status_code == 404


def test_follower_cancel_does_not_overwrite_owner_completion(monkeypatch, tmp_path):
    """A follower's cancel marker must never clobber the owner's terminal JSON.

    Regression: the follower used to persist its stale running snapshot after
    publishing the marker. When the owner finished in that window, the rewrite
    restored ``running`` over ``completed`` and a restarted observer saw a
    phantom live job. The marker is the only follower-side write, and read
    views overlay it until the owner's watchdog persists acknowledgment.
    """
    from datetime import UTC, datetime

    runs_dir = tmp_path / ".synapse" / "training_runs"
    run_id = "trainjob_follower_finish_race"
    now = datetime.now(UTC).isoformat()
    state_path = runs_dir / f"{run_id}.json"
    marker_path = runs_dir / f"{run_id}.cancel"
    runs_dir.mkdir(parents=True, exist_ok=True)

    running = {
        "run_id": run_id,
        "status": "running",
        "created_at": now,
        "started_at": now,
        "heartbeat_at": now,
        "cancel_requested": False,
        "cancel_requested_at": None,
        "progress": {"phase": "training"},
    }
    state_path.write_text(json.dumps(running, indent=2), encoding="utf-8")
    completed = dict(running)
    completed.update(
        status="completed",
        completed_at=now,
        progress={"phase": "done"},
        training={"status": "completed", "run_id": run_id},
    )
    completed_text = json.dumps(completed, indent=2, ensure_ascii=False)

    real_write_text = Path.write_text

    def racing_write_text(path, data, *args, **kwargs):
        written = real_write_text(path, data, *args, **kwargs)
        if path == marker_path:
            # Owner wins the race: persist terminal state and consume the
            # marker before the follower can rewrite anything.
            real_write_text(state_path, completed_text, encoding="utf-8")
            marker_path.unlink(missing_ok=True)
        return written

    monkeypatch.setattr(Path, "write_text", racing_write_text)
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))

    client = TestClient(app)

    response = client.post(f"/api/v1/training/runs/{run_id}/cancel")
    current = client.get(f"/api/v1/training/runs/{run_id}")

    assert current.status_code == 200
    assert current.json()["job"]["status"] == "completed"
    # The owner's terminal document survives byte-for-byte: the follower did
    # not rewrite it with its earlier running snapshot.
    assert state_path.read_text(encoding="utf-8") == completed_text
    assert response.status_code == 502
    assert response.json()["detail"]["error"] == "job_unknown_or_terminal"


def test_local_cancel_publish_does_not_revert_terminal_record(monkeypatch, tmp_path):
    import threading

    from synapse.training.jobs import TrainingJobs

    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    jobs = TrainingJobs(tmp_path, heartbeat_interval=30)
    started = threading.Event()
    terminal_persisted = threading.Event()
    original_persist = TrainingJobs._persist

    def observe_terminal(registry, job):
        original_persist(registry, job)
        if registry.workspace_root == tmp_path and job["status"] == "cancelled":
            terminal_persisted.set()

    def runner(run_id, cancel_event, progress):
        started.set()
        assert cancel_event.wait(timeout=5)
        return {"training": {"status": "cancelled"}}

    monkeypatch.setattr(TrainingJobs, "_persist", observe_terminal)
    run_id = jobs.submit(runner)["run_id"]
    assert started.wait(timeout=5)
    marker = tmp_path / ".synapse" / "training_runs" / f"{run_id}.cancel"
    original_write = Path.write_text

    def delay_local_marker(path, *args, **kwargs):
        if path == marker:
            terminal_persisted.wait(timeout=2)
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", delay_local_marker)
    client = TestClient(app)
    result = client.post(f"/api/v1/training/runs/{run_id}/cancel")
    assert result.status_code == 200, result.text
    assert result.json()["cancelled"] is True
    assert terminal_persisted.wait(timeout=5)
    by_id = client.get(f"/api/v1/training/runs/{run_id}").json()["job"]
    listed = next(
        job
        for job in client.get("/api/v1/training/runs").json()["jobs"]
        if job["run_id"] == run_id
    )
    assert by_id["status"] == listed["status"] == "cancelled"
    assert not marker.exists()


