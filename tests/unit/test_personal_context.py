"""P1.8 personal context and dataset contracts."""
import pytest

from synapse.api.personal_context import (
    CONTEXT_POLICY_REVISION, PersonalAIContext, PersonalContextManager,
)
from synapse.api.personal_datasets import (
    DatasetContractError, PersonalExample, build_personal_manifest,
    manifest_to_samples,
)
from synapse.api.workspace_store import WorkspaceStore

pytestmark = pytest.mark.unit


class Principal:
    tenant_id = "local"
    principal_id = "alice"
    capabilities = ("memory:read",)


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspace.sqlite3")


def test_memory_is_owner_scoped_and_provenance_weighted(store):
    owner = "local:alice"
    store.create_personal_memory({
        "memory_id": "m1", "owner_id": owner, "tenant_id": "local",
        "workspace_id": "/workspace", "content": "Python type hints и pytest",
        "provenance": "user_explicit", "confidence": 1.0,
    })
    store.create_personal_memory({
        "memory_id": "m2", "owner_id": "local:bob", "tenant_id": "local",
        "workspace_id": "/workspace", "content": "Python type hints и pytest",
        "provenance": "user_explicit", "confidence": 1.0,
    })
    manager = PersonalContextManager(store)
    context = manager.build_context(principal=Principal(), workspace_root="/workspace")
    assert context.owner_id == owner
    assembled = manager.assemble(context, query="Python type hints pytest")
    assert any(block.source_id == "m1" for block in assembled.blocks)
    assert all(block.source_id != "m2" for block in assembled.blocks)
    assert assembled.policy_revision == CONTEXT_POLICY_REVISION


def test_inferred_memory_is_excluded_and_budget_enforced(store):
    owner = "local:alice"
    for index in range(5):
        store.create_personal_memory({
            "memory_id": f"m{index}", "owner_id": owner, "tenant_id": "local",
            "workspace_id": "/workspace", "content": f"Python pytest preference {index}",
            "provenance": "agent_inferred", "confidence": 0.9,
        })
    store.create_personal_memory({
        "memory_id": "verified", "owner_id": owner, "tenant_id": "local",
        "workspace_id": "/workspace", "content": "Python pytest verified",
        "provenance": "user_confirmed", "confidence": 1.0,
    })
    manager = PersonalContextManager(store)
    context = manager.build_context(principal=Principal(), workspace_root="/workspace")
    assembled = manager.assemble(context, query="Python pytest", token_budget=120)
    assert all(block.source_id == "verified" for block in assembled.blocks)
    assert assembled.used_tokens <= assembled.token_budget


def test_dataset_requires_consent_and_holdout_separation():
    examples = [
        PersonalExample("e1", "Повтори Synapse", "Synapse", "user", "explicit_owner_consent", verified=True),
        PersonalExample("e2", "2+2?", "4", "user", "explicit_owner_consent", split="holdout", verified=True),
    ]
    manifest = build_personal_manifest(owner_id="local:alice", tenant_id="local", name="d", examples=examples)
    assert manifest["consent"] == "explicit_owner_consent"
    assert len(manifest_to_samples(manifest)) == 2
    bad = [PersonalExample("e3", "x", "y", "user", "no_consent", verified=True)]
    with pytest.raises(DatasetContractError, match="consent"):
        build_personal_manifest(owner_id="local:alice", tenant_id="local", name="d", examples=bad)
    with pytest.raises(DatasetContractError, match="unverified"):
        build_personal_manifest(
            owner_id="local:alice", tenant_id="local", name="d",
            examples=[PersonalExample("e4", "a", "b", "user", "explicit_owner_consent")],
        )
