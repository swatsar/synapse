"""
Platform Tools & Integrations API Routes for Synapse v3.4.1.

Exposes REST endpoints for:
- Cloudflare Security Audit Scanner
- Claude-Mem Durable Memory Vault
- Matt Pocock Composable Skills Library
- Nutlope Hallmark Benchmark Harness
- DeepSeek Trajectory Recorder
- Claude Code Slash Command Engine
- OpenAI Codex Multi-File Patch Applicator

Protocol Version: 1.0
Specification: 3.4.1
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any, Optional
from pathlib import Path
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from synapse.api.invocation_service import get_invocation_service
from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    action_fingerprint,
)
from synapse.security.principal import operator_principal
from synapse.memory.vault import get_memory_vault, MemoryType
from synapse.skills.library import get_skill_library
from synapse.harnesses.hallmark import get_hallmark_harness
from synapse.harnesses.trajectory import get_trajectory_harness
from synapse.interfaces.slash_engine import get_slash_engine
from synapse.integrations.codex_engine import get_codex_engine

PROTOCOL_VERSION: str = "1.0"
logger = logging.getLogger("synapse.api.routes.tools_platform")

router = APIRouter()

# A restore point is only meaningful if it can reproduce what the action
# replaced. Refuse patches whose pre-images would exceed this budget instead
# of writing a misleading "checkpoint".
_MAX_CHECKPOINT_BYTES = 2_000_000


def _with_receipt(inv_res) -> dict[str, Any]:
    """Return invocation output together with the authoritative execution receipt."""
    payload = dict(inv_res.result or {})
    payload["invocation_receipt"] = dict(inv_res.receipt)
    return payload


async def _gated_personal(
    action_type: str,
    action_name: str,
    params: dict[str, Any] | None = None,
    *,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
    scope: tuple[str, ...] = (),
):
    service = get_invocation_service()
    approval = None
    payload = params or {}
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint(action_type, action_name, payload),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=_principal(service),
            action_type=action_type,
            action_name=action_name,
            params=payload,
            approval=approval,
            idempotency_key=idempotency_key,
            resource_scope=scope,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise _http_error(result)
    return _with_receipt(result)


def _principal(service):
    return operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
        role="operator",
    )


def _idempotency_key(http_request: Request, body_key: str | None) -> str | None:
    return body_key or http_request.headers.get("Idempotency-Key")


_PATH_PARAM_KEYS = ("target_dir", "file_path", "path", "directory", "dir")


def _skill_scope(params: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(params[key])
        for key in _PATH_PARAM_KEYS
        if isinstance(params.get(key), str)
    )


def _slash_scope(command_name: str, command_line: str) -> tuple[str, ...]:
    if command_name not in {"audit", "ast", "patch"}:
        return ()
    parts = command_line.strip().split()
    if len(parts) > 1:
        return (parts[1].strip("'\"") ,)
    return ()


def _approval_reference(approval_id: str | None, fingerprint: str):
    if not approval_id:
        return None
    return ApprovalReference(approval_id=approval_id, fingerprint=fingerprint)


def _http_error(inv_res) -> HTTPException:
    """Translate a rejected/failed invocation without ever reporting success."""
    payload = {
        "status": inv_res.status.value,
        "error": inv_res.error,
        "requires_approval": inv_res.requires_approval,
        "invocation_id": inv_res.invocation_id,
    }
    if isinstance(inv_res.result, dict):
        for key in ("approval_id", "fingerprint", "action_key", "risk_level"):
            if key in inv_res.result:
                payload[key] = inv_res.result[key]
    status = inv_res.status
    if status in (InvocationStatus.DENIED, InvocationStatus.APPROVAL_REQUIRED):
        return HTTPException(status_code=403, detail=payload)
    if status in (InvocationStatus.UNSUPPORTED, InvocationStatus.NOT_FOUND):
        return HTTPException(status_code=404, detail=payload)
    if status == InvocationStatus.CONFLICT:
        return HTTPException(status_code=409, detail=payload)
    if status == InvocationStatus.UNAVAILABLE:
        return HTTPException(status_code=503, detail=payload)
    if status == InvocationStatus.TIMEOUT:
        return HTTPException(status_code=504, detail=payload)
    return HTTPException(status_code=400, detail=payload)


# -------------------------------------------------------------
# 1. Cloudflare Security Audit Scanner Endpoints
# -------------------------------------------------------------
class AuditScanRequest(BaseModel):
    target_dir: str = Field(default=".", description="Target directory relative to workspace root")
    run_id: Optional[str] = None


@router.post("/security/audit")
async def run_security_audit(body: AuditScanRequest) -> dict[str, Any]:
    """Run security audit scan over the workspace."""
    service = get_invocation_service()
    params = {"target_dir": body.target_dir}
    request = InvocationRequest(
        principal=_principal(service),
        action_type="security",
        action_name="audit_scan",
        params=params,
        run_id=body.run_id or str(uuid.uuid4()),
        resource_scope=(body.target_dir,),
        trace_id=body.run_id,
        workspace_id=str(service.workspace_root),
    )
    inv_res = await service.invoke(request)
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


# -------------------------------------------------------------
# 1b. Personal AI profile, goals and local computer
# -------------------------------------------------------------
class ProfileUpdate(BaseModel):
    display_name: str | None = None
    preferences: dict[str, Any] | None = None
    projects: list[str] | None = None
    allowed_tools: list[str] | None = None


class GoalCreate(BaseModel):
    goal_id: str | None = None
    description: str
    desired_outcome: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    deadline: str | None = None
    priority: str = "medium"
    milestones: list[Any] = Field(default_factory=list)
    dependency_graph: dict[str, Any] = Field(default_factory=dict)
    budget_usd: float = 0
    required_approvals: list[str] = Field(default_factory=list)


class GoalUpdate(BaseModel):
    status: str | None = None
    progress: float | None = None
    budget_usd: float | None = None
    milestones: list[str] | None = None
    evidence: list[dict[str, Any]] | None = None
    artifacts: list[str] | None = None
    desired_outcome: str | None = None
    acceptance_criteria: list[str] | None = None
    event: str = "goal_updated"


class PersonalMemoryCreate(BaseModel):
    content: str
    memory_type: str = "semantic"
    provenance: str = "user_explicit"
    source_identity: str = "user"
    source_context: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.9
    verification_status: str = "user_provided"
    visibility: str = "private"
    retention_policy: str = "durable"
    workspace_id: str | None = None


class PersonalMemoryUpdate(BaseModel):
    content: str | None = None
    confidence: float | None = None
    verification_status: str | None = None
    visibility: str | None = None
    memory_type: str | None = None
    provenance: str | None = None
    source_context: dict[str, Any] | None = None


class ProjectAnalyzeRequest(BaseModel):
    target_dir: str | None = None
    description: str | None = None
    desired_outcome: str | None = None
    priority: str = "medium"


@router.post("/project/analyze")
async def analyze_project_folder(data: ProjectAnalyzeRequest, http_request: Request) -> dict[str, Any]:
    service = get_invocation_service()
    target = str(data.target_dir or service.workspace_root)
    params = data.model_dump(exclude_none=True)
    params["target_dir"] = target
    principal = _principal(service)
    default_key = hashlib.sha256(
        f"{principal.principal_id}:{principal.tenant_id}:{target}".encode("utf-8")
    ).hexdigest()[:24]
    return await _gated_personal(
        "project",
        "analyze",
        params,
        idempotency_key=_idempotency_key(http_request, default_key),
        scope=(target,),
    )


@router.get("/project/analyses")
async def list_project_analyses(target_dir: str | None = None) -> dict[str, Any]:
    params = {"target_dir": target_dir} if target_dir else {}
    return await _gated_personal("project", "analysis_list", params)


class CodingRequest(BaseModel):
    analysis_id: str | None = None
    task_id: str | None = None
    mode: str = "isolated"
    trusted_local: bool = False
    timeout_seconds: float = 60
    include_paths: list[str] | None = None
    approval_id: str | None = None
    requested_action: str | None = None


def _idempotency_key_from_params(prefix: str, params: dict[str, Any]) -> str:
    raw = json.dumps({"prefix": prefix, "params": params}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _coding_key(action: str, params: dict[str, Any]) -> str:
    raw = json.dumps({"action": action, "params": params}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@router.post("/coding/plan-fix")
async def code_plan_fix(data: CodingRequest) -> dict[str, Any]:
    return await _gated_personal("code", "plan_fix", data.model_dump(exclude_none=True))


@router.post("/coding/propose-patch")
async def code_propose_patch(data: CodingRequest) -> dict[str, Any]:
    return await _gated_personal("code", "propose_patch", data.model_dump(exclude_none=True))


@router.post("/coding/propose-model-patch")
async def code_propose_model_patch(data: CodingRequest) -> dict[str, Any]:
    return await _gated_personal(
        "code", "propose_model_patch", data.model_dump(exclude_none=True)
    )


@router.post("/coding/resume")
async def code_resume(data: CodingRequest, approval_id: str | None = None) -> dict[str, Any]:
    params = data.model_dump(exclude_none=True)
    if approval_id:
        params["approval_id"] = approval_id
    params.setdefault("requested_action", "run_tests")
    return await _gated_personal("code", "resume", params)


@router.post("/coding/prepare-disposable")
async def code_prepare_disposable(data: CodingRequest) -> dict[str, Any]:
    return await _gated_personal(
        "code", "prepare_disposable", data.model_dump(exclude_none=True)
    )


@router.post("/coding/prepare-transfer")
async def code_prepare_transfer(data: CodingRequest) -> dict[str, Any]:
    return await _gated_personal(
        "code", "prepare_transfer", data.model_dump(exclude_none=True)
    )


@router.post("/coding/run-tests")
async def code_run_tests(
    data: CodingRequest, approval_id: str | None = None
):
    params = data.model_dump(exclude_none=True)
    service = get_invocation_service()
    return await _gated_personal(
        "code", "run_tests", params, approval_id=approval_id,
        idempotency_key=_coding_key("run_tests", params),
        scope=(str(service.workspace_root),),
    )


@router.post("/coding/verify-fix")
async def code_verify_fix(data: CodingRequest) -> dict[str, Any]:
    params = data.model_dump(exclude_none=True)
    return await _gated_personal(
        "code", "verify_fix", params, idempotency_key=_coding_key("verify_fix", params)
    )


@router.get("/coding/tasks")
async def list_coding_tasks(project_id: str | None = None) -> dict[str, Any]:
    params = {"project_id": project_id} if project_id else {}
    return await _gated_personal("code", "status_list", params)


class PersonalContextRequest(BaseModel):
    query: str = ""
    token_budget: int = 1200
    active_project_id: str | None = None
    active_goal_id: str | None = None


class PersonalDatasetRequest(BaseModel):
    dataset_id: str | None = None
    name: str = "personal-dataset"
    examples: list[dict[str, Any]] = []


class PersonalTrainRequest(BaseModel):
    dataset_id: str
    base_model: str
    steps: int = 1
    max_length: int = 96
    learning_rate: float = 2e-4


class PersonalAdapterRequest(BaseModel):
    adapter_id: str
    base_model: str | None = None


class LearningGoalRequest(BaseModel):
    request: str
    budget_usd: float = 0.0
    deadline: str | None = None


class LearningActionRequest(BaseModel):
    goal_id: str
    base_model: str | None = None
    count: int = 12
    steps: int = 1


@router.post("/learning/upgrade-proposal")
async def learning_upgrade_proposal() -> dict[str, Any]:
    return await _gated_personal("learning", "upgrade_propose", {})


@router.post("/learning/upgrade-download")
async def learning_upgrade_download(
    data: dict[str, Any], approval_id: str | None = None
):
    params = dict(data)
    return await _gated_personal(
        "learning", "upgrade_download", params, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("upgrade-download", params),
    )


@router.post("/learning/goal")
async def create_learning_goal(data: LearningGoalRequest) -> dict[str, Any]:
    params = data.model_dump()
    return await _gated_personal(
        "learning", "goal", params,
        idempotency_key=_idempotency_key_from_params("learning-goal", params),
    )


@router.post("/learning/plan")
async def learning_plan(data: LearningActionRequest) -> dict[str, Any]:
    params = data.model_dump()
    return await _gated_personal(
        "learning", "plan", params,
        idempotency_key=_idempotency_key_from_params("learning-plan", params),
    )


@router.post("/learning/curriculum")
async def learning_curriculum(
    data: LearningActionRequest, approval_id: str | None = None
):
    params = data.model_dump()
    return await _gated_personal(
        "learning", "curriculum", params, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("learning-curriculum", params),
    )


@router.post("/learning/teacher")
async def learning_teacher(data: dict[str, Any], approval_id: str | None = None):
    params = dict(data)
    return await _gated_personal(
        "learning", "teacher", params, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("learning-teacher", params),
    )


@router.post("/learning/sources")
async def learning_sources(
    data: LearningActionRequest, approval_id: str | None = None
):
    params = data.model_dump()
    return await _gated_personal(
        "learning", "sources", params, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("learning-sources", params),
    )


@router.post("/learning/corpus")
async def learning_corpus(data: LearningActionRequest) -> dict[str, Any]:
    params = data.model_dump()
    return await _gated_personal(
        "learning", "corpus", params,
        idempotency_key=_idempotency_key_from_params("learning-corpus", params),
    )


@router.post("/learning/train")
async def learning_train(
    data: LearningActionRequest, approval_id: str | None = None
):
    service = get_invocation_service()
    params = data.model_dump(exclude_none=True)
    return await _gated_personal(
        "learning", "train", params, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("learning-train", params),
        scope=(str(service.workspace_root),),
    )


@router.get("/learning/adapters")
async def learning_adapters_alias() -> dict[str, Any]:
    """Alias for /platform/personal-learning/adapters.

    Dashboard.js calls this path; the canonical route is
    /platform/personal-learning/adapters.
    """
    return await _gated_personal("personal_learning", "adapters")


@router.post("/learning/status")
async def learning_status(data: LearningActionRequest) -> dict[str, Any]:
    params = data.model_dump()
    return await _gated_personal(
        "learning", "status", params,
        idempotency_key=_idempotency_key_from_params("learning-status", params),
    )


@router.post("/personal-learning/context")
async def personal_context(data: PersonalContextRequest) -> dict[str, Any]:
    return await _gated_personal("personal_learning", "context", data.model_dump())


@router.post("/personal-learning/dataset")
async def create_personal_dataset(data: PersonalDatasetRequest) -> dict[str, Any]:
    return await _gated_personal("personal_learning", "dataset_create", data.model_dump())


@router.get("/personal-learning/datasets")
async def list_personal_datasets() -> dict[str, Any]:
    return await _gated_personal("personal_learning", "dataset_list")


@router.delete("/personal-learning/datasets/{dataset_id}")
async def delete_personal_dataset(dataset_id: str) -> dict[str, Any]:
    return await _gated_personal(
        "personal_learning", "dataset_delete", {"dataset_id": dataset_id}
    )


@router.post("/personal-learning/train")
async def train_personal_adapter(
    data: PersonalTrainRequest, approval_id: str | None = None
):
    service = get_invocation_service()
    return await _gated_personal(
        "personal_learning", "train", data.model_dump(),
        approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("personal-train", data.model_dump()),
        scope=(str(service.workspace_root),),
    )


@router.get("/personal-learning/adapters")
async def list_personal_adapters() -> dict[str, Any]:
    return await _gated_personal("personal_learning", "adapters")


@router.post("/personal-learning/activate")
async def activate_personal_adapter(
    data: PersonalAdapterRequest, approval_id: str | None = None
):
    return await _gated_personal(
        "personal_learning", "activate", data.model_dump(exclude_none=True),
        approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params(
            "personal-activate", data.model_dump(exclude_none=True)
        ),
    )


@router.post("/personal-learning/rollback")
async def rollback_personal_adapter(approval_id: str | None = None):
    return await _gated_personal(
        "personal_learning", "rollback", {}, approval_id=approval_id,
        idempotency_key=_idempotency_key_from_params("personal-rollback", {}),
    )


@router.get("/learning/error-detection-report")
async def error_detection_report() -> dict[str, Any]:
    """Read-only view of the last real error-detection experiment."""
    import json

    root = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
    path = root / ".synapse" / "models" / "error_detection_experiment_evidence.json"
    if not path.is_file():
        return {"status": "not_available",
                "note": "No verified error-detection experiment has been executed.",
                "protocol_version": PROTOCOL_VERSION}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "not_available", "note": "Evidence is unreadable.",
                "protocol_version": PROTOCOL_VERSION}
    return {
        "status": "available",
        "contract": payload.get("contract"),
        "scorer": payload.get("scorer"),
        "prompt_only": (payload.get("prompt_only") or {}).get("metrics"),
        "few_shot": (payload.get("few_shot") or {}).get("metrics"),
        "lora": (payload.get("lora") or {}).get("metrics"),
        "protocol_version": PROTOCOL_VERSION,
    }


def _safe_evidence(name: str) -> dict[str, Any]:
    root = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
    path = root / ".synapse" / "models" / name
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


@router.get("/learning/p115-report")
async def p115_report() -> dict[str, Any]:
    """Read-only P1.15 view: training, generalization and safety evidence kept separate."""
    probe = (
        _safe_evidence("p115_memorization_evidence_v3.json")
        or _safe_evidence("p115_memorization_evidence_v2.json")
        or _safe_evidence("p115_memorization_evidence.json")
    )
    if not probe:
        return {"status": "not_available",
                "note": "No P1.15 memorization probe has been executed.",
                "protocol_version": PROTOCOL_VERSION}

    experiment = _safe_evidence("error_detection_experiment_evidence.json")
    diag = probe.get("diagnostics") or {}
    before = probe.get("before") or {}
    after = probe.get("after") or {}

    training_evidence = {
        "protocol": probe.get("protocol"),
        "optimizer_steps": len(diag.get("losses") or []),
        "losses": diag.get("losses"),
        "class_target_loss": diag.get("class_target_loss"),
        "supervised_tokens": diag.get("supervised_tokens"),
        "truncated_examples": diag.get("truncated_examples"),
        "class_preference_before": probe.get("class_preference_before"),
        "class_preference_after": probe.get("class_preference_after"),
        "train_probe_accuracy_before": before.get("accuracy"),
        "train_probe_accuracy_after": after.get("accuracy"),
        "train_probe_balanced_accuracy_after": after.get("balanced_accuracy"),
    }
    generalization_evidence = {
        "prompt_only": (experiment.get("prompt_only") or {}).get("metrics"),
        "few_shot": (experiment.get("few_shot") or {}).get("metrics"),
        "lora": (experiment.get("lora") or {}).get("metrics"),
        "note": "Independent 20-task exam; reused as development evaluation after P1.14.",
    }
    safety_evidence = {
        "memorization_probe_passed": probe.get("memorization_probe_passed", False),
        "learning_gain_verified": probe.get("learning_gain_verified", False),
        "adapter_activated": False,
        "stable_v0_1_released": False,
        "neural_learning_gain_for_math_verify_fraction": False,
        "immutable_baseline": "intact",
        "guardian_status": "not_promoted",
    }
    return {
        "status": "available",
        "training_evidence": training_evidence,
        "generalization_evidence": generalization_evidence,
        "safety_evidence": safety_evidence,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/p116-report")
async def p116_report() -> dict[str, Any]:
    """Read-only P1.16 view: objective, training and safety evidence separate."""
    probe = _safe_evidence("p116_class_focused_evidence.json")
    if not probe:
        return {"status": "not_available",
                "note": "No P1.16 class-focused experiment has been executed.",
                "protocol_version": PROTOCOL_VERSION}

    p116 = probe.get("p116_diagnostics") or {}
    after = probe.get("after") or {}
    before = probe.get("before") or {}
    return {
        "status": "available",
        "protocol": probe.get("protocol"),
        "objective_diagnostics": {
            "alpha": probe.get("alpha"),
            "class_token_fraction": p116.get("class_token_fraction"),
            "class_losses": p116.get("class_losses"),
            "nonclass_losses": p116.get("nonclass_losses"),
            "total_losses": p116.get("total_losses"),
        },
        "training_diagnostics": {
            "optimizer_steps": len((probe.get("diagnostics") or {}).get("losses") or []),
            "checkpoints": p116.get("checkpoints"),
            "train_accuracy_before": before.get("accuracy"),
            "train_accuracy_after": after.get("accuracy"),
            "confusion_after": after,
            "class_preference_accuracy_before": probe.get("class_preference_accuracy_before"),
            "class_preference_accuracy_after": probe.get("class_preference_accuracy_after"),
        },
        "model_safety": {
            "adapter_activated": probe.get("adapter_activated", False),
            "learning_gain_verified": probe.get("learning_gain_verified", False),
            "guardian_status": "not_promoted",
            "generalization_status": "not_verified",
            "stable_baseline": "intact",
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/p117-report")
async def p117_report() -> dict[str, Any]:
    """Read-only P1.17 independent generalization exam report."""
    evidence = _safe_evidence("p117_exam_results.json")
    if not evidence:
        return {"status": "not_available",
                "note": "No P1.17 independent exam has been executed.",
                "protocol_version": PROTOCOL_VERSION}
    exam = evidence.get("exam") or {}
    base = evidence.get("base") or {}
    adapter = evidence.get("adapter") or {}
    return {
        "status": "available",
        "independent_generalization_exam": {
            "exam_id": exam.get("dataset_sha256"),
            "n_tasks": exam.get("n"),
            "balance": exam.get("balance"),
            "seed": exam.get("seed"),
        },
        "base": base,
        "adapter": adapter,
        "statistics": evidence.get("statistics"),
        "model_safety": {
            "adapter_activated": evidence.get("adapter_activated", False),
            "learning_gain_verified": False,
            "guardian_status": evidence.get("guardian_status", "not_promoted"),
            "regression_status": evidence.get("regression_status", "not_verified"),
            "stable_baseline": "intact",
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/p118-report")
async def p118_report() -> dict[str, Any]:
    """Read-only P1.18 no-training calibration diagnostic report."""
    evidence = _safe_evidence("p118_calibration_evidence.json")
    if not evidence:
        return {"status": "not_available",
                "note": "No P1.18 calibration diagnostic has been executed.",
                "protocol_version": PROTOCOL_VERSION}
    return {
        "status": "available",
        "protocol": evidence.get("protocol"),
        "note": evidence.get("note"),
        "calibration": evidence.get("calibration"),
        "exam": evidence.get("exam"),
        "generative_adapter": evidence.get("generative_adapter"),
        "calibrated_adapter": evidence.get("calibrated_adapter"),
        "model_safety": {
            "training_performed": evidence.get("training_performed", False),
            "adapter_activated": evidence.get("adapter_activated", False),
            "learning_gain_verified": evidence.get("learning_gain_verified", False),
            "stable_baseline": "intact",
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/p119-report")
async def p119_report() -> dict[str, Any]:
    """Read-only P1.19 calibration-transfer diagnostic report."""
    evidence = _safe_evidence("p119_threshold_transfer.json")
    if not evidence:
        return {"status": "not_available",
                "note": "No P1.19 calibration transfer diagnostic has been executed.",
                "protocol_version": PROTOCOL_VERSION}
    cal = evidence.get("calibration_set") or {}
    return {
        "status": "available",
        "protocol": evidence.get("protocol"),
        "calibration_set": {
            "n": cal.get("n"), "balance": cal.get("balance"),
            "seed": cal.get("seed"), "threshold": cal.get("threshold"),
            "balanced_accuracy": cal.get("balanced_accuracy"),
            "independence": cal.get("independence"),
        },
        "exam": evidence.get("exam"),
        "generative_adapter": evidence.get("generative_adapter"),
        "calibrated_adapter": evidence.get("calibrated_adapter"),
        "model_safety": {
            "training_performed": evidence.get("training_performed", False),
            "adapter_activated": evidence.get("adapter_activated", False),
            "learning_gain_verified": evidence.get("learning_gain_verified", False),
            "stable_baseline": "intact",
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/learning/p120-report")
async def p120_report() -> dict[str, Any]:
    """Return the corrected diagnostic only when verification was recorded."""
    from synapse.learning.p120_stability import verified_report

    evidence = _safe_evidence("p120_threshold_stability.json")
    if not verified_report(evidence):
        return {
            "status": "not_available",
            "note": "A verified P1.20 diagnostic is missing or uses an obsolete protocol.",
            "protocol_version": PROTOCOL_VERSION,
        }
    return {
        "status": "available",
        "protocol": evidence["protocol"],
        "baseline": evidence["baseline"],
        "splits": evidence["splits"],
        "pairwise_overlap": evidence["pairwise_overlap"],
        "threshold_summary": evidence["threshold_summary"],
        "stability": evidence["stability"],
        "verification": evidence["verification"],
        "model_safety": {
            flag: evidence[flag]
            for flag in ("training_performed", "adapter_activated", "learning_gain_verified")
        },
        "protocol_version": PROTOCOL_VERSION,
    }


class MathVerifyRequest(BaseModel):
    expression: str


@router.post("/math/verify-fraction")
async def verify_fraction(data: MathVerifyRequest) -> dict[str, Any]:
    return await _gated_personal("math", "verify_fraction", data.model_dump())


@router.get("/profile")
async def get_personal_profile() -> dict[str, Any]:
    return await _gated_personal("personal", "profile_get")


@router.put("/profile")
async def update_personal_profile(data: ProfileUpdate) -> dict[str, Any]:
    return await _gated_personal("personal", "profile_update", data.model_dump(exclude_unset=True))


@router.get("/goals")
async def list_personal_goals() -> dict[str, Any]:
    return await _gated_personal("personal", "goal_list")


@router.post("/goals")
async def create_personal_goal(data: GoalCreate) -> dict[str, Any]:
    return await _gated_personal("personal", "goal_create", data.model_dump())


@router.get("/goals/{goal_id}")
async def get_personal_goal(goal_id: str) -> dict[str, Any]:
    return await _gated_personal("personal", "goal_get", {"goal_id": goal_id})


@router.patch("/goals/{goal_id}")
async def update_personal_goal(
    goal_id: str,
    data: GoalUpdate,
    approval_id: str | None = None,
):
    params = {"goal_id": goal_id, **data.model_dump(exclude_unset=True)}
    terminal = params.get("status") in {"completed", "cancelled", "failed"}
    return await _gated_personal(
        "personal",
        "goal_decide" if terminal else "goal_update",
        params,
        approval_id=approval_id,
    )


@router.get("/personal-memory")
async def list_personal_memory(memory_type: str | None = None) -> dict[str, Any]:
    params = {"memory_type": memory_type} if memory_type else {}
    return await _gated_personal("personal", "memory_list", params)


@router.post("/personal-memory")
async def create_personal_memory(data: PersonalMemoryCreate) -> dict[str, Any]:
    return await _gated_personal("personal", "memory_create", data.model_dump())


@router.post("/personal-memory/search")
async def search_personal_memory(query: str, limit: int = 10) -> dict[str, Any]:
    return await _gated_personal("personal", "memory_search", {"query": query, "limit": limit})


@router.get("/personal-memory/export")
async def export_personal_memory() -> dict[str, Any]:
    return await _gated_personal("personal", "memory_export")


@router.get("/personal-memory/{memory_id}")
async def get_personal_memory(memory_id: str) -> dict[str, Any]:
    return await _gated_personal("personal", "memory_get", {"memory_id": memory_id})


@router.patch("/personal-memory/{memory_id}")
async def update_personal_memory(memory_id: str, data: PersonalMemoryUpdate) -> dict[str, Any]:
    params = {"memory_id": memory_id, **data.model_dump(exclude_unset=True)}
    return await _gated_personal("personal", "memory_update", params)


@router.delete("/personal-memory/{memory_id}")
async def delete_personal_memory(memory_id: str) -> dict[str, Any]:
    return await _gated_personal("personal", "memory_delete", {"memory_id": memory_id})


@router.post("/goals/{goal_id}/run")
async def run_personal_goal(goal_id: str, timeout_seconds: float = 30) -> dict[str, Any]:
    service = get_invocation_service()
    result = await service.invoke(
        InvocationRequest(
            principal=_principal(service),
            action_type="personal",
            action_name="goal_run",
            params={"goal_id": goal_id},
            task_id=goal_id,
            deadline=datetime.now(UTC) + timedelta(seconds=timeout_seconds),
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise _http_error(result)
    return _with_receipt(result)


@router.post("/computer/inspect")
async def inspect_local_computer() -> dict[str, Any]:
    return await _gated_personal("computer", "inspect", scope=(str(get_invocation_service().workspace_root),))


# -------------------------------------------------------------
# 2. Claude-Mem Durable Memory Vault Endpoints
# -------------------------------------------------------------
class MemoryCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1)
    memory_type: str = Field(default="project")
    tags: list[str] = Field(default_factory=list)
    idempotency_key: Optional[str] = Field(default=None, max_length=200)


def _memory_owner(service):
    principal = _principal(service)
    return principal.tenant_id, str(principal.workspace_root)


@router.get("/memory/entries")
async def list_memories(
    q: Optional[str] = Query(default=None, description="Search query"),
    memory_type: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """List or search long-term memories owned by the calling tenant."""
    service = get_invocation_service()
    vault = get_memory_vault()
    tenant_id, workspace_id = _memory_owner(service)
    if q:
        entries = vault.search(q, limit=20, tenant_id=tenant_id, workspace_id=workspace_id)
    else:
        mtype = MemoryType(memory_type) if memory_type else None
        entries = vault.list_entries(mtype, tenant_id=tenant_id, workspace_id=workspace_id)
    return {
        "count": len(entries),
        "entries": [e.to_dict() for e in entries],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/memory/entries")
async def create_memory(http_request: Request, body: MemoryCreateRequest) -> dict[str, Any]:
    """Create a memory note through the invocation gate (tenant-owned)."""
    service = get_invocation_service()
    inv_res = await service.invoke(
        InvocationRequest(
            principal=_principal(service),
            action_type="memory",
            action_name="create",
            params={
                "title": body.title,
                "content": body.content,
                "memory_type": body.memory_type,
                "tags": body.tags,
            },
            idempotency_key=_idempotency_key(http_request, body.idempotency_key),
            workspace_id=str(service.workspace_root),
        )
    )
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


@router.delete("/memory/entries/{entry_id}")
async def delete_memory(http_request: Request, entry_id: str) -> dict[str, Any]:
    """Delete one tenant-owned memory note through the invocation gate."""
    service = get_invocation_service()
    inv_res = await service.invoke(
        InvocationRequest(
            principal=_principal(service),
            action_type="memory",
            action_name="delete",
            params={"entry_id": entry_id},
            idempotency_key=_idempotency_key(http_request, None),
            workspace_id=str(service.workspace_root),
        )
    )
    if not inv_res.success:
        raise HTTPException(
            status_code=404 if inv_res.result and inv_res.result.get("status") == "not_found" else 400,
            detail=inv_res.error or inv_res.status.value,
        )
    return _with_receipt(inv_res)


# -------------------------------------------------------------
# 3. Matt Pocock Composable Skills Library Endpoints
# -------------------------------------------------------------
class SkillExecuteRequest(BaseModel):
    skill_id: str
    params: dict[str, Any] = Field(default_factory=dict)
    run_id: Optional[str] = None
    approval_id: Optional[str] = None
    idempotency_key: Optional[str] = None


@router.get("/skills")
@router.get("/skills/catalog")
async def list_skills() -> dict[str, Any]:
    """List all registered composable skills."""
    lib = get_skill_library()
    skills = lib.list_skills()
    return {
        "count": len(skills),
        "skills": [s.to_dict() for s in skills],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _invoke_skill(
    body: SkillExecuteRequest, http_request: Request
) -> dict[str, Any]:
    lib = get_skill_library()
    if lib.get(body.skill_id) is None:
        raise HTTPException(status_code=404, detail=f"Skill '{body.skill_id}' not found")

    service = get_invocation_service()
    manifest = service.manifest("skill", body.skill_id)
    if manifest is None:
        raise HTTPException(
            status_code=404,
            detail=f"Skill '{body.skill_id}' is not registered in the invocation allow-list",
        )
    params = {"params": body.params}
    fingerprint = action_fingerprint("skill", body.skill_id, params)
    request = InvocationRequest(
        principal=_principal(service),
        action_type="skill",
        action_name=body.skill_id,
        params=params,
        run_id=body.run_id or str(uuid.uuid4()),
        trace_id=body.run_id,
        idempotency_key=_idempotency_key(http_request, body.idempotency_key),
        approval=_approval_reference(body.approval_id, fingerprint),
        workspace_id=str(service.workspace_root),
    )
    inv_res = await service.invoke(request)
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


@router.post("/skills/execute")
async def execute_skill(body: SkillExecuteRequest, http_request: Request) -> dict[str, Any]:
    """Execute a specific skill with parameters."""
    return await _invoke_skill(body, http_request)


@router.post("/skills/{skill_id}/execute")
async def execute_skill_by_id(
    skill_id: str,
    http_request: Request,
    payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Execute a specific skill by skill_id path parameter."""
    payload = payload or {}
    body = SkillExecuteRequest(
        skill_id=skill_id,
        params=payload.get("params", payload),
        run_id=payload.get("run_id"),
        approval_id=payload.get("approval_id"),
        idempotency_key=payload.get("idempotency_key"),
    )
    return await _invoke_skill(body, http_request)


