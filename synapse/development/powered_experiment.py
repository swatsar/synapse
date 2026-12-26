"""Read-only preflight for the powered retention factorial.

This module does **not** train, evaluate, activate or promote anything. It
validates a pre-registered experiment plan and reports whether the plan is
ready for an owner-approved GPU run, or which prerequisites are still missing.

The target design separates three confounds that the earlier replay runs could
not separate:

* extra data/tokens (a token-matched control arm),
* A exposure (a new-A control arm),
* data seed vs training RNG seed (a crossed factorial).

No result is produced here; only a plan/preflight report.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from synapse.learning.retention_stats import (
    paired_difference_power,
    sample_size_paired,
)

PROTOCOL_ID: str = "powered-factorial-v1"
PROMOTION_GATE: str = "holdout_loss_and_no_behavioral_regression"
DEFAULT_ALPHA: float = 0.05
DEFAULT_MIN_DELTA: float = 0.05
DEFAULT_DELTA_OF_INTEREST: float = 0.07
DEFAULT_SIGMA_DIFF: float = 0.5
DEFAULT_TARGET_POWER: float = 0.8
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class ExperimentArm(BaseModel):
    """One training arm. Examples are a planning proxy for tokens."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    role: Literal["baseline", "rehearsal", "new_a_control", "extra_b_control"]
    a_examples: int = Field(ge=0)
    b_examples: int = Field(ge=1)
    description: str = ""

    @property
    def total_examples(self) -> int:
        return self.a_examples + self.b_examples


class PoweredExperimentPlan(BaseModel):
    """Pre-registered, owner-gated plan for the powered factorial."""

    model_config = ConfigDict(extra="forbid")

    protocol_id: str = PROTOCOL_ID
    title: str = "Powered retention factorial"
    hypotheses: list[str] = Field(min_length=1)
    arms: list[ExperimentArm] = Field(min_length=1)
    comparisons: list[str] = Field(min_length=1)
    data_seeds: list[int] = Field(min_length=1)
    rng_seeds: list[int] = Field(min_length=1)
    parent_a_seed: int = 77001
    n_exam_a: int = Field(default=80, ge=1)
    n_exam_b: int = Field(default=80, ge=1)
    exam_a_extended: bool = False
    exam_a_manifest_sha256: str | None = None

    alpha: float = Field(default=DEFAULT_ALPHA, gt=0.0, lt=1.0)
    min_meaningful_delta: float = Field(default=DEFAULT_MIN_DELTA, gt=0.0)
    delta_of_interest: float = Field(default=DEFAULT_DELTA_OF_INTEREST, gt=0.0)
    sigma_diff: float = Field(default=DEFAULT_SIGMA_DIFF, gt=0.0)
    target_power: float = Field(default=DEFAULT_TARGET_POWER, gt=0.0, lt=1.0)

    multiplicity: Literal["global_holm"] = "global_holm"
    powered_claim: bool = False
    descriptive_only: bool = True
    owner_approved: bool = False
    gpu_budget_hours: float | None = Field(default=None, ge=0.0)
    data_rng_decoupled: bool = False
    token_equalized: bool = False
    runner_supports_arms: bool = False

    promotion_gate: str = PROMOTION_GATE
    activation_planned: bool = False
    promotion_planned: bool = False
    holdout_used_for_tuning: bool = False
    notes: list[str] = Field(default_factory=list)


