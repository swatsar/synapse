"""P1.7 release qualification must refuse thin evidence and detect regressions."""
import pytest

from synapse.models.release_evaluation import (
    CATEGORIES,
    EvaluationRun,
    EvaluationTask,
    ReleasePolicy,
    TaskResult,
    build_release_suite,
    qualify_release,
    wilson_interval,
)

pytestmark = pytest.mark.unit


def _run(run_id, tasks, scores):
    return EvaluationRun(
        run_id=run_id, model_id="m", suite_version="v1", dataset_id="holdout",
        digest="same", results=tuple(
            TaskResult(task_id=t.task_id, category=t.category, score=scores.get(t.category, 1.0),
                       output_digest="d", output_excerpt="", latency_seconds=0.01)
            for t in tasks
        ),
    )


def test_suite_has_required_categories_and_independent_samples():
    tasks = build_release_suite(8)
    assert {item.category for item in tasks} == set(CATEGORIES)
    assert len(tasks) == len(CATEGORIES) * 8
    assert len({item.task_id for item in tasks}) == len(tasks)


def test_thin_coverage_blocks_release():
    tasks = build_release_suite(1)
    baseline = _run("b", tasks, {})
    candidate = _run("c", tasks, {})
    decision = qualify_release(baseline=baseline, candidate=candidate)
    assert decision.status == "evaluation_incomplete"
    assert "insufficient_coverage" in decision.reasons
    assert decision.coverage < 1.0


def test_critical_regression_rejects_even_with_full_coverage():
    tasks = build_release_suite(8)
    baseline = _run("b", tasks, {})
    degraded = dict.fromkeys(CATEGORIES, 1.0)
    degraded["structured_json"] = 0.0
    candidate = _run("c", tasks, degraded)
    decision = qualify_release(baseline=baseline, candidate=candidate)
    assert decision.status == "reject"
    assert "structured_json" in decision.critical_regressions


def test_wilson_interval_is_wider_for_small_samples():
    small = wilson_interval(8, 10)
    large = wilson_interval(80, 100)
    assert small[0] < large[0] and small[1] > large[1]


def test_release_eligible_when_all_gates_pass():
    tasks = build_release_suite(8)
    baseline = _run("b", tasks, {})
    candidate = _run("c", tasks, {})
    decision = qualify_release(baseline=baseline, candidate=candidate)
    assert decision.status == "release_eligible"
