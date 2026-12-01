"""P1.15 diagnostics: invalid outputs, class-token supervision, preflight."""
import pytest

from synapse.learning.error_detection import confusion, parse_verdict
from synapse.learning.label_diagnostics import (
    class_preference, class_token_ids, supervised_token_audit,
)
from synapse.training.cpu_preflight import check_cpu_training_preflight

pytestmark = pytest.mark.unit


def test_invalid_outputs_are_counted_and_scored_as_errors():
    result = confusion([(True, True), (False, None), (True, False)])
    assert result["invalid"] == 1
    assert result["valid_json_rate"] == pytest.approx(0.667, abs=0.01)
    assert result["accuracy"] == pytest.approx(0.333, abs=0.01)
    assert result["n"] == 3


def test_strict_parser_rejects_unfinished_and_string_labels():
    assert parse_verdict('{"correct": true, "predicted_result": "5/6", "error_type": "no_error"}') is not None
    assert parse_verdict('{"correct": "true", "error_type": "no_error"}') is not None
    assert parse_verdict('{"correct": maybe, "error_type": "no_error"}') is None
    assert parse_verdict('{"correct": true') is None
    assert parse_verdict("да") is None


def test_supervised_audit_shows_class_label_and_truncation():
    class Tokenizer:
        def decode(self, ids, skip_special_tokens=False):
            return " " + " ".join(str(i) for i in ids)

    audit = supervised_token_audit(
        tokenizer=Tokenizer(), prompt_text="p", response_text='{"correct": true}',
        input_ids=[1, 2, 3], labels=[-100, 2, 3],
    )
    assert audit["supervised_count"] == 2
    assert audit["contains_false"] is False
    assert audit["truncated_target"] is False


def test_class_prefix_matches_training_target_tokenization():
    from synapse.learning.label_diagnostics import CLASS_PREFIX

    assert CLASS_PREFIX.endswith(":"), "probe prefix must match no-space JSON target"
    assert " " not in CLASS_PREFIX


def test_class_preference_uses_boolean_tokens():
    class FakeTensor:
        def __init__(self, values):
            self.values = values

        def to(self, device):
            return self

        @property
        def shape(self):
            return (1, len(self.values))

    class Tok:
        def encode(self, text, add_special_tokens=False):
            return {"true": [101], "false": [102], '{"correct": ': [10, 11],
                    "prompt": [1, 2]}.get(text, [0])

    assert class_token_ids(Tok()) == {True: 101, False: 102}


def test_p115_report_separates_training_generalization_and_safety(monkeypatch, tmp_path):
    import asyncio
    import json

    from synapse.api.routes.tools_platform import p115_report

    models = tmp_path / ".synapse" / "models"
    models.mkdir(parents=True)
    (models / "p115_memorization_evidence_v2.json").write_text(json.dumps({
        "protocol": "p115-memorization-v2",
        "before": {"accuracy": 0.5}, "after": {"accuracy": 0.75},
        "diagnostics": {"losses": [1.0, 0.5], "class_target_loss": 0.4},
        "memorization_probe_passed": True, "learning_gain_verified": False,
        "class_preference_before": [], "class_preference_after": [],
    }), encoding="utf-8")
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    report = asyncio.run(p115_report())
    assert report["status"] == "available"
    assert set(report) >= {
        "training_evidence", "generalization_evidence", "safety_evidence",
    }
    assert report["training_evidence"]["class_target_loss"] == 0.4
    assert report["safety_evidence"]["learning_gain_verified"] is False
    assert report["safety_evidence"]["adapter_activated"] is False
    assert report["safety_evidence"]["memorization_probe_passed"] is True


def test_preflight_reports_swap_and_backend(tmp_path):
    report = check_cpu_training_preflight(model_path=tmp_path / "missing")
    assert "swap_total_gb" in report.measurements
    assert report.measurements["backend"] in {"torch_cpu", "unavailable"}
