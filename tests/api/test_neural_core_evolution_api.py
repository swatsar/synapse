"""HTTP tests for the read-only Evolution Engine diagnostics report."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.neural_core.registry import CoreRegistry

pytestmark = pytest.mark.api


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    service = SimpleNamespace(workspace_root=tmp_path)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    return TestClient(app), CoreRegistry(tmp_path)


def _manifest(version_id: str, loss: float, *, flags: dict | None = None) -> dict:
    return {
        "version_id": version_id,
        "protocol_version": "1.0",
        "status": "candidate",
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "owner_approved": True,
        "architecture": {
            "parameter_count": 10_000,
            "rope": False,
            "kv_heads": 0,
            "kv_latent_dim": 0,
            "mtp_steps": 0,
            "qk_clip_tau": 0.0,
            "moe_shared_expert": False,
            "moe_z_loss_weight": 0.0,
            **(flags or {}),
        },
        "parameter_count": 10_000,
        "steps": 3,
        "step_history": [{"step": index, "loss": loss + 0.1 * index} for index in range(1, 4)],
        "validation_before": {"loss": loss + 0.5},
        "validation_after": {"loss": loss},
        "validation_loss_improved": True,
        "checkpoint_bytes": 40_000,
        "checkpoint_fp32_tensor_bytes": 40_000,
        "checkpoint_compression_ratio": 1.0,
        "weight_update": {"relative_l2_delta": 0.01, "weights_changed": True},
        "optimizer": {"name": "adamw"},
        "base_version": None,
        "created_at": "2026-12-25T00:00:00+00:00",
    }


def _record(registry: CoreRegistry, manifest: dict) -> None:
    version_id = manifest["version_id"]
    version_dir = registry.version_dir(version_id)
    version_dir.mkdir(parents=True, exist_ok=True)
    (version_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    registry.record_version(manifest)


def test_evolution_report_is_read_only_on_empty_workspace(tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch)
    response = client.get("/api/v1/neural-core/evolution/report")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["activated"] is False
    assert payload["promoted"] is False
    assert payload["comparison"]["candidates"] == []
    assert payload["comparison"]["best_version_id"] is None
    assert payload["architecture_search"]["architecture_search"] == "not implemented"
    assert payload["architecture_search"]["activation"] is False
    assert "read-only" in payload["note"]
    assert not (tmp_path / ".synapse" / "neural_core").exists()


def test_evolution_report_ranks_candidates_without_writes(tmp_path, monkeypatch):
    client, registry = _client(tmp_path, monkeypatch)
    _record(registry, _manifest("core_high", 2.0))
    _record(registry, _manifest("core_low", 0.5, flags={"rope": True, "mtp_steps": 2}))
    index_bytes = registry.index_path.read_bytes()
    index_hash = hashlib.sha256(index_bytes).hexdigest()

    response = client.get("/api/v1/neural-core/evolution/report?limit=10")
    assert response.status_code == 200, response.text
    payload = response.json()
    comparison = payload["comparison"]
    assert comparison["count"] == 2
    assert [item["version_id"] for item in comparison["candidates"]] == [
        "core_low",
        "core_high",
    ]
    assert comparison["best_version_id"] == "core_low"
    assert comparison["candidates"][0]["score"] < comparison["candidates"][1]["score"]
    assert comparison["candidates"][0]["evidence"]["activated"] is False
    assert comparison["candidates"][0]["evidence"]["promoted"] is False
    assert "architecture" in payload["architecture_search"]
    assert payload["activated"] is False and payload["promoted"] is False
    assert hashlib.sha256(registry.index_path.read_bytes()).hexdigest() == index_hash
    assert "not implemented" in payload["architecture_search"]["architecture_search"]

    limited = client.get("/api/v1/neural-core/evolution/report?limit=1")
    assert limited.status_code == 200
    assert limited.json()["comparison"]["count"] == 1
