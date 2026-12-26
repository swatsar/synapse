"""Tenant-isolated lifecycle management for LLM transport instances.

Keys never contain secret values. Each identity includes the credential
revision, so rotation produces a new key and old idle clients are retired.
In-flight clients are released by the request that owns them; a retired key is
never handed out again.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from synapse.llm.credentials.protocol import SecretError

PROTOCOL_VERSION = "1.0"


@dataclass(frozen=True)
class TransportIdentity:
    tenant_id: str
    provider_id: str
    endpoint: str
    credential_ref: str | None
    credential_revision: str | None
    transport_config_revision: str | None = None

    @property
    def key(self) -> str:
        payload = "|".join(
            str(item or "")
            for item in (
                self.tenant_id,
                self.provider_id,
                self.endpoint,
                self.credential_ref,
                self.credential_revision,
                self.transport_config_revision
                or os.getenv("SYNAPSE_TRANSPORT_CONFIG_REVISION", "1"),
            )
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TenantTransportManager:
    """Per-identity transport pool with retirement on rotation/deletion."""

    def __init__(self, *, max_idle_per_identity: int = 2):
        self.max_idle_per_identity = max(0, int(max_idle_per_identity))
        self._idle: dict[str, list[Any]] = {}
        self._active: dict[str, int] = {}
        self._retired: set[str] = set()
        self._identity_by_key: dict[str, TransportIdentity] = {}

    async def acquire(
        self,
        identity: TransportIdentity,
        factory: Callable[[], Awaitable[Any]] | Callable[[], Any],
    ) -> tuple[str, Any]:
        key = identity.key
        if key in self._retired:
            raise SecretError("credential revision has been retired")
        self._identity_by_key[key] = identity
        transports = self._idle.get(key, [])
        transport = transports.pop() if transports else None
        if transport is None:
            result = factory()
            transport = await result if hasattr(result, "__await__") else result
        self._active[key] = self._active.get(key, 0) + 1
        return key, transport

    def release(self, key: str, transport: Any, *, retire: bool = False) -> None:
        self._active[key] = max(0, self._active.get(key, 0) - 1)
        if retire or key in self._retired:
            self._retired.add(key)
            self._close(transport)
            return
        idle = self._idle.setdefault(key, [])
        if len(idle) < self.max_idle_per_identity:
            idle.append(transport)
        else:
            self._close(transport)

    def active_count(self, provider_id: str, *, tenant_id: str | None = None) -> int:
        return sum(
            count
            for key, count in self._active.items()
            if (identity := self._identity_by_key.get(key))
            and identity.provider_id == provider_id
            and (tenant_id is None or identity.tenant_id == tenant_id)
        )

    def retire(
        self, provider_id: str, *, tenant_id: str | None = None
    ) -> list[str]:
        retired = []
        for key, identity in list(self._identity_by_key.items()):
            if identity.provider_id != provider_id:
                continue
            if tenant_id is not None and identity.tenant_id != tenant_id:
                continue
            self._retired.add(key)
            for transport in self._idle.pop(key, []):
                self._close(transport)
            retired.append(key)
        return retired

    async def close(self) -> None:
        for transports in self._idle.values():
            for transport in transports:
                self._close(transport)
        self._idle.clear()
        self._active.clear()
        self._identity_by_key.clear()

    @staticmethod
    def _close(transport: Any) -> None:
        closer = getattr(transport, "aclose", None) or getattr(transport, "close", None)
        if closer is None:
            return
        try:
            result = closer()
            if hasattr(result, "__await__"):
                import asyncio

                asyncio.get_event_loop().create_task(result)
        except Exception:
            pass
