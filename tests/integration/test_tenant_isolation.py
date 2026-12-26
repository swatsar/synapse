"""Tenant-scoped provider selection and real pricing receipts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.budget.ledger import BudgetLedger
from synapse.core.invocation import InvocationRequest, Principal
from synapse.llm.providers.persistence import InMemoryProfileStore
from synapse.llm.providers.profile import ProviderProfile
from synapse.llm.providers.registry import ProviderRegistry
from synapse.security.capability_manager import CapabilityManager


class TenantRouter:
    def __init__(self, provider="tenant-b-provider", *, cost_usd=None, usage=None):
        self.provider = provider
        self.cost_usd = cost_usd
        self.usage = usage
        self.calls = 0
        self.contexts = []

    def route(self, *_args, **_kwargs):
        return SimpleNamespace(
            provider=self.provider,
            model="demo-model",
            cost_tier=SimpleNamespace(value="low"),
            to_dict=lambda: {},
        )

    async def execute(self, **kwargs):
        self.calls += 1
        self.contexts.append(kwargs.get("tenant_context"))
        result = {
            "success": True,
            "content": "ok",
            "model_used": "demo-model",
            "provider_used": self.provider,
            "route_decision": {},
            "usage": self.usage if self.usage is not None else {"total_tokens": 5},
            "attempts": [],
        }
        if self.cost_usd is not None:
            result["cost_usd"] = self.cost_usd
            result["cost_verified"] = True
            result["cost_source"] = "provider_receipt"
        return result


@pytest.fixture
def gated(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_BUDGET_PRICE_LOW", "0.01")
    manager = CapabilityManager()
    manager.grant("llm:route")
    from synapse.core.invocation_store import SqliteInvocationStore

    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
    )
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    ledger.ensure_budget(
        "tenant-b", 1.0, principal_id="api-operator", workspace_id=str(tmp_path)
    )
    ledger.ensure_budget(
        "local", 1.0, principal_id="api-operator", workspace_id=str(tmp_path)
    )
    service.budget_ledger = ledger
    registry = ProviderRegistry(InMemoryProfileStore())
    monkeypatch.setattr(
        "synapse.api.routes.providers.provider_service.registry", registry
    )
    register_platform_actions(service)
    return service, registry, ledger, tmp_path


def _principal(tenant_id, principal_id, root):
    return Principal(
        principal_id=principal_id,
        tenant_id=tenant_id,
        capabilities=("llm:route",),
        workspace_root=root,
    )


def _invoke(service, principal, key="tenant-test"):
    import asyncio

    return asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=principal,
                action_type="llm",
                action_name="route_execute",
                params={"task": "hi"},
                idempotency_key=key,
            )
        )
    )


def test_cross_tenant_provider_selection_is_denied(gated):
    service, registry, _, root = gated
    import asyncio

    asyncio.run(
        registry.register(
            ProviderProfile(
                id="tenant-b-provider",
                display_name="Tenant B provider",
                tenant_id="tenant-b",
                base_url="https://api.anthropic.com",
            )
        )
    )
    service.omnirouter = TenantRouter()
    denied = _invoke(service, _principal("tenant-a", "operator-a", root))
    assert denied.success is False
    assert "tenant" in (denied.error or "")
    assert service.omnirouter.calls == 0


def test_tenant_can_use_its_own_provider(gated):
    service, registry, _, root = gated
    import asyncio

    asyncio.run(
        registry.register(
            ProviderProfile(
                id="tenant-b-provider",
                display_name="Tenant B provider",
                tenant_id="tenant-b",
                base_url="https://api.anthropic.com",
            )
        )
    )
    service.omnirouter = TenantRouter()
    allowed = _invoke(service, _principal("tenant-b", "api-operator", root))
    assert allowed.success is True
    assert service.omnirouter.calls == 1
    context = service.omnirouter.contexts[-1]
    assert context.tenant_id == "tenant-b"
    assert context.principal_id == "api-operator"
    assert context.allowed_provider_ids == ("tenant-b-provider",)


def test_provider_receipt_settles_confirmed_cost(gated):
    service, _, ledger, root = gated
    service.omnirouter = TenantRouter(cost_usd=0.03)
    result = _invoke(service, _principal("local", "api-operator", root), key="receipt-1")
    assert result.success is True
    summary = ledger.summary("local")["budgets"][0]
    assert summary["settled_usd"] == pytest.approx(0.03)
    assert summary["reserved_usd"] == pytest.approx(0.0)


def test_receipts_record_each_provider_attempt(gated):
    service, _, ledger, root = gated

    class RetryRouter(TenantRouter):
        def __init__(self):
            super().__init__(cost_usd=0.03)
            self.attempts = [
                {"provider": "local", "model": "demo-model", "provider_request_id": "req-1"},
                {"provider": "local", "model": "fallback-model", "provider_request_id": "req-2"},
            ]

        async def execute(self, **kwargs):
            self.contexts.append(kwargs.get("tenant_context"))
            self.calls += 1
            result = {
                "success": True,
                "content": "ok",
                "model_used": "demo-model",
                "provider_used": "local",
                "route_decision": {},
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "attempts": self.attempts,
                "cost_verified": True,
                "cost_source": "provider_receipt",
            }
            return result

    service.omnirouter = RetryRouter()
    result = _invoke(service, _principal("local", "api-operator", root), key="retry-receipt")
    assert result.success is True
    entry = ledger.entry(result.receipt["invocation_id"])
    receipts = entry["usage"]["receipts"]
    assert len(receipts) == 2
    assert {item["provider_request_id"] for item in receipts} == {"req-1", "req-2"}
    assert entry["provider_retries"] == 2
    assert all(item["pricing_revision"] for item in receipts)
    # A single aggregate provider cost cannot be split into two confirmed
    # receipts; each attempt remains explicitly unverified.
    assert all(item["verification_status"] == "unknown" for item in receipts)


def test_duplicate_settlement_does_not_charge_twice(gated):
    _, _, ledger, root = gated
    reservation = ledger.reserve(
        tenant_id="local",
        invocation_id="direct-settle",
        action_key="llm/route_execute",
        cost_tier="low",
        principal_id="api-operator",
        workspace_id=str(root),
    )
    first = ledger.settle("direct-settle", actual_usd=reservation.reserved_usd, cost_status="confirmed")
    second = ledger.settle("direct-settle", actual_usd=reservation.reserved_usd, cost_status="confirmed")
    assert first is not None
    assert second is None
    assert ledger.summary("local")["budgets"][0]["settled_usd"] == pytest.approx(0.01)


def test_replay_after_credential_revision_change_is_not_rebilled(gated):
    service, _, ledger, root = gated
    service.omnirouter = TenantRouter(cost_usd=0.03)
    principal = _principal("local", "api-operator", root)
    first = _invoke(service, principal, key="rotate-replay")
    settled_before = ledger.summary("local")["budgets"][0]["settled_usd"]
    service.omnirouter.cost_usd = 0.09  # a newer, more expensive revision
    replay = _invoke(service, principal, key="rotate-replay")
    assert first.success is True and replay.success is True
    # The decisive invariant is that no second provider dispatch or charge occurs.
    assert service.omnirouter.calls == 1
    assert ledger.summary("local")["budgets"][0]["settled_usd"] == pytest.approx(
        settled_before
    )


def test_unknown_usage_is_not_settled_as_zero(gated):
    service, _, ledger, root = gated
    service.omnirouter = TenantRouter(usage={})
    result = _invoke(service, _principal("local", "api-operator", root), key="unknown-usage")
    assert result.success is True
    invocation_id = result.receipt["invocation_id"]
    entry = ledger.observations(invocation_id) if hasattr(ledger, "observations") else None
    summary = ledger.summary("local")["budgets"][0]
    assert summary["unknown_usd"] == pytest.approx(0.01)
    assert summary["settled_usd"] == pytest.approx(0.0)

