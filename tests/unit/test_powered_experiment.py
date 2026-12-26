"""Unit tests for the read-only powered-factorial preflight."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from scripts.validate_powered_experiment import main
from synapse.development.powered_experiment import (
    PROMOTION_GATE,
    ExperimentArm,
    PoweredExperimentPlan,
    load_plan,
    preflight_powered_experiment,
    render_preflight_markdown,
    stage1_plan,
    target_plan,
)

pytestmark = pytest.mark.unit


def _ready_target() -> PoweredExperimentPlan:
    return target_plan().model_copy(
        update={
            "owner_approved": True,
            "gpu_budget_hours": 8.0,
            "exam_a_extended": True,
            "exam_a_manifest_sha256": "a" * 64,
            "runner_supports_arms": True,
        }
    )


def test_target_plan_is_fail_closed_without_prerequisites():
    result = preflight_powered_experiment(target_plan())

    assert result["status"] == "blocked"
    assert result["executes_gpu"] is False
    assert result["read_only"] is True
    for blocker in (
        "owner_approval_required",
        "gpu_budget_required",
        "sealed_exam_a_not_extended",
        "sealed_exam_a_not_frozen",
    ):
        assert blocker in result["blockers"]
    # a 4-arm runner now exists; no runner_multi_arm_unsupported blocker
    assert "runner_multi_arm_unsupported" not in result["blockers"]


def test_target_plan_is_ready_when_all_prerequisites_are_recorded():
    result = preflight_powered_experiment(_ready_target())

    assert result["status"] == "ready"
    assert result["planned_runs"] == 64  # 4 arms x 4 data seeds x 4 RNG seeds
    assert result["multiplicity_family_size"] == 64  # 4 comparisons x 16 blocks
    assert result["required_cases_for_delta_of_interest"] == 401
    assert result["required_cases_for_min_effect"] == 785
    assert result["power_at_planned_n"] > 0.9
    assert result["power_method"] == "paired_normal_approximation"


def test_stage1_is_runnable_but_explicitly_descriptive_and_underpowered():
    plan = stage1_plan().model_copy(update={"owner_approved": True, "gpu_budget_hours": 2.0})
    result = preflight_powered_experiment(plan)

    assert result["status"] == "ready"
    assert result["planned_runs"] == 6  # 2 arms x 1 data seed x 3 RNG seeds
    assert "descriptive_only_not_powered" in result["warnings"]
    assert "exam_a_underpowered_for_min_effect" in result["warnings"]
    assert "single_data_seed_descriptive" in result["warnings"]
    assert "data_rng_coupled_descriptive" in result["warnings"]


def test_preflight_blocks_policy_and_statistical_violations():
    base = _ready_target()

    assert (
        "alpha_above_preregistered_limit"
        in preflight_powered_experiment(base.model_copy(update={"alpha": 0.10}))["blockers"]
    )
    assert (
        "min_effect_below_preregistered"
        in preflight_powered_experiment(base.model_copy(update={"min_meaningful_delta": 0.01}))[
            "blockers"
        ]
    )
    assert (
        "insufficient_data_seeds"
        in preflight_powered_experiment(base.model_copy(update={"data_seeds": [1, 1]}))["blockers"]
    )
    assert (
        "insufficient_rng_seeds"
        in preflight_powered_experiment(base.model_copy(update={"rng_seeds": [1, 1]}))["blockers"]
    )
    assert (
        "promotion_gate_changed"
        in preflight_powered_experiment(base.model_copy(update={"promotion_gate": "changed"}))[
            "blockers"
        ]
    )
    assert (
        "activation_or_promotion_planned"
        in preflight_powered_experiment(base.model_copy(update={"activation_planned": True}))[
            "blockers"
        ]
    )
    assert (
        "holdout_used_for_tuning"
        in preflight_powered_experiment(base.model_copy(update={"holdout_used_for_tuning": True}))[
            "blockers"
        ]
    )


def test_token_control_must_match_the_rehearsal_arm():
    plan = _ready_target().model_copy(
        update={
            "arms": [
                ExperimentArm(name="b_only", role="baseline", a_examples=0, b_examples=8),
                ExperimentArm(name="replay_old_a", role="rehearsal", a_examples=8, b_examples=8),
                ExperimentArm(
                    name="new_a_control", role="new_a_control", a_examples=4, b_examples=8
                ),
                ExperimentArm(
                    name="extra_b_control",
                    role="extra_b_control",
                    a_examples=0,
                    b_examples=16,
                ),
            ]
        }
    )

    result = preflight_powered_experiment(plan)
    assert "token_matched_control_missing" in result["blockers"]


def test_plan_json_round_trip_and_schema_rejects_unknown_fields():
    plan = _ready_target()
    restored = PoweredExperimentPlan.model_validate(json.loads(plan.model_dump_json()))
    assert restored == plan

    with pytest.raises(ValidationError):
        PoweredExperimentPlan.model_validate({**plan.model_dump(), "unknown_field": "nope"})


def test_cli_writes_only_the_output_and_returns_blocked(tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(target_plan().model_dump_json(), encoding="utf-8")
    before = plan_path.read_bytes()
    output = tmp_path / "report.json"

    code = main(["--plan", str(plan_path), "--output", str(output)])

    assert code == 2
    assert before == plan_path.read_bytes()
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["preflight"]["status"] == "blocked"
    assert payload["preflight"]["executes_gpu"] is False
    assert payload["plan"]["promotion_gate"] == PROMOTION_GATE


def test_cli_markdown_ready_stage1_and_invalid_input(tmp_path):
    ready = stage1_plan().model_copy(update={"owner_approved": True, "gpu_budget_hours": 2.0})
    plan_path = tmp_path / "stage1.json"
    plan_path.write_text(ready.model_dump_json(), encoding="utf-8")
    output = tmp_path / "stage1.md"

    assert main(["--plan", str(plan_path), "--format", "markdown", "--output", str(output)]) == 0
    text = output.read_text(encoding="utf-8")
    assert "**Status: READY.**" in text
    assert "descriptive" in text.lower()
    assert "no GPU execution" in text

    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert main(["--plan", str(bad)]) == 1


def test_load_plan_rejects_missing_file(tmp_path):
    with pytest.raises(OSError):
        load_plan(Path(tmp_path) / "missing.json")


def test_markdown_contains_no_proof_or_activation_claim():
    plan = _ready_target()
    text = render_preflight_markdown(plan, preflight_powered_experiment(plan)).lower()

    for forbidden in ("proven", "compliant", "activated", "promoted"):
        assert forbidden not in text
    assert "no gpu execution" in text
