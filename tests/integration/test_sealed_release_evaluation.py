"""Opt-in sealed 24x20 independent release evaluation and v3 decision."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BASE = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"
_MERGED = _REPO / ".synapse" / "models" / "derived" / "Synapse-Base-v0.1-rc"

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _file_digest(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def test_sealed_release_evaluation(tmp_path):
    if os.getenv("SYNAPSE_SEALED_EVAL") != "1":
        pytest.skip("set SYNAPSE_SEALED_EVAL=1 to run the sealed 24x20 evaluation")
    if not (_BASE / "config.json").is_file() or not (_MERGED / "config.json").is_file():
        pytest.skip("checkpoints not available")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.models.release_qualification import (
        DurableReleaseEvaluation, ReleaseContract, ReleasePolicyV3,
        compare_paired, qualify_v3,
    )
    from synapse.models.sealed_holdout import (
        SAMPLES_PER_CATEGORY, build_sealed_suite, suite_manifest,
    )

    tasks = build_sealed_suite()
    manifest = suite_manifest(tasks)
    assert manifest["task_count"] == 480
    assert manifest["duplicates"] == 0 and manifest["answer_leakage"] == []
    contract = ReleaseContract(
        contract_id="p172-sealed-contract-v1", suite_version=manifest["suite_id"],
        suite_digest=manifest["digest"],
        baseline_model_hash=_file_digest(_BASE / "model.safetensors"),
        candidate_model_hash=_file_digest(_MERGED / "model.safetensors"),
        tokenizer_digest=_file_digest(_BASE / "tokenizer.json"),
        prompt_revision="sealed-prompts-v1",
        chat_template_digest=_file_digest(_BASE / "tokenizer_config.json"),
        decoding={"max_new_tokens": 24, "do_sample": False},
        scoring_revision="contains-v2",
        noninferiority_margin=0.15, critical_margin=0.15,
        required_samples_per_category=SAMPLES_PER_CATEGORY,
        min_discordant_pairs_for_power=20,
    )
    policy = ReleasePolicyV3()
    durable = DurableReleaseEvaluation(
        os.getenv("SYNAPSE_SEALED_EVAL_ROOT", tmp_path / "sealed-eval")
    )
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    started = time.monotonic()
    try:
        base = LocalTransformersProvider(_BASE, device="cpu")
        baseline = durable.run(
            run_id="p172-sealed-baseline", model_id="Qwen/Qwen2.5-0.5B-Instruct",
            tasks=tasks, generate=base._generate_sync,
            model_hash=contract.baseline_model_hash, contract=contract,
        )
        del base
        import gc
        gc.collect()
        clear_local_provider_cache()
        candidate_provider = LocalTransformersProvider(_MERGED, device="cpu")
        candidate = durable.run(
            run_id="p172-sealed-candidate", model_id="Synapse-Base-v0.1-rc",
            tasks=tasks, generate=candidate_provider._generate_sync,
            model_hash=contract.candidate_model_hash, contract=contract,
        )
        del candidate_provider
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    comparison = compare_paired(
        baseline=baseline, candidate=candidate,
        contract=contract, expected_tasks=tasks,
    )
    decision = qualify_v3(
        comparison=comparison, policy=policy,
        technical_ok=True, runtime_ok=True, authorized=True, suite_ok=True,
    )
    report = {
        "manifest": manifest,
        "contract": contract.to_dict(),
        "policy": policy.to_dict(),
        "coverage": comparison.coverage,
        "baseline_tasks": len(baseline.results),
        "candidate_tasks": len(candidate.results),
        "overall": {
            "baseline": comparison.overall_baseline,
            "candidate": comparison.overall_candidate,
            "delta": comparison.overall_delta,
        },
        "improvements": comparison.improvements,
        "regressions": comparison.regressions,
        "overall_upper_bound": decision.overall_upper_bound,
        "decision": decision.to_dict(),
        "wall_seconds": round(time.monotonic() - started, 2),
        "protocol_version": "1.0",
    }
    path = os.getenv("SYNAPSE_SEALED_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert comparison.coverage == 1.0
    assert len(baseline.results) == len(candidate.results) == 480
    assert decision.status in {
        "release_eligible", "evaluation_incomplete", "keep_candidate", "reject"
    }