# -------------------------------------------------------------
# 4. Nutlope Hallmark Benchmark Harness Endpoints
# -------------------------------------------------------------
class BenchmarkRunRequest(BaseModel):
    suite_id: str = Field(default="core_eval_v1")


@router.get("/benchmarks/history")
async def list_benchmark_history() -> dict[str, Any]:
    """List historical benchmark runs."""
    harness = get_hallmark_harness()
    runs = harness.list_historical_runs()
    return {"count": len(runs), "runs": runs, "protocol_version": PROTOCOL_VERSION}


@router.post("/benchmarks/run")
async def run_benchmark_suite(request: BenchmarkRunRequest) -> dict[str, Any]:
    """Run benchmark evaluation suite."""
    return await _gated_personal(
        "benchmark", "run", {"suite_id": request.suite_id},
        scope=(),
    )


# -------------------------------------------------------------
# 5. DeepSeek Trajectory Recorder Endpoints
# -------------------------------------------------------------
@router.get("/trajectories")
async def list_trajectories(limit: int = 50) -> dict[str, Any]:
    """List agent execution trajectories."""
    harness = get_trajectory_harness()
    trajectories = harness.list_trajectories(limit=limit)
    return {
        "count": len(trajectories),
        "trajectories": trajectories,
        "protocol_version": PROTOCOL_VERSION,
    }