def target_plan() -> PoweredExperimentPlan:
    """The full 4-arm factorial; currently blocked by missing prerequisites."""

    return PoweredExperimentPlan(
        title="Powered retention factorial (target design)",
        hypotheses=[
            "Primary: rehearsal of the parent-A examples improves A retention versus a "
            "token-matched new-A control.",
            "Secondary: rehearsal improves A retention versus B-only training.",
            "Secondary: rehearsal does not reduce B acquisition versus B-only training.",
        ],
        arms=[
            ExperimentArm(
                name="b_only",
                role="baseline",
                a_examples=0,
                b_examples=8,
                description="Sequential B training without A exposure.",
            ),
            ExperimentArm(
                name="replay_old_a",
                role="rehearsal",
                a_examples=8,
                b_examples=8,
                description="B plus 8 parent-A rehearsal examples (1:1).",
            ),
            ExperimentArm(
                name="new_a_control",
                role="new_a_control",
                a_examples=8,
                b_examples=8,
                description="B plus 8 new A examples; matches A exposure and tokens.",
            ),
            ExperimentArm(
                name="extra_b_control",
                role="extra_b_control",
                a_examples=0,
                b_examples=16,
                description="B-only with extra B data; matches total example count.",
            ),
        ],
        comparisons=[
            "replay_old_a_vs_new_a_control_on_a",
            "replay_old_a_vs_b_only_on_a",
            "replay_old_a_vs_extra_b_control_on_a",
            "replay_old_a_vs_b_only_on_b",
        ],
        data_seeds=[88317, 88318, 88319, 88320],
        rng_seeds=[1, 2, 3, 4],
        n_exam_a=800,
        n_exam_b=800,
        exam_a_extended=False,
        exam_a_manifest_sha256=None,
        alpha=DEFAULT_ALPHA,
        min_meaningful_delta=DEFAULT_MIN_DELTA,
        delta_of_interest=DEFAULT_DELTA_OF_INTEREST,
        sigma_diff=DEFAULT_SIGMA_DIFF,
        target_power=DEFAULT_TARGET_POWER,
        powered_claim=True,
        descriptive_only=False,
        owner_approved=False,
        gpu_budget_hours=None,
        data_rng_decoupled=True,
        token_equalized=True,
        runner_supports_arms=True,
        notes=[
            "The 800-case extended exam and freeze/verify tooling now exist; "
            "this plan still needs the frozen dataset hash recorded through "
            "target_plan_with_frozen_exam before any training.",
            "A 4-arm runner (run_powered_factorial) now implements every arm "
            "with real token accounting; a powered claim still needs strict "
            "token matching to hold and owner approval.",
        ],
    )


def target_plan_with_frozen_exam(
    dataset_sha256: str, *, runner_supports_arms: bool | None = None
) -> PoweredExperimentPlan:
    """Target design with the extended sealed-exam prerequisite recorded.

    ``runner_supports_arms`` inherits ``target_plan`` (a 4-arm runner now
    exists); pass ``False`` to assert otherwise. Still fails closed on owner
    approval, GPU budget, token matching and a frozen exam.
    ``dataset_sha256`` must come from a sealed manifest.
    """

    if not _HEX64.fullmatch(dataset_sha256.lower()):
        raise ValueError("dataset_sha256 must be a 64-character hex digest")
    base = target_plan()
    updates: dict[str, Any] = {
        "exam_a_extended": True,
        "exam_a_manifest_sha256": dataset_sha256.lower(),
    }
    if runner_supports_arms is not None:
        updates["runner_supports_arms"] = runner_supports_arms
    return PoweredExperimentPlan.model_validate({**base.model_dump(), **updates})


def stage1_plan() -> PoweredExperimentPlan:
    """A runnable descriptive replication with the current two-arm runner."""

    return PoweredExperimentPlan(
        title="Stage 1 descriptive replication (not powered)",
        hypotheses=[
            "Descriptive: estimate the rehearsal-vs-no-replay A delta and its "
            "variance across training RNG seeds.",
        ],
        arms=[
            ExperimentArm(
                name="no_replay",
                role="baseline",
                a_examples=0,
                b_examples=8,
            ),
            ExperimentArm(
                name="replay",
                role="rehearsal",
                a_examples=8,
                b_examples=8,
            ),
        ],
        comparisons=[
            "replay_vs_no_replay_on_a",
            "replay_vs_no_replay_on_b",
        ],
        data_seeds=[88317],
        rng_seeds=[1, 2, 3],
        n_exam_a=80,
        n_exam_b=80,
        alpha=DEFAULT_ALPHA,
        min_meaningful_delta=DEFAULT_MIN_DELTA,
        delta_of_interest=DEFAULT_DELTA_OF_INTEREST,
        sigma_diff=DEFAULT_SIGMA_DIFF,
        target_power=DEFAULT_TARGET_POWER,
        powered_claim=False,
        descriptive_only=True,
        owner_approved=False,
        gpu_budget_hours=None,
        data_rng_decoupled=False,
        token_equalized=False,
        runner_supports_arms=True,
        notes=[
            "Descriptive only: underpowered for the 0.05 minimum effect at n=80.",
            "Data seeds and RNG seeds are still coupled in the current runner; do "
            "not interpret the result as a factorial effect.",
        ],
    )


