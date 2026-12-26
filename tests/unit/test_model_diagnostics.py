"""Unit tests for read-only model diagnostics (simple-cause exclusion)."""

from __future__ import annotations

import json

import pytest

from synapse.learning.model_diagnostics import SIMPLE_CAUSES, diagnose_readiness

pytestmark = pytest.mark.unit


def _model(tmp_path, name="Qwen--Qwen3-1.7B", gen=None, tok=None, cfg=None):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "tokenizer.json").write_text("{}", encoding="utf-8")
    (d / "vocab.json").write_text("{}", encoding="utf-8")
    (d / "config.json").write_text(
        json.dumps(
            cfg
            or {
                "vocab_size": 151936,
                "hidden_size": 2048,
                "num_hidden_layers": 28,
                "max_position_embeddings": 40960,
                "tie_word_embeddings": True,
            }
        ),
        encoding="utf-8",
    )
    (d / "generation_config.json").write_text(
        json.dumps(
            gen
            or {
                "eos_token_id": [151645, 151643],
                "pad_token_id": 151643,
                "do_sample": False,
                "bos_token_id": 151643,
            }
        ),
        encoding="utf-8",
    )
    (d / "tokenizer_config.json").write_text(
        json.dumps(tok or {"eos_token_id": 151645, "pad_token_id": 151643, "chat_template": "..."}),
        encoding="utf-8",
    )
    return d


def test_simple_causes_list_complete():
    for cause in (
        "tokenizer",
        "chat_template",
        "eos_stop_tokens",
        "sampling",
        "adapter_incompatibility",
        "quantization",
    ):
        assert cause in SIMPLE_CAUSES


def test_clean_model_read_only(tmp_path):
    d = _model(tmp_path)
    out = diagnose_readiness(d)
    assert out["read_only"] is True
    assert out["n_issues"] == 0
    assert out["n_checks"] >= 8
    assert "does NOT prove a weight defect" in out["conclusion"]
    assert out["adapter"]["provided"] is False


def test_sampling_true_flagged_not_weight_cause(tmp_path):
    d = _model(
        tmp_path,
        gen={
            "eos_token_id": 1,
            "pad_token_id": 0,
            "do_sample": True,
            "temperature": 0.6,
            "top_p": 0.95,
            "top_k": 20,
        },
    )
    out = diagnose_readiness(d)
    samp = next(c for c in out["checks"] if c["check"] == "sampling_explicit")
    assert samp["detail"]["do_sample"] is True
    assert (
        "not a weight defect" in out["sampling_note"]
        or "not a weight defect" in out["sampling_note"].lower()
        or "sampling cause" in out["sampling_note"]
    )


def test_adapter_compatibility_checks(tmp_path):
    d = _model(tmp_path)
    ap = tmp_path / "adapter"
    ap.mkdir()
    (ap / "adapter_config.json").write_text(
        json.dumps(
            {
                "peft_type": "LORA",
                "base_model_name_or_path": str(d),
                "task_type": "CAUSAL_LM",
                "target_modules": ["q_proj", "v_proj"],
                "r": 8,
                "lora_alpha": 16,
                "inference_mode": True,
            }
        ),
        encoding="utf-8",
    )
    (ap / "adapter_model.safetensors").write_bytes(b"\x00")
    out = diagnose_readiness(d, adapter_path=ap)
    assert out["adapter"]["provided"] is True and out["adapter"]["peft_type"] == "LORA"
    assert out["adapter"]["base_model_name_or_path"] == str(d)
    names = {c["check"] for c in out["checks"]}
    assert {
        "adapter_base_matches_model",
        "adapter_weights_present",
        "adapter_peft_type",
        "adapter_target_modules",
    } <= names


def test_broken_adapter_and_missing_tokenizer_flagged(tmp_path):
    d = _model(tmp_path)
    (d / "tokenizer.json").unlink()
    out = diagnose_readiness(d, adapter_path=tmp_path / "nope")
    assert "tokenizer_json_present" in out["issues"]
    assert "adapter_dir_exists" in out["issues"]
    assert any(c.get("simple_cause") == "adapter_incompatibility" for c in out["checks"])
    assert out["n_issues"] > 0
