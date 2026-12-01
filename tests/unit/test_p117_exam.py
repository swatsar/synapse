"""P1.17 unit tests: exam, seal, stats, safety. No model load required."""
import json
from fractions import Fraction

import pytest

from synapse.learning import p117_exam as exam
from synapse.learning import p117_stats as stats

pytestmark = pytest.mark.unit


def test_generation_is_deterministic():
    a = exam.generate_exam(seed=exam.SEED)
    b = exam.generate_exam(seed=exam.SEED)
    assert [c.content_hash for c in a] == [c.content_hash for c in b]
    assert [c.case_id for c in a] == [c.case_id for c in b]


def test_balance_40_40_and_operation_distribution():
    cases = exam.generate_exam()
    assert len(cases) == 80
    assert sum(c.correct for c in cases) == 40
    assert sum(not c.correct for c in cases) == 40
    for op in exam.OPERATIONS:
        group = [c for c in cases if c.operation == op]
        assert len(group) == 20
        assert sum(c.correct for c in group) == 10
        assert sum(not c.correct for c in group) == 10


def test_fraction_oracle_reverifies_every_label():
    import re

    for c in exam.generate_exam():
        m = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", c.expression)
        a, b, op, d, e = m.groups()
        x, y = Fraction(int(a), int(b)), Fraction(int(d), int(e))
        actual = {
            "+": x + y, "-": x - y, "*": x * y, "/": x / y,
        }[op]
        assert (Fraction(c.claimed_result) == actual) == c.correct


def test_wrong_labels_are_genuinely_false():
    import re

    wrong = [c for c in exam.generate_exam() if not c.correct]
    assert len(wrong) == 40
    for c in wrong:
        assert c.error_type in exam.ERROR_TYPES
        m = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", c.expression)
        a, b, op, d, e = m.groups()
        x, y = Fraction(int(a), int(b)), Fraction(int(d), int(e))
        actual = {"+": x + y, "-": x - y, "*": x * y, "/": x / y}[op]
        assert Fraction(c.claimed_result) != actual


def test_no_zero_denominator_or_division_by_zero():
    import re

    for c in exam.generate_exam():
        m = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", c.expression)
        assert int(m.group(2)) != 0 and int(m.group(5)) != 0
        if m.group(3) == "/":
            assert Fraction(int(m.group(4)), int(m.group(5))) != 0


def test_no_duplicate_cases():
    cases = exam.generate_exam()
    assert len({c.content_hash for c in cases}) == 80
    assert len({c.case_id for c in cases}) == 80
    assert len({c.expression_normalized for c in cases}) == 80


def test_semantic_group_ids_present():
    cases = exam.generate_exam()
    assert len({c.semantic_group_id for c in cases}) >= 8
    assert all(c.semantic_group_id and c.provenance for c in cases)


def test_no_leakage_against_prior_corpora():
    import re

    from synapse.learning.error_detection import generate_balanced_corpus

    cases = exam.generate_exam()
    exam_text = {c.expression_normalized for c in cases}
    exam_ops = set()
    for c in cases:
        m = re.fullmatch(r"(-?\d+)/(\d+)\s*([+\-*/])\s*(-?\d+)/(\d+)", c.expression)
        exam_ops.add(tuple(Fraction(int(m.group(i)), int(m.group(i + 1))) for i in (1, 4)))

    for seed in (91, 307):
        for s in generate_balanced_corpus(count=20, seed=seed):
            prior = re.sub(r"\s+", "", s.prompt_task.split("=")[0])
            assert prior not in exam_text
            m = re.fullmatch(r"(-?\d+)/(\d+)\+(-?\d+)/(\d+)", prior)
            if m:
                ops = tuple(Fraction(int(m.group(i)), int(m.group(i + 1))) for i in (1, 3))
                assert ops not in exam_ops


def test_exam_manifest_and_seal(tmp_path):
    cases = exam.generate_exam()
    manifest = exam.exam_manifest(cases)
    assert manifest["balance"] == {"correct": 40, "incorrect": 40}
    sealed = exam.seal_exam_manifest(manifest, path=tmp_path / "sealed.json")
    assert sealed["status"] == "sealed"
    verified = exam.verify_sealed_exam(tmp_path / "sealed.json")
    assert verified["dataset_sha256"] == manifest["dataset_sha256"]

    # Tampering must be detected.
    tampered = json.loads((tmp_path / "sealed.json").read_text(encoding="utf-8"))
    tampered["cases"][0]["correct"] = not tampered["cases"][0]["correct"]
    (tmp_path / "sealed.json").write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError):
        exam.verify_sealed_exam(tmp_path / "sealed.json")


