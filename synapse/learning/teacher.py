"""Authorized cloud teacher execution through the existing OmniRouter.

Fail-closed by default: no provider is approved until an owner explicitly
records a verified terms revision and a permitted use. No API keys are stored
here; credentials remain in the existing CredentialStore.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.learning.autonomous import (
    LearningContractError, TeacherPolicy,
)

PROTOCOL_VERSION: str = "1.0"
PERMITTED_USES: frozenset[str] = frozenset({
    "synthetic_training_data", "training_other_model", "sample_filtering",
    "curriculum_planning", "distillation",
})


@dataclass(frozen=True)
class TeacherOutcome:
    status: str
    request_id: str
    provider_id: str
    model_id: str
    use: str
    response_hash: str
    tokens: int
    cost_confirmed: float | None
    cost_estimated: float | None
    generated_sample_ids: tuple[str, ...]
    receipt: dict[str, Any]
    error: str | None = None
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["generated_sample_ids"] = list(self.generated_sample_ids)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


class TeacherPolicyStore:
    """Durable owner-scoped policies; does not store credentials."""

    def __init__(self, workspace_root: str | Path | None = None):
        root = Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
        self.path = root / ".synapse" / "learning" / "teacher_policies.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def set(self, owner_id: str, policy: TeacherPolicy) -> dict[str, Any]:
        policy.validate(use="curriculum_planning")
        data = self._load()
        records = data.setdefault(owner_id, {})
        key = f"{policy.provider_id}:{policy.model_id}"
        record = {**policy.to_dict(), "approved_at": datetime.now(UTC).isoformat()}
        records[key] = record
        self._save(data)
        return record

    def get(self, owner_id: str, provider_id: str, model_id: str) -> TeacherPolicy | None:
        record = self._load().get(owner_id, {}).get(f"{provider_id}:{model_id}")
        if not record:
            return None
        clean = {k: v for k, v in record.items() if k != "approved_at"}
        return TeacherPolicy(**clean)


def execute_teacher_request(
    *,
    router: Any,
    policy: TeacherPolicy,
    use: str,
    prompt: str,
    request_id: str,
    sample_prefix: str = "teacher-sample",
) -> TeacherOutcome:
    """Run one bounded, authorized teacher request; never auto-fallback."""
    if router is None:
        return TeacherOutcome(
            status="teacher_unavailable", request_id=request_id,
            provider_id=policy.provider_id, model_id=policy.model_id, use=use,
            response_hash="", tokens=0, cost_confirmed=None, cost_estimated=None,
            generated_sample_ids=(), receipt={},
            error="no configured router for this provider",
        )
    try:
        policy.validate(use=use)
    except LearningContractError as exc:
        return TeacherOutcome(
            status="denied", request_id=request_id,
            provider_id=policy.provider_id, model_id=policy.model_id, use=use,
            response_hash="", tokens=0, cost_confirmed=None, cost_estimated=None,
            generated_sample_ids=(), receipt={}, error=str(exc),
        )
    requirements = {
        "provider": policy.provider_id,
        "model": policy.model_id,
        "local_only": False,
        "max_tokens": policy.max_tokens,
        "max_cost_usd": policy.max_cost_usd,
    }
    try:
        result = router.execute(
            task_description=f"synapse:teacher:{use}",
            prompt=prompt,
            requirements=requirements,
            refresh=False,
        )
        if hasattr(result, "__await__"):
            import asyncio
            result = asyncio.run(result)
    except Exception as exc:
        return TeacherOutcome(
            status="inference_failed", request_id=request_id,
            provider_id=policy.provider_id, model_id=policy.model_id, use=use,
            response_hash="", tokens=0, cost_confirmed=None, cost_estimated=None,
            generated_sample_ids=(), receipt={},
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
    if not isinstance(result, dict) or not result.get("success"):
        return TeacherOutcome(
            status="inference_failed", request_id=request_id,
            provider_id=policy.provider_id, model_id=policy.model_id, use=use,
            response_hash="", tokens=0, cost_confirmed=None, cost_estimated=None,
            generated_sample_ids=(), receipt=result if isinstance(result, dict) else {},
            error="provider reported unsuccessful response",
        )
    content = str(result.get("content", ""))
    usage = result.get("usage") or {}
    tokens = int(usage.get("total_tokens") or usage.get("output_tokens") or 0)
    estimated = float(result.get("cost_estimated") or 0.0) or None
    confirmed = float(result.get("cost_confirmed")) if result.get("cost_confirmed") is not None else None
    if estimated is not None and estimated > policy.max_cost_usd:
        return TeacherOutcome(
            status="budget_exceeded", request_id=request_id,
            provider_id=policy.provider_id, model_id=policy.model_id, use=use,
            response_hash=hashlib.sha256(content.encode()).hexdigest(), tokens=tokens,
            cost_confirmed=confirmed, cost_estimated=estimated,
            generated_sample_ids=(), receipt=result, error="estimated cost exceeds policy",
        )
    sample_ids = tuple(
        f"{sample_prefix}-{hashlib.sha256(content.encode()).hexdigest()[:8]}-{i}"
        for i in range(max(1, min(8, len(content) // 200)))
    )
    return TeacherOutcome(
        status="completed", request_id=request_id,
        provider_id=policy.provider_id, model_id=policy.model_id, use=use,
        response_hash=hashlib.sha256(content.encode()).hexdigest(),
        tokens=tokens, cost_confirmed=confirmed, cost_estimated=estimated,
        generated_sample_ids=sample_ids, receipt=result,
    )


__all__ = [
    "PERMITTED_USES", "PROTOCOL_VERSION", "TeacherOutcome",
    "TeacherPolicyStore", "execute_teacher_request",
]
