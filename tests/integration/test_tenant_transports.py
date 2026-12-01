"""Tenant-isolated LLM transport lifecycle."""

from __future__ import annotations

import asyncio

import pytest

from synapse.llm.credentials.protocol import SecretError
from synapse.llm.transports import TenantTransportManager, TransportIdentity


class FakeTransport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def identity(tenant="tenant-a", revision="r1", endpoint="https://api.example.invalid"):
    return TransportIdentity(
        tenant_id=tenant,
        provider_id="shared-provider",
        endpoint=endpoint,
        credential_ref="secret://db/providers/shared/api_key",
        credential_revision=revision,
    )


@pytest.mark.asyncio
async def test_transport_identity_includes_tenant_endpoint_and_revision():
    assert identity().key != identity(tenant="tenant-b").key
    assert identity().key != identity(revision="r2").key
    assert identity().key != identity(endpoint="https://other.invalid").key
    assert "secret" not in identity().key
    assert "tenant-a" not in identity().key


@pytest.mark.asyncio
async def test_idle_transport_is_reused_only_within_one_identity():
    manager = TenantTransportManager()
    key, first = await manager.acquire(identity(), FakeTransport)
    manager.release(key, first)
    same_key, reused = await manager.acquire(identity(), FakeTransport)
    assert same_key == key
    assert reused is first
    other_key, _ = await manager.acquire(identity(tenant="tenant-b"), FakeTransport)
    assert other_key != key
    manager.release(same_key, reused)
    manager.release(other_key, FakeTransport())
    await manager.close()


@pytest.mark.asyncio
async def test_rotation_retires_old_revision_for_new_requests():
    manager = TenantTransportManager()
    old_key, transport = await manager.acquire(identity(revision="r1"), FakeTransport)
    manager.release(old_key, transport)

    manager.retire("shared-provider", tenant_id="tenant-a")

    with pytest.raises(SecretError):
        await manager.acquire(identity(revision="r1"), FakeTransport)
    assert transport.closed is True
    new_key, _ = await manager.acquire(identity(revision="r2"), FakeTransport)
    assert new_key != old_key


@pytest.mark.asyncio
async def test_active_transports_are_counted_until_released():
    manager = TenantTransportManager()
    key, first = await manager.acquire(identity(), FakeTransport)
    _, second = await manager.acquire(identity(), FakeTransport)
    assert manager.active_count("shared-provider") == 2
    assert manager.active_count("shared-provider", tenant_id="tenant-b") == 0
    manager.release(key, first)
    manager.release(key, second)
    assert manager.active_count("shared-provider") == 0


@pytest.mark.asyncio
async def test_close_releases_idle_transports():
    manager = TenantTransportManager()
    key, transport = await manager.acquire(identity(), FakeTransport)
    manager.release(key, transport)
    await manager.close()
    assert transport.closed is True
