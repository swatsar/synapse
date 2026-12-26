"""Opt-in real P1.7 chain: training evidence, merge, qualification, rollback."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_real_release_qualification(tmp_path):
    if os.getenv("SYNAPSE_REAL_RELEASE") != "1":
        pytest.skip("set SYNAPSE_REAL_RELEASE=1 to run real release qualification")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("real checkpoint unavailable")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.models.model_merge import (
        DERIVED_ID, merge_lora_adapter, reload_and_check,
    )
    from synapse.models.release_evaluation import (
        build_release_suite, qualify_release, run_release_evaluation,
    )
    from synapse.models.stable_runtime import StableRuntimeManager
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    samples = [
        CuratedSample("Повтори: Synapse", "Synapse", "identity", "first_party", "explicit_first_party", "train"),
        CuratedSample("2 + 2 = ?", "4", "math", "first_party", "explicit_first_party", "train"),
        CuratedSample("Ответь только: да", "да", "instruction", "first_party", "explicit_first_party", "replay"),
        CuratedSample("Столица России?", "Москва", "fact", "first_party", "explicit_first_party", "holdout"),
    ]
    training = run_local_lora_training(
        base_model=_MODEL, workspace_root=tmp_path, samples=samples,
        steps=1, max_length=64, require_gpu=False,
    )
    assert training["success"], json.dumps(training, ensure_ascii=False)[:800]
    adapter = Path(training["adapter_path"])

    merge = merge_lora_adapter(
        base_path=_MODEL, adapter_path=adapter, output_root=tmp_path / "derived"
    )
    assert merge.status == "completed", merge.error
    assert merge.changed_tensors > 0
    merged = Path(merge.output_path)
    health = reload_and_check(merged)
    assert health["success"], health

    tasks = build_release_suite(1)  # deliberately thin: must block release
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        base_provider = LocalTransformersProvider(_MODEL, device="cpu")
        def base_generate(prompt, max_new_tokens=24):
            return base_provider._generate_sync(prompt, max_new_tokens=max_new_tokens)
        baseline = run_release_evaluation(
            run_id="baseline", model_id="Qwen/Qwen2.5-0.5B-Instruct",
            tasks=tasks, generate=base_generate,
        )
        del base_provider
        import gc
        gc.collect()
        clear_local_provider_cache()

        merged_provider = LocalTransformersProvider(merged, device="cpu")
        def merged_generate(prompt, max_new_tokens=24):
            return merged_provider._generate_sync(prompt, max_new_tokens=max_new_tokens)
        candidate = run_release_evaluation(
            run_id="candidate", model_id=DERIVED_ID,
            tasks=tasks, generate=merged_generate,
        )
        del merged_provider
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    decision = qualify_release(baseline=baseline, candidate=candidate)
    assert decision.status == "evaluation_incomplete", decision.to_dict()

    manager = StableRuntimeManager(tmp_path)
    # Initial fallback is the verified adopted upstream checkpoint, explicitly
    # not labelled as a previous own Synapse stable release.
    manager.activate(
        model_id="adopted-upstream-fallback", path=_MODEL, revision="upstream-root",
        artifact_hash="upstream", authorized=True,
    )
    manager.activate(
        model_id=DERIVED_ID, path=merged, revision=merge.merged_hash[:12],
        artifact_hash=merge.merged_hash, authorized=True,
    )
    assert manager.active()["model_id"] == DERIVED_ID
    restored = manager.rollback()
    assert restored["model_id"] != DERIVED_ID
    assert reload_and_check(restored["path"])["success"]

    evidence = {
        "adapter_path": str(adapter),
        "merged_path": str(merged),
        "merged_hash": merge.merged_hash,
        "changed_tensors": merge.changed_tensors,
        "reload_health": health,
        "decision": decision.to_dict(),
        "runtime_active_after_rollback": restored["model_id"],
        "protocol_version": "1.0",
    }
    path = os.getenv("SYNAPSE_RELEASE_EVIDENCE_PATH")
    if path:
        Path(path).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
