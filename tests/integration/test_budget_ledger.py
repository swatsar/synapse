"""Durable budget ledger: atomic reservations, settlement and LLM integration."""

from __future__ import annotations

import multiprocessing as mp
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.budget.ledger import BudgetExceeded, BudgetLedger
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


def _reserve_worker(db_path, invocation_id, queue):
    os.environ["SYNAPSE_BUDGET_PRICE_LOW"] = "0.1"
    ledger = BudgetLedger(db_path)
    try:
        reservation = ledger.reserve(
            tenant_id="tenant-a",
            invocation_id=invocation_id,
            action_key="llm/route_execute",
            cost_tier="low",
        )
        queue.put(("reserved", reservation.reserved_usd))
    except BudgetExceeded:
        queue.put(("exceeded", 0.0))


class PricedRouter:
    def __init__(self, *, attempts=0, usage=None):
        self.calls = 0
        self.attempts = attempts
        self.usage = usage if usage is not None else {"total_tokens": 10}

    def route(self, *_args, **_kwargs):
        return SimpleNamespace(
            cost_tier=SimpleNamespace(value="medium"),
            model="priced-model",
            provider="local",
            to_dict=lambda: {},
        )

    async def execute(self, **_kwargs):
        self.calls += 1
        return {
            "success": True,
            "content": "local answer",
            "model_used": "priced-model",
            "provider_used": "local",
            "route_decision": {"model": "priced-model"},
            "usage": self.usage,
            "attempts": [{"provider": "local", "model": "priced-model"}] * self.attempts,
        }


def build_service(tmp_path, ledger, router, *, limit=1.0):
    manager = CapabilityManager()
    manager.grant("llm:route")
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    service.budget_ledger = ledger
    service.omnirouter = router
    register_platform_actions(service)
    ledger.ensure_budget("local", limit, workspace_id=str(tmp_path))
    return service


def post(client, key):
    return client.post(
        "/api/v1/router/execute",
        json={"task": "summarise", "idempotency_key": key},
    )


def test_concurrent_reservations_from_separate_processes(tmp_path):
    db_path = str(tmp_path / "budget.sqlite3")
    ledger = BudgetLedger(db_path)
    ledger.ensure_budget("tenant-a", 0.25)
    context = mp.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(target=_reserve_worker, args=(db_path, f"inv-{i}", queue))
        for i in range(6)
    ]
    for process in processes:
        process.start()
    outcomes = []
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0
    while not queue.empty():
        outcomes.append(queue.get())

    assert sum(kind == "reserved" for kind, _ in outcomes) == 2
    assert sum(kind == "exceeded" for kind, _ in outcomes) == 4
    summary = ledger.summary("tenant-a")["budgets"][0]
    assert summary["reserved_usd"] == pytest.approx(0.2)
    assert summary["remaining_usd"] == pytest.approx(0.05)


def test_duplicate_invocation_reservation_is_not_a_second_charge(tmp_path):
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    ledger.ensure_budget("tenant-a", 1.0)
    os.environ["SYNAPSE_BUDGET_PRICE_LOW"] = "0.1"

    first = ledger.reserve(
        tenant_id="tenant-a", invocation_id="same", action_key="llm/x", cost_tier="low"
    )
    second = ledger.reserve(
        tenant_id="tenant-a", invocation_id="same", action_key="llm/x", cost_tier="low"
    )

    assert first.already_reserved is False
    assert second.already_reserved is True
    assert second.reserved_usd == first.reserved_usd
    assert ledger.summary("tenant-a")["budgets"][0]["reserved_usd"] == pytest.approx(0.1)


def test_settlement_releases_unused_reservation_and_counts_retries(tmp_path):
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    ledger.ensure_budget("tenant-a", 1.0)
    os.environ["SYNAPSE_BUDGET_PRICE_LOW"] = "0.2"
    ledger.reserve(
        tenant_id="tenant-a", invocation_id="settle", action_key="llm/x", cost_tier="low"
    )

    entry = ledger.settle(
        "settle", actual_usd=0.05, usage={"total_tokens": 5}, provider_retries=1
    )

    summary = ledger.summary("tenant-a")["budgets"][0]
    assert summary["reserved_usd"] == pytest.approx(0.0)
    assert summary["settled_usd"] == pytest.approx(0.05)
    assert entry["provider_retries"] == 1
    assert entry["cost_status"] == "confirmed"


