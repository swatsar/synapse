"""Opt-in FULL 24x8 real inference and paired release qualification."""
from __future__ import annotations

import hashlib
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
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def test_full_release_evaluation(tmp_path):
    if os.getenv("SYNAPSE_RELEASE_FULL") != "1":
        pytest.skip("set SYNAPSE_RELEASE_FULL=1 to run the full 24x8 evaluation")
    if not (_BASE / "config.json").is_file() or not (_MERGED / "config.json").is_file():
        pytest.skip("baseline or merged checkpoint not available")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.models.release_evaluation import (
        build_release_suite, suite_digest,
    )
    from synapse.models.release_qualification import (
        DurableReleaseEvaluation, ReleaseContract, compare_paired, qualify,
    )

    tasks = build_release_suite(8)
    assert len(tasks) == 192
    contract = ReleaseContract(
        contract_id="p17-full-contract-v1",
        suite_version="release-suite-v1", suite_digest=suite_digest(tasks),
        baseline_model_hash=_file_digest(_BASE / "model.safetensors"),
        candidate_model_hash=_file_digest(_MERGED / "model.safetensors"),
        tokenizer_digest=_file_digest(_BASE / "tokenizer.json"),
        prompt_revision="release-prompts-v1",
        chat_template_digest=hashlib.sha256(
            (_BASE / "tokenizer_config.json").read_bytes()
        ).hexdigest(),
        decoding={"max_new_tokens": 24, "do_sample": False},
        scoring_revision="contains-v1",
        noninferiority_margin=0.15, critical_margin=0.05,
        required_samples_per_category=8,
        min_discordant_pairs_for_power=20,
    )
    durable = DurableReleaseEvaluation(
        os.getenv("SYNAPSE_RELEASE_EVAL_ROOT", tmp_path / "durable-eval")
    )
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    started = time.monotonic()
    try:
        base_provider = LocalTransformersProvider(_BASE, device="cpu")
        baseline = durable.run(
            run_id="p17-baseline", model_id="Qwen/Qwen2.5-0.5B-Instruct",
            tasks=tasks, generate=base_provider._generate_sync,
            model_hash=contract.baseline_model_hash, contract=contract,
        )
        del base_provider
        import gc
        gc.collect()
        clear_local_provider_cache()
        candidate_provider = LocalTransformersProvider(_MERGED, device="cpu")
        candidate = durable.run(
            run_id="p17-candidate", model_id="Synapse-Base-v0.1-rc",
            tasks=tasks, generate=candidate_provider._generate_sync,
            model_hash=contract.candidate_model_hash, contract=contract,
        )
        del candidate_provider
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    comparison = compare_paired(
        baseline=baseline, candidate=candidate, contract=contract
    )
    decision = qualify(
        comparison=comparison, contract=contract,
        technical_ok=True, runtime_ok=True, authorized=True,
    )
    report = {
        "contract": contract.to_dict(),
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
        "sufficient_power": comparison.sufficient_power,
        "decision": decision.to_dict(),
        "wall_seconds": round(time.monotonic() - started, 2),
        "protocol_version": "1.0",
    }
    path = os.getenv("SYNAPSE_FULL_EVAL_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert comparison.coverage == 1.0
    assert len(baseline.results) == len(candidate.results) == 192
    assert comparison.overall_delta is not None
    assert decision.status in {
        "evaluation_incomplete", "keep_candidate", "reject", "release_eligible"
    }
