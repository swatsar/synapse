"""P1.14 canonical binary error-detection contract."""
import pytest

from synapse.learning.error_detection import (
    ERROR_TYPES, canonical_prompt, confusion, generate_balanced_corpus,
    parse_verdict,
)

pytestmark = pytest.mark.unit


def test_balanced_corpus_has_two_verified_classes_and_no_duplicates():
    samples = generate_balanced_corpus(count=20, seed=91)
    assert len(samples) == 20
    assert sum(1 for s in samples if s.correct) == 10
    assert sum(1 for s in samples if not s.correct) == 10
    assert len({s.content_hash for s in samples}) == 20
    assert all(s.error_type in ERROR_TYPES for s in samples)
    assert all(s.correct_result and s.claimed_result for s in samples)
    assert "expected" not in canonical_prompt(samples[0].prompt_task).casefold()


def test_train_exam_have_no_exact_or_related_variant_leakage():
    from fractions import Fraction

    train = generate_balanced_corpus(count=20, seed=91)
    exam = generate_balanced_corpus(count=20, seed=307)
    assert not ({s.content_hash for s in train} & {s.content_hash for s in exam})

    def operands(sample):
        left = sample.prompt_task.split("=")[0].strip()
        a, b = left.split("+")[0].strip().split("/")
        c, d = left.split("+")[1].strip().split("/")
        return tuple(Fraction(x) for x in (a, b, c, d))

    train_ops = {operands(s) for s in train if s.split == "train"}
    exam_ops = {operands(s) for s in exam}
    assert not (train_ops & exam_ops), "same operands leaked between train and exam"


def test_verified_labels_match_exact_fraction_arithmetic():
    from fractions import Fraction

    for sample in generate_balanced_corpus(count=20, seed=91):
        left = sample.prompt_task.split("=")[0].strip()
        a, b = left.split("+")[0].strip().split("/")
        c, d = left.split("+")[1].strip().split("/")
        expected = Fraction(int(a), int(b)) + Fraction(int(c), int(d))
        assert Fraction(sample.correct_result) == expected
        claimed = Fraction(sample.claimed_result)
        assert sample.correct == (claimed == expected)
        assert sample.error_type in ERROR_TYPES


def test_verdict_parser_is_strict_and_canonical():
    assert parse_verdict('{"correct": true, "predicted_result": "5/6", "error_type": "no_error"}').correct is True
    parsed = parse_verdict('{"correct": false, "predicted_result": "2/5", "error_type": "wrong_common_denominator"}')
    assert parsed is not None and parsed.correct is False
    assert parse_verdict("да, конечно") is None
    assert parse_verdict('{"correct": "maybe", "error_type": "no_error"}') is None
    assert parse_verdict('{"correct": true, "error_type": "unknown"}') is None


def test_deterministic_math_tool_is_separate_from_neural_learning():
    from synapse.api.platform_actions import _math_verify_fraction

    class Req:
        params = {"expression": "1/2 + 1/3 = 2/5"}

    import asyncio

    result = asyncio.run(_math_verify_fraction(Req()))
    assert result["correct"] is False
    assert result["canonical_result"] == "5/6"
    assert result["neural_learning_gain"] is False
    assert result["capability"] == "deterministic_tool"


def test_model_error_type_synonym_is_normalized_not_invalid():
    # Real P1.15 output: correct=false but error_type used Qwen3's wording.
    parsed = parse_verdict(
        '{"correct": false, "predicted_result": "8/25", '
        '"error_type": "incorrect_common_denominator"}'
    )
    assert parsed is not None and parsed.correct is False
    assert parsed.error_type == "wrong_common_denominator"


def test_invalid_outputs_are_misses_in_per_class_recall():
    # Two false-class examples: one answered correctly, one invalid JSON.
    result = confusion([(True, True), (False, False), (False, None)])
    assert result["invalid"] == 1 and result["invalid_false"] == 1
    assert result["accuracy"] == pytest.approx(0.667, abs=0.01)
    # incorrect_recall must count the invalid output as a miss (1/2), not 1/1.
    assert result["incorrect_recall"] == pytest.approx(0.5, abs=0.01)
    assert result["balanced_accuracy"] == pytest.approx(0.75, abs=0.01)


def test_confusion_matrix_detects_one_class_prediction():
    perfect = confusion([(True, True)] * 4 + [(False, False)] * 4)
    assert perfect["accuracy"] == 1.0
    assert perfect["balanced_accuracy"] == 1.0
    assert perfect["one_class_prediction"] is False
    always_yes = confusion([(True, True)] * 4 + [(False, True)] * 4)
    assert always_yes["accuracy"] == 0.5
    assert always_yes["one_class_prediction"] is True
    assert always_yes["incorrect_recall"] == 0.0
