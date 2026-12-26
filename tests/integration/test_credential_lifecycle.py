"""Secure credential staging across workers and real provider activity tracking."""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
from contextlib import asynccontextmanager

import pytest

from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend
from synapse.llm.credentials.staging import (
    claim_staged_secret,
    stage_secret,
)
from synapse.llm.credentials.store import CredentialStore
from synapse.llm.providers import activity as provider_activity


@asynccontextmanager
async def _open_store(db_path):
    store = CredentialStore()
    store.register_backend(
        EncryptedDatabaseSecretBackend(str(db_path), master_key="lifecycle-key"),
        make_default=True,
    )
    try:
        yield store
    finally:
        await store.close()


def _claim_worker(db_path, claims_path, token, binding, queue):
    os.environ["SYNAPSE_SECRET_KEY"] = "lifecycle-key"
    os.environ["SYNAPSE_STAGING_CLAIMS_PATH"] = str(claims_path)

    async def claim():
        async with _open_store(db_path) as store:
            return await claim_staged_secret(
                store,
                token,
                purpose="provider_create",
                principal_id="api-operator",
                expected_binding=binding,
            )

    result = asyncio.run(claim())
    queue.put(result[0] if result else None)


@pytest.fixture
async def staged(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_SECRET_KEY", "lifecycle-key")
    monkeypatch.setenv("SYNAPSE_STAGING_CLAIMS_PATH", str(tmp_path / "claims.sqlite3"))
    async with _open_store(tmp_path / "credentials.sqlite3") as store:
        yield store, tmp_path


@pytest.mark.asyncio
async def test_staged_secret_single_use_across_workers(staged):
    store, tmp_path = staged
    staged_secret = await stage_secret(
        store, "sk-shared-secret", purpose="provider_create", principal_id="api-operator"
    )
    context = mp.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(
            target=_claim_worker,
            args=(
                tmp_path / "credentials.sqlite3",
                tmp_path / "claims.sqlite3",
                staged_secret.token,
                staged_secret.credential_binding,
                queue,
            ),
        )
        for _ in range(5)
    ]
    for process in processes:
        process.start()
    results = []
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0
    while not queue.empty():
        results.append(queue.get())

    assert results.count("sk-shared-secret") == 1
    assert results.count(None) == 4


@pytest.mark.asyncio
async def test_staged_secret_survives_a_credential_store_restart(staged, tmp_path):
    store, _ = staged
    staged_secret = await stage_secret(
        store, "sk-restart", purpose="provider_create", principal_id="api-operator"
    )

    await store.close()
    async with _open_store(tmp_path / "credentials.sqlite3") as restarted:
        result = await claim_staged_secret(
            restarted,
            staged_secret.token,
            purpose="provider_create",
            principal_id="api-operator",
            expected_binding=staged_secret.credential_binding,
        )

    assert result is not None and result[0] == "sk-restart"


@pytest.mark.asyncio
async def test_expired_staged_secret_is_never_consumed(staged):
    store, _ = staged
    staged_secret = await stage_secret(
        store,
        "sk-expired",
        purpose="provider_create",
        principal_id="api-operator",
        expires_in_seconds=0,
    )

    result = await claim_staged_secret(
        store,
        staged_secret.token,
        purpose="provider_create",
        principal_id="api-operator",
        expected_binding=staged_secret.credential_binding,
    )

    assert result is None


@pytest.mark.asyncio
async def test_binding_mismatch_prevents_consumption(staged):
    store, _ = staged
    staged_secret = await stage_secret(
        store, "sk-bound", purpose="provider_create", principal_id="api-operator"
    )

    result = await claim_staged_secret(
        store,
        staged_secret.token,
        purpose="provider_create",
        principal_id="api-operator",
        expected_binding="hmac-sha256:" + "0" * 64,
    )

    assert result is None


def test_provider_activity_spans_real_router_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_PROVIDER_ACTIVITY_DB", str(tmp_path / "activity.sqlite3"))
    monkeypatch.delenv("SYNAPSE_LOCAL_ONLY", raising=False)
    monkeypatch.delenv("SYNAPSE_FORCE_LOCAL", raising=False)
    from synapse.api.invocation_service import InvocationService
    from synapse.api.platform_actions import register_platform_actions
    from synapse.core.invocation import InvocationRequest, Principal
    from synapse.llm.omnirouter import OmniRouter
    from synapse.security.capability_manager import CapabilityManager

    seen = []

    class FakeProvider:
        def __init__(self, **_kwargs):
            pass

        async def generate(self, *_args, **_kwargs):
            seen.append(provider_activity.active_count("anthropic"))
            return {"content": "local answer", "usage": {"total_tokens": 1}}

    monkeypatch.setattr("synapse.llm.provider.LiteLLMProvider", FakeProvider)
    manager = CapabilityManager()
    manager.grant("llm:route")
    service = InvocationService(capability_manager=manager, workspace_root=tmp_path)
    router = OmniRouter()
    service.omnirouter = router
    register_platform_actions(service)

    principal = Principal(
        principal_id="operator",
        workspace_root=tmp_path,
        capabilities=("llm:route",),
    )
    outcome = asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=principal,
                action_type="llm",
                action_name="route_execute",
                params={"task": "hi", "requirements": {"provider": "anthropic"}},
            )
        )
    )

    assert seen == [1]
    assert provider_activity.active_count("anthropic") == 0
    assert outcome.success is True