def _add_check(
    checks: list[dict[str, Any]],
    blockers: list[str],
    warnings: list[str],
    *,
    name: str,
    ok: bool,
    detail: str,
    blocker: str | None = None,
    warning: str | None = None,
) -> None:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    if ok:
        return
    if blocker and blocker not in blockers:
        blockers.append(blocker)
    if warning and warning not in warnings:
        warnings.append(warning)


def preflight_powered_experiment(plan: PoweredExperimentPlan) -> dict[str, Any]:
    """Validate a plan without training, evaluation, activation or promotion."""

    checks: list[dict[str, Any]] = []
    blockers: list[str] = []
    warnings: list[str] = []

    required_for_interest = sample_size_paired(
        plan.delta_of_interest,
        plan.sigma_diff,
        plan.alpha,
        plan.target_power,
    )
    required_for_min_effect = sample_size_paired(
        plan.min_meaningful_delta,
        plan.sigma_diff,
        plan.alpha,
        plan.target_power,
    )
    power_at_plan = paired_difference_power(
        plan.delta_of_interest,
        plan.sigma_diff,
        plan.n_exam_a,
        plan.alpha,
    )

    _add_check(
        checks,
        blockers,
        warnings,
        name="owner_approval",
        ok=plan.owner_approved,
        detail="--owner-approved is required before any GPU run",
        blocker="owner_approval_required",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="gpu_budget",
        ok=bool(plan.gpu_budget_hours and plan.gpu_budget_hours > 0),
        detail="a positive GPU-hour budget is required",
        blocker="gpu_budget_required",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="alpha",
        ok=plan.alpha <= 0.05,
        detail=f"alpha={plan.alpha}; pre-registered maximum is 0.05",
        blocker="alpha_above_preregistered_limit",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="min_meaningful_delta",
        ok=plan.min_meaningful_delta >= 0.05,
        detail=f"min_meaningful_delta={plan.min_meaningful_delta}; minimum is 0.05",
        blocker="min_effect_below_preregistered",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="target_power",
        ok=plan.target_power >= 0.8,
        detail=f"target_power={plan.target_power}; minimum is 0.8",
        blocker="target_power_below_preregistered",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="multiplicity",
        ok=plan.multiplicity == "global_holm",
        detail="one global Holm family over all comparisons and blocks",
        blocker="multiplicity_not_global_holm",
    )

    names = [arm.name for arm in plan.arms]
    _add_check(
        checks,
        blockers,
        warnings,
        name="unique_arm_names",
        ok=len(names) == len(set(names)),
        detail="arm names must be unique",
        blocker="duplicate_arm_names",
    )
    roles = {arm.role for arm in plan.arms}
    _add_check(
        checks,
        blockers,
        warnings,
        name="required_arms",
        ok={"baseline", "rehearsal"}.issubset(roles),
        detail="need at least one baseline and one rehearsal arm",
        blocker="required_arms_missing",
    )

    if plan.token_equalized:
        rehearsal = next((arm for arm in plan.arms if arm.role == "rehearsal"), None)
        controls = [arm for arm in plan.arms if arm.role in {"new_a_control", "extra_b_control"}]
        totals = {arm.total_examples for arm in controls}
        matched = bool(rehearsal) and bool(controls) and totals == {rehearsal.total_examples}
        _add_check(
            checks,
            blockers,
            warnings,
            name="token_matched_controls",
            ok=matched,
            detail="rehearsal and both controls must have equal total examples",
            blocker="token_matched_control_missing",
        )
    else:
        warnings.append("token_equalization_not_claimed")

    unique_data_seeds = set(plan.data_seeds)
    data_seed_required = 2 if plan.powered_claim else 1
    _add_check(
        checks,
        blockers,
        warnings,
        name="data_seed_replication",
        ok=len(unique_data_seeds) >= data_seed_required
        and len(plan.data_seeds) == len(unique_data_seeds),
        detail=f"at least {data_seed_required} unique data seed(s) are required",
        blocker="insufficient_data_seeds" if plan.powered_claim else None,
        warning="single_data_seed_descriptive",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="rng_seed_replication",
        ok=len(set(plan.rng_seeds)) >= 2 and len(plan.rng_seeds) == len(set(plan.rng_seeds)),
        detail="at least two unique RNG seeds are required for replication",
        blocker="insufficient_rng_seeds",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="data_rng_decoupled",
        ok=plan.data_rng_decoupled or not plan.powered_claim,
        detail="data seeds and training RNG seeds must vary independently for a powered claim",
        blocker="data_rng_coupling" if plan.powered_claim else None,
        warning="data_rng_coupled_descriptive",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="runner_supports_arms",
        ok=plan.runner_supports_arms or len(plan.arms) <= 2,
        detail="the runner must implement every arm and token accounting",
        blocker="runner_multi_arm_unsupported",
    )
    if plan.n_exam_a < required_for_min_effect:
        warnings.append("exam_a_underpowered_for_min_effect")
    if not plan.powered_claim and len(unique_data_seeds) == 1:
        if "single_data_seed_descriptive" not in warnings:
            warnings.append("single_data_seed_descriptive")
    if not plan.powered_claim and not plan.data_rng_decoupled:
        if "data_rng_coupled_descriptive" not in warnings:
            warnings.append("data_rng_coupled_descriptive")

    if plan.powered_claim:
        _add_check(
            checks,
            blockers,
            warnings,
            name="sealed_exam_a_extended",
            ok=plan.exam_a_extended,
            detail="a powered A claim needs a sealed exam larger than the 80-case form",
            blocker="sealed_exam_a_not_extended",
        )
        manifest_ok = bool(
            plan.exam_a_manifest_sha256 and _HEX64.fullmatch(plan.exam_a_manifest_sha256.lower())
        )
        _add_check(
            checks,
            blockers,
            warnings,
            name="sealed_exam_a_manifest",
            ok=manifest_ok,
            detail="record the frozen A exam SHA256 before training",
            blocker="sealed_exam_a_not_frozen",
        )
        _add_check(
            checks,
            blockers,
            warnings,
            name="exam_a_power",
            ok=plan.n_exam_a >= required_for_min_effect,
            detail=(
                f"n_exam_a={plan.n_exam_a}; normal-approximation requirement for "
                f"delta={plan.min_meaningful_delta} is {required_for_min_effect}"
            ),
            blocker="exam_a_underpowered_for_min_effect",
        )
        _add_check(
            checks,
            blockers,
            warnings,
            name="descriptive_claim",
            ok=not plan.descriptive_only,
            detail="a powered claim cannot also be marked descriptive-only",
            blocker="powered_claim_marked_descriptive",
        )
    else:
        warnings.append("descriptive_only_not_powered")
        if not plan.descriptive_only:
            blockers.append("plan_not_marked_descriptive")

    _add_check(
        checks,
        blockers,
        warnings,
        name="promotion_gate",
        ok=plan.promotion_gate == PROMOTION_GATE,
        detail=f"promotion gate must remain {PROMOTION_GATE}",
        blocker="promotion_gate_changed",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="no_activation_or_promotion",
        ok=not plan.activation_planned and not plan.promotion_planned,
        detail="the plan must not activate or promote a model",
        blocker="activation_or_promotion_planned",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="no_holdout_tuning",
        ok=not plan.holdout_used_for_tuning,
        detail="holdout data must not be used for tuning",
        blocker="holdout_used_for_tuning",
    )
    _add_check(
        checks,
        blockers,
        warnings,
        name="comparisons_registered",
        ok=bool(plan.comparisons),
        detail="at least one named comparison must be pre-registered",
        blocker="comparisons_missing",
    )

    planned_runs = len(plan.arms) * len(plan.data_seeds) * len(plan.rng_seeds)
    family_size = len(plan.comparisons) * len(plan.data_seeds) * len(plan.rng_seeds)

    return {
        "status": "ready" if not blockers else "blocked",
        "protocol_id": plan.protocol_id,
        "blockers": blockers,
        "warnings": warnings,
        "checks": checks,
        "planned_runs": planned_runs,
        "planned_evaluations": planned_runs * 2,
        "multiplicity_family_size": family_size,
        "required_cases_for_delta_of_interest": required_for_interest,
        "required_cases_for_min_effect": required_for_min_effect,
        "power_at_planned_n": round(power_at_plan, 4),
        "power_method": "paired_normal_approximation",
        "read_only": True,
        "executes_gpu": False,
        "note": "preflight only; no training, evaluation, activation or promotion",
    }


