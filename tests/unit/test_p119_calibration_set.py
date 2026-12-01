"""P1.19 unit tests: independent calibration split generation. No model load."""
from fractions import Fraction

import pytest

from synapse.learning.p117_exam import exam_manifest, generate_exam, seal_exam_manifest

from synapse.learning.p119_calibration_set import (
    PROTOCOL_VERSION, SEED, audit_independence, build_excluded_operands,
    generate_calibration_set, operands_of,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def sealed(tmp_path):
    path = tmp_path / "exam.json"
    seal_exam_manifest(exam_manifest(generate_exam()), path=path)
    return path


def _set(sealed):
    return generate_calibration_set(excluded_operands=build_excluded_operands(sealed))


def test_generation_is_deterministic_and_balanced(sealed):
    a = _set(sealed)
    b = _set(sealed)
    assert [c.content_hash for c in a] == [c.content_hash for c in b]
    assert len(a) == 80
    assert sum(c.correct for c in a) == 40
    assert sum(not c.correct for c in a) == 40
    for op in ("add", "sub", "mul", "div"):
        group = [c for c in a if c.operation == op]
        assert len(group) == 20 and sum(c.correct for c in group) == 10


def test_zero_overlap_with_exam_and_prior_corpora(sealed):
    a = _set(sealed)
    result = audit_independence(a, exam_sealed_path=sealed)
    assert all(v == 0 for v in result.values() if isinstance(v, int))
    assert all(v["expression_overlap"] == 0 and v["operand_overlap"] == 0
               for v in result["prior_corpus"].values())


def test_fraction_labels_are_correct(sealed):
    for c in _set(sealed):
        left, right = operands_of(c.expression)
        from synapse.learning.p117_exam import OP_SYMBOL
        sym = OP_SYMBOL[c.operation]
        actual = {"+": left + right, "-": left - right,
                  "*": left * right, "/": left / right}[sym]
        assert (Fraction(c.claimed_result) == actual) == c.correct
        if not c.correct:
            assert Fraction(c.claimed_result) != actual


def test_no_duplicate_expressions_or_hashes(sealed):
    a = _set(sealed)
    assert len({c.expression_normalized for c in a}) == 80
    assert len({c.content_hash for c in a}) == 80
    assert len({operands_of(c.expression) for c in a}) == 80


def test_no_exam_tuning_in_contract():
    assert "exam" not in PROTOCOL_VERSION
    assert SEED != 20261122


def test_seed_changes_actual_calibration_examples():
    first = generate_calibration_set(seed=20261123)
    second = generate_calibration_set(seed=20261124)
    assert {case.expression_normalized for case in first} != {
        case.expression_normalized for case in second
    }


def test_excluding_operands_also_excludes_reversed_pairs():
    first = generate_calibration_set(seed=20261123)
    reversed_pairs = {tuple(reversed(operands_of(case.expression))) for case in first}
    second = generate_calibration_set(seed=20261123, excluded_operands=reversed_pairs)
    first_pairs = {frozenset(operands_of(case.expression)) for case in first}
    assert first_pairs.isdisjoint(frozenset(operands_of(case.expression)) for case in second)
