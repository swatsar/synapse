"""Read-only hardware capability diagnostics for the experimental own core.

This is the minimal Python-only predecessor of a future hardware abstraction
layer: it reports what the current PyTorch runtime can see, without adding
dependencies, allocating significant device memory, choosing a backend for the
model, or changing any weights. Device/dtype support is *diagnostic* only;
`train_core` still uses the same CPU/FP32 candidate lifecycle.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import sys
from typing import Any

PROTOCOL_VERSION = "1.0"


def _torch_module() -> Any | None:
    if importlib.util.find_spec("torch") is None:
        return None
    try:
        import torch

        return torch
    except ImportError:
        return None


def _dtype_probe(torch: Any, name: str) -> bool:
    dtype = getattr(torch, name, None)
    if dtype is None:
        return False
    try:
        value = torch.zeros(1, dtype=dtype)
        return bool(torch.isfinite(value).all().item())
    except (RuntimeError, TypeError, ValueError, AttributeError):
        return False


def hardware_report(*, max_batch_size: int = 64) -> dict[str, Any]:
    """Return a bounded JSON-safe capability report; never mutates state."""
    if not isinstance(max_batch_size, int) or isinstance(max_batch_size, bool):
        raise ValueError("max_batch_size must be a positive integer")
    if not 1 <= max_batch_size <= 512:
        raise ValueError("max_batch_size must be between 1 and 512")
    torch = _torch_module()
    report: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "logical_cpu_count": os.cpu_count(),
        "torch_available": torch is not None,
        "torch_version": getattr(torch, "__version__", None),
        "devices": ["cpu"] if torch is not None else [],
        "cuda_available": False,
        "cuda_device_count": 0,
        "mps_available": False,
        "device_memory": {},
        "dtype_support": {},
        "recommended": {},
        "note": (
            "Read-only diagnostics only; device/dtype detection does not select "
            "a backend, change precision, offload weights or start training. "
            "The own core still trains FP32 immutable candidates and stores "
            "int8-compressed checkpoints."
        ),
    }
    if torch is None:
        report["recommended"] = {
            "device": "unavailable",
            "precision": "unavailable",
            "batch_size": None,
            "checkpoint_format": "int8_quantized_v1",
            "reason": "torch training extra is not installed",
        }
        return report
    cuda_available = bool(getattr(torch.cuda, "is_available", lambda: False)())
    cuda_count = int(torch.cuda.device_count()) if cuda_available else 0
    mps_available = bool(
        getattr(getattr(torch, "backends", None), "mps", None) is not None
        and getattr(torch.backends.mps, "is_available", lambda: False)()
    )
    devices = ["cpu"]
    if cuda_available:
        devices.extend(f"cuda:{index}" for index in range(min(cuda_count, 8)))
    if mps_available:
        devices.append("mps")
    report.update(
        {
            "devices": devices,
            "cuda_available": cuda_available,
            "cuda_device_count": cuda_count,
            "mps_available": mps_available,
        }
    )
    if cuda_available and cuda_count:
        try:
            properties = torch.cuda.get_device_properties(0)
            report["device_memory"]["cuda:0"] = {
                "total_bytes": int(getattr(properties, "total_memory", 0)),
                "name": str(getattr(properties, "name", "unknown")),
            }
        except (RuntimeError, AttributeError, ValueError):
            report["device_memory"]["cuda:0"] = {"total_bytes": 0, "name": "unknown"}
    report["dtype_support"] = {
        name: _dtype_probe(torch, name)
        for name in (
            "float32",
            "float16",
            "bfloat16",
            "float8_e4m3fn",
            "float8_e5m2",
            "int8",
            "uint8",
        )
    }
    cpu_count = max(1, os.cpu_count() or 1)
    if cuda_available:
        memory_bytes = int(report["device_memory"].get("cuda:0", {}).get("total_bytes", 0))
        suggested = 16 if memory_bytes >= 8 * (1 << 30) else 8
        device = "cuda:0"
    else:
        suggested = min(8, max(1, cpu_count // 2))
        device = "cpu"
    report["recommended"] = {
        "device": device,
        "precision": "float32",
        "batch_size": min(max_batch_size, suggested),
        "checkpoint_format": "int8_quantized_v1",
        "reason": (
            "bounded heuristic from CPU count / visible CUDA memory; the "
            "candidate lifecycle does not automatically apply it"
        ),
    }
    return report


__all__ = ["PROTOCOL_VERSION", "hardware_report"]
