"""Unit tests for the unified invocation contract and gate.

These tests exercise the real service, real SQLite ledger and real approval
store. No authorization check is mocked: a denial must come from the code under
test, not from a stub.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ActionManifest,
    ApprovalReference,
    CheckpointPolicy,
    InvocationRequest,
    InvocationStatus,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore, ClaimResult
from synapse.security.approval_authority import ApprovalAuthority


def make_service(tmp_path: Path, *, caps=("fs:read",), checkpoint_manager=None):
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    approvals = ApprovalAuthority(store)
    invocation_store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(
        capability_manager=None,
        workspace_root=tmp_path,
        store=invocation_store,
        approvals=approvals,
        checkpoint_manager=checkpoint_manager,
    )
    principal = Principal(
        principal_id="operator-1",
        capabilities=tuple(caps),
        workspace_root=tmp_path,
    )
    return service, principal, invocation_store, approvals


def request_for(principal, *, params=None, key=None, approval=None, scope=()):
    return InvocationRequest(
        principal=principal,
        action_type="workspace",
        action_name="write",
        params=params or {"file": "a.txt"},
        idempotency_key=key,
        approval=approval,
        resource_scope=scope,
    )


@pytest.mark.asyncio
async def test_unregistered_action_is_unsupported_and_never_runs(tmp_path):
    service, principal, _, _ = make_service(tmp_path)
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return {"success": True}

    result = await service.invoke(request_for(principal), handler=handler)
    assert result.status is InvocationStatus.UNSUPPORTED
    assert result.success is False
    assert called is False


@pytest.mark.asyncio
async def test_missing_capability_is_denied_before_executor(tmp_path):
    service, principal, _, _ = make_service(tmp_path, caps=())
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            required_capabilities=("fs:write",),
            risk_level=2,
        ),
        lambda request: {"success": True},
    )
    result = await service.invoke(request_for(principal))
    assert result.status is InvocationStatus.DENIED
    assert result.success is False
    assert "Missing capabilities" in (result.error or "")


@pytest.mark.asyncio
async def test_approval_is_bound_to_exact_parameters(tmp_path):
    service, principal, _, approvals = make_service(tmp_path)
    calls = []
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            required_capabilities=("fs:read",),
            risk_level=3,
            requires_approval=True,
        ),
        lambda request: calls.append(dict(request.params)) or {"success": True},
    )

    first = await service.invoke(
        request_for(principal, params={"file": "a.txt", "content": "one"})
    )
    assert first.requires_approval is True
    approval_id = first.result["approval_id"]
    assert approvals.approve(approval_id) is not None

    # Approval fingerprint was computed for the original parameters. A modified
    # parameter set must be rejected even with the correct approval id.
    modified = {"file": "a.txt", "content": "two"}
    fingerprint = action_fingerprint("workspace", "write", modified)
    rejected = await service.invoke(
        request_for(
            principal,
            params=modified,
            key="key-modified",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )
    assert rejected.status is InvocationStatus.DENIED
    assert calls == []

    original = {"file": "a.txt", "content": "one"}
    original_fp = action_fingerprint("workspace", "write", original)
    accepted = await service.invoke(
        request_for(
            principal,
            params=original,
            key="key-original",
            approval=ApprovalReference(approval_id, original_fp),
        )
    )
    assert accepted.success is True
    assert calls == [original]


@pytest.mark.asyncio
async def test_approval_cannot_be_reused(tmp_path):
    service, principal, _, approvals = make_service(tmp_path)
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return {"success": True}

    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            risk_level=3,
            requires_approval=True,
        ),
        handler,
    )
    params = {"file": "a.txt"}
    pending = await service.invoke(request_for(principal, params=params))
    approvals.approve(pending.result["approval_id"])
    fingerprint = action_fingerprint("workspace", "write", params)

    first = await service.invoke(
        request_for(
            principal,
            params=params,
            key="one",
            approval=ApprovalReference(pending.result["approval_id"], fingerprint),
        )
    )
    assert first.success is True and calls == 1

    second = await service.invoke(
        request_for(
            principal,
            params=params,
            key="two",
            approval=ApprovalReference(pending.result["approval_id"], fingerprint),
        )
    )
    assert second.status is InvocationStatus.DENIED
    assert "consumed" in (second.error or "")
    assert calls == 1


@pytest.mark.asyncio
async def test_invocations_without_idempotency_keys_never_replay_each_other(tmp_path):
    service, principal, store, _ = make_service(tmp_path)
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return {"success": True, "value": calls}

    service.register(
        ActionManifest(action_type="workspace", action_name="write"),
        handler,
    )
    first = await service.invoke(request_for(principal))
    second = await service.invoke(request_for(principal))
    assert first.success is True and second.success is True
    assert first.duplicate is False and second.duplicate is False
    assert second.result["value"] == 2
    assert calls == 2

    # The ledger must also treat a missing key as non-idempotent.
    claimed_a = store.claim(
        invocation_id="no-key-a",
        principal_id="local:operator-1",
        idempotency_key=None,
        action_key="workspace/write",
        fingerprint="f",
    )
    claimed_b = store.claim(
        invocation_id="no-key-b",
        principal_id="local:operator-1",
        idempotency_key=None,
        action_key="workspace/write",
        fingerprint="f",
    )
    assert claimed_a.kind == "claimed"
    assert claimed_b.kind == "claimed"


@pytest.mark.asyncio
async def test_idempotent_replay_never_executes_twice(tmp_path):
    service, principal, store, _ = make_service(tmp_path)
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return {"success": True, "value": calls}

    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            idempotency_required=True,
        ),
        handler,
    )

    first = await service.invoke(request_for(principal, key="same-key"))
    assert first.success is True and calls == 1
    second = await service.invoke(request_for(principal, key="same-key"))
    assert second.success is True
    assert second.duplicate is True
    assert calls == 1
    assert store.find_by_key("local:operator-1", "same-key") is not None


@pytest.mark.asyncio
async def test_running_idempotency_key_is_a_conflict(tmp_path):
    service, principal, store, _ = make_service(tmp_path)
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            idempotency_required=True,
        ),
        lambda request: {"success": True},
    )
    # Simulate a process that claimed the key and crashed mid-execution.
    store.claim(
        invocation_id="crashed-invocation",
        principal_id="local:operator-1",
        idempotency_key="in-flight",
        action_key="workspace/write",
        fingerprint=action_fingerprint(
            "workspace", "write", {"file": "a.txt"}
        ),
    )
    result = await service.invoke(request_for(principal, key="in-flight"))
    assert result.status is InvocationStatus.CONFLICT
    assert result.success is False


@pytest.mark.asyncio
async def test_idempotency_key_reuse_with_different_params_conflicts(tmp_path):
    service, principal, _, _ = make_service(tmp_path)
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            idempotency_required=True,
        ),
        lambda request: {"success": True},
    )
    first = await service.invoke(request_for(principal, key="k", params={"file": "a"}))
    assert first.success is True
    second = await service.invoke(request_for(principal, key="k", params={"file": "b"}))
    assert second.status is InvocationStatus.CONFLICT


@pytest.mark.asyncio
async def test_executor_exception_and_failure_shapes_are_never_success(tmp_path):
    service, principal, _, _ = make_service(tmp_path)
    service.register(
        ActionManifest(action_type="workspace", action_name="explode"),
        _raiser,
    )
    failed = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="workspace",
            action_name="explode",
        )
    )
    assert failed.status is InvocationStatus.FAILED
    assert failed.success is False
    assert "RuntimeError" in (failed.error or "")

    service.register(
        ActionManifest(action_type="workspace", action_name="false"),
        lambda request: {"success": False, "error": "nope"},
    )
    false_result = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="workspace",
            action_name="false",
        )
    )
    assert false_result.success is False

    service.register(
        ActionManifest(action_type="workspace", action_name="blocked"),
        lambda request: {"status": "blocked", "error": "policy"},
    )
    blocked = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="workspace",
            action_name="blocked",
        )
    )
    assert blocked.status is InvocationStatus.FAILED
    assert blocked.success is False


async def _raiser(_request):
    raise RuntimeError("executor blew up")


@pytest.mark.asyncio
async def test_required_checkpoint_failure_blocks_execution(tmp_path):
    class FailingCheckpointManager:
        def create_checkpoint(self, **kwargs):
            raise RuntimeError("disk full")

    service, principal, store, _ = make_service(
        tmp_path, checkpoint_manager=FailingCheckpointManager()
    )
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return {"success": True}

    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            checkpoint_policy=CheckpointPolicy.REQUIRED,
        ),
        handler,
    )
    result = await service.invoke(request_for(principal, key="cp-required"))
    assert result.status is InvocationStatus.FAILED
    assert result.success is False
    assert called is False
    events = [event["event"] for event in store.events(result.invocation_id)]
    assert "checkpoint_failed" in events
    # The claimed row must be finished as failed, not left running.
    stored = store.find_by_key("local:operator-1", "cp-required")
    assert stored is not None and stored.status == "failed"


@pytest.mark.asyncio
async def test_optional_checkpoint_failure_is_recorded_and_execution_continues(tmp_path):
    class FailingCheckpointManager:
        def create_checkpoint(self, **kwargs):
            raise RuntimeError("optional failure")

    service, principal, store, _ = make_service(
        tmp_path, checkpoint_manager=FailingCheckpointManager()
    )
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            checkpoint_policy=CheckpointPolicy.OPTIONAL,
        ),
        lambda request: {"success": True},
    )
    result = await service.invoke(request_for(principal, key="cp-optional"))
    assert result.success is True
    events = [event["event"] for event in store.events(result.invocation_id)]
    assert "checkpoint_failed" in events
    assert "execution_finished" in events


@pytest.mark.asyncio
async def test_workspace_escape_is_denied(tmp_path):
    service, principal, _, _ = make_service(tmp_path)
    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            resource_scope="workspace",
        ),
        lambda request: {"success": True},
    )
    result = await service.invoke(
        request_for(principal, scope=("../outside.txt",))
    )
    assert result.status is InvocationStatus.DENIED


@pytest.mark.asyncio
async def test_expired_deadline_never_executes(tmp_path):
    service, principal, store, _ = make_service(tmp_path)
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return {"success": True}

    service.register(
        ActionManifest(action_type="workspace", action_name="write"), handler
    )
    result = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="workspace",
            action_name="write",
            deadline=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    assert result.status is InvocationStatus.TIMEOUT
    assert called is False


@pytest.mark.asyncio
async def test_async_deadline_cancels_handler(tmp_path):
    service, principal, _, _ = make_service(tmp_path)

    async def slow(_request):
        await asyncio.sleep(5)
        return {"success": True}

    service.register(
        ActionManifest(action_type="workspace", action_name="slow"), slow
    )
    result = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="workspace",
            action_name="slow",
            deadline=datetime.now(UTC) + timedelta(milliseconds=50),
        )
    )
    assert result.status is InvocationStatus.TIMEOUT
    assert result.success is False


@pytest.mark.asyncio
async def test_unauthenticated_principal_is_denied(tmp_path):
    service, _, _, _ = make_service(tmp_path)
    service.register(
        ActionManifest(action_type="workspace", action_name="write"),
        lambda request: {"success": True},
    )
    anonymous = Principal(principal_id="anon", authenticated=False)
    result = await service.invoke(request_for(anonymous))
    assert result.status is InvocationStatus.DENIED
    assert "not authenticated" in (result.error or "")


def test_invocation_request_is_isolated_and_has_no_client_approval_flag():
    principal = Principal(principal_id="p")
    caller_params = {"nested": {"value": 1}}
    request = InvocationRequest(
        principal=principal,
        action_type="a",
        action_name="b",
        params=caller_params,
    )
    # The service keeps a deep copy, so a caller cannot mutate the request
    # after submitting it.
    caller_params["nested"]["value"] = 2
    assert request.params["nested"]["value"] == 1
    with pytest.raises(TypeError):
        request.params["new"] = 2  # type: ignore[index]
    assert not hasattr(request, "approval_granted")
