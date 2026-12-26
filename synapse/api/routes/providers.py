"""Provider onboarding API backed by Synapse's single ProviderRegistry.

The route keeps the legacy response shape for existing clients, but provider
state is owned by the registry and credentials are represented only by
secret:// references. Connection tests and model discovery are real adapter
operations; no fake success or hardcoded context windows are returned.
"""
from __future__ import annotations

import inspect
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    action_fingerprint,
)
from synapse.llm.catalog import ModelCatalog, descriptors_from_provider_models
from synapse.llm.credentials import SecretError, create_default_credential_store
from synapse.llm.providers import (
    ApiMode,
    AuthType,
    JsonProfileStore,
    ModelCatalogSource,
    ProviderProfile,
    ProviderRegistry,
)

PROTOCOL_VERSION: str = "1.0"
router = APIRouter()


class ProviderCreate(BaseModel):
    name: str
    api_key: str | None = None
    credential_ref: str | None = None
    models: list[str] = Field(default_factory=list)
    priority: int = 3
    base_url: str | None = None
    api_mode: ApiMode = ApiMode.OPENAI_COMPATIBLE
    auth_type: AuthType = AuthType.API_KEY
    tenant_id: str | None = None

    @model_validator(mode="after")
    def require_credential_input(self):
        if self.auth_type != AuthType.NONE and not self.api_key and not self.credential_ref:
            raise ValueError("api_key or credential_ref is required for authenticated providers")
        return self


class ProviderUpdate(BaseModel):
    name: str | None = None
    api_key: str | None = None
    credential_ref: str | None = None
    models: list[str] | None = None
    priority: int | None = None
    base_url: str | None = None
    api_mode: ApiMode | None = None
    auth_type: AuthType | None = None
    tenant_id: str | None = None


class PriorityUpdate(BaseModel):
    priority: int


