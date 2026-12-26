"""HTTP gate for managed agent task submit/cancel routes.

The record helpers are stubbed in-process: no external agent CLI, network call
or asyncio job is ever started. Only the InvocationService gate is under test.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.api

TASK_ID = "agent_task_test"
SUBMIT_BODY = {"agent": "codex", "task": "test"}
KNOWN_AGENTS = frozenset({"codex", "claude_code", "opencode"})


class _AwaitableRecord(dict):
    """A record dict usable by handlers that await (or do not await) helpers."""

    def __await__(self):
        async def _ready() -> dict[str, Any]:
            return dict(self)

        return _ready().__await__()


def _field(body: Any, name: str) -> Any:
    """Read one request field from a dict or from an AgentTaskRequest model."""
    if isinstance(body, dict):
        return body.get(name)
    return getattr(body, name, None)


class _Recorder:
    """In-memory replacement for the two lazily imported record helpers."""

    def __init__(self) -> None:
        self.session_id = ""
        self.submit_calls: list[tuple[Any, Any]] = []
        self.cancel_calls: list[str] = []
        self.records: list[dict[str, Any]] = []

    def submit(
        self,
        manager: Any,
        body: Any,
        *,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> _AwaitableRecord:
        self.submit_calls.append((session_id, body))
        agent = _field(body, "agent")
        task = str(_field(body, "task") or "")
        # Mirror the real record helper's validation: rejections are exceptions,
        # never a successful record with an error field inside it.
        if not task.strip():
            raise HTTPException(422, "Invalid task or acceptance criteria")
        if agent not in KNOWN_AGENTS:
            raise HTTPException(404, "Unknown agent")
        record = _AwaitableRecord(
            {
                "id": TASK_ID,
                "session_id": session_id or _field(body, "session_id") or self.session_id,
                "task": task.strip(),
                "success": True,
                "payload": {
                    "managed_agent": agent,
                    "model": _field(body, "model"),
                    "acceptance_criteria": _field(body, "acceptance_criteria") or [],
                    "timeout_seconds": _field(body, "timeout_seconds") or 120,
                },
            }
        )
        self.records.append(dict(record))
        return record

    def cancel(self, manager: Any, task_id: str, **kwargs: Any) -> _AwaitableRecord:
        self.cancel_calls.append(str(task_id))
        if not str(task_id).startswith("agent_task_"):
            raise ValueError("Agent task not found")
        return _AwaitableRecord({"id": str(task_id), "success": True})


class _FakeManager:
    """Minimal ManagedAgentRuns stand-in; it never starts asyncio jobs."""

    def __init__(self, store: WorkspaceStore, workspace: Any) -> None:
        self.store = store
        self.workspace = workspace
        self.active: dict[str, Any] = {}

    def recover_expired(self) -> None:
        return None


def _client(tmp_path, monkeypatch):
    import synapse.api.agent_runs as agent_runs
    import synapse.api.routes.tools_platform as tools_platform

    recorder = _Recorder()
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    # Keep the executor listing deterministic: no CLI discovery or network.
    monkeypatch.setattr(agent_runs, "detect_models", lambda: [], raising=False)
    # Patch before register_platform_actions so a lazy (or early) import of the
    # handler module can only ever see these stubs.
    monkeypatch.setattr(agent_runs, "submit_agent_task_record", recorder.submit, raising=False)
    monkeypatch.setattr(agent_runs, "cancel_agent_task_record", recorder.cancel, raising=False)

    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    workspace_store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    recorder.session_id = workspace_store.create_session("agent task gate")["id"]
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(workspace_store),
    )
    # TestClient without a lifespan never initializes app.state.managed_agent_runs.
    # The gate handler resolves service.managed_agent_runs first, so bind it here;
    # the app.state fallback is patched too for completeness.
    fake_manager = _FakeManager(workspace_store, tmp_path)
    service.managed_agent_runs = fake_manager
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    monkeypatch.setattr(tools_platform, "get_invocation_service", lambda: service)
    monkeypatch.setattr(app.state, "managed_agent_runs", fake_manager, raising=False)
    app.state.rate_limiter.reset()
    # _local_operator checks both the URL host and the loopback client address.
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    return client, service, recorder


def _submit_url(recorder: _Recorder) -> str:
    return f"/api/v1/sessions/{recorder.session_id}/agent-tasks"


def _cancel_url(task_id: str = TASK_ID) -> str:
    return f"/api/v1/tasks/{task_id}/cancel"


def _record_id(body: dict[str, Any]) -> str:
    """Find the created record id in a flat or wrapped handler result."""
    for key in ("id", "task_id"):
        value = body.get(key)
        if isinstance(value, str):
            return value
    for value in body.values():
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            return value["id"]
    raise AssertionError(f"no record id in response: {body}")


def test_agent_executors_is_read_only_and_keeps_loopback_check(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)

    response = client.get("/api/v1/agent-executors")
    assert response.status_code == 200, response.text
    assert "agents" in response.json()

    outside = client.get("/api/v1/agent-executors", headers={"host": "outside.example"})
    assert outside.status_code == 403

    assert recorder.submit_calls == []
    assert recorder.cancel_calls == []
    assert recorder.records == []
    assert service.approvals.store.list_all_tasks() == []


def test_submit_denied_without_agent_invoke_capability(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)
    service.capability_manager.revoke("agent:invoke")

    denied = client.post(_submit_url(recorder), json=SUBMIT_BODY)
    assert denied.status_code == 403, denied.text
    detail = denied.json()["detail"]
    assert detail["status"] == "denied"
    assert "agent:invoke" in str(detail["error"])
    assert recorder.submit_calls == []
    assert recorder.cancel_calls == []
    assert recorder.records == []


def test_submit_requires_approval_is_idempotent_and_executes_once(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)
    key = "agent-task-submit-1"

    pending = client.post(_submit_url(recorder), json=SUBMIT_BODY)
    assert pending.status_code == 403, pending.text
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert detail["requires_approval"] is True
    assert detail["approval_id"]
    assert recorder.submit_calls == []
    assert recorder.records == []

    assert service.approvals.approve(detail["approval_id"]) is not None

    params = {"approval_id": detail["approval_id"], "idempotency_key": key}
    headers = {"Idempotency-Key": key}
    done = client.post(_submit_url(recorder), json=SUBMIT_BODY, params=params, headers=headers)
    assert done.status_code == 202, done.text
    body = done.json()
    assert body["success"] is True
    assert body["invocation_receipt"]["action_type"] == "agent_task"
    assert body["invocation_receipt"]["action_name"] == "submit"
    assert body["invocation_receipt"]["duplicate"] is False
    assert len(recorder.submit_calls) == 1
    assert len(recorder.records) == 1

    replay = client.post(_submit_url(recorder), json=SUBMIT_BODY, params=params, headers=headers)
    assert replay.status_code == 202, replay.text
    replay_body = replay.json()
    assert replay_body["invocation_receipt"]["duplicate"] is True
    assert _record_id(replay_body) == _record_id(body)
    assert len(recorder.submit_calls) == 1


def test_cancel_is_gated_and_requires_agent_lifecycle(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)

    done = client.post(_cancel_url(), params={"idempotency_key": "agent-task-cancel-1"})
    assert 200 <= done.status_code < 300, done.text
    body = done.json()
    assert body["invocation_receipt"]["action_type"] == "agent_task"
    assert body["invocation_receipt"]["action_name"] == "cancel"
    assert recorder.cancel_calls == [TASK_ID]

    service.capability_manager.revoke("agent:lifecycle")
    denied = client.post(_cancel_url(), params={"idempotency_key": "agent-task-cancel-2"})
    assert denied.status_code == 403, denied.text
    assert "agent:lifecycle" in str(denied.json()["detail"]["error"])
    assert recorder.cancel_calls == [TASK_ID]


def test_empty_task_is_rejected_without_a_record(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)
    key = "agent-task-empty-1"

    response = client.post(
        _submit_url(recorder),
        json={"agent": "codex", "task": ""},
        params={"idempotency_key": key},
        headers={"Idempotency-Key": key},
    )
    assert 400 <= response.status_code < 500, response.text
    assert recorder.submit_calls == []
    assert recorder.records == []
    assert service.approvals.store.list_all_tasks() == []


def test_unknown_agent_is_rejected_after_approval_without_a_record(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)
    body = {"agent": "definitely_not_an_agent", "task": "test"}
    key = "agent-task-unknown-1"

    pending = client.post(_submit_url(recorder), json=body)
    assert pending.status_code == 403, pending.text
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert recorder.submit_calls == []
    assert service.approvals.approve(detail["approval_id"]) is not None

    done = client.post(
        _submit_url(recorder),
        json=body,
        params={"approval_id": detail["approval_id"], "idempotency_key": key},
        headers={"Idempotency-Key": key},
    )
    assert done.status_code == 400, done.text
    assert done.json()["detail"]["status"] == "failed"
    assert done.json().get("success") is not True
    assert recorder.records == []


def test_cancel_unknown_task_reports_an_honest_failure(tmp_path, monkeypatch):
    client, _, recorder = _client(tmp_path, monkeypatch)
    unknown = "not_an_agent_task"

    # The helper raises ValueError, the handler catches it and reports a failed
    # invocation; the gated route therefore never answers with a bare 404.
    response = client.post(
        _cancel_url(unknown), params={"idempotency_key": "agent-task-cancel-unknown-1"}
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["status"] == "failed"
    assert recorder.cancel_calls == [unknown]
    assert recorder.records == []


def test_denied_and_approval_pending_requests_never_call_record_helpers(tmp_path, monkeypatch):
    client, service, recorder = _client(tmp_path, monkeypatch)
    manager = service.capability_manager

    manager.revoke("agent:invoke")
    try:
        denied = client.post(_submit_url(recorder), json=SUBMIT_BODY)
        assert denied.status_code == 403, denied.text
    finally:
        manager.grant("agent:invoke")

    pending = client.post(_submit_url(recorder), json=SUBMIT_BODY)
    assert pending.status_code == 403, pending.text
    assert pending.json()["detail"]["status"] == "approval_required"

    manager.revoke("agent:lifecycle")
    try:
        cancel_denied = client.post(_cancel_url())
        assert cancel_denied.status_code == 403, cancel_denied.text
    finally:
        manager.grant("agent:lifecycle")

    assert recorder.submit_calls == []
    assert recorder.cancel_calls == []
    assert recorder.records == []
