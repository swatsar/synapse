"""Torch-free unit tests for the read-only Evolution Engine diagnostic.

Contract under test (EXPERIMENTAL, diagnostic only): ``EvolutionWeights``,
``evolution_objective`` (bounded J = L_task + lambda_i * C_i),
``compare_candidates`` and ``architecture_search_report``. No candidate is
trained, accepted, activated, promoted or written: all fixtures are
deterministic in-memory manifests and an in-memory fake registry.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
import math
from pathlib import Path

import pytest

from synapse.neural_core import evolution
from synapse.neural_core.evolution import (
    PROTOCOL_VERSION,
    EvolutionWeights,
    architecture_search_report,
    compare_candidates,
    evolution_objective,
)

pytestmark = pytest.mark.unit

_COST_TERMS = {
    "compute": "compute_cost",
    "memory": "memory_cost",
    "regression": "regression_cost",
    "latency": "latency_cost",
}
_TERM_KEYS = {"task_loss", *_COST_TERMS.values()}
_OBJECTIVE_KEYS = {
    "version_id",
    "score",
    "terms",
    "weights",
    "normalization",
    "status",
    "evidence",
    "protocol_version",
}
_COMPARE_KEYS = {
    "candidates",
    "skipped",
    "count",
    "best_version_id",
    "weights",
    "note",
    "protocol_version",
}


def _manifest(
    version_id: str = "core_a",
    *,
    loss: float = 1.25,
    rope: bool = True,
    mtp_steps: int = 2,
    moe_shared_expert: bool = True,
    optimizer: str = "muonclip",
) -> dict:
    """Deterministic manifest shaped like an immutable core candidate."""
    return {
        "version_id": version_id,
        "protocol_version": "1.0",
        "created_at": "2026-12-25T01:00:00+00:00",
        "base_version": None,
        "status": "candidate",
        "activated": False,
        "promoted": False,
        "architecture": {
            "dim": 16,
            "layers": 2,
            "heads": 2,
            "max_seq_len": 64,
            "experts": 2,
            "expert_hidden": 24,
            "top_k": 1,
            "rope": rope,
            "kv_heads": 2,
            "kv_latent_dim": 0,
            "mtp_steps": mtp_steps,
            "qk_clip_tau": 100.0,
            "moe_shared_expert": moe_shared_expert,
            "moe_z_loss_weight": 0.01,
            "protocol_version": "1.0",
        },
        "train_config": {
            "steps": 4,
            "batch_size": 2,
            "learning_rate": 1e-3,
            "optimizer": optimizer,
        },
        "parameter_count": 500_000,
        "steps": 4,
        "step_history": [
            {"step": 1, "loss": 2.0, "elapsed_ms": 120.0},
            {"step": 2, "loss": 1.8, "elapsed_ms": 110.0},
            {"step": 3, "loss": 1.6, "elapsed_ms": 100.0},
            {"step": 4, "loss": 1.4, "elapsed_ms": 90.0},
        ],
        "validation_before": {"loss": 1.75, "examples": 4},
        "validation_after": {"loss": loss, "examples": 4},
        "validation_loss_improved": loss < 1.75,
        "optimizer": {"name": optimizer, "learning_rate": 1e-3},
        "objectives": {"multi_token_prediction": {"steps": mtp_steps}},
        "hardware": {"cpu_count": 4, "memory_bytes": 8_000_000_000},
        "note": "experimental own hybrid core candidate; not activated/served",
    }


class FakeRegistry:
    """In-memory CoreRegistry stand-in: records reads, forbids every write."""

    def __init__(self, manifests: list[dict], *, missing: tuple[str, ...] = ()) -> None:
        self._manifests = {item["version_id"]: copy.deepcopy(item) for item in manifests}
        self.versions = [
            {
                "version_id": version_id,
                "created_at": "2026-12-25T01:00:00+00:00",
                "status": "candidate",
                "activated": False,
                "promoted": False,
            }
            for version_id in [*self._manifests, *missing]
        ]
        self.calls: list[tuple] = []
        self.write_calls: list[tuple] = []
        self.returned: list[tuple] = []

    def list_versions(self) -> list[dict]:
        self.calls.append(("list_versions",))
        return copy.deepcopy(self.versions)

    def get_manifest(self, version_id: str) -> dict | None:
        self.calls.append(("get_manifest", version_id))
        manifest = copy.deepcopy(self._manifests.get(version_id))
        self.returned.append((version_id, manifest, copy.deepcopy(manifest)))
        return manifest

    def status(self) -> dict:
        self.calls.append(("status",))
        return {"versions_count": len(self.versions)}

    def record_version(self, manifest: dict) -> None:
        self.write_calls.append(("record_version", manifest))
        raise AssertionError("the Evolution Engine must never write to the registry")

    def activate(self, version_id: str) -> None:
        self.write_calls.append(("activate", version_id))
        raise AssertionError("the Evolution Engine must never activate a candidate")

    def promote(self, version_id: str) -> None:
        self.write_calls.append(("promote", version_id))
        raise AssertionError("the Evolution Engine must never promote a candidate")


def _snapshot(registry: FakeRegistry) -> tuple:
    return (
        copy.deepcopy(registry._manifests),
        copy.deepcopy(registry.versions),
        list(registry.calls),
    )


def _assert_read_only(registry: FakeRegistry, snapshot: tuple) -> None:
    manifests, versions, calls_before = snapshot
    assert registry._manifests == manifests
    assert registry.versions == versions
    assert registry.write_calls == []
    allowed = {"list_versions", "get_manifest", "status", "latest_version"}
    assert all(name in allowed for name, *_ in registry.calls[len(calls_before) :])
    for _, returned, pristine in registry.returned:
        assert returned == pristine, "handed-out manifest must not be mutated in place"


def _flatten(obj) -> list[tuple[str, object]]:
    """All (key, value) pairs in a nested dict/list document."""
    pairs: list[tuple[str, object]] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            pairs.append((str(key), value))
            pairs.extend(_flatten(value))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if isinstance(item, (dict, list, tuple)):
                pairs.extend(_flatten(item))
            else:
                pairs.append(("", item))
    return pairs


def _numeric_leaves(obj, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], float]]:
    """Numeric leaves with their key path plus sibling string tokens."""
    leaves: list[tuple[tuple[str, ...], float]] = []
    if isinstance(obj, dict):
        tokens = tuple(str(value) for value in obj.values() if isinstance(value, str))
        for key, value in obj.items():
            leaves.extend(_numeric_leaves(value, (*path, str(key), *tokens)))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            leaves.extend(_numeric_leaves(item, path))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        leaves.append((path, float(obj)))
    return leaves


def test_protocol_version_and_objective_result_contract():
    assert PROTOCOL_VERSION == "1.0"
    result = evolution_objective(_manifest())

    assert _OBJECTIVE_KEYS <= set(result)
    assert result["protocol_version"] == PROTOCOL_VERSION
    assert result["version_id"] == "core_a"
    assert result["status"] != "insufficient_data"
    assert isinstance(result["score"], (int, float)) and math.isfinite(result["score"])
    assert _TERM_KEYS <= set(result["terms"])
    assert result["normalization"]
    assert result["evidence"]
    assert all(result.get(key) is not True for key in ("activated", "promoted", "activation"))
    assert "AGI" not in json.dumps(result, ensure_ascii=False, default=str)


def test_evolution_weights_defaults_frozen_and_to_dict():
    weights = EvolutionWeights()
    assert dataclasses.is_dataclass(weights)
    assert (weights.compute, weights.memory, weights.regression, weights.latency) == (
        1.0,
        1.0,
        1.0,
        1.0,
    )
    assert weights.to_dict() == {
        "compute": 1.0,
        "memory": 1.0,
        "regression": 1.0,
        "latency": 1.0,
    }
    custom = EvolutionWeights(compute=0.25, memory=0.5, regression=0.75, latency=2.0)
    assert custom.to_dict() == {
        "compute": 0.25,
        "memory": 0.5,
        "regression": 0.75,
        "latency": 2.0,
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        weights.compute = 2.0


def test_evolution_weights_reject_negative_nan_inf_bool_and_non_numbers():
    bad_values = (-0.1, float("nan"), float("inf"), -float("inf"), True, False, None, "1.0")
    for field in _COST_TERMS:
        for bad in bad_values:
            with pytest.raises((ValueError, TypeError)):
                EvolutionWeights(**{field: bad})


def test_exact_score_formula_with_defaults_custom_and_zero_weights():
    manifest = _manifest(loss=1.25)
    first = evolution_objective(manifest)
    terms = first["terms"]
    assert terms["task_loss"] == pytest.approx(1.25)
    assert first["score"] == pytest.approx(
        terms["task_loss"] + sum(terms[key] for key in _COST_TERMS.values())
    )
    for key, value in EvolutionWeights().to_dict().items():
        assert first["weights"][key] == pytest.approx(value)
    assert evolution_objective(manifest) == first, "diagnostic must be deterministic"

    zeros = EvolutionWeights(compute=0.0, memory=0.0, regression=0.0, latency=0.0)
    zero_result = evolution_objective(manifest, weights=zeros)
    assert zero_result["score"] == pytest.approx(terms["task_loss"])
    assert zero_result["terms"] == terms
    for key, value in zeros.to_dict().items():
        assert zero_result["weights"][key] == pytest.approx(value)

    custom = EvolutionWeights(compute=2.5, memory=0.0, regression=3.0, latency=0.75)
    custom_result = evolution_objective(manifest, weights=custom)
    assert custom_result["score"] == pytest.approx(
        terms["task_loss"]
        + 2.5 * terms["compute_cost"]
        + 3.0 * terms["regression_cost"]
        + 0.75 * terms["latency_cost"]
    )
    for key, value in custom.to_dict().items():
        assert custom_result["weights"][key] == pytest.approx(value)


def test_cost_terms_are_finite_bounded_in_zero_one_except_task_loss():
    for loss in (0.0, 0.25, 1.25, 12.5):
        result = evolution_objective(_manifest(loss=loss))
        terms = result["terms"]
        assert terms["task_loss"] == pytest.approx(loss)
        for key in _COST_TERMS.values():
            value = terms[key]
            assert isinstance(value, (int, float)) and not isinstance(value, bool)
            assert math.isfinite(value)
            assert 0.0 <= value <= 1.0, key
        assert result["score"] >= terms["task_loss"]


def test_increasing_a_lambda_has_an_exact_monotonic_effect():
    manifest = _manifest(loss=2.5)  # regressed candidate: exercises cost proxies
    base_weights = EvolutionWeights(compute=0.5, memory=0.5, regression=0.5, latency=0.5)
    base = evolution_objective(manifest, weights=base_weights)
    terms = base["terms"]
    assert any(
        terms[key] > 0 for key in _COST_TERMS.values()
    ), "the deterministic fixture must exercise at least one bounded cost term"
    delta = 0.75
    for field, term_key in _COST_TERMS.items():
        bumped = dataclasses.replace(base_weights, **{field: getattr(base_weights, field) + delta})
        higher = evolution_objective(manifest, weights=bumped)
        assert higher["terms"] == terms
        assert higher["score"] - base["score"] == pytest.approx(delta * terms[term_key])
        assert higher["score"] >= base["score"]
        if terms[term_key] > 0:
            assert higher["score"] > base["score"]
        lowered = dataclasses.replace(base_weights, **{field: 0.0})
        assert evolution_objective(manifest, weights=lowered)["score"] <= base["score"]


def test_insufficient_data_for_missing_nan_inf_and_none_validation_loss():
    def drop_after(manifest):
        manifest.pop("validation_after")

    def drop_loss(manifest):
        manifest["validation_after"].pop("loss")

    def none_after(manifest):
        manifest["validation_after"] = None

    def set_loss(value):
        def apply(manifest):
            manifest["validation_after"]["loss"] = value

        return apply

    cases = [
        ("missing validation_after", drop_after),
        ("missing loss", drop_loss),
        ("none validation_after", none_after),
        ("nan loss", set_loss(float("nan"))),
        ("inf loss", set_loss(float("inf"))),
        ("none loss", set_loss(None)),
        ("string loss", set_loss("not-a-loss")),
    ]
    for label, mutate in cases:
        manifest = _manifest()
        mutate(manifest)
        result = evolution_objective(manifest, weights=EvolutionWeights(compute=3.0))
        assert result["status"] == "insufficient_data", label
        assert result["score"] is None, label
        assert result["version_id"] == "core_a"
        assert result["protocol_version"] == PROTOCOL_VERSION
        assert _TERM_KEYS <= set(result["terms"]), label
        task_loss = result["terms"]["task_loss"]
        assert task_loss is None or (
            isinstance(task_loss, float) and not math.isfinite(task_loss)
        ), label


def test_evidence_reports_no_activation_and_architecture_flags():
    result = evolution_objective(_manifest())
    pairs = _flatten(result["evidence"])
    assert any(key == "activated" and value is False for key, value in pairs)
    assert any(key == "promoted" and value is False for key, value in pairs)
    evidence_text = json.dumps(result["evidence"], ensure_ascii=False, default=str)
    for flag in ("rope", "mtp_steps", "moe_shared_expert", "kv_heads"):
        assert flag in evidence_text, flag
    assert not any(
        key in {"activated", "promoted", "activation"} and value is True
        for key, value in _flatten(result)
    )


def test_objective_does_not_mutate_the_manifest():
    manifest = _manifest()
    pristine = copy.deepcopy(manifest)
    evolution_objective(manifest)
    evolution_objective(manifest, weights=EvolutionWeights(latency=7.0))
    assert manifest == pristine


def test_compare_candidates_ranking_tie_break_skipping_and_best_version_id():
    manifests = [
        _manifest("core_c", loss=3.0),
        _manifest("core_a", loss=0.5),
        _manifest("core_b", loss=0.5),
        _manifest("core_d", loss=1.25),
        _manifest("core_bad_nan", loss=float("nan")),
    ]
    bad_missing = _manifest("core_bad_missing")
    bad_missing.pop("validation_after")
    manifests.append(bad_missing)
    registry = FakeRegistry(manifests, missing=("core_no_manifest",))
    snapshot = _snapshot(registry)

    report = compare_candidates(registry)
    assert _COMPARE_KEYS <= set(report)
    assert report["protocol_version"] == PROTOCOL_VERSION
    assert isinstance(report["note"], str) and report["note"]
    for key, value in EvolutionWeights().to_dict().items():
        assert report["weights"][key] == pytest.approx(value)

    candidates = report["candidates"]
    ids = [item["version_id"] for item in candidates]
    assert set(ids) == {"core_a", "core_b", "core_c", "core_d"}
    assert len(ids) == len(set(ids))
    pairs = [(item["score"], item["version_id"]) for item in candidates]
    assert pairs == sorted(pairs), "candidates must be sorted by (score, version_id)"
    assert len({item["score"] for item in candidates}) < len(
        candidates
    ), "fixture must exercise the version_id tie-break"
    assert ids.index("core_a") < ids.index("core_b")
    assert report["best_version_id"] == pairs[0][1]
    assert report["count"] == len(candidates)

    expected_scores = {
        item["version_id"]: evolution_objective(item)["score"]
        for item in manifests
        if item["version_id"] in ids
    }
    for item in candidates:
        assert item["score"] == pytest.approx(expected_scores[item["version_id"]])

    skipped = report["skipped"]
    assert skipped
    skipped_text = json.dumps(skipped, ensure_ascii=False, default=str)
    for version_id in ("core_bad_nan", "core_bad_missing", "core_no_manifest"):
        assert version_id in skipped_text
    assert "reason" in skipped_text, "skips must carry an honest explanation"
    _assert_read_only(registry, snapshot)


def test_compare_candidates_honours_custom_weights_and_limit():
    manifests = [
        _manifest("core_a", loss=0.5),
        _manifest("core_b", loss=1.25),
        _manifest("core_c", loss=2.0),
    ]
    registry = FakeRegistry(manifests)
    snapshot = _snapshot(registry)
    weights = EvolutionWeights(compute=2.0, memory=0.0, regression=3.0, latency=0.5)

    report = compare_candidates(registry, weights=weights, limit=2)
    assert len(report["candidates"]) <= 2
    for key, value in weights.to_dict().items():
        assert report["weights"][key] == pytest.approx(value)
    for item in report["candidates"]:
        expected = evolution_objective(registry._manifests[item["version_id"]], weights=weights)[
            "score"
        ]
        assert item["score"] == pytest.approx(expected)
    assert report["best_version_id"] == report["candidates"][0]["version_id"]
    _assert_read_only(registry, snapshot)


def test_architecture_search_report_counts_flags_optimizers_and_mtp_steps():
    manifests = [
        _manifest("core_a", rope=True, mtp_steps=0, moe_shared_expert=False, optimizer="adamw"),
        _manifest("core_b", rope=True, mtp_steps=2, moe_shared_expert=True, optimizer="muonclip"),
        _manifest("core_c", rope=False, mtp_steps=2, moe_shared_expert=True, optimizer="adamw"),
    ]
    registry = FakeRegistry(manifests)
    snapshot = _snapshot(registry)

    report = architecture_search_report(registry)
    text = json.dumps(report, ensure_ascii=False, default=str)
    for token in ("rope", "mtp_steps", "moe_shared_expert", "adamw", "muonclip"):
        assert token in text, token
    leaves = _numeric_leaves(report)
    assert any("rope" in path and value == 2 for path, value in leaves)
    assert any("mtp_steps" in path and value == 2 for path, value in leaves)
    assert any("moe_shared_expert" in path and value == 2 for path, value in leaves)
    assert any("mtp_steps" in path for path, _ in leaves)
    flat_values = [value for _, value in _flatten(report)]
    assert "adamw" in flat_values and "muonclip" in flat_values
    assert any(
        isinstance(value, list) and 0 in value and 2 in value for value in flat_values
    ), "distinct mtp_steps values must be summarized"
    _assert_read_only(registry, snapshot)


def test_architecture_search_report_is_honest_about_no_search_and_no_activation():
    registry = FakeRegistry([_manifest("core_a"), _manifest("core_b", optimizer="adamw")])
    snapshot = _snapshot(registry)

    report = architecture_search_report(registry)
    assert report["architecture_search"] == "not implemented"
    assert report["activation"] is False
    assert report.get("protocol_version", PROTOCOL_VERSION) == PROTOCOL_VERSION
    assert "not implemented" in json.dumps(report, ensure_ascii=False, default=str).lower()
    assert not any(
        key in {"activated", "promoted", "activation"} and value is True
        for key, value in _flatten(report)
    )
    _assert_read_only(registry, snapshot)


def test_evolution_module_is_stdlib_only_and_has_no_write_operations():
    source = Path(evolution.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    third_party = {
        "torch",
        "numpy",
        "scipy",
        "pandas",
        "sqlalchemy",
        "pydantic",
        "httpx",
        "requests",
        "yaml",
        "litellm",
        "transformers",
        "peft",
    }
    assert not imports & third_party

    forbidden = {
        "write_text",
        "write_bytes",
        "mkdir",
        "unlink",
        "rmtree",
        "dump",
        "record_version",
        "activate",
        "promote",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            assert func.attr not in forbidden
        elif isinstance(func, ast.Name) and func.id == "open":
            modes = [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            assert not any(any(letter in mode for letter in "wax+") for mode in modes)


def test_diagnostics_create_no_files(tmp_path):
    before = sorted(item.name for item in tmp_path.iterdir())
    manifests = [_manifest("core_a"), _manifest("core_b")]
    registry = FakeRegistry(manifests)
    evolution_objective(manifests[0])
    compare_candidates(registry)
    architecture_search_report(registry)
    assert sorted(item.name for item in tmp_path.iterdir()) == before