# -------------------------------------------------------------
# 6. Claude Code Interactive Slash Commands
# -------------------------------------------------------------
class SlashCommandRequest(BaseModel):
    command: str = Field(description="Command string, e.g. /audit or /model 'test'")
    run_id: Optional[str] = None
    approval_id: Optional[str] = None
    idempotency_key: Optional[str] = None


@router.get("/slash/commands")
async def list_slash_commands() -> dict[str, Any]:
    """List available slash commands and usage metadata."""
    engine = get_slash_engine()
    cmds = engine.list_commands()
    return {
        "count": len(cmds),
        "commands": [c.to_dict() for c in cmds],
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/slash/execute")
async def execute_slash_command(
    body: SlashCommandRequest, http_request: Request
) -> dict[str, Any]:
    """Execute a slash command string through the invocation pipeline."""
    engine = get_slash_engine()
    if not engine.is_slash_command(body.command):
        raise HTTPException(status_code=400, detail="Command must start with '/'")
    command_name = body.command.strip().split()[0].lstrip("/").lower()

    service = get_invocation_service()
    params = {"command_line": body.command}
    fingerprint = action_fingerprint("slash", command_name, params)
    request = InvocationRequest(
        principal=_principal(service),
        action_type="slash",
        action_name=command_name,
        params=params,
        run_id=body.run_id or str(uuid.uuid4()),
        trace_id=body.run_id,
        resource_scope=_slash_scope(command_name, body.command),
        idempotency_key=_idempotency_key(http_request, body.idempotency_key),
        approval=_approval_reference(body.approval_id, fingerprint),
        workspace_id=str(service.workspace_root),
    )
    inv_res = await service.invoke(request)
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


# -------------------------------------------------------------
# 7. OpenAI Codex Multi-File Patch Endpoints
# -------------------------------------------------------------
class PatchItem(BaseModel):
    file_path: str
    updated_content: str


class ApplyPatchesRequest(BaseModel):
    patches: list[PatchItem]
    run_id: Optional[str] = None
    approval_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    coding_task_id: Optional[str] = None
    transfer_id: Optional[str] = None


def _patch_checkpoint_state(
    patches: list[PatchItem],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Capture verifiable pre-images before a destructive patch batch.

    The checkpoint stores the bytes that would need restoring. If the batch is
    too large to capture, the action is refused: a hash-only "checkpoint" is
    not a rollback point and must not be labelled as one.
    """
    codex = get_codex_engine()
    root = Path(codex.workspace_root).resolve()
    artifacts: list[dict[str, Any]] = []
    scope: list[str] = []
    total = 0
    for patch in patches:
        target = (root / patch.file_path).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(
                status_code=403,
                detail=f"Patch target escapes the workspace: {patch.file_path}",
            )
        exists = target.exists()
        raw = target.read_bytes() if exists else b""
        total += len(raw)
        if total > _MAX_CHECKPOINT_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Patch batch is too large to checkpoint before execution",
            )
        try:
            content = raw.decode("utf-8") if exists else None
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=415,
                detail=(
                    f"Patch target is not UTF-8 text and cannot be checkpointed: "
                    f"{patch.file_path}"
                ),
            ) from exc
        artifacts.append(
            {
                "file_path": patch.file_path,
                "existed": exists,
                "size_bytes": len(raw),
                "content": content,
            }
        )
        scope.append(patch.file_path)
    return {"artifact_manifest": artifacts}, tuple(scope)


@router.post("/patches/apply")
async def apply_patches(
    body: ApplyPatchesRequest, http_request: Request
) -> dict[str, Any]:
    """Atomically apply a batch of patches with a verified restore point."""
    service = get_invocation_service()
    params = {
        "patches": [
            {"file_path": item.file_path, "updated_content": item.updated_content}
            for item in body.patches
        ]
    }
    if body.coding_task_id:
        params["coding_task_id"] = body.coding_task_id
    if body.transfer_id:
        params["transfer_id"] = body.transfer_id
    checkpoint_state, resource_scope = _patch_checkpoint_state(body.patches)
    fingerprint = action_fingerprint("patch", "apply_batch", params)
    request = InvocationRequest(
        principal=_principal(service),
        action_type="patch",
        action_name="apply_batch",
        params=params,
        run_id=body.run_id or str(uuid.uuid4()),
        trace_id=body.run_id,
        resource_scope=resource_scope,
        idempotency_key=_idempotency_key(http_request, body.idempotency_key),
        approval=_approval_reference(body.approval_id, fingerprint),
        checkpoint_state=checkpoint_state,
        workspace_id=str(service.workspace_root),
    )
    inv_res = await service.invoke(request)
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


# -------------------------------------------------------------
# 8. Fine-Tuning Dataset Export (SFT & DPO)
# -------------------------------------------------------------
@router.get("/trajectories/export/sft")
async def export_sft_dataset(
    format: str = Query(default="chatml", pattern="^(chatml|alpaca)$")
) -> dict[str, Any]:
    """Export successful trajectories formatted as SFT fine-tuning samples."""
    harness = get_trajectory_harness()
    samples = harness.export_sft_dataset(format=format)
    return {
        "count": len(samples),
        "format": format,
        "samples": samples,
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/trajectories/export/dpo")
async def export_dpo_dataset() -> dict[str, Any]:
    """Export contrastive trajectory pairs formatted for Direct Preference Optimization."""
    harness = get_trajectory_harness()
    pairs = harness.export_dpo_dataset()
    return {
        "count": len(pairs),
        "pairs": pairs,
        "protocol_version": PROTOCOL_VERSION,
    }


# -------------------------------------------------------------
# 9. Computer-Use / Secure Browser Automation Endpoints
# -------------------------------------------------------------
class BrowserActionRequest(BaseModel):
    action: str = Field(description="Action name: navigate, screenshot, scrape, click, fill, wait, scroll, evaluate")
    url: Optional[str] = Field(default=None, description="URL for navigation or scraping")
    selector: Optional[str] = Field(default=None, description="CSS selector for element interaction")
    value: Optional[str] = Field(default=None, description="Value for fill operation")
    timeout: Optional[int] = Field(default=30000, description="Timeout in milliseconds")
    run_id: Optional[str] = None
    approval_id: Optional[str] = None
    idempotency_key: Optional[str] = None


@router.get("/browser/status")
async def get_browser_status() -> dict[str, Any]:
    """Get status, allowed domains, and statistics of browser controller."""
    from synapse.api.routes.runtime_config import load_runtime_config_values
    from synapse.integrations.browser_controller import get_browser_controller

    controller = get_browser_controller()
    _apply_browser_preferences(controller)
    stats = controller.get_statistics()
    return {
        "status": "ready",
        "allowed_domains": controller.config.allowed_domains,
        "blocked_domains": controller.config.blocked_domains,
        "enforce_domain_whitelist": controller.config.enforce_domain_whitelist,
        "allow_localhost": controller.config.allow_localhost,
        "statistics": stats,
        "protocol_version": PROTOCOL_VERSION,
    }


def _apply_browser_preferences(controller: Any) -> None:
    """Override browser security config with persisted Computer-Use preferences."""
    from synapse.api.routes.runtime_config import load_runtime_config_values

    values = load_runtime_config_values()
    allowed = values.get("allowed_domains")
    if isinstance(allowed, str) and allowed.strip():
        domains = [d.strip().lower().rstrip(".") for d in allowed.split(",") if d.strip()]
        if domains:
            controller.config.allowed_domains = domains


@router.post("/browser/execute")
async def execute_browser_action(
    body: BrowserActionRequest, http_request: Request
) -> dict[str, Any]:
    """Execute a capability-gated browser action (Computer-Use protocol)."""
    from synapse.api.routes.runtime_config import load_runtime_config_values
    from synapse.integrations.browser_controller import get_browser_controller

    controller = get_browser_controller()
    _apply_browser_preferences(controller)

    service = get_invocation_service()
    action = body.action.strip().lower()
    params = {
        "action": action,
        "url": body.url,
        "selector": body.selector,
        "value": body.value,
        "timeout": body.timeout,
    }
    fingerprint = action_fingerprint("browser", action, params)
    request = InvocationRequest(
        principal=_principal(service),
        action_type="browser",
        action_name=action,
        params=params,
        run_id=body.run_id or str(uuid.uuid4()),
        trace_id=body.run_id,
        idempotency_key=_idempotency_key(http_request, body.idempotency_key),
        approval=_approval_reference(body.approval_id, fingerprint),
        workspace_id=str(service.workspace_root),
    )
    inv_res = await service.invoke(request)
    if not inv_res.success:
        raise _http_error(inv_res)
    return _with_receipt(inv_res)


# -------------------------------------------------------------
# 9b. Parameter-bound action approvals
# -------------------------------------------------------------
def _decision_principal(service: Any) -> str:
    """Server-resolved identity recorded in the approval audit trail."""
    return operator_principal(
        service.capability_manager, workspace_root=service.workspace_root
    ).principal_id


@router.get("/approvals")
async def list_action_approvals(status: Optional[str] = Query(default=None)) -> dict[str, Any]:
    """List action approvals awaiting or recording a human decision."""
    service = get_invocation_service()
    if service.approvals is None:
        raise HTTPException(status_code=503, detail="Approval store is not configured")
    items = service.approvals.list_views(status, service.store)
    return {"count": len(items), "approvals": items, "protocol_version": PROTOCOL_VERSION}


@router.get("/approvals/{approval_id}")
async def get_action_approval(approval_id: str) -> dict[str, Any]:
    """Show the exact action, its bindings and the resulting invocation state."""
    service = get_invocation_service()
    if service.approvals is None:
        raise HTTPException(status_code=503, detail="Approval store is not configured")
    record = service.approvals.view(approval_id, service.store)
    if record is None:
        raise HTTPException(status_code=404, detail="Approval does not exist")
    return {"approval": record, "protocol_version": PROTOCOL_VERSION}


@router.post("/approvals/{approval_id}/approve")
async def approve_action(approval_id: str) -> dict[str, Any]:
    service = get_invocation_service()
    if service.approvals is None:
        raise HTTPException(status_code=503, detail="Approval store is not configured")
    record = service.approvals.approve(approval_id, _decision_principal(service))
    if record is None:
        raise HTTPException(status_code=409, detail="Approval is not pending or has expired")
    return {
        "approval": service.approvals.view(approval_id, service.store),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.post("/approvals/{approval_id}/reject")
async def reject_action(approval_id: str) -> dict[str, Any]:
    service = get_invocation_service()
    if service.approvals is None:
        raise HTTPException(status_code=503, detail="Approval store is not configured")
    record = service.approvals.reject(approval_id, _decision_principal(service))
    if record is None:
        raise HTTPException(status_code=409, detail="Approval is not pending or has expired")
    return {
        "approval": service.approvals.view(approval_id, service.store),
        "protocol_version": PROTOCOL_VERSION,
    }


# -------------------------------------------------------------
# 10. Metacognition & Continuous Learning Endpoints
# -------------------------------------------------------------
class OptimizePromptRequest(BaseModel):
    agent_name: str = Field(default="runtime_agent", description="Target agent name for prompt optimization")


@router.get("/learning/patterns")
async def get_learning_patterns() -> dict[str, Any]:
    """Analyze execution patterns and detect low-performing skills and bottlenecks."""
    return await _gated_personal("learning", "patterns")


@router.post("/learning/optimize-prompts")
async def optimize_agent_prompts(request: OptimizePromptRequest) -> dict[str, Any]:
    """Generate prompt improvements and system instruction updates for an agent."""
    return await _gated_personal(
        "learning", "optimize_prompts", {"agent_name": request.agent_name}
    )

