"""Opt-in bounded training matrix for verified skill acquisition."""
from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

pytestmark = [pytest.mark.integration, pytest.mark.slow]

UNSEEN = []
for i in range(8):
    d = 13 + i
    a, b = 2 + i % 4, 3 + i % 5
    r = Fraction(a, d) + Fraction(b, d)
    UNSEEN.append((
        f"Найди сумму дробей {a}/{d} и {b}/{d}. Ответь дробью.",
        f"{r.numerator}/{r.denominator}",
    ))


def _samples(n, seed):
    from synapse.training.base_training import CuratedSample

    out = []
    for i in range(n):
        d = 19 + i + seed
        a, b = 1 + (i * 3) % d, 2 + (i * 5) % d
        r = Fraction(a, d) + Fraction(b, d)
        variants = [
            f"Вычисли: {a}/{d} + {b}/{d}. Ответь дробью.",
            f"Найди сумму {a}/{d} и {b}/{d}. Ответь дробью.",
            f"Сложи дроби {a}/{d} и {b}/{d}. Ответь дробью.",
        ]
        out.append(CuratedSample(
            variants[i % 3], f"{r.numerator}/{r.denominator}", "math",
            "first_party", "explicit_first_party", "train",
        ))
    out.append(CuratedSample("Столица России?", "Москва", "replay",
                             "first_party", "explicit_first_party", "holdout"))
    return out


def test_bounded_training_matrix(tmp_path):
    if os.getenv("SYNAPSE_TRAIN_MATRIX") != "1":
        pytest.skip("set SYNAPSE_TRAIN_MATRIX=1 to run the bounded matrix")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import run_local_lora_training

    from synapse.learning.autonomous import fraction_answer_match, generate_reduction_corpus

    configs = [
        ("diverse-more-steps", 24, 6, 3e-4),
        ("reduction-drill", 24, 8, 3e-4),
    ]
    report = {"configs": []}
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        for name, n, steps, lr in configs:
            training_samples = _samples(n, len(name))
            if name == "reduction-drill":
                from synapse.training.base_training import CuratedSample

                training_samples = [
                    CuratedSample(r.instruction, r.expected, "math", "first_party",
                                  "explicit_first_party", "train")
                    for r in generate_reduction_corpus(count=n)
                ] + [
                    CuratedSample("Столица России?", "Москва", "replay",
                                  "first_party", "explicit_first_party", "holdout")
                ]
            result = run_local_lora_training(
                base_model=_MODEL, workspace_root=tmp_path, samples=training_samples,
                steps=steps, max_length=128, learning_rate=lr,
                require_gpu=False, adapter_name=f"matrix-{name}",
            )
            assert result["success"], result
            provider = LocalTransformersProvider(
                _MODEL, device="cpu", adapter_path=result["adapter_path"]
            )
            hits = 0
            outputs = []
            for prompt, expected in UNSEEN:
                text = provider._generate_sync(prompt, max_new_tokens=48)["content"]
                hit = fraction_answer_match(text, expected)
                hits += int(hit)
                outputs.append({"expected": expected, "output": text[:120], "hit": hit})
            del provider
            import gc
            gc.collect()
            clear_local_provider_cache()
            diagnostics = result["training"]["diagnostics"]
            report["configs"].append({
                "name": name, "samples": n, "steps": steps, "lr": lr,
                "trainable": result["training"]["trainable_parameter_count"],
                "losses": diagnostics["losses"],
                "supervised_tokens": diagnostics["supervised_tokens"],
                "grad_norm_max": max(diagnostics["grad_norms"] or [0]),
                "delta_norm_last": diagnostics["lora_delta_norms"][-1] if diagnostics["lora_delta_norms"] else 0,
                "unseen_correct": hits, "unseen_total": len(UNSEEN),
                "outputs": outputs,
            })
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    path = os.getenv("SYNAPSE_MATRIX_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert len(report["configs"]) == 2
