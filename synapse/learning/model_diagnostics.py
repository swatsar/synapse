"""Read-only model diagnostics: exclude simple causes before weight edits.

Phase F / tasks.md §27. Pure inspection of a local model directory and optional
LoRA adapter. Nothing is modified, generated, activated, or sent externally.
This does NOT prove a weight defect or a fix; it only surfaces *simple* causes
to rule out first (tokenizer, chat template, EOS/stop, sampling, adapter
compatibility, quantization, revision mismatch). Statistical correlation !=
causation; weight-space changes require the controlled lifecycle in §28.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import json
from pathlib import Path
from typing import Any

__all__ = ["diagnose_readiness", "SIMPLE_CAUSES"]

SIMPLE_CAUSES: tuple[str, ...] = (
    "tokenizer",
    "chat_template",
    "double_formatting",
    "eos_stop_tokens",
    "sampling",
    "inference_runtime",
    "evaluation_harness",
    "dataset",
    "adapter_incompatibility",
    "quantization",
    "revision_mismatch",
)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def diagnose_readiness(
    model_dir: str | Path, adapter_path: str | Path | None = None
) -> dict[str, Any]:
    """Read-only readiness diagnostics for a model (+ optional adapter)."""
    root = Path(model_dir).expanduser()
    checks: list[dict[str, Any]] = []
    issues: list[str] = []

    def check(name: str, ok: bool, detail: Any, simple_cause: str | None = None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            issues.append(name)
            if simple_cause:
                checks[-1]["simple_cause"] = simple_cause

    config = _read_json(root / "config.json")
    gen = _read_json(root / "generation_config.json")
    tok = _read_json(root / "tokenizer_config.json")

    # tokenizer
    check(
        "tokenizer_json_present", (root / "tokenizer.json").is_file(), "tokenizer.json", "tokenizer"
    )
    check(
        "vocab_present",
        (root / "vocab.json").is_file() or (root / "tokenizer.json").is_file(),
        "vocab",
        "tokenizer",
    )
    check(
        "chat_template_present",
        bool(tok.get("chat_template")) or (root / "chat_template.jinja").is_file(),
        "chat_template",
        "chat_template",
    )

    # EOS / pad / stop
    eos = gen.get("eos_token_id", tok.get("eos_token_id"))
    pad = gen.get("pad_token_id", tok.get("pad_token_id"))
    check("eos_token_id_set", eos is not None, eos, "eos_stop_tokens")
    check("pad_token_id_set", pad is not None or eos is not None, pad, "eos_stop_tokens")
    check(
        "generation_config_valid_json",
        bool(gen) or not (root / "generation_config.json").exists(),
        "generation_config.json",
        "inference_runtime",
    )

    # sampling (NOT a weight cause; caller may override with do_sample=False / greedy)
    check(
        "sampling_explicit",
        gen.get("do_sample") is not None,
        {
            "do_sample": gen.get("do_sample"),
            "temperature": gen.get("temperature"),
            "top_p": gen.get("top_p"),
            "top_k": gen.get("top_k"),
        },
        "sampling",
    )
    sampling_note = (
        "generation_config has do_sample=true + temperature/top_p/top_k; evaluation must override "
        "do_sample=False (greedy) or set seed; these flags are a sampling cause, not a weight defect."
        if gen.get("do_sample") is True
        else "do_sample not true; still verify caller overrides"
    )

    # config sanity
    check(
        "vocab_size_consistent",
        isinstance(config.get("vocab_size"), int) and config["vocab_size"] > 0,
        config.get("vocab_size"),
        "dataset",
    )
    check(
        "hidden_size_present",
        isinstance(config.get("hidden_size"), int),
        config.get("hidden_size"),
        "inference_runtime",
    )
    check(
        "num_hidden_layers_present",
        isinstance(config.get("num_hidden_layers"), int),
        config.get("num_hidden_layers"),
        "inference_runtime",
    )
    check(
        "max_position_embeddings_present",
        isinstance(config.get("max_position_embeddings"), int),
        config.get("max_position_embeddings"),
        "dataset",
    )

    # quantization
    quant = config.get("quantization_config") or {}
    check("no_active_quantization_or_acknowledged", not quant, quant or "none", "quantization")

    adapter_info: dict[str, Any] = {"provided": adapter_path is not None}
    if adapter_path is not None:
        ap = Path(adapter_path).expanduser()
        adapter_info["path"] = str(ap)
        check("adapter_dir_exists", ap.is_dir(), str(ap), "adapter_incompatibility")
        acfg = _read_json(ap / "adapter_config.json")
        check(
            "adapter_config_present", bool(acfg), "adapter_config.json", "adapter_incompatibility"
        )
        check(
            "adapter_weights_present",
            (ap / "adapter_model.safetensors").is_file(),
            "adapter_model.safetensors",
            "adapter_incompatibility",
        )
        peft_type = acfg.get("peft_type")
        check("adapter_peft_type", peft_type == "LORA", peft_type, "adapter_incompatibility")
        base = acfg.get("base_model_name_or_path")
        # revision mismatch / base mismatch (best-effort string check; not a proof)
        base_match = bool(base) and Path(str(base)).name == root.name
        check(
            "adapter_base_matches_model", base_match or base == str(root), base, "revision_mismatch"
        )
        check(
            "adapter_task_type",
            acfg.get("task_type") == "CAUSAL_LM",
            acfg.get("task_type"),
            "adapter_incompatibility",
        )
        check(
            "adapter_target_modules",
            bool(acfg.get("target_modules")),
            acfg.get("target_modules"),
            "adapter_incompatibility",
        )
        adapter_info.update(
            {
                "peft_type": peft_type,
                "r": acfg.get("r"),
                "lora_alpha": acfg.get("lora_alpha"),
                "target_modules": acfg.get("target_modules"),
                "base_model_name_or_path": base,
                "inference_mode": acfg.get("inference_mode"),
            }
        )

    return {
        "model_dir": str(root),
        "checks": checks,
        "n_checks": len(checks),
        "n_issues": len(issues),
        "issues": issues,
        "simple_causes_to_exclude_first": list(SIMPLE_CAUSES),
        "sampling_note": sampling_note,
        "adapter": adapter_info,
        "read_only": True,
        "conclusion": "readiness/simple-cause checks only; does NOT prove a weight defect; weight edits require §28 lifecycle",
    }
