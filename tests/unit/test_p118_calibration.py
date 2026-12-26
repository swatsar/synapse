"""P1.18 unit tests: margin calibration logic, no model load."""
import pytest

from synapse.learning.p118_calibration import (
    PROTOCOL_VERSION, apply_threshold, balanced_accuracy_of, select_threshold,
)

pytestmark = pytest.mark.unit


class _Tok:
    def __init__(self, table):
        self.table = table

    def encode(self, text, add_special_tokens=False):
        return self.table.get(text, [0])


def test_class_token_ids_derived_from_exact_target():
    from synapse.learning.p118_calibration import minimal_class_token_ids

    tok = _Tok({
        '{"correct":': [1, 2, 3],
        '{"correct": true}': [1, 2, 3, 830, 5],
        '{"correct": false}': [1, 2, 3, 895, 5],
    })
    assert minimal_class_token_ids(tok) == (830, 895)

    with pytest.raises(ValueError):
        minimal_class_token_ids(_Tok({'{"correct":': [1], '{"correct": true}': [1, 9]}))


def test_balanced_accuracy():
    assert balanced_accuracy_of([True, False], [True, False]) == 1.0
    assert balanced_accuracy_of([True, True], [True, False]) == 0.5
    with pytest.raises(ValueError):
        balanced_accuracy_of([True], [True, False])


def test_threshold_selection_is_deterministic():
    margins = [-4.0, -1.0, 0.5, 3.0]
    labels = [False, False, True, True]
    t1 = select_threshold(margins, labels)
    t2 = select_threshold(margins, labels)
    assert t1 == t2
    preds = apply_threshold(margins, t1)
    assert preds == [False, False, True, True]


def test_threshold_can_fix_a_bias_shift():
    # Adapter prefers true for everything at threshold 0; a positive threshold
    # restores false predictions without any training.
    margins = [2.0, 1.5, 1.0, 0.5, -0.5, -1.0]
    labels = [True, True, False, False, False, False]
    biased = [m > 0 for m in margins]
    assert balanced_accuracy_of(biased, labels) == 0.75
    t = select_threshold(margins[:2] + margins[2:4], labels[:2] + labels[2:4])
    calibrated = apply_threshold(margins, t)
    assert balanced_accuracy_of(calibrated, labels) >= balanced_accuracy_of(biased, labels)


def test_p118_report_is_not_available_without_evidence(monkeypatch, tmp_path):
    import asyncio

    from synapse.api.routes.tools_platform import p118_report

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    assert asyncio.run(p118_report())["status"] == "not_available"


def test_learning_adapters_alias_is_registered():
    """dashboard.js calls /platform/learning/adapters — it must return 200 (regression)."""
    from fastapi.testclient import TestClient
    from synapse.api.app import app

    client = TestClient(app)
    assert client.get("/api/v1/platform/learning/adapters").status_code == 200
    assert client.get("/api/v1/platform/personal-learning/adapters").status_code == 200


def test_no_exam_tuning_in_contract():
    assert "exam" not in PROTOCOL_VERSION
    assert "train" not in PROTOCOL_VERSION


def test_threshold_distinguishes_close_margins():
    margins = [1.0000001, 1.0000002, 1.0000003]
    labels = [False, True, True]
    assert apply_threshold(margins, select_threshold(margins, labels)) == labels
