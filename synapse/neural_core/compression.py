"""Low-resource checkpoint compression for the experimental own core.

Stores floating tensors with >= ``min_numel`` elements as symmetric int8 with a
per-tensor FP32 scale (about 4x smaller before zip overhead); small tensors
(LayerNorm/bias) stay FP32. Loading dequantizes to FP32. This is storage
compression only: it does not prune architecture, change training math, or
activate a model.
"""

from __future__ import annotations

from typing import Any, Mapping

import torch

PROTOCOL_VERSION = "1.0"
FORMAT_INT8 = "int8_quantized_v1"
FORMAT_FLOAT32 = "float32_v1"


def quantize_state_dict(
    state_dict: Mapping[str, torch.Tensor],
    *,
    min_numel: int = 64,
) -> dict[str, Any]:
    if not isinstance(min_numel, int) or isinstance(min_numel, bool) or min_numel < 1:
        raise ValueError("min_numel must be a positive integer")
    entries: dict[str, Any] = {}
    for key, tensor in state_dict.items():
        if not torch.is_tensor(tensor):
            raise ValueError(f"state entry {key!r} is not a tensor")
        value = tensor.detach().cpu()
        if value.is_floating_point() and value.numel() >= min_numel:
            max_abs = float(value.abs().max().item()) if value.numel() else 0.0
            scale = max_abs / 127.0 if max_abs > 0.0 else 1.0
            quantized = torch.round(value / scale).clamp(-127, 127).to(torch.int8)
            entries[key] = {
                "dtype": "int8",
                "shape": list(value.shape),
                "scale": float(scale),
                "data": quantized,
            }
        else:
            entries[key] = {
                "dtype": "float32",
                "shape": list(value.shape),
                "data": value.to(torch.float32),
            }
    return {
        "format": FORMAT_INT8,
        "entries": entries,
        "protocol_version": PROTOCOL_VERSION,
    }


def dequantize_state_dict(payload: Mapping[str, Any]) -> dict[str, torch.Tensor]:
    if not isinstance(payload, Mapping):
        raise ValueError("quantized state payload must be a mapping")
    if payload.get("format") != FORMAT_INT8:
        raise ValueError(f"unsupported quantized state format: {payload.get('format')!r}")
    entries = payload.get("entries")
    if not isinstance(entries, Mapping):
        raise ValueError("quantized state entries are missing")
    state: dict[str, torch.Tensor] = {}
    for key, item in entries.items():
        if not isinstance(item, Mapping):
            raise ValueError(f"invalid quantized entry: {key!r}")
        shape = tuple(int(dim) for dim in (item.get("shape") or []))
        data = item.get("data")
        if not torch.is_tensor(data):
            raise ValueError(f"missing tensor data for {key!r}")
        if item.get("dtype") == "int8":
            scale = float(item.get("scale") or 0.0)
            tensor = data.to(torch.float32) * scale
        elif item.get("dtype") == "float32":
            tensor = data.to(torch.float32)
        else:
            raise ValueError(f"unsupported entry dtype for {key!r}")
        state[str(key)] = tensor.reshape(shape)
    return state


def fp32_tensor_bytes(state_dict: Mapping[str, torch.Tensor]) -> int:
    """Approximate uncompressed float32 payload bytes for tensor entries."""
    return sum(
        int(tensor.numel()) * 4
        for tensor in state_dict.values()
        if torch.is_tensor(tensor) and tensor.is_floating_point()
    )


__all__ = [
    "FORMAT_FLOAT32",
    "FORMAT_INT8",
    "PROTOCOL_VERSION",
    "dequantize_state_dict",
    "fp32_tensor_bytes",
    "quantize_state_dict",
]
