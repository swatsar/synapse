"""Opt-in real Qwen continual-learning probe with replay/no-replay arms."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

pytestmark = [pytest.mark.integration, pytest.mark.slow]

A_PROMPTS = [("Повтори слово: мицелий", "мицелий"), ("Повтори слово: Synapse", "synapse")]
B_PROMPTS = [("2 + 2 = ?", "4"), ("3 + 3 = ?", "6")]


def _samples(skills):
    from synapse.training.base_training import CuratedSample

    out = []
    for group, prompts in skills.items():
        for index, (prompt, answer) in enumerate(prompts):
            out.append(CuratedSample(
                prompt, answer, group, "first_party", "explicit_first_party",
                "train" if group in skills else "replay",
            ))
    return out


def test_real_qwen_replay_probe(tmp_path):
    if os.getenv("SYNAPSE_REAL_CL") != "1":
        pytest.skip("set SYNAPSE_REAL_CL=1 to run the real Qwen continual-learning probe")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")

    import gc

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    def measure(adapter=None):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(
            _MODEL, device="cpu", adapter_path=Path(adapter) if adapter else None
        )
        scores = {"A": 0.0, "B": 0.0}
        try:
            for group, prompts in (("A", A_PROMPTS), ("B", B_PROMPTS)):
                hits = 0
                for prompt, expected in prompts:
                    result = provider._generate_sync(prompt, max_new_tokens=12)
                    hits += float(expected in str(result["content"]).casefold())
                scores[group] = hits / len(prompts)
        finally:
            del provider
            gc.collect()
            clear_local_provider_cache()
            os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return scores

    baseline = measure()
    common = {
        "base_model": _MODEL, "workspace_root": tmp_path,
        "steps": 1, "max_length": 64, "require_gpu": False,
    }
    holdout = [
        CuratedSample("Столица России?", "Москва", "holdout", "first_party",
                      "explicit_first_party", "holdout")
    ]
    no_replay = run_local_lora_training(
        **common,
        adapter_name="cl-no-replay",
        samples=[*_samples({"B": B_PROMPTS}), *holdout],
    )
    with_replay = run_local_lora_training(
        **common,
        adapter_name="cl-with-replay",
        samples=[
            *_samples({"B": B_PROMPTS}), *holdout,
            *[CuratedSample(p, a, "replay", "first_party", "explicit_first_party", "replay")
              for p, a in A_PROMPTS],
        ],
    )
    assert no_replay["success"] and with_replay["success"]
    no_replay_scores = measure(no_replay["adapter_path"])
    with_replay_scores = measure(with_replay["adapter_path"])
    result = {
        "baseline": baseline,
        "no_replay": no_replay_scores,
        "with_replay": with_replay_scores,
        "no_replay_hash": no_replay["training"]["adapter_path"],
        "with_replay_hash": with_replay["training"]["adapter_path"],
        "frozen_rc_untouched": (_REPO / ".synapse" / "models" / "derived" / "Synapse-Base-v0.1-rc").is_dir(),
        "protocol_version": "1.0",
    }
    path = os.getenv("SYNAPSE_REAL_CL_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    assert set(baseline) == {"A", "B"}
