"""Real CPU/RAM/disk preflight for first-party local training.

Resource limits that the OS does not enforce are explicitly reported as
best-effort, not as hard isolation. No Docker is required.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"


@dataclass(frozen=True)
class CpuTrainingPreflight:
    ready: bool
    status: str
    blockers: tuple[str, ...]
    measurements: dict[str, Any]
    limitations: tuple[str, ...]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def check_cpu_training_preflight(
    *,
    model_path: str | Path,
    required_packages: tuple[str, ...] = ("torch", "transformers", "peft"),
    estimated_weight_bytes: int | None = None,
    sequence_length: int = 128,
    micro_batch_size: int = 2,
    min_free_ram_gb: float = 2.0,
    min_free_disk_gb: float = 2.0,
) -> CpuTrainingPreflight:
    blockers: list[str] = []
    limitations: list[str] = []
    path = Path(model_path).expanduser().resolve()
    if not path.is_dir():
        blockers.append("base_model_path_missing")
    measurements: dict[str, Any] = {
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count() or 0,
        "model_path": str(path),
        "model_config_present": (path / "config.json").is_file(),
        "model_weight_bytes": 0,
        "sequence_length": sequence_length,
        "micro_batch_size": micro_batch_size,
    }
    for name in required_packages:
        if importlib.util.find_spec(name) is None:
            blockers.append(f"missing_package:{name}")
    try:
        import torch

        measurements["torch_version"] = torch.__version__
        measurements["torch_cuda_available"] = bool(torch.cuda.is_available())
    except ImportError:
        measurements["torch_version"] = None
    try:
        import psutil

        memory = psutil.virtual_memory()
        swap = psutil.swap_memory()
        disk = shutil.disk_usage(path if path.is_dir() else Path.cwd())
        measurements.update({
            "ram_total_gb": round(memory.total / 2**30, 2),
            "ram_available_gb": round(memory.available / 2**30, 2),
            "swap_total_gb": round(swap.total / 2**30, 2),
            "swap_free_gb": round(swap.free / 2**30, 2),
            "disk_free_gb": round(disk.free / 2**30, 2),
            "backend": (
                "torch_cpu" if importlib.util.find_spec("torch") is not None
                else "unavailable"
            ),
        })
        if memory.available / 2**30 < min_free_ram_gb:
            blockers.append("insufficient_available_ram")
        if disk.free / 2**30 < min_free_disk_gb:
            blockers.append("insufficient_free_disk")
    except ImportError:
        blockers.append("psutil_required_for_resource_preflight")

    weight = path / "model.safetensors"
    size = weight.stat().st_size if weight.is_file() else 0
    if not size:
        index = path / "model.safetensors.index.json"
        if index.is_file():
            try:
                payload = json.loads(index.read_text(encoding="utf-8"))
                mapping = payload.get("weight_map") or {}
                names = sorted({str(value) for value in mapping.values()})
                size = sum((path / name).stat().st_size for name in names if (path / name).is_file())
            except (OSError, ValueError):
                size = 0
    if size:
        measurements["model_weight_bytes"] = size
        if estimated_weight_bytes and size > estimated_weight_bytes:
            blockers.append("model_exceeds_resource_budget")
        # fp32 weights + AdamW states + activations, deliberately conservative.
        estimate_gb = (size * 3.0) / 2**30
        measurements["estimated_training_ram_gb"] = round(estimate_gb, 2)
        if estimate_gb > measurements.get("ram_available_gb", 0):
            blockers.append("estimated_training_ram_exceeds_available")
    else:
        blockers.append("model_weights_not_found")

    limitations = (
        "CPU resource limits are best-effort; no OS hard isolation on Windows.",
        "RAM estimate is conservative and not a guarantee against OOM.",
        "This preflight does not execute model repository code.",
    )
    return CpuTrainingPreflight(
        ready=not blockers,
        status="ready" if not blockers else "blocked",
        blockers=tuple(dict.fromkeys(blockers)),
        measurements=measurements,
        limitations=limitations,
    )


__all__ = ["CpuTrainingPreflight", "PROTOCOL_VERSION", "check_cpu_training_preflight"]
