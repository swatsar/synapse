"""Unit tests for the read-only safetensors Weight Inspector."""

from __future__ import annotations

import json

import pytest
import torch

from synapse.learning.weight_inspector import inspect_weights, model_tensor_names

pytestmark = pytest.mark.unit


def _write_sharded(tmp_path):
    from safetensors.torch import save_file

    d = tmp_path / "model"
    d.mkdir()
    save_file(
        {
            "model.embed_tokens.weight": torch.arange(12, dtype=torch.float32).reshape(3, 4),
            "model.layers.0.self_attn.q_proj.weight": torch.tensor([[1.0, 0.0], [0.0, 3.0]]),
            "model.norm.weight": torch.tensor([float("nan"), float("inf"), 1.0, 2.0]),
        },
        str(d / "model-00001-of-00002.safetensors"),
    )
    save_file(
        {"lm_head.weight": torch.zeros(2, 2)},
        str(d / "model-00002-of-00002.safetensors"),
    )
    (d / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "model.embed_tokens.weight": "model-00001-of-00002.safetensors",
                    "model.layers.0.self_attn.q_proj.weight": "model-00001-of-00002.safetensors",
                    "model.norm.weight": "model-00001-of-00002.safetensors",
                    "lm_head.weight": "model-00002-of-00002.safetensors",
                }
            }
        ),
        encoding="utf-8",
    )
    return d


def test_model_tensor_names_across_shards(tmp_path):
    d = _write_sharded(tmp_path)
    names = model_tensor_names(d)
    assert names == sorted(
        [
            "model.embed_tokens.weight",
            "model.layers.0.self_attn.q_proj.weight",
            "model.norm.weight",
            "lm_head.weight",
        ]
    )


def test_inspect_weights_metadata_and_stats_read_only(tmp_path):
    d = _write_sharded(tmp_path)
    before = {p.name: p.stat().st_mtime_ns for p in d.iterdir()}
    out = inspect_weights(d, compute_stats=True)
    after = {p.name: p.stat().st_mtime_ns for p in d.iterdir()}
    assert before == after  # nothing written / mutated

    s = out["summary"]
    assert s["read_only"] is True
    assert s["n_tensors"] == 4
    assert s["n_shards"] == 2
    assert s["total_params"] == 12 + 4 + 4 + 4

    embed = next(t for t in out["tensors"] if t["name"] == "model.embed_tokens.weight")
    assert embed["shape"] == [3, 4] and embed["n_params"] == 12
    assert embed["nan_count"] == 0 and embed["inf_count"] == 0
    # arange(12) L2 = sqrt(sum 0..11^2)
    assert embed["l2_norm"] == pytest.approx((sum(i * i for i in range(12))) ** 0.5, abs=1e-4)

    norm = next(t for t in out["tensors"] if t["name"] == "model.norm.weight")
    assert norm["nan_count"] == 1 and norm["inf_count"] == 1
    assert s["global_nan_count"] == 1 and s["global_inf_count"] == 1

    q = next(t for t in out["tensors"] if t["name"].endswith("q_proj.weight"))
    assert q["l2_norm"] == pytest.approx((1 + 9) ** 0.5, abs=1e-4)  # sqrt(10)
    assert q["sparsity"] == pytest.approx(0.5, abs=1e-6)

    lm = next(t for t in out["tensors"] if t["name"] == "lm_head.weight")
    assert lm["l2_norm"] == 0.0 and lm["sparsity"] == 1.0


def test_metadata_only_and_max_tensors_and_integrity(tmp_path):
    d = _write_sharded(tmp_path)
    meta = inspect_weights(d, compute_stats=False)
    assert meta["summary"]["total_params"] == 24
    assert "l2_norm" not in meta["tensors"][0]
    assert meta["summary"]["stats_computed_for"] == 0

    capped = inspect_weights(d, compute_stats=True, max_tensors=2)
    assert capped["summary"]["n_tensors"] == 4  # metadata always complete
    assert sum(1 for t in capped["tensors"] if "l2_norm" in t) == 2

    with_hash = inspect_weights(d, compute_stats=False, check_integrity=True)
    assert len(with_hash["summary"]["sha256_tree"]) == 64


def test_missing_model_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        inspect_weights(tmp_path / "nope")
