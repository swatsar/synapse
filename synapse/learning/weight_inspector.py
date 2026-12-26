"""Read-only Weight Inspector for local safetensors models (Phase F / tasks.md §26).

Pure inspection: it never modifies weights, never activates a model, never
sends anything externally. Reads tensor *metadata* always; optionally computes
per-tensor norms / sparsity / NaN-Inf on CPU, streaming one tensor at a time so
billions of parameters are never placed in an LLM context. Aggregate statistics
only. Supports sharded `*.safetensors` with `model.safetensors.index.json`.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import json
import math
from pathlib import Path
from typing import Any

from safetensors import safe_open

__all__ = ["inspect_weights", "model_tensor_names", "sha256_tree"]


def sha256_tree(root: Path) -> str:
    """Stable SHA256 over a model directory tree (for integrity reporting)."""
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _shards(model_dir: Path) -> list[Path]:
    index = model_dir / "model.safetensors.index.json"
    if index.is_file():
        weight_map = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
        files = sorted({str(v) for v in weight_map.values()})
        return [model_dir / name for name in files]
    return sorted(model_dir.glob("*.safetensors"))


def model_tensor_names(model_dir: str | Path) -> list[str]:
    """All tensor names across shards (read-only)."""
    root = Path(model_dir).expanduser()
    names: list[str] = []
    for shard in _shards(root):
        with safe_open(str(shard), framework="pt", device="cpu") as handle:
            names.extend(handle.keys())
    return sorted(names)


def inspect_weights(
    model_dir: str | Path,
    *,
    compute_stats: bool = True,
    max_tensors: int | None = None,
    check_integrity: bool = False,
) -> dict[str, Any]:
    """Inspect a safetensors model read-only.

    Returns per-tensor records (name, shape, dtype, n_params, shard) and, when
    ``compute_stats``, CPU statistics: L2 norm, min/max, mean, sparsity, NaN/Inf
    counts. ``max_tensors`` caps how many tensors are *statistically* read
    (metadata is always complete). No tensor values are returned or persisted;
    only aggregates. Original tree is never written to.
    """
    root = Path(model_dir).expanduser()
    shards = _shards(root)
    if not shards:
        raise FileNotFoundError(f"no safetensors shards in {root}")

    tensors: list[dict[str, Any]] = []
    total_params = 0
    embed_sizes: dict[str, int] = {}
    total_norm_sq = 0.0
    global_nan = 0
    global_inf = 0
    stat_budget = max_tensors

    for shard in shards:
        with safe_open(str(shard), framework="pt", device="cpu") as handle:
            for name in handle.keys():
                # cheap metadata from safetensors slice info
                slice_info = handle.get_slice(name)
                shape = list(slice_info.get_shape())
                dtype = slice_info.get_dtype()
                n_params = 1
                for dim in shape:
                    n_params *= int(dim)
                record: dict[str, Any] = {
                    "name": name,
                    "shape": shape,
                    "dtype": str(dtype),
                    "n_params": n_params,
                    "shard": shard.name,
                }
                total_params += n_params
                if name in (
                    "model.embed_tokens.weight",
                    "embed_tokens.weight",
                    "lm_head.weight",
                    "model.lm_head.weight",
                ):
                    embed_sizes[name] = n_params

                do_stats = compute_stats and (stat_budget is None or stat_budget > 0)
                if do_stats:
                    try:
                        tensor = handle.get_tensor(name)
                        data = tensor.detach().to("cpu").float()
                        numel = data.numel()
                        finite = data.isfinite()
                        nan_count = int((~(data == data)).sum().item()) if numel else 0
                        inf_count = int((~finite & (data == data)).sum().item()) if numel else 0
                        # robust stats on finite values only
                        flat = data.reshape(-1)
                        finite_vals = flat[flat.isfinite()]
                        nonzero = int((finite_vals != 0).sum().item()) if finite_vals.numel() else 0
                        l2 = float(torch_norm(finite_vals)) if finite_vals.numel() else 0.0
                        record.update(
                            {
                                "nan_count": nan_count,
                                "inf_count": inf_count,
                                "sparsity": round(1.0 - nonzero / max(1, numel), 6),
                                "l2_norm": round(l2, 6),
                                "min": (
                                    float(finite_vals.min().item()) if finite_vals.numel() else None
                                ),
                                "max": (
                                    float(finite_vals.max().item()) if finite_vals.numel() else None
                                ),
                                "mean": (
                                    float(finite_vals.mean().item())
                                    if finite_vals.numel()
                                    else None
                                ),
                            }
                        )
                        total_norm_sq += l2 * l2
                        global_nan += nan_count
                        global_inf += inf_count
                        del tensor, data, flat, finite_vals
                    except Exception as exc:  # never fail inspection on a single tensor
                        record["stats_error"] = str(exc)
                    if stat_budget is not None:
                        stat_budget -= 1
                tensors.append(record)

    # honest unique-parameter count vs raw safetensors sum
    config: dict[str, Any] = {}
    config_path = root / "config.json"
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            config = {}
    tie_word_embeddings = bool(config.get("tie_word_embeddings", False))
    embed_n = embed_sizes.get("model.embed_tokens.weight") or embed_sizes.get("embed_tokens.weight")
    lm_n = embed_sizes.get("lm_head.weight") or embed_sizes.get("model.lm_head.weight")
    unique_params = total_params
    if tie_word_embeddings and embed_n is not None and lm_n is not None and embed_n == lm_n:
        unique_params -= lm_n  # tied output head duplicates the embedding tensor

    summary = {
        "n_tensors": len(tensors),
        "tie_word_embeddings": tie_word_embeddings,
        "unique_params": unique_params,
        "total_params_raw_safetensors": total_params,
        "total_params": total_params,  # backwards-compatible alias
        "n_shards": len(shards),
        "shard_files": [s.name for s in shards],
        "total_l2_norm": round(math.sqrt(total_norm_sq), 6) if compute_stats else None,
        "global_nan_count": global_nan if compute_stats else None,
        "global_inf_count": global_inf if compute_stats else None,
        "stats_computed_for": (
            (len(tensors) if max_tensors is None else max_tensors) if compute_stats else 0
        ),
        "read_only": True,
    }
    if check_integrity:
        summary["sha256_tree"] = sha256_tree(root)

    return {"model_dir": str(root), "summary": summary, "tensors": tensors}


def torch_norm(vec):  # small helper; torch already required by safetensors 'pt'
    import torch

    return float(torch.linalg.vector_norm(vec).item())