def _provider_id(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", name.lower()).strip("_")


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class ProviderService:
    """Compatibility facade over ProviderRegistry and ModelCatalog."""

    def __init__(self, registry: ProviderRegistry | None = None):
        if registry is None:
            config_path = Path(__file__).resolve().parents[3] / "config" / "providers.json"
            credentials = create_default_credential_store()
            if "db" in credentials.list_backends():
                from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend
                secret_path = Path(os.getenv("SYNAPSE_CREDENTIALS_DB_PATH", str(config_path.with_name("credentials.sqlite3"))))
                secret_path.parent.mkdir(parents=True, exist_ok=True)
                credentials.register_backend(EncryptedDatabaseSecretBackend(str(secret_path)))
            registry = ProviderRegistry(JsonProfileStore(config_path), credentials)
        self.registry = registry
        self.catalog = ModelCatalog()
        self._priorities: dict[str, int] = {}

    def active_requests(self, provider_id: str) -> int:
        """In-flight adapter/router calls, visible across workers."""
        from synapse.llm.providers.activity import active_count

        return active_count(provider_id)

    @contextmanager
    def _track_request(self, provider_id: str):
        from synapse.llm.providers.activity import track

        with track(provider_id):
            yield

    async def list_providers(self) -> list[dict[str, Any]]:
        profiles = await self.registry.list(include_disabled=True)
        return [self._public(p) for p in profiles]

    async def get_provider(
        self, provider_id: str, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        profile = await self.registry.get(provider_id, tenant_id=tenant_id)
        return self._public(profile) if profile else None

    async def _store_api_key(self, provider_id: str, api_key: str) -> str:
        credentials = self.registry._credentials
        if credentials is None or "db" not in credentials.list_backends():
            raise HTTPException(status_code=503, detail=(
                "Secure credential storage is not configured. Set SYNAPSE_SECRET_KEY "
                "and restart, or provide an existing secret:// credential_ref."
            ))
        ref = f"secret://db/providers/{provider_id}/api_key"
        await credentials.store(ref, api_key, {"provider_id": provider_id})
        return ref

    async def create_provider(self, data: ProviderCreate) -> dict[str, Any]:
        provider_id = _provider_id(data.name)
        credential_ref = data.credential_ref
        if data.api_key:
            credential_ref = await self._store_api_key(provider_id, data.api_key)
        elif data.auth_type == AuthType.NONE:
            credential_ref = None
        profile = ProviderProfile(
            id=provider_id,
            display_name=data.name,
            api_mode=data.api_mode,
            base_url=data.base_url,
            auth_type=data.auth_type,
            credential_ref=credential_ref,
            model_catalog_source=(ModelCatalogSource.MANUAL if data.models else ModelCatalogSource.PROVIDER_API),
            default_model=data.models[0] if data.models else None,
            fallback_models=data.models[1:],
            tenant_id=data.tenant_id,
            metadata={"legacy_models": list(data.models), "priority": data.priority},
        )
        await self.registry.register(profile)
        self._priorities[provider_id] = data.priority
        return self._public(profile)

    async def update_provider(
        self,
        provider_id: str,
        data: ProviderUpdate,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        profile = await self.registry.get(provider_id, tenant_id=tenant_id)
        if profile is None:
            return None
        values = profile.to_public_dict()
        patch = data.model_dump(exclude_unset=True)
        if "name" in patch:
            values["display_name"] = patch.pop("name")
        if patch.get("api_key"):
            patch["credential_ref"] = await self._store_api_key(provider_id, patch["api_key"])
        patch.pop("api_key", None)
        values.update({k: v for k, v in patch.items() if v is not None})
        if values["auth_type"] == AuthType.NONE:
            values["credential_ref"] = None
        elif not values.get("credential_ref"):
            raise HTTPException(status_code=422, detail="An authenticated provider requires a credential")
        values["id"] = provider_id
        # Tenant ownership is immutable through this facade: a provider cannot
        # be reassigned to another tenant by an update payload.
        values["tenant_id"] = profile.tenant_id
        values["api_mode"] = values["api_mode"].value if isinstance(values["api_mode"], ApiMode) else values["api_mode"]
        values["auth_type"] = values["auth_type"].value if isinstance(values["auth_type"], AuthType) else values["auth_type"]
        values.pop("protocol_version", None)
        updated = ProviderProfile(**values)
        await self.registry.register(updated)
        return self._public(updated)

    async def delete_provider(
        self, provider_id: str, *, tenant_id: str | None = None
    ) -> bool:
        profile = await self.registry.get(provider_id, tenant_id=tenant_id)
        if profile is None:
            return False
        return await self.registry.unregister(provider_id)

    async def test_connection(
        self, provider_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any]:
        profile = await self.registry.get(provider_id, tenant_id=tenant_id)
        if profile is None:
            return {"success": False, "error": "provider_not_found"}
        with self._track_request(provider_id):
            return (await self.registry.test_connection(provider_id, tenant_id=tenant_id)).to_dict()

    async def list_models(self, provider_id: str) -> list[dict[str, Any]]:
        with self._track_request(provider_id):
            discovered = await self.registry.discover_models(provider_id)
        descriptors = descriptors_from_provider_models(provider_id, discovered)
        self.catalog.merge(descriptors)
        if descriptors:
            return [d.to_dict() for d in descriptors]
        profile = await self.registry.get(provider_id)
        if profile is None:
            return []
        return [{"id": model, "display_name": model, "context_window": None,
                 "max_output": None, "capabilities": {}}
                for model in profile.metadata.get("legacy_models", [])]

    async def set_priority(
        self,
        provider_id: str,
        priority: int,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        profile = await self.registry.get(provider_id, tenant_id=tenant_id)
        if profile is None:
            return None
        self._priorities[provider_id] = priority
        profile.metadata["priority"] = priority
        await self.registry.register(profile)
        return self._public(profile)

    def _public(self, profile: ProviderProfile) -> dict[str, Any]:
        data = profile.to_public_dict()
        data["name"] = profile.display_name
        data["models"] = list(profile.fallback_models) + ([profile.default_model] if profile.default_model else [])
        data["priority"] = self._priorities.get(profile.id, profile.metadata.get("priority", 3))
        return data


provider_service = ProviderService()


def _gate_service():
    from synapse.api.invocation_service import get_invocation_service

    return get_invocation_service()


def _gate_principal(service):
    from synapse.security.principal import operator_principal

    return operator_principal(
        service.capability_manager,
        workspace_root=service.workspace_root,
        principal_id="api-operator",
    )


def _gate_error(result):
    detail = {
        "status": result.status.value,
        "error": result.error,
        "requires_approval": bool(result.requires_approval),
        "invocation_receipt": result.receipt,
    }
    if result.status is InvocationStatus.APPROVAL_REQUIRED:
        detail.update(result.result or {})
    if result.status in (
        InvocationStatus.DENIED,
        InvocationStatus.APPROVAL_REQUIRED,
    ):
        return HTTPException(status_code=403, detail=detail)
    if result.status is InvocationStatus.NOT_FOUND:
        return HTTPException(status_code=404, detail=detail)
    if result.status is InvocationStatus.CONFLICT:
        return HTTPException(status_code=409, detail=detail)
    if result.status is InvocationStatus.UNAVAILABLE:
        return HTTPException(status_code=503, detail=detail)
    return HTTPException(status_code=502, detail=detail)


async def _gate_invoke(
    service,
    action: str,
    params: dict[str, Any],
    *,
    idempotency_key: str | None,
    approval_id: str | None = None,
    secret_handoff: str | None = None,
    credential_binding: str | None = None,
):
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint(
                "provider", action, params, credential_binding=credential_binding
            ),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=_gate_principal(service),
            action_type="provider",
            action_name=action,
            params=params,
            idempotency_key=idempotency_key,
            approval=approval,
            secret_handoff=secret_handoff,
            credential_binding=credential_binding,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise _gate_error(result)
    payload = result.result or {}
    provider = payload.get("provider")
    if isinstance(provider, dict):
        # Preserve the legacy provider response shape while keeping the receipt.
        return {**provider, "invocation_receipt": payload.get("invocation_receipt", result.receipt)}
    return payload


async def _secret_handoff(
    data: BaseModel, service, purpose: str, principal_id: str
) -> tuple[dict[str, Any], str | None, str | None]:
    """Encrypt a raw API key into durable one-time staging via CredentialStore."""
    from synapse.llm.credentials.staging import stage_secret
    from synapse.runtime.container import get_runtime_container

    payload = data.model_dump(exclude_unset=True)
    api_key = payload.pop("api_key", None)
    payload.pop("tenant_id", None)  # server-resolved from principal
    if not api_key:
        return payload, None, None
    credentials = getattr(service, "credential_store", None) or get_runtime_container().credential_store
    staged = await stage_secret(
        credentials, api_key, purpose=purpose, principal_id=principal_id
    )
    # Only the token and its HMAC leave the HTTP layer; the raw key is already
    # encrypted in the credential database.
    return payload, staged.token, staged.credential_binding


async def _discard_staged(service, token: str | None) -> None:
    if not token:
        return
    from synapse.llm.credentials.staging import discard_staged_secret
    from synapse.runtime.container import get_runtime_container

    credentials = getattr(service, "credential_store", None) or get_runtime_container().credential_store
    await discard_staged_secret(credentials, token)


@router.get("")
async def list_providers():
    return {"providers": await _maybe_await(provider_service.list_providers()), "protocol_version": PROTOCOL_VERSION}


@router.get("/{provider_id}")
async def get_provider(provider_id: str):
    provider = await _maybe_await(provider_service.get_provider(provider_id))
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    return provider


@router.post("", status_code=201)
async def create_provider(
    data: ProviderCreate,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    service = _gate_service()
    principal = _gate_principal(service)
    params, token, binding = await _secret_handoff(
        data, service, "provider_create", principal.principal_id
    )
    # Staged secrets are encrypted and TTL-bound; they are consumed by the
    # manifest handler or expire. They are never discarded before a decision.
    return await _gate_invoke(
        service,
        "create",
        params,
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        secret_handoff=token,
        credential_binding=binding,
    )


@router.put("/{provider_id}")
async def update_provider(
    provider_id: str,
    data: ProviderUpdate,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    service = _gate_service()
    principal = _gate_principal(service)
    params, token, binding = await _secret_handoff(
        data, service, "provider_update", principal.principal_id
    )
    params["provider_id"] = provider_id
    return await _gate_invoke(
        service,
        "update",
        params,
        idempotency_key=idempotency_key,
        approval_id=approval_id,
        secret_handoff=token,
        credential_binding=binding,
    )


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(
    provider_id: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    await _gate_invoke(
        _gate_service(),
        "delete",
        {"provider_id": provider_id},
        idempotency_key=idempotency_key,
        approval_id=approval_id,
    )


@router.post("/{provider_id}/test")
async def test_provider_connection(
    provider_id: str, idempotency_key: str | None = None
):
    # A probe can send stored credentials to a configured endpoint; it is gated.
    return await _gate_invoke(
        _gate_service(),
        "test",
        {"provider_id": provider_id},
        idempotency_key=idempotency_key,
    )


@router.get("/{provider_id}/models")
async def list_provider_models(provider_id: str):
    models = await _maybe_await(provider_service.list_models(provider_id))
    return {"models": models, "protocol_version": PROTOCOL_VERSION}


@router.patch("/{provider_id}/priority")
async def set_provider_priority(
    provider_id: str,
    data: PriorityUpdate,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    return await _gate_invoke(
        _gate_service(),
        "priority",
        {"provider_id": provider_id, "priority": data.priority},
        idempotency_key=idempotency_key,
        approval_id=approval_id,
    )
