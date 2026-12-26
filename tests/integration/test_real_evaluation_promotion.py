"""REAL evaluation/promotion experiment on the local CPU checkpoint.

Opt-in (``SYNAPSE_REAL_MODEL_EVAL=1``) because it loads a ~1 GB checkpoint three
times. It performs no training: it uses the already-promoted real LoRA adapter
as the passing candidate and an adversarially scaled copy as the degraded one.
The Guardian must promote the former and reject the latter.
"""
from __future__ import annotations

import gc
import json
import os
import shutil
from pathlib import Path

import pytest

from synapse.models.evaluation import LocalModelEvaluator, build_evaluation_report
from synapse.models.lineage import BASE_ROOT_VERSION, from_adapter_manifest
from synapse.models.regression_guardian import RegressionGuardian

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = _REPO_ROOT / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"
_ADAPTERS = _REPO_ROOT / ".synapse" / "adapters"
_SCALE = 30.0


def _real_adapter():
    for adapter in sorted(_ADAPTERS.iterdir()):
        manifest_path = adapter / "training_manifest.json"
        if not manifest_path.is_file():
            continue
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if payload.get("promotion_status") == "promoted" and (adapter / "adapter_model.safetensors").is_file():
            payload["adapter_path"] = str(adapter)
            return adapter, payload
    return None, None


def _make_degraded_adapter(source: Path, target: Path) -> dict:
    """Scale LoRA B matrices; this is a real weight change that breaks behaviour."""
    from safetensors.torch import load_file, save_file

    target.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if item.is_file() and item.name != "adapter_model.safetensors":
            shutil.copy2(item, target / item.name)
    tensors = load_file(str(source / "adapter_model.safetensors"))
    mutated = {
        name: (tensor * _SCALE if "lora_B" in name else tensor.clone())
        for name, tensor in tensors.items()
    }
    save_file(mutated, str(target / "adapter_model.safetensors"))
    return {"scaled_tensors": sum(1 for name in tensors if "lora_B" in name), "scale": _SCALE}


@pytest.mark.asyncio
async def test_real_promotion_and_rejection(tmp_path, monkeypatch):
    if os.getenv("SYNAPSE_REAL_MODEL_EVAL") != "1":
        pytest.skip("set SYNAPSE_REAL_MODEL_EVAL=1 to run the real evaluation experiment")
    if not (_MODEL / "config.json").is_file() or not (_MODEL / "model.safetensors").is_file():
        pytest.skip("real local checkpoint is not available")
    adapter_dir, manifest = _real_adapter()
    if adapter_dir is None:
        pytest.skip("no real promoted adapter is available")

    pytest.importorskip("torch")
    pytest.importorskip("transformers")
    pytest.importorskip("safetensors")
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    # Explicit adapter_path wins; this only disables automatic discovery.
    monkeypatch.setenv("SYNAPSE_DISABLE_ADAPTERS", "1")

    async def measure(adapter_path):
        provider = LocalTransformersProvider(
            _MODEL, device="cpu", adapter_path=str(adapter_path) if adapter_path else None
        )
        try:
            return await LocalModelEvaluator(provider.generate).run()
        finally:
            del provider
            gc.collect()
            clear_local_provider_cache()

    baseline = await measure(None)
    passing = await measure(adapter_dir)

    degraded_dir = tmp_path / "degraded_adapter"
    mutation = _make_degraded_adapter(adapter_dir, degraded_dir)
    degraded = await measure(degraded_dir)

    passing_version = str(manifest["run_id"])
    degraded_version = "adversarial-lora-b-30x"

    passing_manifest = dict(manifest)
    degraded_manifest = dict(manifest)
    degraded_manifest["run_id"] = degraded_version
    degraded_manifest["adapter_path"] = str(degraded_dir)

    passing_record = from_adapter_manifest(
        passing_manifest, model_id="real-passing-adapter", version=passing_version,
        owner_id="owner-1", tenant_id="local",
    )
    degraded_record = from_adapter_manifest(
        degraded_manifest, model_id="real-degraded-adapter", version=degraded_version,
        owner_id="owner-1", tenant_id="local",
    )

    guardian = RegressionGuardian(tmp_path)
    guardian.lineage.register(passing_record)
    guardian.lineage.register(degraded_record)

    passing_report = build_evaluation_report(
        report_id="real-passing", model_id="real-passing-adapter",
        baseline_version=BASE_ROOT_VERSION, candidate_version=passing_version,
        baseline=baseline, candidate=passing,
        training_dataset_ids=[str(manifest["snapshot_id"])],
        evaluator="real_local_transformers_cpu",
    )
    degraded_report = build_evaluation_report(
        report_id="real-degraded", model_id="real-degraded-adapter",
        baseline_version=BASE_ROOT_VERSION, candidate_version=degraded_version,
        baseline=baseline, candidate=degraded,
        training_dataset_ids=["synthetic-adversarial-mutation"],
        evaluator="real_local_transformers_cpu",
    )

    passing_decision = guardian.guard_promotion(passing_report, authorized=True)
    degraded_decision = guardian.guard_promotion(degraded_report, authorized=True)

    assert passing_decision.status == "promote", passing_decision.reasons
    assert degraded_decision.status == "reject", degraded_decision.reasons
    assert guardian.lineage.get("real-passing-adapter", passing_version).status == "stable"
    assert guardian.lineage.get("real-degraded-adapter", degraded_version).status == "candidate"

    evidence_path = os.getenv("SYNAPSE_EVAL_EVIDENCE_PATH")
    if evidence_path:
        output = {
            "protocol_version": "1.0",
            "base_model": str(_MODEL),
            "passing_adapter": str(adapter_dir),
            "degraded_adapter": str(degraded_dir),
            "mutation": mutation,
            "scores": {
                category: {
                    "baseline": baseline[category].score,
                    "passing": passing[category].score,
                    "degraded": degraded[category].score,
                }
                for category in sorted(baseline)
            },
            "decisions": {
                "passing": passing_decision.model_dump(),
                "degraded": degraded_decision.model_dump(),
            },
        }
        Path(evidence_path).write_text(
            json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8"
        )
