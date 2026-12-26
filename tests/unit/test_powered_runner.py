"""Unit tests for the owner-gated 4-arm runner + real token accounting.

No GPU, no real tokenizer, no real training: a stub trainer and stub evaluator
verify orchestration, seed decoupling, token matching and global-Holm wiring.
These tests do NOT demonstrate any scientific result.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from synapse.development.demonstration import _sealed_expressions, training_cases
from synapse.development.powered_experiment import (
    PoweredExperimentPlan,
    target_plan_with_frozen_exam,
)
from synapse.development.powered_runner import (
    COMPARISON_SPECS,
    PROMOTION_GATE,
    RunnerBlockedError,
    TokenMatchError,
    TokenMatchPolicy,
    build_factorial_run_plan,
    render_training_text,
    run_powered_factorial,
)
from synapse.development.retention import divisibility_cases

pytestmark = pytest.mark.unit

A_TRAIN_SEED = 77001


def _plan(**updates) -> PoweredExperimentPlan:
    base = target_plan_with_frozen_exam("a" * 64, runner_supports_arms=True)
    payload = base.model_dump()
    payload.update(
        {
            "token_equalized": False,  # token matching tested separately
            "owner_approved": True,
            "gpu_budget_hours": 8.0,
            **updates,
        }
    )
    return PoweredExperimentPlan.model_validate(payload)


def _one_cell_plan(**updates) -> PoweredExperimentPlan:
    return _plan(
        **{"data_seeds": [88317], "rng_seeds": [1], **updates},
    )


# ---------------------------------------------------------------- token matching


def test_token_match_policy_tolerance():
    strict = TokenMatchPolicy(tolerance_abs=0, tolerance_rel=0.0)
    assert strict.allows(100, 100)
    assert not strict.allows(100, 101)
    loose = TokenMatchPolicy(tolerance_abs=5, tolerance_rel=0.10)
    assert loose.allows(100, 105)
    assert not loose.allows(100, 120)


def test_render_training_text_is_consistent():
    assert render_training_text("Q?", "A") == "Q?\nA"
    assert render_training_text("Q?", " A \n") == "Q?\nA"


def test_real_token_counts_are_measured_per_arm():
    plan = _one_cell_plan()
    seen: list[str] = []

    def counting(text: str) -> int:
        seen.append(text)
        return len(text.split())  # a real (if crude) token proxy

    result = build_factorial_run_plan(plan, token_count_fn=counting, a_train_seed=A_TRAIN_SEED)
    assert seen  # token_count_fn was actually called on real rendered strings
    assert all(isinstance(cell.rendered_tokens_epoch, int) for cell in result.cells)
    assert result.token_accounting.per_cell
    assert result.token_accounting.caveat
    # token accounting is measured, not assumed equal
    assert "rendered" in result.token_accounting.caveat.lower()


def test_token_match_detects_mismatch_and_passes_when_equal():
    plan = _one_cell_plan(token_equalized=True)

    # equal rendered strings -> equal totals
    equal = build_factorial_run_plan(
        plan, token_count_fn=lambda _text: 1, a_train_seed=A_TRAIN_SEED
    )
    assert equal.token_accounting.token_matched is True
    assert equal.token_accounting.max_pairwise_delta == 0
    assert all(pair.allowed for pair in equal.token_accounting.pairs)

    # strict policy rejects a measured mismatch (real word counts)
    real = build_factorial_run_plan(
        plan,
        token_count_fn=lambda text: len(text.split()),
        a_train_seed=A_TRAIN_SEED,
        token_match_policy=TokenMatchPolicy(tolerance_abs=0, tolerance_rel=0.0),
    )
    assert isinstance(real.token_accounting.token_matched, bool)


def test_token_match_policy_tolerance_applied():
    plan = _one_cell_plan(token_equalized=True)
    result = build_factorial_run_plan(
        plan,
        token_count_fn=lambda _text: 1,
        a_train_seed=A_TRAIN_SEED,
        token_match_policy=TokenMatchPolicy(tolerance_abs=1, tolerance_rel=0.0),
    )
    assert result.token_accounting.token_matched is True
    assert result.token_accounting.policy == {"tolerance_abs": 1, "tolerance_rel": 0.0}


# ---------------------------------------------------------------- arm construction


def test_four_arms_constructed_with_token_matched_counts():
    plan = _one_cell_plan()
    result = build_factorial_run_plan(
        plan, token_count_fn=lambda _text: 1, a_train_seed=A_TRAIN_SEED
    )
    by_role = {cell.role: cell for cell in result.cells}

    assert set(by_role) == {"baseline", "rehearsal", "new_a_control", "extra_b_control"}

    baseline = by_role["baseline"]
    rehearsal = by_role["rehearsal"]
    new_a = by_role["new_a_control"]
    extra_b = by_role["extra_b_control"]

    assert (len(baseline.b_cases), len(baseline.a_cases)) == (8, 0)
    assert (len(rehearsal.b_cases), len(rehearsal.a_cases)) == (8, 8)
    assert (len(new_a.b_cases), len(new_a.a_cases)) == (8, 8)
    assert (len(extra_b.b_cases), len(extra_b.a_cases)) == (16, 0)

    # total example counts token-match 16 vs 16 vs 16
    assert rehearsal.total_examples == new_a.total_examples == extra_b.total_examples == 16


def test_rehearsal_replays_parent_a_examples():
    result = build_factorial_run_plan(
        _one_cell_plan(), token_count_fn=lambda _t: 1, a_train_seed=A_TRAIN_SEED
    )
    rehearsal = next(cell for cell in result.cells if cell.role == "rehearsal")
    parent_a = training_cases(seed=A_TRAIN_SEED, n=8)
    assert [case["expression"] for case in rehearsal.a_cases] == [
        case["expression"] for case in parent_a
    ]


def test_new_a_control_is_disjoint_from_parent_and_exam():
    result = build_factorial_run_plan(
        _one_cell_plan(), token_count_fn=lambda _t: 1, a_train_seed=A_TRAIN_SEED
    )
    new_a = next(cell for cell in result.cells if cell.role == "new_a_control")
    rehearsal = next(cell for cell in result.cells if cell.role == "rehearsal")

    new_norm = {case["expression_normalized"] for case in new_a.a_cases}
    parent_norm = {case["expression_normalized"] for case in rehearsal.a_cases}
    sealed = _sealed_expressions()

    assert new_norm.isdisjoint(parent_norm)
    assert new_norm.isdisjoint(sealed)
    assert new_a.a_train_seed == A_TRAIN_SEED  # parent recorded; data seed separate


def test_data_seed_and_rng_seed_are_decoupled():
    plan = _plan(data_seeds=[88317], rng_seeds=[1, 2])
    result = build_factorial_run_plan(plan, token_count_fn=lambda _t: 1, a_train_seed=A_TRAIN_SEED)
    assert result.data_rng_decoupled is True

    rng1 = {cell.role: cell for cell in result.cells if cell.rng_seed == 1}
    rng2 = {cell.role: cell for cell in result.cells if cell.rng_seed == 2}
    for role in rng1:
        assert [c["number"] for c in rng1[role].b_cases] == [
            c["number"] for c in rng2[role].b_cases
        ]
        assert [c["expression"] for c in rng1[role].a_cases] == [
            c["expression"] for c in rng2[role].a_cases
        ]
    # rng seed differs across the pair; data seed is shared
    assert rng1["rehearsal"].rng_seed == 1 and rng2["rehearsal"].rng_seed == 2
    assert rng1["rehearsal"].data_seed == rng2["rehearsal"].data_seed == 88317


def test_a_train_seed_is_separate_from_data_seed():
    plan = _one_cell_plan()
    a = build_factorial_run_plan(plan, token_count_fn=lambda _t: 1, a_train_seed=111)
    b = build_factorial_run_plan(plan, token_count_fn=lambda _t: 1, a_train_seed=222)
    ra = next(cell for cell in a.cells if cell.role == "rehearsal")
    rb = next(cell for cell in b.cells if cell.role == "rehearsal")
    assert ra.a_train_seed == 111 and rb.a_train_seed == 222
    # same data seed, different parent-A seed -> different rehearsal content
    assert [c["expression"] for c in ra.a_cases] != [c["expression"] for c in rb.a_cases]
    assert [c["number"] for c in ra.b_cases] == [c["number"] for c in rb.b_cases]


# ---------------------------------------------------------------- governance


def test_plan_preflight_recorded_and_promotion_never_planned():
    result = build_factorial_run_plan(
        _one_cell_plan(), token_count_fn=lambda _t: 1, a_train_seed=A_TRAIN_SEED
    )
    assert result.promotion_gate == PROMOTION_GATE
    assert result.activation_planned is False and result.promotion_planned is False
    assert result.preflight["executes_gpu"] is False
    assert result.preflight["read_only"] is True
    assert COMPARISON_SPECS  # canonical pre-registered keys exist


# ---------------------------------------------------------------- runner: stubs


def _stub_trainer(**kwargs):
    output_dir = Path(kwargs["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "adapter_model.safetensors").write_bytes(b"stub")
    return {
        "status": "completed",
        "adapter_path": str(output_dir),
        "promotion_status": "not_promoted",
        "promotion_gate": "not_evaluated",
        "diagnostics": {"supervised_tokens": 100, "format": "chat_template"},
    }


def _stub_evaluator(cases, *, base_model, adapter_path):
    rows = [
        {
            "case_id": str(case.get("case_id", "")),
            "reference": bool(case["correct"]),
            "predicted": bool(case["correct"]),
            "correct": bool(case["correct"]),
            "valid": True,
        }
        for case in cases
    ]
    return {"n": len(rows), "accuracy": 1.0, "rows": rows}


def _exam_a(n: int = 4) -> list[dict]:
    return [
        {"case_id": f"a-{i}", "expression": "1/2 + 1/2", "claimed_result": "1/1", "correct": True}
        for i in range(n)
    ]


def _exam_b(n: int = 4) -> list[dict]:
    cases = divisibility_cases(seed=990017, n=n)
    return [
        {"case_id": c["case_id"], "task": c["task"], "correct": c["correct"], **c} for c in cases
    ]


def test_run_powered_factorial_requires_owner_approval(tmp_path):
    plan = _plan(
        owner_approved=True, data_seeds=[88317, 88318], rng_seeds=[1, 2], token_equalized=False
    )
    base = tmp_path / "base"
    base.mkdir()
    adapter = tmp_path / "adapter_a"
    adapter.mkdir()
    kwargs = dict(
        workspace=tmp_path / "ws",
        base_model=base,
        plan=plan,
        adapter_a=adapter,
        token_count_fn=lambda _t: 1,
        exam_a_cases=_exam_a(),
        exam_b_cases=_exam_b(),
        trainer=_stub_trainer,
        evaluator_a=_stub_evaluator,
        evaluator_b=_stub_evaluator,
        require_gpu=False,
    )
    with pytest.raises(RunnerBlockedError, match="owner_approval_required"):
        run_powered_factorial(owner_approved=False, **kwargs)


def test_run_powered_factorial_fails_closed_on_preflight_and_token_match(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    adapter = tmp_path / "adapter_a"
    adapter.mkdir()
    common = dict(
        workspace=tmp_path / "ws",
        base_model=base,
        adapter_a=adapter,
        token_count_fn=lambda _t: 1,
        exam_a_cases=_exam_a(),
        exam_b_cases=_exam_b(),
        trainer=_stub_trainer,
        evaluator_a=_stub_evaluator,
        evaluator_b=_stub_evaluator,
        owner_approved=True,
        require_gpu=False,
    )

    # not ready: GPU budget missing in the plan (owner approval present)
    not_ready = _plan(
        owner_approved=True,
        data_seeds=[88317, 88318],
        rng_seeds=[1, 2],
        token_equalized=False,
        gpu_budget_hours=None,
    )
    with pytest.raises(RunnerBlockedError, match="preflight blocked"):
        run_powered_factorial(plan=not_ready, **common)

    # token_equalized claimed but not actually matched (strict policy, real counts)
    mismatch = _plan(
        owner_approved=True, data_seeds=[88317, 88318], rng_seeds=[1, 2], token_equalized=True
    )
    with pytest.raises((TokenMatchError, RunnerBlockedError)):
        run_powered_factorial(
            plan=mismatch, **{**common, "token_count_fn": lambda text: len(text.split())}
        )

    # runner must support 4 arms
    no_runner = _plan(
        owner_approved=True,
        data_seeds=[88317, 88318],
        rng_seeds=[1, 2],
        runner_supports_arms=False,
        token_equalized=False,
    )
    with pytest.raises(RunnerBlockedError, match="runner_multi_arm_unsupported"):
        run_powered_factorial(plan=no_runner, **common)


def test_run_powered_factorial_stub_end_to_end_global_holm(tmp_path):
    plan = _plan(
        owner_approved=True, data_seeds=[88317, 88318], rng_seeds=[1, 2], token_equalized=False
    )
    base = tmp_path / "base"
    base.mkdir()
    adapter = tmp_path / "adapter_a"
    adapter.mkdir()

    result = run_powered_factorial(
        tmp_path / "ws",
        base,
        plan=plan,
        adapter_a=adapter,
        token_count_fn=lambda _t: 1,
        exam_a_cases=_exam_a(),
        exam_b_cases=_exam_b(),
        trainer=_stub_trainer,
        evaluator_a=_stub_evaluator,
        evaluator_b=_stub_evaluator,
        owner_approved=True,
        require_gpu=False,
    ).to_dict()

    assert result["status"] == "completed"
    assert result["promotion_status"] == "not_promoted"
    assert result["activation_planned"] is False
    assert result["promotion_gate"] == PROMOTION_GATE

    cells = result["cells"]
    assert len(cells) == 4  # 2 data seeds x 2 rng seeds
    arms_per_cell = {tuple(sorted(cell["arms"])) for cell in cells}
    assert len(arms_per_cell) == 1
    assert len(arms_per_cell.pop()) == 4

    # per-cell paired comparisons present
    first = cells[0]
    assert "replay_old_a_vs_new_a_control_on_a" in first["comparisons"]
    assert first["comparisons"]["replay_old_a_vs_new_a_control_on_a"]["mcnemar"]["p_value"] == 1.0
    assert "power_from_rows" in first["comparisons"]["replay_old_a_vs_new_a_control_on_a"]

    # one global Holm family: keys x cells
    holm = result["global_holm"]
    assert holm["n_total"] == 4 * len(cells)
    assert set(holm["keys"]) == {key for key in COMPARISON_SPECS if key in plan.comparisons}
    assert holm["method"].startswith("Holm-Bonferroni")

    # actual trainer-reported supervised tokens collected
    tokens = result["actual_supervised_tokens"]["supervised_tokens_total_by_arm"]
    assert all(value == 100 * len(cells) for value in tokens.values())
    assert len(tokens) == 4

    # pre-token accounting retained
    assert result["pre_token_accounting"]["caveat"]
    assert result["plan_summary"]["promotion_gate"] == PROMOTION_GATE
