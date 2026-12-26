"""Opt-in P1.15 memorization probe v3: corrected assistant-only supervision.

Preserves v1 and v2 probes/evidence. v3 fixes the root-cause defect found by
the v2 token audit: `trainer._assistant_target` now strips the ExperienceStore
"User: ...\\nAssistant: " envelope so the chat template supervises only the
real JSON response (v1/v2 had the whole question duplicated inside the
assistant target).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_memorization_probe_v3(tmp_path):
    if os.getenv("SYNAPSE_P115_PROBE_V3") != "1":
        pytest.skip("set SYNAPSE_P115_PROBE_V3=1 to run the corrected bounded probe")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("approved Qwen3 checkpoint not available")

    from synapse.api.coding import _unwrap_single_json_fence
    from synapse.learning.error_detection import (
        canonical_prompt, confusion, generate_balanced_corpus, parse_verdict,
    )
    from synapse.learning.label_diagnostics import class_preference
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    pool = generate_balanced_corpus(count=20, seed=91)
    train = [item for item in pool if item.split == "train"]
    selected = ([item for item in train if item.correct][:4]
                + [item for item in train if not item.correct][:4])
    assert len(selected) == 8
    prompts = [canonical_prompt(item.prompt_task) for item in selected]

    def evaluate(adapter=None):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(
            str(_MODEL), device="cpu", adapter_path=Path(adapter) if adapter else None
        )
        tokenizer, model = provider._load()
        pairs = []
        rows = []
        preferences = []
        for item, prompt in zip(selected, prompts):
            gen = provider._generate_sync(prompt, max_new_tokens=96, enable_thinking=False)
            verdict = parse_verdict(_unwrap_single_json_fence(gen["content"]))
            predicted = verdict.correct if verdict else None
            pairs.append((item.correct, predicted))
            rows.append({
                "expected": item.correct, "predicted": predicted,
                "raw": gen["content"][:300],
                "adapter_applied": gen.get("adapter_applied"),
            })
            formatted = LocalTransformersProvider._format_prompt(
                tokenizer, prompt, enable_thinking=False
            )
            preferences.append(class_preference(
                model=model, tokenizer=tokenizer, prompt_text=formatted, device="cpu",
            ))
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return confusion(pairs), rows, preferences

    before, before_rows, before_pref = evaluate()
    samples = [
        CuratedSample(
            canonical_prompt(item.prompt_task),
            json.dumps({
                "correct": item.correct, "predicted_result": item.correct_result,
                "error_type": item.error_type, "explanation": item.explanation,
            }, ensure_ascii=False, separators=(",", ":")),
            "math", "first_party", "explicit_first_party", "train",
        )
        for item in selected
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))
    result = run_local_lora_training(
        base_model=str(_MODEL), workspace_root=tmp_path, samples=samples,
        steps=10, max_length=768, learning_rate=2e-4,
        require_gpu=False, adapter_name="p115-memorization-probe-v3",
        micro_batch_size=2, enable_thinking=False,
        diagnose_class=True, diagnostic_prompts=prompts,
    )
    assert result["success"], result
    after, after_rows, after_pref = evaluate(result["adapter_path"])
    reloaded, reloaded_rows, _ = evaluate(result["adapter_path"])

    diagnostics = result["training"]["diagnostics"]
    report = {
        "protocol": "p115-memorization-v3",
        "fixes": [
            "parser_alias_incorrect_common_denominator",
            "max_length_768_no_truncation",
            "assistant_only_target_no_transcript_double_wrap",
        ],
        "before": before, "after": after, "reloaded": reloaded,
        "before_rows": before_rows, "after_rows": after_rows,
        "reloaded_rows": reloaded_rows,
        "class_preference_before": before_pref,
        "class_preference_after": after_pref,
        "diagnostics": diagnostics,
        "adapter_path": result["adapter_path"],
        "memorization_probe_passed": after["accuracy"] == 1.0
        and after["balanced_accuracy"] == 1.0,
        "learning_gain_verified": False,
    }
    out = os.getenv("SYNAPSE_P115_EVIDENCE_V3")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert diagnostics.get("class_preference_before")
    assert diagnostics.get("class_preference_after")
    assert after["n"] == 8
    assert all(row["adapter_applied"] is True for row in after_rows)

    audits = diagnostics.get("supervised_audits", [])
    assert audits, "supervised token audit must be recorded"
    # The real assistant target starts at the JSON response, not at 'User: '.
    assert not any(a["decoded_supervised"].lstrip().startswith("User:")
                   for a in audits), "transcript envelope leaked into assistant target"
