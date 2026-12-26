"""P1.9 autonomous learning contracts and verified corpus."""
import pytest

from synapse.learning.autonomous import (
    CURRICULUM_SOURCE_URL, LearningContractError, TeacherPolicy,
    build_curriculum, corpus_quality_report, fraction_exam,
    diverse_fraction_exam, fraction_answer_match, generate_diverse_corpus,
    generate_fraction_corpus, generate_reduction_corpus, official_source,
    parse_learning_goal,
)
from synapse.learning.model_selection import (
    ModelCandidate, benchmark_candidate, discover_candidates, recommend,
    select_for_goal,
)

pytestmark = pytest.mark.unit


def test_goal_parses_russian_school_math_request():
    goal = parse_learning_goal(
        raw_request="Synapse, изучи математику за 5 класс, начни с дробей",
        owner_id="local:alice", tenant_id="local", budget_usd=3,
    )
    assert goal.domain == "school"
    assert goal.subject == "mathematics"
    assert goal.topic == "ordinary_fractions"
    assert goal.budget_usd == 3.0
    assert "fraction_addition" in goal.required_competencies


def test_curriculum_has_prerequisites_and_official_source():
    goal = parse_learning_goal(
        raw_request="изучи дроби 5 класс", owner_id="local:alice", tenant_id="local"
    )
    nodes = build_curriculum(goal)
    assert len(nodes) >= 3
    assert any("frac-add" in node.prerequisites for node in nodes)
    source = official_source()
    assert source.location == CURRICULUM_SOURCE_URL
    assert source.verified is False and source.fetched is False


def test_corpus_is_uniquely_verified_and_exam_is_disjoint():
    corpus = generate_fraction_corpus(count=12)
    quality = corpus_quality_report(corpus)
    assert quality["verified"] == 12 and quality["duplicates"] == 0
    assert all(item.verification_method == "exact_fraction_arithmetic" for item in corpus)
    exam = fraction_exam()
    assert len(exam) == 6
    assert not set(item.content_hash for item in corpus) & set(task.task_id for task in exam)


def test_math_scorer_accepts_equivalent_fractions_and_rejects_wrong_values():
    assert fraction_answer_match("Ответ: 7/14", "1/2") is True
    assert fraction_answer_match("8/38", "4/19") is True
    assert fraction_answer_match("9/15", "3/5") is True
    assert fraction_answer_match(r"$\frac{3}{7}$", "3/7") is True
    assert fraction_answer_match(r"\frac{7}{14}", "1/2") is True
    assert fraction_answer_match(r"\frac{3}{7}", "5/7") is False
    assert fraction_answer_match("7/14", "1/3") is False
    assert fraction_answer_match("нет", "да") is False
    reduction = generate_reduction_corpus(count=10)
    assert all(item.verification_method == "exact_fraction_reduction" for item in reduction)


def test_diverse_corpus_has_multiple_task_families_and_independent_exam():
    corpus = generate_diverse_corpus(count=18)
    families = {item.verification_method for item in corpus}
    assert len(families) >= 5
    assert corpus_quality_report(corpus)["duplicates"] == 0
    exam = diverse_fraction_exam()
    assert len(exam) == 12
    assert len({item.competency for item in exam}) >= 3
    assert not set(item.content_hash for item in corpus) & {item.task_id for item in exam}


def test_teacher_policy_blocks_unapproved_training_data_use():
    policy = TeacherPolicy(provider_id="cloud", model_id="teacher", permitted_use=())
    with pytest.raises(LearningContractError, match="approved"):
        policy.validate(use="synthetic_training_data")
    allowed = TeacherPolicy(
        provider_id="cloud", model_id="teacher",
        permitted_use=("synthetic_training_data",), terms_revision="terms-1",
        approved_by_owner=True, max_requests=10, max_tokens=1000,
        terms_verified_source="provider-terms-url", effective_date="2026-11-20",
        allow_training_other_model=True, max_cost_usd=1.0,
    )
    allowed.validate(use="synthetic_training_data")


def test_model_discovery_marks_unavailable_families(tmp_path):
    candidates = discover_candidates(tmp_path)
    assert any(item.status == "not_downloaded" for item in candidates)
    assert not any(item.available for item in candidates)
    assert recommend(candidates, [])["status"] == "no_local_benchmark"


def test_role_selection_proposes_upgrade_but_never_downloads(tmp_path):
    candidate = ModelCandidate("Qwen/Qwen2.5-0.5B-Instruct", "/x", "lightweight",
                               True, "available", 0, "")
    from synapse.learning.model_selection import CandidateScore

    score = CandidateScore(candidate.model_id, 0.5, 4, 8, 1.0, 10, "h", ())
    decision = select_for_goal(
        goal="Обучись математике за 5 класс",
        candidates=[candidate], scores=[score],
        resources={"workspace_root": tmp_path},
    )
    assert decision["status"] == "recommended"
    assert decision["upgrade_candidate"] == "Qwen/Qwen3-1.7B"
    assert decision["upgrade_status"] == "awaiting_owner_approval"


def test_benchmark_scoring_with_controlled_generator():
    candidate = ModelCandidate("test", "/nowhere", "test", True, "available", 0, "")
    score = benchmark_candidate(
        candidate, generate=lambda prompt, max_new_tokens: {"content": "13", "usage": {"output_tokens": 1}}
    )
    assert score.total == 8
    assert 0 <= score.score <= 1