def render_preflight_markdown(plan: PoweredExperimentPlan, result: dict[str, Any]) -> str:
    """Render a compact, human-readable preflight report."""

    lines = [
        f"# {plan.title}",
        "",
        f"**Status: {result['status'].upper()}.** Preflight only; no GPU execution.",
        "",
    ]
    if result["blockers"]:
        lines += ["## Blockers", ""]
        lines += [f"- `{blocker}`" for blocker in result["blockers"]]
        lines.append("")
    if result["warnings"]:
        lines += ["## Warnings", ""]
        lines += [f"- `{warning}`" for warning in result["warnings"]]
        lines.append("")

    lines += [
        "## Design",
        "",
        "| arm | role | A examples | B examples | total |",
        "|---|---|---:|---:|---:|",
    ]
    for arm in plan.arms:
        lines.append(
            f"| {arm.name} | {arm.role} | {arm.a_examples} | "
            f"{arm.b_examples} | {arm.total_examples} |"
        )
    lines += [
        "",
        f"- data seeds: `{plan.data_seeds}`",
        f"- RNG seeds: `{plan.rng_seeds}`",
        f"- planned runs: **{result['planned_runs']}**",
        f"- planned evaluations: **{result['planned_evaluations']}**",
        f"- multiplicity family: **{result['multiplicity_family_size']}**",
        "",
        "## Power planning (normal approximation)",
        "",
        "| quantity | value |",
        "|---|---:|",
        f"| alpha | {plan.alpha} |",
        f"| minimum meaningful delta | {plan.min_meaningful_delta} |",
        f"| delta of interest | {plan.delta_of_interest} |",
        f"| sigma_diff assumption | {plan.sigma_diff} |",
        f"| A cases | {plan.n_exam_a} |",
        f"| required A cases for delta of interest | {result['required_cases_for_delta_of_interest']} |",
        f"| required A cases for minimum effect | {result['required_cases_for_min_effect']} |",
        f"| power at planned A cases | {result['power_at_planned_n']} |",
        "",
        "The planning model is a paired normal approximation, not exact McNemar "
        "power. Exact power is computed after the run from saved paired rows.",
        "",
    ]
    if plan.notes:
        lines += ["## Notes", ""]
        lines += [f"- {note}" for note in plan.notes]
        lines.append("")
    lines += [
        "## Governance",
        "",
        f"- owner approved: `{plan.owner_approved}`",
        f"- GPU budget hours: `{plan.gpu_budget_hours}`",
        f"- powered claim: `{plan.powered_claim}`",
        f"- descriptive only: `{plan.descriptive_only}`",
        f"- promotion gate: `{plan.promotion_gate}`",
        "- activation/promotion: never part of this preflight",
        "",
    ]
    return "\n".join(lines)


def load_plan(path: str | Path) -> PoweredExperimentPlan:
    """Load and validate a JSON plan; no side effects."""

    return PoweredExperimentPlan.model_validate_json(Path(path).read_text(encoding="utf-8"))


def plan_payload(plan: PoweredExperimentPlan) -> dict[str, Any]:
    """JSON-safe plan + preflight payload for the CLI."""

    return {
        "plan": plan.model_dump(),
        "preflight": preflight_powered_experiment(plan),
    }


def dumps_plan_payload(plan: PoweredExperimentPlan) -> str:
    return json.dumps(plan_payload(plan), indent=2, ensure_ascii=False)
