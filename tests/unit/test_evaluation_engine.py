"""Tests for the Phase 10 mode-separated Evaluation Engine (stdlib only)."""

from __future__ import annotations

import copy
import json

import pytest

from synapse.evaluation.engine import (
    EVALUATION_MODES,
    MODE_CORE_ONLY,
    MODE_CORE_PLUS_TOOLS,
    MODE_FULL_SYSTEM,
    REGISTRY_VERSION,
    EvaluationEngine,
    EvaluationEngineError,
    build_benchmark_registry,
    forbid_mode_merge,
    registry_sha256,
    validate_registry,
)

pytestmark = pytest.mark.unit

_NEURAL = {
    "copy",
    "reverse",
    "selective_copy",
    "associative_recall",
    "mqar",
    "induction_tasks",
    "dyck",
    "parity",
    "modular_arithmetic",
    "tinystories",
    "babylm",
    "wikitext",
    "blimp",
}
_WORLD = {
    "arc_agi",
    "swe_bench",
    "terminal_bench",
    "livecodebench",
    "livebench",
    "metr_time_horizons",
    "hle",
    "frontiermath",
    "gpqa_diamond",
    "mmlu_pro",
    "gaia",
    "bfcl",
    "longmemeval",
    "memoryagentbench",
    "webarena",
    "mmmu_pro",
    "mlperf",
}


def _verified_registry() -> dict:
    registry = build_benchmark_registry()
    entry = next(row for row in registry["benchmarks"] if row["benchmark_id"] == "copy")
    entry.update(
        {
            "official_version": "test-fixture-1.0",
            "license": "test-fixture-license",
            "dataset_availability": "available",
            "methodology_verified": True,
            "official_verification": "verified",
            "integration_status": "integrated",
            "status": "ready",
        }
    )
    return registry


def test_default_registry_is_versioned_and_all_n_a():
    registry = build_benchmark_registry()
    assert registry["registry_version"] == REGISTRY_VERSION
    assert registry["benchmark_count"] == len(registry["benchmarks"]) == 30
    ids = {entry["benchmark_id"] for entry in registry["benchmarks"]}
    assert ids == _NEURAL | _WORLD
    assert len(ids) == 30
    for entry in registry["benchmarks"]:
        assert entry["status"] == "N/A"
        assert entry["integration_status"] == "not_integrated"
        assert entry["official_verification"] == "not_performed"
        assert entry["official_version"] is None
        assert entry["license"] is None
        assert entry["dataset_availability"] == "unverified"
        assert entry["methodology_verified"] is False
        assert list(entry["eligible_modes"]) == list(EVALUATION_MODES)
    validate_registry(registry)
    checksum = registry_sha256(registry)
    assert len(checksum) == 64
    assert checksum == registry_sha256(build_benchmark_registry())
    assert json.loads(json.dumps(registry, allow_nan=False)) == registry


def test_validate_registry_rejects_unversioned_or_dishonest_entries():
    registry = build_benchmark_registry()
    broken = copy.deepcopy(registry)
    broken["registry_version"] = ""
    with pytest.raises(EvaluationEngineError):
        validate_registry(broken)

    broken = copy.deepcopy(registry)
    broken["benchmarks"].append(copy.deepcopy(broken["benchmarks"][0]))
    with pytest.raises(EvaluationEngineError, match="duplicate benchmark_id"):
        validate_registry(broken)

    broken = copy.deepcopy(registry)
    broken["benchmarks"][0]["status"] = "ready"
    with pytest.raises(EvaluationEngineError):
        validate_registry(broken)

    broken = copy.deepcopy(registry)
    broken["benchmarks"][0].update(
        {
            "status": "ready",
            "integration_status": "integrated",
            "official_version": "1.0",
            "license": "MIT",
            "dataset_availability": "available",
            "methodology_verified": True,
            "official_verification": "verified",
        }
    )
    validated = validate_registry(broken)
    assert validated["benchmarks"][0]["status"] == "ready"

    broken = copy.deepcopy(registry)
    broken["benchmarks"][0]["official_version"] = "1.0"
    with pytest.raises(EvaluationEngineError):
        validate_registry(broken)


def test_report_separates_three_modes_and_forbids_single_own_core_metric():
    engine = EvaluationEngine()
    report = engine.report()
    assert list(report["modes"]) == list(EVALUATION_MODES)
    assert report["modes_are_independent"] is True
    assert report["cross_mode_aggregation"] == "forbidden"
    assert report["merged_own_core_intelligence_metric"] == "not_defined_by_design"
    assert report["registry_version"] == REGISTRY_VERSION
    assert report["registry_benchmark_count"] == 30
    assert report["integrated_benchmark_count"] == 0
    for mode, bucket in report["modes"].items():
        assert bucket["result_count"] == 0
        assert bucket["results"] == []
        assert bucket["attributed_to_own_core"] is (mode == MODE_CORE_ONLY)
    assert report["modes"][MODE_CORE_ONLY]["label"] == "Synapse Core Only"
    assert report["modes"][MODE_CORE_PLUS_TOOLS]["attributed_to_own_core"] is False
    assert report["modes"][MODE_FULL_SYSTEM]["attributed_to_own_core"] is False
    assert "overall" not in report and "own_core_intelligence" not in report
    json.dumps(report, allow_nan=False)
    with pytest.raises(EvaluationEngineError, match="forbidden"):
        engine.merge_modes_into_own_core_metric()
    with pytest.raises(EvaluationEngineError, match="forbidden"):
        forbid_mode_merge()


