"""Read-only audit of local model assets and their provenance."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from synapse.models.lineage import ModelLineageStore

PROTOCOL_VERSION: str = "1.0"


def _checkpoint_weight_bytes(path: Path) -> int:
    """Count complete checkpoint weights, including indexed shards."""
    single = path / "model.safetensors"
    try:
        if single.is_file():
            return single.stat().st_size
        index = json.loads((path / "model.safetensors.index.json").read_text(encoding="utf-8"))
        weight_map = index["weight_map"]
        names = set(weight_map.values())
        if not names or any(
            not isinstance(name, str) or Path(name).name != name or not name.endswith(".safetensors")
            for name in names
        ):
            return 0
        shards = [path / name for name in names]
        return sum(shard.stat().st_size for shard in shards) if all(shard.is_file() for shard in shards) else 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0


def audit_model_assets(workspace_root: str | Path | None = None) -> dict[str, Any]:
    root = Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
    synapse = root / ".synapse"
    models_dir = synapse / "models"
    adapters_dir = synapse / "adapters"
    registry_path = models_dir / "registry.json"
    evaluations_path = models_dir / "evaluations.json"

    registry_models: list[dict[str, Any]] = []
    if registry_path.is_file():
        try:
            registry_models = json.loads(registry_path.read_text(encoding="utf-8")).get("models", [])
        except (OSError, ValueError):
            registry_models = []

    checkpoints: list[dict[str, Any]] = []
    for model in registry_models:
        model_path = model.get("local_path")
        path = (root / str(model_path)).resolve() if model_path else None
        checkpoints.append({
            "model_id": model.get("model_id"),
            "source": model.get("source"),
            "local_path_exists": path is not None and path.is_dir(),
            "weight_bytes": _checkpoint_weight_bytes(path) if path is not None else 0,
            "license_present": path is not None and (path / "LICENSE").is_file(),
            "declared_license": model.get("license"),
            "artifact_hash": model.get("artifact_hash"),
        })

    adapters: list[dict[str, Any]] = []
    if adapters_dir.is_dir():
        for item in sorted(adapters_dir.iterdir()):
            manifest_path = item / "training_manifest.json"
            weight = item / "adapter_model.safetensors"
            if not (manifest_path.is_file() and weight.is_file()):
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            adapters.append({
                "name": item.name,
                "bytes": weight.stat().st_size,
                "run_id": manifest.get("run_id"),
                "base_model_hash": manifest.get("base_model_hash"),
                "adapter_hash": manifest.get("adapter_hash"),
                "promotion_status": manifest.get("promotion_status"),
                "promotion_gate": manifest.get("promotion_gate"),
                "holdout_loss_before": manifest.get("holdout_loss_before"),
                "holdout_loss_after": manifest.get("holdout_loss_after"),
                "behavioral_gate": manifest.get("behavioral_gate"),
            })

    lineage = [record.model_dump() for record in ModelLineageStore(root).list()]
    decisions: dict[str, str] = {}
    if evaluations_path.is_file():
        try:
            payload = json.loads(evaluations_path.read_text(encoding="utf-8"))
            decisions = {
                key: str(value.get("status"))
                for key, value in (payload.get("decisions") or {}).items()
            }
        except (OSError, ValueError):
            decisions = {}

    stable_base = [
        item for item in lineage
        if item.get("family") == "synapse_base" and item.get("status") == "stable"
        and item.get("origin") == "synapse_trained_adapter"
    ]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "workspace_root": str(root),
        "checkpoints": checkpoints,
        "adapter_count": len(adapters),
        "adapters": adapters,
        "lineage_count": len(lineage),
        "evaluation_decisions": decisions,
        "has_own_stable_synapse_base": bool(stable_base),
        "note": (
            "An adopted third-party open-weight checkpoint is not a Synapse-trained "
            "base model. LoRA adapters are personal/task artifacts, not a full base."
        ),
    }


__all__ = ["PROTOCOL_VERSION", "audit_model_assets"]
