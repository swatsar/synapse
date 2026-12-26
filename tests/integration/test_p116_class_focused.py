"""Opt-in P1.16 real Qwen3 experiment: minimal JSON target + class-focused loss."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_p116_class_focused_experiment(tmp_path):
    if os.getenv("SYNAPSE_P116") != "1":
        pytest.skip("set SYNAPSE_P116=1 to run the bounded Qwen3 experiment")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("approved Qwen3 checkpoint not available")

    import torch

    from synapse.api.coding import _unwrap_single_json_fence
    from synapse.learning.error_detection import confusion, generate_balanced_corpus
    from synapse.learning.p116_contract import (
        ALPHA, PROTOCOL_VERSION, minimal_target, p116_prompt, parse_minimal_verdict,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    pool = generate_balanced_corpus(count=20, seed=91)
    train = [x for x in pool if x.split == "train"]
    selected = ([x for x in train if x.correct][:4]
                + [x for x in train if not x.correct][:4])
    assert len(selected) == 8
    prompts = [p116_prompt(item.prompt_task) for item in selected]

    def score_preference(tokenizer, model, prompt):
        """Conditional log-prob of true vs false after the minimal prefix."""
        prefix = '{"correct":'
        text = LocalTransformersProvider._format_prompt(
            tokenizer, prompt, enable_thinking=False
        )
        base_ids = list(tokenizer.encode(text, add_special_tokens=False))
        prefix_ids = list(tokenizer.encode(prefix, add_special_tokens=False))
        input_ids = torch.tensor([base_ids + prefix_ids], dtype=torch.long)
        with torch.no_grad():
            logits = model(input_ids=input_ids).logits[0, -1, :].float()
        log_probs = torch.log_softmax(logits, dim=-1)
        true_lp = float(log_probs[tokenizer.encode("true", add_special_tokens=False)[0]].item())
        false_lp = float(log_probs[tokenizer.encode("false", add_special_tokens=False)[0]].item())
        return {
            "true_logprob": round(true_lp, 4),
            "false_logprob": round(false_lp, 4),
            "margin": round(true_lp - false_lp, 4),
            "preferred": True if true_lp > false_lp else False,
        }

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
            gen = provider._generate_sync(prompt, max_new_tokens=48, enable_thinking=False)
            verdict = parse_minimal_verdict(_unwrap_single_json_fence(gen["content"]))
            pairs.append((item.correct, verdict))
            rows.append({
                "expected": item.correct, "predicted": verdict,
                "raw": gen["content"][:250],
                "adapter_applied": gen.get("adapter_applied"),
            })
            preferences.append(score_preference(tokenizer, model, prompt))
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return confusion(pairs), rows, preferences

    before, before_rows, before_pref = evaluate()

    samples = [
        CuratedSample(
            p116_prompt(item.prompt_task),
            minimal_target(item.correct),
            "math", "first_party", "explicit_first_party", "train",
        )
        for item in selected
    ]
    # Replay/holdout record must also use the P1.16 minimal target format.
    samples.append(CuratedSample(
        "Проверь: 1/2 + 1/2 = 1", minimal_target(True), "replay",
        "first_party", "explicit_first_party", "holdout",
    ))

    result = run_local_lora_training(
        base_model=str(_MODEL), workspace_root=tmp_path, samples=samples,
        steps=10, max_length=768, learning_rate=2e-4,
        require_gpu=False, adapter_name="p116-class-focused",
        micro_batch_size=2, enable_thinking=False,
        p116_class_focused=True, p116_alpha=ALPHA,
    )
    assert result["success"], result
    after, after_rows, after_pref = evaluate(result["adapter_path"])
    reloaded, reloaded_rows, reloaded_pref = evaluate(result["adapter_path"])

    diag = result["training"]["diagnostics"]
    p116 = diag["p116"]
    pref_before = sum(1 for i, p in enumerate(before_pref) if p["preferred"] == selected[i].correct)
    pref_after = sum(1 for i, p in enumerate(after_pref) if p["preferred"] == selected[i].correct)

    report = {
        "protocol": PROTOCOL_VERSION,
        "alpha": ALPHA,
        "before": before, "after": after, "reloaded": reloaded,
        "before_rows": before_rows, "after_rows": after_rows,
        "reloaded_rows": reloaded_rows,
        "class_preference_before": before_pref,
        "class_preference_after": after_pref,
        "class_preference_accuracy_before": pref_before,
        "class_preference_accuracy_after": pref_after,
        "p116_diagnostics": p116,
        "diagnostics": {k: diag[k] for k in (
            "losses", "grad_norms", "lora_delta_norms", "supervised_tokens",
            "truncated_examples", "class_target_loss", "class_preference_before",
            "class_preference_after",
        ) if k in diag},
        "adapter_path": result["adapter_path"],
        "memorization_probe_passed": after["accuracy"] == 1.0 and after["balanced_accuracy"] == 1.0,
        "binary_train_skill_observed": after["accuracy"] == 1.0 and after["balanced_accuracy"] == 1.0,
        "learning_gain_verified": False,
        "adapter_activated": False,
    }
    out = os.getenv("SYNAPSE_P116_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert after["n"] == 8
    assert all(r["adapter_applied"] is True for r in after_rows)
    assert all(r["adapter_applied"] is True for r in reloaded_rows)
    assert p116["class_token_fraction"] > 0.05
    assert set(p116["checkpoints"]) >= {"2", "5", "10"}
