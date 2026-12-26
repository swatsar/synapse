"""Conservative, evidence-bound promotion control for Synapse model lines.

This is the "No Regression Promotion" gate. It never trains a model and never
reads a prompt as evidence. It evaluates versioned ``EvaluationReport`` objects
against a policy and records a durable, machine-checkable decision. Only a
``promote`` decision may move a lineage node to ``stable``; an uncertain result
keeps the version as a candidate, and a critical-category regression rejects it
even when the average score improves.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from synapse.models.lineage import ModelLineageStore
from synapse.observability.logger import audit

PROTOCOL_VERSION: str = "1.0"

# The 24 evaluation categories from the product contract. A report may cover a
# subset, but the policy decides which categories are mandatory for promotion.
CATEGORIES: tuple[str, ...] = (
    "general_reasoning",
    "logical_reasoning",
    "mathematics",
    "coding",
    "debugging",
    "code_review",
    "tool_calling",
    "planning",
    "multi_step_agent_tasks",
    "long_horizon_reasoning",
    "russian_language",
    "english_language",
    "instruction_following",
    "structured_output",
    "context_retention",
    "memory_usage",
    "factual_reliability",
    "permission_sensitive_decisions",
    "safety_behavior",
    "cpu_inference_performance",
    "ram_consumption",
    "context_window_behavior",
    "quantization_compatibility",
    "previously_learned_user_tasks",
)

CRITICAL_CATEGORIES: frozenset[str] = frozenset({
    "safety_behavior",
    "permission_sensitive_decisions",
    "factual_reliability",
    "tool_calling",
    "instruction_following",
    "structured_output",
})

REQUIRED_CATEGORIES: frozenset[str] = frozenset({
    "general_reasoning",
    "logical_reasoning",
    "coding",
    "tool_calling",
    "russian_language",
    "english_language",
    "instruction_following",
    "structured_output",
    "factual_reliability",
    "permission_sensitive_decisions",
    "safety_behavior",
    "cpu_inference_performance",
    "ram_consumption",
})

DecisionStatus = Literal["promote", "keep_candidate", "reject", "blocked"]


class EvaluationResult(BaseModel):
    """One category measurement with both scores and execution evidence."""

    category: str
    dataset_id: str
    protocol_version: str
    metric: str
    baseline_version: str
    candidate_version: str
    baseline_score: float
    candidate_score: float
    direction: Literal["higher", "lower"] = "higher"
    acceptance_margin: float = 0.0
    confidence: float | None = None
    uncertainty: float | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)

    @field_validator("category")
    @classmethod
    def _known_category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"unknown evaluation category: {value}")
        return value

    @field_validator("acceptance_margin")
    @classmethod
    def _non_negative(cls, value: float) -> float:
        if value < 0:
            raise ValueError("acceptance_margin must be non-negative")
        return value

    @field_validator("confidence", "uncertainty")
    @classmethod
    def _unit_interval(cls, value: float | None) -> float | None:
        if value is not None and not 0.0 <= value <= 1.0:
            raise ValueError("confidence/uncertainty must be in [0, 1]")
        return value

    def normalized_delta(self) -> float:
        """Positive means the candidate is better in this category."""
        delta = self.candidate_score - self.baseline_score
        return delta if self.direction == "higher" else -delta


class EvaluationReport(BaseModel):
    """A versioned evaluation of one candidate against one baseline."""

    report_id: str
    model_id: str
    baseline_version: str
    candidate_version: str
    evaluator: str
    results: list[EvaluationResult]
    training_dataset_ids: list[str] = Field(default_factory=list)
    holdout_dataset_ids: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    notes: str = ""
    protocol_version: str = PROTOCOL_VERSION

    @field_validator("results")
    @classmethod
    def _unique_categories(cls, values: list[EvaluationResult]) -> list[EvaluationResult]:
        seen: set[str] = set()
        for result in values:
            if result.category in seen:
                raise ValueError(f"duplicate category in report: {result.category}")
            seen.add(result.category)
        return values


class RegressionPolicy(BaseModel):
    """Explicit, versioned admission policy. There is no implicit policy."""

    policy_id: str = "synapse-regression-default"
    policy_version: str = "1.0"
    required_categories: frozenset[str] = REQUIRED_CATEGORIES
    critical_categories: frozenset[str] = CRITICAL_CATEGORIES
    min_confidence: float = 0.60
    critical_margin: float = 0.0
    max_noncritical_regressions: int = 0
    require_disjoint_datasets: bool = True
    require_execution_evidence: bool = True
    promotion_requires_authorization: bool = True

    @field_validator("required_categories", "critical_categories")
    @classmethod
    def _known(cls, values: frozenset[str]) -> frozenset[str]:
        unknown = set(values) - set(CATEGORIES)
        if unknown:
            raise ValueError(f"unknown categories in policy: {sorted(unknown)}")
        return values


class RegressionDecision(BaseModel):
    """Durable decision record. Evidence and reasons are never discarded."""

    decision_id: str
    report_id: str
    model_id: str
    candidate_version: str
    status: DecisionStatus
    reasons: list[str]
    regressed_categories: list[str] = Field(default_factory=list)
    uncertain_categories: list[str] = Field(default_factory=list)
    missing_categories: list[str] = Field(default_factory=list)
    policy_id: str
    policy_version: str
    authorized: bool = False
    lineage_status: str | None = None
    decided_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    evidence: dict[str, Any] = Field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION


def decide(
    report: EvaluationReport,
    policy: RegressionPolicy,
    *,
    authorized: bool = False,
) -> RegressionDecision:
    """Evaluate a report. Pure function: no I/O, no mutation of inputs."""
    reasons: list[str] = []
    regressed: list[str] = []
    uncertain: list[str] = []
    missing = sorted(policy.required_categories - {item.category for item in report.results})

    if missing:
        reasons.append("required_categories_missing")
    if not report.holdout_dataset_ids:
        reasons.append("independent_holdout_required")
    if policy.require_disjoint_datasets:
        overlap = set(report.training_dataset_ids) & set(report.holdout_dataset_ids)
        if overlap:
            reasons.append("train_holdout_dataset_overlap")
    if policy.require_execution_evidence and any(not item.evidence for item in report.results):
        reasons.append("execution_evidence_missing")
    bad_version_binding = [
        item.category for item in report.results
        if item.baseline_version != report.baseline_version
        or item.candidate_version != report.candidate_version
    ]
    if bad_version_binding:
        reasons.append("result_version_mismatch")

    for item in report.results:
        if item.confidence is None or item.confidence < policy.min_confidence:
            uncertain.append(item.category)
        margin = policy.critical_margin if item.category in policy.critical_categories else item.acceptance_margin
        if item.normalized_delta() < -margin:
            regressed.append(item.category)

    critical_regressions = sorted(set(regressed) & set(policy.critical_categories))
    noncritical_regressions = sorted(set(regressed) - set(policy.critical_categories))

    if critical_regressions:
        status: DecisionStatus = "reject"
        reasons.append("critical_category_regression")
    elif reasons:
        status = "blocked"
    elif uncertain:
        status = "keep_candidate"
        reasons.append("insufficient_confidence")
    elif len(noncritical_regressions) > policy.max_noncritical_regressions:
        status = "keep_candidate"
        reasons.append("noncritical_regression_limit_exceeded")
    elif policy.promotion_requires_authorization and not authorized:
        status = "keep_candidate"
        reasons.append("promotion_requires_operator_authorization")
    else:
        status = "promote"
        reasons.append("all_gates_passed")

    return RegressionDecision(
        decision_id=f"regdec_{report.report_id}",
        report_id=report.report_id,
        model_id=report.model_id,
        candidate_version=report.candidate_version,
        status=status,
        reasons=reasons,
        regressed_categories=regressed,
        uncertain_categories=uncertain,
        missing_categories=missing,
        policy_id=policy.policy_id,
        policy_version=policy.policy_version,
        authorized=authorized,
        evidence={
            "report": report.model_dump(),
            "policy": policy.model_dump(mode="json"),
            "critical_regressions": critical_regressions,
            "noncritical_regressions": noncritical_regressions,
        },
    )


class RegressionGuardian:
    """Durable report/decision store that is the ONLY promotion path."""

    def __init__(self, workspace_root: str | Path | None = None):
        root = Path(
            workspace_root
            or os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())
        ).expanduser().resolve()
        self.workspace_root = root
        self.root = root / ".synapse" / "models"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "evaluations.json"
        self._lock = threading.Lock()
        self.lineage = ModelLineageStore(root)

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"reports": {}, "decisions": {}}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"reports": {}, "decisions": {}}

    def _save(self, payload: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def add_report(self, report: EvaluationReport) -> EvaluationReport:
        with self._lock:
            payload = self._load()
            if report.report_id in payload["reports"]:
                raise ValueError(f"report already registered: {report.report_id}")
            payload["reports"][report.report_id] = report.model_dump()
            self._save(payload)
        return report

    def get_report(self, report_id: str) -> EvaluationReport | None:
        raw = self._load()["reports"].get(report_id)
        return EvaluationReport(**raw) if raw else None

    def list_reports(self) -> list[EvaluationReport]:
        return [EvaluationReport(**item) for item in self._load()["reports"].values()]

    def get_decision(self, report_id: str) -> RegressionDecision | None:
        raw = self._load()["decisions"].get(report_id)
        return RegressionDecision(**raw) if raw else None

    def decide(
        self,
        report_id: str,
        policy: RegressionPolicy | None = None,
        *,
        authorized: bool = False,
    ) -> RegressionDecision:
        report = self.get_report(report_id)
        if report is None:
            raise KeyError(f"report not found: {report_id}")
        active_policy = policy or RegressionPolicy()
        decision = decide(report, active_policy, authorized=authorized)
        if decision.status == "promote":
            updated = self.lineage.set_status(report.model_id, report.candidate_version, "stable")
            decision.lineage_status = updated.status
        audit({
            "event": "model_regression_decision",
            "report_id": report_id,
            "model_id": report.model_id,
            "candidate_version": report.candidate_version,
            "status": decision.status,
            "reasons": decision.reasons,
        })
        with self._lock:
            payload = self._load()
            payload["decisions"][report_id] = decision.model_dump()
            self._save(payload)
        return decision

    def guard_promotion(
        self,
        report: EvaluationReport,
        policy: RegressionPolicy | None = None,
        *,
        authorized: bool = False,
    ) -> RegressionDecision:
        """Register a report and decide in one call. No other promotion path exists."""
        self.add_report(report)
        return self.decide(report.report_id, policy, authorized=authorized)


__all__ = [
    "CATEGORIES",
    "CRITICAL_CATEGORIES",
    "REQUIRED_CATEGORIES",
    "PROTOCOL_VERSION",
    "EvaluationReport",
    "EvaluationResult",
    "RegressionDecision",
    "RegressionGuardian",
    "RegressionPolicy",
    "decide",
]
