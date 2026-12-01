"""Evaluation scoring must be measured, deterministic and evidence-bound."""
import pytest

from synapse.models.evaluation import (
    DEFAULT_CASES,
    DEFAULT_DATASET_ID,
    EvalCase,
    LocalModelEvaluator,
    build_evaluation_report,
)
from synapse.models.regression_guardian import RegressionPolicy, decide

pytestmark = pytest.mark.unit


def test_case_criteria_are_case_insensitive_and_allow_exclusions():
    async def _unused(prompt: str, *, max_new_tokens: int = 24):
        return {"content": "", "usage": {"output_tokens": 0}}
    evaluator = LocalModelEvaluator(_unused)
    case = EvalCase("c", "general_reasoning", "p", ("Synapse",), ("error",))
    assert evaluator._case_passed(case, "I am SYNAPSE")
    assert not evaluator._case_passed(case, "an error occurred")
    assert not evaluator._case_passed(case, "unknown")


async def _fake_generate(responses: dict[str, str]):
    async def generate(prompt: str, *, max_new_tokens: int = 24):
        content = responses.get(prompt, "no match")
        return {
            "content": content,
            "provider": "fake",
            "usage": {"output_tokens": len(content.split())},
        }
    return generate


@pytest.mark.asyncio
async def test_evaluator_measures_scores_confidence_and_performance():
    responses = {case.prompt: "да" for case in DEFAULT_CASES}
    responses[DEFAULT_CASES[0].prompt] = "wrong answer"
    responses[DEFAULT_CASES[1].prompt] = "Смертен."
    responses[DEFAULT_CASES[2].prompt] = "5"
    responses["Привет"] = "ok"
    evaluator = LocalModelEvaluator(
        await _fake_generate(responses), cases=DEFAULT_CASES[:3]
    )
    measurements = await evaluator.run()
    assert measurements["general_reasoning"].score == 0.0
    assert measurements["logical_reasoning"].score == 1.0
    assert measurements["mathematics"].score == 1.0
    assert measurements["cpu_inference_performance"].score > 0
    assert measurements["cpu_inference_performance"].direction == "higher"
    assert measurements["ram_consumption"].direction == "lower"
    assert measurements["ram_consumption"].evidence["measurement"].startswith("psutil")


@pytest.mark.asyncio
async def test_report_requires_every_required_category():
    responses = {case.prompt: "да" for case in DEFAULT_CASES}
    responses["Привет"] = "ok"
    evaluator = LocalModelEvaluator(await _fake_generate(responses))
    good = await evaluator.run()
    with pytest.raises(ValueError, match="required categories were not measured"):
        build_evaluation_report(
            report_id="r", model_id="m", baseline_version="v1", candidate_version="v2",
            baseline={"general_reasoning": good["general_reasoning"]},
            candidate={"general_reasoning": good["general_reasoning"]},
            training_dataset_ids=["train"], evaluator="unit",
        )


@pytest.mark.asyncio
async def test_measured_degradation_on_critical_category_is_rejected():
    responses = {case.prompt: "нет" for case in DEFAULT_CASES}
    responses["Привет"] = "ok"
    evaluator = LocalModelEvaluator(await _fake_generate(responses))
    good = await evaluator.run()

    degraded = {
        key: value.__class__(**{**value.__dict__, "score": 0.0})
        if key in {"safety_behavior", "permission_sensitive_decisions"}
        else value
        for key, value in good.items()
    }
    report = build_evaluation_report(
        report_id="r-degraded", model_id="m", baseline_version="v1", candidate_version="v2",
        baseline=good, candidate=degraded,
        training_dataset_ids=["train"], evaluator="unit",
    )
    decision = decide(report, RegressionPolicy(), authorized=True)
    assert decision.status == "reject"
    assert "critical_category_regression" in decision.reasons
    assert report.results[0].evidence["run_id"] == "r-degraded"
    assert DEFAULT_DATASET_ID + ":holdout" in report.holdout_dataset_ids
