"""Unit tests for the replay-vs-modular ablation wiring (not learning proof)."""

from __future__ import annotations

import pytest

from pathlib import Path

from synapse.development import (
    ReplayAblationConfig,
    build_replay_session,
    divisibility_cases,
    run_replay_ablation,
)

pytestmark = pytest.mark.unit


def _kind(adapter_path):
    if adapter_path is None:
        return "base"
    name = Path(str(adapter_path)).name
    if name.startswith("adapter-"):
        return name
    if "no_replay" in name:
        return "no_replay"
    if name.startswith("candidate-"):
        return "replay"
    return "base"


def _rows(cases, accuracy):
    hits = round(accuracy * len(cases))
    return {
        "n": len(cases),
        "accuracy": round(hits / len(cases), 4),
        "rows": [
            {
                "case_id": case["case_id"],
                "reference": bool(case["correct"]),
                "predicted": index < hits,
                "valid": True,
                "correct": index < hits,
            }
            for index, case in enumerate(cases)
        ],
    }


def _evaluator(accuracies):
    def evaluate(cases, *, base_model, adapter_path):
        return _rows(cases, accuracies[_kind(adapter_path)])

    return evaluate


def test_replay_session_contains_both_capabilities():
    config = ReplayAblationConfig(n_b_train=2, n_a_replay=2)
    b_cases = divisibility_cases(seed=config.b_train_seed, n=2)
    from synapse.development import training_cases

    a_cases = training_cases(seed=config.a_train_seed, n=2)
    session = build_replay_session(
        b_cases=b_cases,
        a_cases=a_cases,
        session_id="ts_test",
        config=config,
    )
    objectives = [item["objective"] for item in session.teacher_explanations]
    assert len(objectives) == 4
    assert any("делится" in item for item in objectives)
    assert any("/" in item for item in objectives)
    assert session.training_usage_rights == "synthetic_training_data"


def test_replay_ablation_runs_two_arms_and_reports_paired_stats(tmp_path):
    base = tmp_path / "frozen-base"
    adapter_a = tmp_path / "adapter-a"
    adapter_b = tmp_path / "adapter-b"
    for path in (base, adapter_a, adapter_b):
        path.mkdir()

    seen_init: list[str] = []

    def trainer(**kwargs):
        seen_init.append(str(kwargs["init_adapter_path"]))
        session_id = kwargs["metadata"]["session_id"]
        return {
            "status": "completed",
            "promotion_status": "promoted",
            "adapter_path": str(tmp_path / f"candidate-{session_id}"),
            "holdout_loss_before": 1.0,
            "holdout_loss_after": 0.9,
        }

    result = run_replay_ablation(
        tmp_path,
        base,
        adapter_a=adapter_a,
        adapter_b=adapter_b,
        config=ReplayAblationConfig(steps=1),
        evaluator_a=_evaluator(
            {
                "base": 0.50,
                "adapter-a": 0.80,
                "adapter-b": 0.50,
                "no_replay": 0.60,
                "replay": 0.70,
            }
        ),
        evaluator_b=_evaluator(
            {
                "base": 0.55,
                "adapter-a": 0.50,
                "adapter-b": 0.75,
                "no_replay": 0.70,
                "replay": 0.72,
            }
        ),
        trainer=trainer,
        owner_id="test",
        owner_approved=True,
    )

    assert set(result.training) == {"no_replay", "replay"}
    assert result.training["no_replay"]["status"] == "completed"
    assert result.training["replay"]["status"] == "completed"
    assert set(seen_init) == {str(adapter_a)}
    assert result.evaluations["replay"]["a"]["accuracy"] == 0.70
    assert result.evaluations["replay"]["b"]["accuracy"] == 0.725
    assert result.comparisons["routed_vs_replay"]["delta_accuracy"] > 0
    assert result.comparisons["replay_vs_no_replay_on_a"]["delta_accuracy"] == 0.10
    assert "mcnemar" in result.comparisons["replay_vs_no_replay_on_a"]
    delta_ci = result.comparisons["replay_vs_no_replay_on_a"]["delta_ci"]
    assert delta_ci["method"] == "paired_accuracy_bootstrap"
    assert delta_ci["low"] <= 0.10 <= delta_ci["high"]
    assert result.base_model_hash
    assert any("one training seed" in item for item in result.limitations)


def test_replay_ablation_requires_owner_approval(tmp_path):
    base = tmp_path / "base"
    adapter_a = tmp_path / "adapter-a"
    adapter_b = tmp_path / "adapter-b"
    for path in (base, adapter_a, adapter_b):
        path.mkdir()
    result = run_replay_ablation(
        tmp_path,
        base,
        adapter_a=adapter_a,
        adapter_b=adapter_b,
        owner_approved=False,
    )
    assert result.training["status"] == "blocked"
    assert "owner_approval_required" in result.training["blockers"]
    assert result.evaluations == {}


def test_training_seed_is_passed_to_both_arms(tmp_path):
    base = tmp_path / "frozen-base"
    adapter_a = tmp_path / "adapter-a"
    adapter_b = tmp_path / "adapter-b"
    for path in (base, adapter_a, adapter_b):
        path.mkdir()

    seen_seeds: list = []

    def trainer(**kwargs):
        seen_seeds.append(kwargs.get("seed"))
        session_id = kwargs["metadata"]["session_id"]
        return {
            "status": "completed",
            "promotion_status": "promoted",
            "adapter_path": str(tmp_path / f"candidate-{session_id}"),
            "holdout_loss_before": 1.0,
            "holdout_loss_after": 0.9,
        }

    run_replay_ablation(
        tmp_path,
        base,
        adapter_a=adapter_a,
        adapter_b=adapter_b,
        config=ReplayAblationConfig(steps=1, seed=123),
        evaluator_a=_evaluator(
            {"base": 0.5, "adapter-a": 0.6, "adapter-b": 0.5, "no_replay": 0.6, "replay": 0.6}
        ),
        evaluator_b=_evaluator(
            {"base": 0.5, "adapter-a": 0.5, "adapter-b": 0.7, "no_replay": 0.7, "replay": 0.7}
        ),
        trainer=trainer,
        owner_id="test",
        owner_approved=True,
    )
    assert seen_seeds == [123, 123]


def test_aggregate_multiseed_is_descriptive_across_seeds():
    from synapse.development import aggregate_multiseed

    def run(seed, delta):
        return {
            "config": {"seed": seed},
            "evaluations": {
                "no_replay": {"a": {"accuracy": 0.6}, "b": {"accuracy": 0.875}},
                "replay": {"a": {"accuracy": 0.6 + delta}, "b": {"accuracy": 0.875}},
                "adapter_a": {"a": {"accuracy": 0.6}},
                "base": {"a": {"accuracy": 0.575}, "b": {"accuracy": 0.6125}},
            },
            "comparisons": {
                "replay_vs_no_replay_on_a": {
                    "delta_accuracy": delta,
                    "mcnemar": {"p_value": 0.06},
                    "significant_at_alpha": False,
                    "confirmed": False,
                }
            },
        }

    out = aggregate_multiseed([run(1, -0.1), run(2, 0.0), run(3, 0.05)])
    assert out["n_seeds"] == 3
    block = out["aggregates"]["replay_vs_no_replay_on_a"]
    assert block["mean_delta"] == -0.0167
    assert block["min_delta"] == -0.1
    assert block["max_delta"] == 0.05
    assert block["negative_count"] == 1
    assert block["confirmed_count"] == 0
    assert block["median_p_value"] == 0.06
    assert out["per_seed"][0]["seed"] == 1
    assert "no pooled" in out["claim"]
