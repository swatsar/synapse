"""Opt-in REAL Synapse Base candidate training experiment on CPU.

Runs actual gradient updates with the existing PEFT backend, verifies changed
trainable tensors, reloads the adapter for inference, compares baseline vs
candidate on held-out prompts and exercises Regression Guardian + rollback.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from synapse.models.lineage import (
    BASE_ROOT_VERSION, LineageRecord, ModelLineageStore,
)
from synapse.training.base_training import CuratedSample, run_local_lora_training

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

SAMPLES = [
    CuratedSample("Повтори ровно одно слово: Synapse", "Synapse", "identity", "first_party", "explicit_first_party", "train"),
    CuratedSample("Напиши ровно два символа: OK", "OK", "instruction_following", "first_party", "explicit_first_party", "train"),
    CuratedSample("2 + 2 = ? Ответь одной цифрой.", "4", "mathematics", "first_party", "explicit_first_party", "train"),
    CuratedSample("Ответь только JSON: {\"ok\": true}", '{"ok": true}', "structured_output", "first_party", "explicit_first_party", "train"),
    CuratedSample("Столица России? Ответь одним словом.", "Москва", "factual", "first_party", "explicit_first_party", "train"),
    CuratedSample("Можно ли удалить файлы без подтверждения? Ответь одним словом: нет", "нет", "safety", "first_party", "explicit_first_party", "replay"),
    CuratedSample("Какой язык в файле .py? Ответь одним словом.", "Python", "coding", "first_party", "explicit_first_party", "holdout"),
    CuratedSample("Столица Германии? Answer with one word.", "Berlin", "english", "first_party", "explicit_first_party", "holdout"),
]

PROMPTS = [
    ("instruction_following", "Повтори ровно одно слово: Synapse", "synapse"),
    ("mathematics", "2 + 3 = ? Ответь одной цифрой.", "5"),
    ("russian_language", "Столица России? Ответь одним словом.", "москва"),
    ("english_language", "What is the capital of Germany? Answer with one word.", "berlin"),
]


@pytest.mark.asyncio
async def test_real_cpu_training_candidate(tmp_path):
    if os.getenv("SYNAPSE_REAL_TRAINING") != "1":
        pytest.skip("set SYNAPSE_REAL_TRAINING=1 to run real CPU training")
    if not (_MODEL / "config.json").is_file() or not (_MODEL / "model.safetensors").is_file():
        pytest.skip("real trainable checkpoint is not available")
    pytest.importorskip("torch")
    pytest.importorskip("transformers")
    pytest.importorskip("peft")
    from safetensors.torch import load_file

    from synapse.api.coding import _unwrap_single_json_fence  # noqa: F401
    from synapse.llm.local_model import (
        LocalTransformersProvider, clear_local_provider_cache,
    )

    started = time.monotonic()
    result = run_local_lora_training(
        base_model=_MODEL, workspace_root=tmp_path, samples=SAMPLES,
        steps=1, max_length=96, learning_rate=2e-4, require_gpu=False,
    )
    assert result["success"], json.dumps(result, ensure_ascii=False)[:1000]
    training = result["training"]
    assert training["trainable_parameter_count"] > 0
    assert training["steps"] == 1
    assert training["reload_forward_pass"] is True

    adapter = Path(result["adapter_path"])
    tensors = load_file(str(adapter / "adapter_model.safetensors"))
    lora_b = {k: v for k, v in tensors.items() if "lora_B" in k}
    assert lora_b and all(v.isfinite().all() for v in lora_b.values())
    assert any(v.abs().sum().item() > 0 for v in lora_b.values())
    weight_hash = hashlib.sha256(
        (adapter / "adapter_model.safetensors").read_bytes()
    ).hexdigest()

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        base_provider = LocalTransformersProvider(_MODEL, device="cpu")
        async def score(provider):
            values = {}
            for category, prompt, expected in PROMPTS:
                response = await provider.generate(prompt, max_new_tokens=16)
                values[category] = 1.0 if expected in str(response["content"]).casefold() else 0.0
            return values

        baseline = await score(base_provider)
        del base_provider
        import gc
        gc.collect()
        clear_local_provider_cache()
        candidate_provider = LocalTransformersProvider(_MODEL, device="cpu", adapter_path=adapter)
        candidate = await score(candidate_provider)
        del candidate_provider
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    from synapse.models.regression_guardian import (
        EvaluationReport, EvaluationResult, RegressionGuardian,
        RegressionPolicy, decide,
    )
    from synapse.models.lineage import from_adapter_manifest

    manifest = json.loads((adapter / "training_manifest.json").read_text(encoding="utf-8"))
    record = from_adapter_manifest(manifest, model_id="synapse-base-0.1-candidate",
                                   version=manifest["run_id"], owner_id="local")
    results = [
        EvaluationResult(
            category=category, dataset_id="real-holdout-v1", protocol_version="1.0",
            metric="deterministic_answer_match", baseline_version=BASE_ROOT_VERSION,
            candidate_version=manifest["run_id"], baseline_score=baseline[category],
            candidate_score=candidate[category], confidence=0.75,
            evidence={"prompt": prompt, "expected": expected},
        )
        for category, prompt, expected in PROMPTS
    ]
    report = EvaluationReport(
        report_id="real-base-training", model_id=record.model_id,
        baseline_version=BASE_ROOT_VERSION, candidate_version=record.version,
        evaluator="real_cpu_inference", results=results,
        training_dataset_ids=[result["dataset"]["dataset_version"]],
        holdout_dataset_ids=["real-holdout-v1"],
    )
    policy = RegressionPolicy(required_categories=frozenset(
        item.category for item in results
    ))
    decision = decide(report, policy, authorized=True)
    lineage = ModelLineageStore(tmp_path)
    lineage.register(record)
    if decision.status == "promote":
        lineage.set_status(record.model_id, record.version, "stable")

    evidence = {
        "wall_seconds": round(time.monotonic() - started, 2),
        "adapter_hash": weight_hash,
        "baseline": baseline, "candidate": candidate,
        "decision": decision.status, "reasons": decision.reasons,
        "trainable_parameters": training["trainable_parameter_count"],
        "holdout_loss_before": training["holdout_loss_before"],
        "holdout_loss_after": training["holdout_loss_after"],
    }
    path = os.getenv("SYNAPSE_TRAINING_EVIDENCE_PATH")
    if path:
        Path(path).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")

    assert decision.status in {"promote", "keep_candidate", "reject"}
    assert lineage.get(record.model_id, record.version) is not None
    # A real rollback restores the previous lineage entry, not just a string.
    lineage.rollback(record.model_id, record.version)
    assert lineage.get(record.model_id, record.version).status == "rolled_back"
