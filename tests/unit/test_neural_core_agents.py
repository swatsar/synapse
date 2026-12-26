"""Unit tests for declarative core agent profiles and their controlled replication."""

from __future__ import annotations

import pytest

from synapse.cognition import CognitionScope, CognitionValidationError
from synapse.neural_core.agents import CoreAgentStore

pytestmark = pytest.mark.unit


def _scope(tmp_path, *, tenant="tenant-a", user="api-operator"):
    return CognitionScope(
        tenant_id=tenant,
        workspace_id=str((tmp_path / "workspace").resolve()),
        user_id=user,
    )


def test_core_agent_store_create_manage_replicate_and_isolation(tmp_path):
    db_path = tmp_path / ".synapse" / "neural_core" / "agents.sqlite3"
    store = CoreAgentStore(db_path)
    scope = _scope(tmp_path)
    other = _scope(tmp_path, tenant="tenant-b")
    try:
        assert store.list_agents(scope) == ([], 0)
        assert not db_path.exists()
        created = store.create_agent(
            scope,
            name="core_self_developer",
            role="self_development",
            description="Declarative profile",
            allowed_capabilities=["model:train", "cognition:write"],
            config={"candidate_version": "core_v1"},
            metadata={"provenance": "core"},
            created_by_kind="principal",
            created_by_id="api-operator",
        )
        agent_id = created["agent_id"]
        assert agent_id.startswith("ca_")
        assert created["status"] == "active"
        assert created["generation"] == 0
        assert created["replicated_from"] is None
        assert created["allowed_capabilities"] == ["model:train", "cognition:write"]
        assert len(created["content_hash"]) == 64
        assert store.get_agent(other, agent_id) is None
        assert store.list_agents(other) == ([], 0)

        disabled = store.manage_agent(scope, agent_id, "disable", note="pause")
        assert disabled["status"] == "disabled"
        enabled = store.manage_agent(scope, agent_id, "enable")
        assert enabled["status"] == "active"
        replica = store.replicate_agent(scope, agent_id, name="developer replica")
        assert replica["agent_id"] != agent_id
        assert replica["replicated_from"] == agent_id
        assert replica["generation"] == 1
        assert replica["status"] == "active"
        assert replica["allowed_capabilities"] == created["allowed_capabilities"]
        assert replica["config"] == created["config"]
        agents, total = store.list_agents(scope)
        assert total == 2
        assert {item["agent_id"] for item in agents} == {agent_id, replica["agent_id"]}
        active, active_total = store.list_agents(scope, status="active")
        assert active_total == 2 and active
        events = store.list_events(scope, agent_id=replica["agent_id"])
        assert [event["event_type"] for event in events] == ["agent_replicated"]
        assert events[0]["data"]["replicated_from"] == agent_id
        archived = store.manage_agent(scope, agent_id, "archive")
        assert archived["status"] == "archived"
        assert store.list_agents(scope, status="archived")[1] == 1
    finally:
        store.close()

    reopened = CoreAgentStore(db_path)
    try:
        assert reopened.list_agents(scope)[1] == 2
        assert reopened.get_agent(scope, agent_id)["status"] == "archived"
    finally:
        reopened.close()


def test_core_agent_store_validation_and_archived_replication(tmp_path):
    store = CoreAgentStore(tmp_path / "agents.sqlite3")
    scope = _scope(tmp_path)
    try:
        with pytest.raises(CognitionValidationError, match="allowed_capabilities"):
            store.create_agent(scope, name="bad", role="test")
        with pytest.raises(CognitionValidationError, match="secret"):
            store.create_agent(
                scope,
                name="bad",
                role="test",
                allowed_capabilities=["model:train"],
                metadata={"api_key": "hidden"},
            )
        with pytest.raises(CognitionValidationError, match="agent_id"):
            store.get_agent(scope, "../escape")
        with pytest.raises(CognitionValidationError, match="status"):
            store.list_agents(scope, status="unknown")
        with pytest.raises(CognitionValidationError, match="not found"):
            store.manage_agent(scope, "ca_missing", "enable")
        agent = store.create_agent(
            scope,
            name="core",
            role="self_development",
            allowed_capabilities=["model:train"],
        )
        store.manage_agent(scope, agent["agent_id"], "archive")
        with pytest.raises(CognitionValidationError, match="archived"):
            store.replicate_agent(scope, agent["agent_id"])
    finally:
        store.close()
