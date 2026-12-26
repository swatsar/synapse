"""A7: edge formulations for planner request matching.

Both matchers are heuristics, but a wrong match has real side effects: a
discussion about learning must not start a training run, and a question about
an external agent's runtime must not execute that agent. Word-boundary checks
protect English cues and topic extraction from substring corruption.
"""
from __future__ import annotations

import pytest

from synapse.agents.planner import PlannerAgent


@pytest.fixture
def planner():
    return PlannerAgent()


@pytest.mark.parametrize(
    ("task", "topic"),
    [
        ("learn memory management", "memory management"),
        ("teach me model evaluation", "model evaluation"),
        ("learn model evaluation", "model evaluation"),
        ("please learn rust", "rust"),
        ("help me learn rust", "rust"),
        ("научи меня русскому языку", "русскому языку"),
        ("научи модель писать код", "модель писать код"),
        ("научись обнаруживать уязвимости", "обнаруживать уязвимости"),
        ("хочу научиться Python", "python"),
    ],
)
def test_learning_topic_is_not_corrupted_by_substring_stripping(planner, task, topic):
    assert planner._match_learning_request(task.lower()) == topic


@pytest.mark.parametrize(
    "task",
    [
        "объясни, как обучают модели",
        "давай обсудим машинное обучение",
        "давай поговорим про обучение моделей",
        "please explain learning rate",
        "please describe training pipeline",
        "что ты узнал, когда выполнял задание: \"научись X\"",
        "what did you learn from that task?",
    ],
)
def test_discussion_and_follow_up_questions_do_not_start_training(planner, task):
    assert planner._match_learning_request(task.lower()) is None


@pytest.mark.parametrize(
    ("task", "agent"),
    [
        ("run codex audit", "codex"),
        ("use codex", "codex"),
        ("connect claude code", "claude_code"),
        ("запусти codex для аудита репозитория", "codex"),
        ("передай задачу через внешний агент", "codex"),
    ],
)
def test_explicit_agent_requests_still_route(planner, task, agent):
    assert planner._match_agent_request(task.lower()) == agent


@pytest.mark.parametrize(
    "task",
    [
        # "run" inside "runtime", "use" inside "user": questions, not commands.
        "explain claude code runtime",
        "claude code user guide",
        # Asking about the interface is not a request to execute the agent.
        "объясни интерфейс claude code",
    ],
)
def test_incidental_substrings_do_not_execute_an_external_agent(planner, task):
    assert planner._match_agent_request(task.lower()) is None


@pytest.mark.asyncio
async def test_discussion_about_learning_does_not_create_a_training_plan(planner):
    plan = await planner.create_plan(
        task="давай обсудим машинное обучение",
        context={"perceived": {"metadata": {}}},
    )
    assert plan.steps[0].skill != "learning_loop"


@pytest.mark.asyncio
async def test_runtime_question_does_not_delegate_to_external_agent(planner):
    plan = await planner.create_plan(
        task="explain claude code runtime",
        context={"perceived": {"metadata": {}}},
    )
    assert plan.steps[0].skill != "external_agent"