def test_unknown_price_is_never_treated_as_zero(tmp_path, monkeypatch):
    monkeypatch.delenv("SYNAPSE_BUDGET_PRICE_UNKNOWN", raising=False)
    monkeypatch.setenv("SYNAPSE_BUDGET_UNKNOWN_RESERVE_USD", "0.07")
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    ledger.ensure_budget("tenant-a", 1.0)

    reservation = ledger.reserve(
        tenant_id="tenant-a", invocation_id="unknown", action_key="llm/x"
    )
    assert reservation.cost_status == "unknown"
    assert reservation.reserved_usd == pytest.approx(0.07)

    ledger.settle("unknown", actual_usd=None, usage={})
    summary = ledger.summary("tenant-a")["budgets"][0]
    assert summary["reserved_usd"] == pytest.approx(0.0)
    assert summary["unknown_usd"] == pytest.approx(0.07)
    assert any(event["event"] == "budget_settled" for event in ledger.events("unknown"))


def test_restart_preserves_budget_accounting(tmp_path):
    db_path = tmp_path / "budget.sqlite3"
    first = BudgetLedger(db_path)
    first.ensure_budget("tenant-a", 1.0)
    os.environ["SYNAPSE_BUDGET_PRICE_LOW"] = "0.1"
    first.reserve(
        tenant_id="tenant-a", invocation_id="persist", action_key="llm/x", cost_tier="low"
    )
    first.settle("persist", actual_usd=0.04, usage={})

    restarted = BudgetLedger(db_path)
    summary = restarted.summary("tenant-a")["budgets"][0]
    assert summary["settled_usd"] == pytest.approx(0.04)
    assert summary["reserved_usd"] == pytest.approx(0.0)


def test_llm_call_settles_once_and_replay_does_not_double_charge(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_BUDGET_PRICE_MEDIUM", "0.01")
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    router = PricedRouter(attempts=1)
    service = build_service(tmp_path, ledger, router)
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    client = TestClient(app)

    first = post(client, "budget-llm-1")
    assert first.status_code == 200
    assert first.json()["budget_reserved_usd"] == pytest.approx(0.01)
    replay = post(client, "budget-llm-1")
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True

    summary = ledger.summary("local")["budgets"][0]
    # One recorded provider attempt with a tier estimate; an unverified extra
    # attempt cannot be silently charged twice.
    assert summary["settled_usd"] == pytest.approx(0.01)
    assert summary["reserved_usd"] == pytest.approx(0.0)
    assert router.calls == 1


def test_budget_exhaustion_blocks_the_provider_call(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_BUDGET_PRICE_MEDIUM", "0.01")
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    router = PricedRouter()
    service = build_service(tmp_path, ledger, router, limit=0.001)
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    client = TestClient(app)

    denied = post(client, "budget-exhausted")

    assert denied.status_code == 400
    assert "budget exhausted" in denied.json()["detail"]
    assert router.calls == 0


def test_budget_events_never_contain_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_BUDGET_PRICE_MEDIUM", "0.01")
    ledger = BudgetLedger(tmp_path / "budget.sqlite3")
    router = PricedRouter()
    service = build_service(tmp_path, ledger, router)
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    client = TestClient(app)

    response = client.post(
        "/api/v1/router/execute",
        json={"task": "secret prompt", "parameters": {"api_key": "sk-budget-secret"}},
        params={"idempotency_key": "secret-budget"},
    )
    assert response.status_code == 200
    invocation_id = response.json()["invocation_receipt"]["invocation_id"]
    events = str(ledger.events(invocation_id)) + str(service.store.events(invocation_id))
    assert "sk-budget-secret" not in events
    assert "secret prompt" not in events
