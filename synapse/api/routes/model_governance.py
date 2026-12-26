"""Read-only HTTP view of model lineage and regression decisions.

All mutations go through the existing gated training/model routes and through
``RegressionGuardian.decide`` in the training pipeline. This router deliberately
exposes no promotion button: a promotion needs evidence and explicit operator
authorization, not a decorative UI control.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from synapse.models.lineage import ModelLineageStore
from synapse.models.regression_guardian import RegressionGuardian, RegressionPolicy

PROTOCOL_VERSION: str = "1.0"

router = APIRouter()


@router.get("/lineage")
async def list_lineage() -> dict[str, Any]:
    store = ModelLineageStore()
    return {
        "records": [record.model_dump() for record in store.list()],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/lineage/{model_id}/{version}")
async def get_lineage(model_id: str, version: str) -> dict[str, Any]:
    record = ModelLineageStore().get(model_id, version)
    if record is None:
        raise HTTPException(status_code=404, detail="lineage record not found")
    return record.model_dump()


@router.get("/evaluations")
async def list_evaluations() -> dict[str, Any]:
    guardian = RegressionGuardian()
    return {
        "reports": [report.model_dump() for report in guardian.list_reports()],
        "policy": RegressionPolicy().model_dump(mode="json"),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/release-qualification")
async def release_qualification() -> dict[str, Any]:
    """Read-only sealed-holdout qualification summary for the current release."""
    import json

    path = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
    evidence = path / ".synapse" / "models" / "sealed_eval_evidence.json"
    if not evidence.is_file():
        return {
            "status": "not_available",
            "note": "No sealed release evaluation has been executed on this installation.",
            "protocol_version": PROTOCOL_VERSION,
        }
    try:
        payload = json.loads(evidence.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "not_available", "note": "Evaluation evidence is unreadable.",
                "protocol_version": PROTOCOL_VERSION}
    decision = payload.get("decision") or {}
    return {
        "status": decision.get("status", "unknown"),
        "coverage": payload.get("coverage"),
        "baseline": payload.get("overall", {}).get("baseline"),
        "candidate": payload.get("overall", {}).get("candidate"),
        "improvements": payload.get("improvements"),
        "regressions": payload.get("regressions"),
        "reasons": decision.get("reasons", []),
        "suite": (payload.get("manifest") or {}).get("suite_id"),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/evaluations/{report_id}")
async def get_evaluation(report_id: str) -> dict[str, Any]:
    guardian = RegressionGuardian()
    report = guardian.get_report(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="evaluation report not found")
    return {
        "report": report.model_dump(),
        "decision": (
            decision.model_dump() if (decision := guardian.get_decision(report_id)) else None
        ),
        "protocol_version": PROTOCOL_VERSION,
    }
