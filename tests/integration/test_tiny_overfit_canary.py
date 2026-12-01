"""Opt-in tiny-overfit canary on real Qwen with chat-template training."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

pytestmark = [pytest.mark.integration, pytest.mark.slow]

PROMPTS = [
    ("Вычисли: 1/5 + 2/5. Ответь дробью.", "3/5"),
    ("Вычисли: 2/7 + 3/7. Ответь дробью.", "5/7"),
    ("Вычисли: 1/9 + 4/9. Ответь дробью.", "5/9"),
    ("Вычисли: 3/11 + 5/11. Ответь дробью.", "8/11"),
]
UNSEEN = [
    ("Найди сумму 2/13 и 7/13. Ответь дробью.", "9/13"),
    ("Сложи 4/17 и 6/17. Ответь дробью.", "10/17"),
]


def test_tiny_overfit(tmp_path):
    if os.getenv("SYNAPSE_TINY_OVERFIT") != "1":
        pytest.skip("set SYNAPSE_TINY_OVERFIT=1 to run the real canary")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    samples = [
        CuratedSample(p, a, "math", "first_party", "explicit_first_party", "train")
        for p, a in PROMPTS
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))
    result = run_local_lora_training(
        base_model=_MODEL, workspace_root=tmp_path, samples=samples,
        steps=6, max_length=128, require_gpu=False,
        adapter_name="tiny-overfit-canary",
    )
    assert result["success"], result
    diagnostics = result["training"]["diagnostics"]
    assert diagnostics["format"] == "chat_template"
    assert diagnostics["supervised_tokens"] > 0
    assert diagnostics["grad_norms"] and max(diagnostics["grad_norms"]) > 0
    assert diagnostics["lora_delta_norms"][-1] > 0

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        provider = LocalTransformersProvider(
            _MODEL, device="cpu", adapter_path=result["adapter_path"]
        )
        seen_hits = 0
        unseen_hits = 0
        outputs = []
        for prompt, expected in PROMPTS + UNSEEN:
            text = provider._generate_sync(prompt, max_new_tokens=24)["content"]
            hit = expected in str(text).casefold()
            if (prompt, expected) in PROMPTS:
                seen_hits += int(hit)
            else:
                unseen_hits += int(hit)
            outputs.append({"prompt": prompt, "expected": expected, "output": text, "hit": hit})
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    evidence = {
        "losses": diagnostics["losses"], "grad_norms": diagnostics["grad_norms"],
        "lora_delta_norms": diagnostics["lora_delta_norms"],
        "seen_hits": seen_hits, "unseen_hits": unseen_hits, "outputs": outputs,
    }
    path = os.getenv("SYNAPSE_TINY_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    assert seen_hits >= 1, evidence
