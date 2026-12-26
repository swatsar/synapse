"""Read-only own-weight introspection and delta auditing for the experimental core.

The core can inspect its own parameters through detached snapshots and compact
statistics (shapes, norms, SHA-256), and compare a candidate against its parent.
Raw values are never returned over HTTP. Weight changes happen only through the
controlled, owner-approved candidate training lifecycle in ``growth.py``.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Mapping

import torch

PROTOCOL_VERSION = "1.0"


def _float32_cpu(tensor: torch.Tensor) -> torch.Tensor:
    if not torch.is_tensor(tensor):
        raise ValueError("weight entries must be tensors")
    return tensor.detach().to(device="cpu", dtype=torch.float32).contiguous().clone()


def _update_digest(digest: Any, key: str, tensor: torch.Tensor) -> None:
    digest.update(str(key).encode("utf-8"))
    digest.update(b"\x00")
    digest.update(str(tuple(tensor.shape)).encode("ascii"))
    digest.update(b"\x00")
    digest.update(bytes(tensor.untyped_storage()))
    digest.update(b"\x00")


def state_dict_sha256(weights: Mapping[str, torch.Tensor]) -> str:
    if not isinstance(weights, Mapping):
        raise ValueError("weights must be a mapping")
    digest = hashlib.sha256()
    for key in sorted(weights):
        _update_digest(digest, key, _float32_cpu(weights[key]))
    return digest.hexdigest()


def summarize_state_dict(
    weights: Mapping[str, torch.Tensor],
    *,
    include_tensors: bool = True,
) -> dict[str, Any]:
    """Return deterministic, JSON-safe own-weight statistics (no raw values)."""
    if not isinstance(weights, Mapping):
        raise ValueError("weights must be a mapping")
    digest = hashlib.sha256()
    tensors_out: list[dict[str, Any]] = []
    total_numel = 0
    total_l2_sq = 0.0
    total_abs = 0.0
    peak_abs = 0.0
    for key in sorted(weights):
        tensor = _float32_cpu(weights[key])
        _update_digest(digest, key, tensor)
        numel = int(tensor.numel())
        abs_tensor = tensor.abs()
        max_abs = float(abs_tensor.max().item()) if numel else 0.0
        mean_abs = float(abs_tensor.mean().item()) if numel else 0.0
        l2_norm = float(torch.sqrt(torch.sum(tensor * tensor)).item()) if numel else 0.0
        total_numel += numel
        total_l2_sq += l2_norm * l2_norm
        total_abs += mean_abs * numel
        peak_abs = max(peak_abs, max_abs)
        if include_tensors:
            tensors_out.append(
                {
                    "name": str(key),
                    "shape": list(tensor.shape),
                    "numel": numel,
                    "l2_norm": round(l2_norm, 6),
                    "max_abs": round(max_abs, 6),
                    "mean_abs": round(mean_abs, 6),
                }
            )
    summary: dict[str, Any] = {
        "tensor_count": len(weights),
        "parameter_count": total_numel,
        "dtype": "float32",
        "weight_sha256": digest.hexdigest(),
        "total_l2_norm": round(math.sqrt(total_l2_sq), 6),
        "global_mean_abs": round(total_abs / total_numel, 6) if total_numel else 0.0,
        "peak_abs": round(peak_abs, 6),
        "raw_values_exposed": False,
        "protocol_version": PROTOCOL_VERSION,
    }
    if include_tensors:
        summary["tensors"] = tensors_out
    return summary


def compute_weight_delta(
    parent_weights: Mapping[str, torch.Tensor],
    child_weights: Mapping[str, torch.Tensor],
) -> dict[str, Any]:
    """Compare two detached weight snapshots without mutating either."""
    if not isinstance(parent_weights, Mapping) or not isinstance(child_weights, Mapping):
        raise ValueError("weight snapshots must be mappings")
    if set(parent_weights) != set(child_weights):
        raise ValueError("weight keys mismatch between parent and child")
    parent_digest = hashlib.sha256()
    child_digest = hashlib.sha256()
    parent_sq = 0.0
    child_sq = 0.0
    delta_sq = 0.0
    max_abs_delta = 0.0
    changed = 0
    for key in sorted(parent_weights):
        parent = _float32_cpu(parent_weights[key])
        child = _float32_cpu(child_weights[key])
        if parent.shape != child.shape:
            raise ValueError(f"weight shape mismatch for {key!r}")
        _update_digest(parent_digest, key, parent)
        _update_digest(child_digest, key, child)
        difference = child - parent
        parent_sq += float(torch.sum(parent * parent).item())
        child_sq += float(torch.sum(child * child).item())
        delta_sq += float(torch.sum(difference * difference).item())
        key_max = float(difference.abs().max().item()) if difference.numel() else 0.0
        if key_max > 0.0:
            changed += 1
        max_abs_delta = max(max_abs_delta, key_max)
    parent_l2 = math.sqrt(parent_sq)
    child_l2 = math.sqrt(child_sq)
    delta_l2 = math.sqrt(delta_sq)
    tensor_count = len(parent_weights)
    return {
        "tensor_count": tensor_count,
        "changed_tensors": changed,
        "unchanged_tensors": tensor_count - changed,
        "changed_fraction": round(changed / max(1, tensor_count), 4),
        "parent_l2_norm": round(parent_l2, 6),
        "child_l2_norm": round(child_l2, 6),
        "l2_delta": round(delta_l2, 6),
        "relative_l2_delta": round(delta_l2 / max(parent_l2, 1e-12), 6),
        "max_abs_delta": round(max_abs_delta, 6),
        "parent_weight_sha256": parent_digest.hexdigest(),
        "child_weight_sha256": child_digest.hexdigest(),
        "weights_changed": changed > 0 and delta_l2 > 0.0,
        "in_place": False,
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "PROTOCOL_VERSION",
    "compute_weight_delta",
    "state_dict_sha256",
    "summarize_state_dict",
]
