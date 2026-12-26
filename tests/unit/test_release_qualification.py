"""P1.7.1 paired analysis and durable evaluation contracts."""
from pathlib import Path

import pytest

from synapse.models.release_evaluation import (
    EvaluationRun, EvaluationTask, TaskResult, build_release_suite, suite_digest,
)
from synapse.models.release_qualification import (
    DurableReleaseEvaluation, ReleaseContract, compare_paired, qualify,
)

pytestmark = pytest.mark.unit


def _contract(tasks, power=1):
    return ReleaseContract(
        contract_id="c1", suite_version="v1", suite_digest=suite_digest(tasks),
        baseline_model_hash="b", candidate_model_hash="c", tokenizer_digest="t",
        prompt_revision="p", chat_template_digest="ct",
        decoding={"max_new_tokens": 8}, scoring_revision="s1",
        noninferiority_margin=0.15, critical_margin=0.05,
        required_samples_per_category=8, min_discordant_pairs_for_power=power,
    )


def _run(run_id, tasks, fn):
    return EvaluationRun(
        run_id=run_id, model_id="m", suite_version="v1", dataset_id="d",
        digest=suite_digest(tasks),
        results=tuple(
            TaskResult(t.task_id, t.category, fn(t), "d", "", 0.01) for t in tasks
        ),
    )


def test_paired_comparison_counts_discordant_pairs():
    tasks = build_release_suite(8)
    contract = _contract(tasks, power=1)
    base = _run("b", tasks, lambda t: 1.0 if t.category == "mathematics" else 0.0)
    cand = _run("c", tasks, lambda t: 0.0 if t.category == "mathematics" else 1.0)
    comparison = compare_paired(baseline=base, candidate=cand, contract=contract)
    math = next(item for item in comparison.categories if item.category == "mathematics")
    assert math.regressions == 8 and math.improvements == 0
    assert comparison.regressions == 8
    assert comparison.coverage == 1.0


def test_insufficient_power_blocks_release():
    tasks = build_release_suite(8)
    contract = _contract(tasks, power=20)
    base = _run("b", tasks, lambda t: 0.0)
    cand = _run("c", tasks, lambda t: 0.0)
    comparison = compare_paired(baseline=base, candidate=cand, contract=contract)
    decision = qualify(
        comparison=comparison, contract=contract,
        technical_ok=True, runtime_ok=True, authorized=True,
    )
    assert decision.status == "evaluation_incomplete"
    assert "insufficient_statistical_power" in decision.reasons


def test_critical_regression_rejects():
    tasks = build_release_suite(8)
    contract = _contract(tasks, power=1)
    base = _run("b", tasks, lambda t: 1.0)
    cand = _run("c", tasks, lambda t: 0.0 if t.category == "structured_json" else 1.0)
    comparison = compare_paired(baseline=base, candidate=cand, contract=contract)
    decision = qualify(
        comparison=comparison, contract=contract,
        technical_ok=True, runtime_ok=True, authorized=True,
    )
    assert decision.status == "reject"


def test_unauthorized_release_is_kept_candidate():
    tasks = build_release_suite(8)
    contract = _contract(tasks, power=1)
    run = _run("b", tasks, lambda t: 1.0)
    comparison = compare_paired(baseline=run, candidate=run, contract=contract)
    decision = qualify(
        comparison=comparison, contract=contract,
        technical_ok=True, runtime_ok=True, authorized=False,
    )
    assert decision.status == "keep_candidate"


def test_durable_evaluation_resumes_without_recomputing(tmp_path):
    tasks = build_release_suite(8)
    contract = _contract(tasks, power=1)
    durable = DurableReleaseEvaluation(tmp_path)
    calls = {"n": 0}

    def generate(prompt, max_new_tokens=8):
        calls["n"] += 1
        if calls["n"] > 2:
            raise AssertionError("completed tasks must not be regenerated")
        return {"content": "ok"}

    def limited(prompt, max_new_tokens=8):
        if calls["n"] >= 2:
            raise AssertionError("cached tasks must not be regenerated")
        return generate(prompt, max_new_tokens)

    first = durable.run(
        run_id="r", model_id="m", tasks=tasks[:2], generate=limited,
        model_hash="h", contract=contract,
    )
    assert len(first.results) == 2
    second = durable.run(
        run_id="r", model_id="m", tasks=tasks[:2],
        generate=lambda *a, **k: (_ for _ in ()).throw(AssertionError("recompute")),
        model_hash="h", contract=contract,
    )
    assert len(second.results) == 2

    with pytest.raises(ValueError, match="identity"):
        durable.run(
            run_id="r", model_id="m", tasks=tasks[:2],
            generate=lambda *a, **k: {"content": "x"},
            model_hash="different", contract=contract,
        )