def test_no_textual_hints_correlating_with_class():
    hints = ["ошиб", "верн", "правильн", "correct", "true", "false"]
    for c in exam.generate_exam():
        low = (c.expression + " " + c.claimed_result).lower()
        assert not any(h in low for h in hints)


def test_balanced_accuracy_scorer_is_invalid_aware():
    from synapse.learning.error_detection import confusion

    m = confusion([(True, True), (False, False), (True, None)])
    assert m["invalid"] == 1 and m["invalid_true"] == 1
    assert m["accuracy"] == pytest.approx(0.667, abs=0.01)
    assert m["balanced_accuracy"] == pytest.approx(0.75, abs=0.01)
    assert m["one_class_prediction"] is False


def test_one_class_detection():
    from synapse.learning.error_detection import confusion

    m = confusion([(True, True), (False, True)])
    assert m["one_class_prediction"] is True
    m2 = confusion([(True, True), (False, False)])
    assert m2["one_class_prediction"] is False


def test_wilson_interval():
    ci = stats.wilson_interval(75, 100)
    assert ci["point"] == 0.75
    assert ci["low"] < 0.75 < ci["high"]
    assert ci["method"] == "wilson_score"
    with pytest.raises(ValueError):
        stats.wilson_interval(0, 0)


def test_mcnemar_exact():
    r = stats.mcnemar_exact(9, 1)
    assert r["b"] == 9 and r["c"] == 1
    assert r["p_value"] < 0.05
    assert r["significant_at_0_05"] is True
    assert stats.mcnemar_exact(0, 0)["p_value"] == 1.0


def test_paired_metrics():
    r = stats.paired_metrics([True, False, True, False], [True, True, False, False])
    assert r["both_correct"] == 1
    assert r["fixed_by_adapter"] == 1
    assert r["regressed_by_adapter"] == 1
    assert r["both_wrong"] == 1
    assert sum(r["transition_matrix"].values()) == 4


def test_balanced_accuracy_ci():
    pairs = [(True, True)] * 8 + [(False, False)] * 7 + [(False, True)]
    ci = stats.balanced_accuracy_ci(pairs, n_boot=200)
    assert 0 <= ci["low"] <= ci["point"] <= ci["high"] <= 1
    assert ci["method"] == "stratified_bootstrap_balanced_accuracy"


def test_paired_balanced_diff_ci():
    base = [(True, False)] * 5 + [(False, True)] * 5
    adapter = [(True, True)] * 5 + [(False, True)] * 5
    ci = stats.paired_balanced_diff_ci(base, adapter, n_boot=200)
    assert ci["point"] > 0
    assert ci["low"] <= ci["high"]


def test_no_automatic_promotion_in_contracts():
    assert "promotion" not in exam.PROTOCOL_VERSION.lower()
    assert "activation" not in stats.PROTOCOL_VERSION.lower()


def test_exam_rejects_resealed_cases_with_stale_dataset_digest(tmp_path):
    manifest = exam.exam_manifest(exam.generate_exam())
    manifest["cases"][0]["correct"] = not manifest["cases"][0]["correct"]
    path = tmp_path / "sealed.json"
    exam.seal_exam_manifest(manifest, path=path)
    with pytest.raises(ValueError, match="dataset"):
        exam.verify_sealed_exam(path)


def test_resource_preflight_reads_local_fixture(tmp_path):
    from synapse.training.cpu_preflight import check_cpu_training_preflight

    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    (tmp_path / "model.safetensors").write_bytes(b"weights")
    report = check_cpu_training_preflight(
        model_path=tmp_path, required_packages=(), sequence_length=128,
        min_free_ram_gb=0, min_free_disk_gb=0,
    )
    assert report.measurements["model_config_present"] is True
    assert report.measurements["model_weight_bytes"] == len(b"weights")


def test_dashboard_report_is_not_available_without_evidence(monkeypatch, tmp_path):
    import asyncio

    from synapse.api.routes.tools_platform import p117_report

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    report = asyncio.run(p117_report())
    assert report["status"] == "not_available"