def test_unverified_default_benchmarks_cannot_record_results():
    engine = EvaluationEngine()
    for benchmark_id in ("copy", "arc_agi", "mlperf"):
        with pytest.raises(EvaluationEngineError, match="not_integrated"):
            engine.record_result(
                benchmark_id=benchmark_id,
                mode=MODE_CORE_ONLY,
                metrics={"accuracy": 0.5},
            )
    assert all(bucket == [] for bucket in engine._results.values())


def test_record_result_is_mode_isolated_and_attributed():
    engine = EvaluationEngine(_verified_registry())
    recorded = engine.record_result(
        benchmark_id="copy",
        mode=MODE_CORE_ONLY,
        metrics={"accuracy": 0.25, "convergence_steps": 100},
        sample_size=1000,
        provenance={"candidate_version": "v-test", "checkpoint_sha256": "abc"},
    )
    assert recorded["attributed_to_own_core"] is True
    assert recorded["mode"] == MODE_CORE_ONLY
    assert recorded["metrics"] == {"accuracy": 0.25, "convergence_steps": 100.0}

    engine.record_result(
        benchmark_id="copy",
        mode=MODE_FULL_SYSTEM,
        metrics={"accuracy": 0.75},
        sample_size=1000,
    )
    report = engine.report()
    assert report["modes"][MODE_CORE_ONLY]["result_count"] == 1
    assert report["modes"][MODE_CORE_PLUS_TOOLS]["result_count"] == 0
    assert report["modes"][MODE_FULL_SYSTEM]["result_count"] == 1
    assert report["modes"][MODE_CORE_ONLY]["results"][0]["attributed_to_own_core"] is True
    assert report["modes"][MODE_FULL_SYSTEM]["results"][0]["attributed_to_own_core"] is False
    core_summary = engine.mode_summary(MODE_CORE_ONLY)
    system_summary = engine.mode_summary(MODE_FULL_SYSTEM)
    assert core_summary["result_count"] == 1
    assert core_summary["benchmarks"]["copy"]["mean_metrics"]["accuracy"] == 0.25
    assert system_summary["benchmarks"]["copy"]["mean_metrics"]["accuracy"] == 0.75
    assert system_summary["attributed_to_own_core"] is False
    assert core_summary["benchmarks"]["copy"]["mean_metrics"] != (
        system_summary["benchmarks"]["copy"]["mean_metrics"]
    )
    json.dumps(report, allow_nan=False)


def test_record_result_rejects_merged_modes_bad_metrics_and_ineligible_modes():
    engine = EvaluationEngine(_verified_registry())
    for bad_mode in ("all", "combined", "core_plus_full", [MODE_CORE_ONLY, MODE_FULL_SYSTEM]):
        with pytest.raises(EvaluationEngineError):
            engine.record_result(benchmark_id="copy", mode=bad_mode, metrics={"accuracy": 0.5})
    with pytest.raises(EvaluationEngineError, match="non-empty mapping"):
        engine.record_result(benchmark_id="copy", mode=MODE_CORE_ONLY, metrics={})
    with pytest.raises(EvaluationEngineError, match="finite"):
        engine.record_result(
            benchmark_id="copy", mode=MODE_CORE_ONLY, metrics={"accuracy": float("nan")}
        )
    with pytest.raises(EvaluationEngineError, match="finite"):
        engine.record_result(benchmark_id="copy", mode=MODE_CORE_ONLY, metrics={"accuracy": True})
    with pytest.raises(EvaluationEngineError, match="sample_size"):
        engine.record_result(
            benchmark_id="copy",
            mode=MODE_CORE_ONLY,
            metrics={"accuracy": 0.5},
            sample_size=0,
        )
    with pytest.raises(EvaluationEngineError, match="JSON-safe"):
        engine.record_result(
            benchmark_id="copy",
            mode=MODE_CORE_ONLY,
            metrics={"accuracy": 0.5},
            provenance={"bad": float("inf")},
        )
    with pytest.raises(EvaluationEngineError, match="unknown benchmark_id"):
        engine.record_result(benchmark_id="missing", mode=MODE_CORE_ONLY, metrics={"accuracy": 0.5})
    with pytest.raises(EvaluationEngineError):
        engine.mode_summary("all")

    restricted = _verified_registry()
    restricted["benchmarks"][0]["eligible_modes"] = [MODE_CORE_ONLY]
    restricted_engine = EvaluationEngine(restricted)
    with pytest.raises(EvaluationEngineError, match="not eligible"):
        restricted_engine.record_result(
            benchmark_id="copy",
            mode=MODE_FULL_SYSTEM,
            metrics={"accuracy": 0.5},
        )
    assert restricted_engine.report()["modes"][MODE_FULL_SYSTEM]["result_count"] == 0
