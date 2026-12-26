"""Deterministic capability-to-adapter routing for retained generations.

The negative return-to-A result showed that using adapter B alone regresses
capability A. This module makes retention an explicit, measurable routing
decision instead of assuming that a stored checkpoint means the current model
still has the skill. It does not change permissions or activate adapters: a
router only names which already-approved adapter should serve a task.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

PROTOCOL_VERSION: str = "1.0"


@dataclass(frozen=True)
class RouteRule:
    capability: str
    adapter_id: str
    marker: str
    priority: int = 0

    def matches(self, task: str) -> bool:
        return self.marker.lower() in str(task).lower()


@dataclass(frozen=True)
class CapabilityRouter:
    """Deterministic, auditable first-match router."""

    rules: tuple[RouteRule, ...] = field(default_factory=tuple)

    def route(self, task: str) -> str | None:
        for rule in sorted(self.rules, key=lambda item: (-item.priority, item.capability)):
            if rule.matches(task):
                return rule.adapter_id
        return None

    @classmethod
    def for_phase9(cls, adapter_a: str, adapter_b: str) -> "CapabilityRouter":
        return cls(rules=(
            RouteRule("divisibility_verdict", adapter_b, "делится", priority=10),
            RouteRule("divisibility_verdict", adapter_b, "divisible", priority=10),
            RouteRule("fraction_verdict", adapter_a, "/", priority=1),
        ))

    def to_dict(self) -> dict[str, Any]:
        return {"rules": [asdict(rule) for rule in self.rules], "protocol_version": PROTOCOL_VERSION}


@dataclass(frozen=True)
class RetentionRoutingReport:
    """Honest aggregation of separately captured per-capability evidence."""

    per_capability: dict[str, dict[str, Any]]
    overall_accuracy: float
    overall_n: int
    routed_accuracy: float
    single_adapter_accuracy: float
    base_accuracy: float
    derivation: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _accuracy(rows: Iterable[dict[str, Any]]) -> tuple[float, int]:
    items = list(rows)
    if not items:
        return 0.0, 0
    hits = sum(1 for row in items if row.get("correct") is True)
    return round(hits / len(items), 4), len(items)


def build_retention_report(
    *,
    a_eval: dict[str, Any],
    b_eval: dict[str, Any],
    a_with_b_eval: dict[str, Any],
    b_base_eval: dict[str, Any],
    a_base_eval: dict[str, Any],
) -> RetentionRoutingReport:
    """Aggregate previously captured evidence into a routed retention report.

    No new inference is performed here. Every number comes from an existing
    immutable evaluation result, so the derivation is recorded explicitly.
    """
    a_rows = list(a_eval.get("rows") or [])
    b_rows = list(b_eval.get("rows") or [])
    routed_accuracy, routed_n = _accuracy(list(a_rows) + list(b_rows))
    a_b_accuracy, _ = _accuracy(list(a_with_b_eval.get("rows") or []) + list(b_rows))
    base_accuracy, base_n = _accuracy(list(a_base_eval.get("rows") or []) + list(b_base_eval.get("rows") or []))

    per_capability = {
        "fraction_verdict": {
            "routed": a_eval.get("accuracy"),
            "single_adapter_b": a_with_b_eval.get("accuracy"),
            "base": a_base_eval.get("accuracy"),
            "n": a_eval.get("n"),
        },
        "divisibility_verdict": {
            "routed": b_eval.get("accuracy"),
            "single_adapter_b": b_eval.get("accuracy"),
            "base": b_base_eval.get("accuracy"),
            "n": b_eval.get("n"),
        },
    }
    return RetentionRoutingReport(
        per_capability=per_capability,
        overall_accuracy=routed_accuracy,
        overall_n=routed_n,
        routed_accuracy=routed_accuracy,
        single_adapter_accuracy=a_b_accuracy,
        base_accuracy=base_accuracy,
        derivation="recomputed from previously captured immutable evaluation rows; no new inference",
    )


__all__ = [
    "PROTOCOL_VERSION",
    "CapabilityRouter",
    "RetentionRoutingReport",
    "RouteRule",
    "build_retention_report",
]
