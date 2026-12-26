"""Unit tests for deterministic capability-to-adapter routing."""
from __future__ import annotations

import pytest

from synapse.development import CapabilityRouter, build_retention_report

pytestmark = pytest.mark.unit


def _rows(hits: int, total: int) -> list[dict]:
    return [{"case_id": str(i), "correct": i < hits} for i in range(total)]


def test_router_prefers_divisibility_marker_over_fraction_slash():
    router = CapabilityRouter.for_phase9("adapter-a", "adapter-b")
    assert router.route("Число 123 делится на 7.") == "adapter-b"
    assert router.route("Is 123 divisible by 7?") == "adapter-b"
    assert router.route("1/2 + 1/3 = 5/6") == "adapter-a"
    assert router.route("unrelated task") is None


def test_routed_report_recomputes_from_captured_evidence():
    report = build_retention_report(
        a_eval={"accuracy": 0.65, "n": 20, "rows": _rows(13, 20)},
        b_eval={"accuracy": 0.75, "n": 20, "rows": _rows(15, 20)},
        a_with_b_eval={"accuracy": 0.50, "n": 20, "rows": _rows(10, 20)},
        b_base_eval={"accuracy": 0.55, "n": 20, "rows": _rows(11, 20)},
        a_base_eval={"accuracy": 0.50, "n": 20, "rows": _rows(10, 20)},
    )
    assert report.overall_accuracy == 0.7
    assert report.overall_n == 40
    assert report.single_adapter_accuracy == 0.625
    assert report.base_accuracy == 0.525
    assert "no new inference" in report.derivation
    assert report.per_capability["fraction_verdict"]["single_adapter_b"] == 0.50
