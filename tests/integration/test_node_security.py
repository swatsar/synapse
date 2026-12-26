"""Node Runtime security invariants without external infrastructure."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend
from synapse.llm.credentials.store import CredentialStore
from synapse.node.authority import NodeAuthorizationError, NodeAuthority
from synapse.node.certs import generate_ca, load_ca
from synapse.node.protocol import PROTOCOL_VERSION, ProtocolError, decode, encode
from synapse.node.store import NodeRuntimeStore


@pytest.fixture
def node_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_SECRET_KEY", "node-security-master")
    generate_ca(tmp_path / "ca_cert.pem")
    ca_key, ca_cert = load_ca(tmp_path / "ca_cert.pem")
    credentials = CredentialStore()
    credentials.register_backend(
        EncryptedDatabaseSecretBackend(
            str(tmp_path / "credentials.sqlite3"), master_key="node-security-master"
        ),
        make_default=True,
    )
    store = NodeRuntimeStore(tmp_path / "node_runtime.sqlite3")
    return NodeAuthority(store, ca_key=ca_key, ca_cert=ca_cert), store, credentials


def _enroll(authority, credentials, *, node_id="node-01", tenant="local", caps=("node:inspect",)):
    token = authority.store.create_enrollment_token(
        tenant_id=tenant, allowed_capabilities=list(caps)
    )
    return asyncio.run(
        authority.enroll(
            token=token,
            node_id=node_id,
            tenant_id=tenant,
            advertised_capabilities=list(caps),
            credential_store=credentials,
        )
    )


def test_enrollment_token_is_single_use(node_env):
    authority, _, credentials = node_env
    token = authority.store.create_enrollment_token(
        tenant_id="local", allowed_capabilities=["node:inspect"]
    )
    asyncio.run(
        authority.enroll(
            token=token, node_id="one", tenant_id="local",
            advertised_capabilities=["node:inspect"], credential_store=credentials,
        )
    )
    with pytest.raises(NodeAuthorizationError, match="enrollment token"):
        asyncio.run(
            authority.enroll(
                token=token, node_id="two", tenant_id="local",
                advertised_capabilities=["node:inspect"], credential_store=credentials,
            )
        )


def test_expired_enrollment_token_is_rejected(node_env):
    authority, _, credentials = node_env
    token = authority.store.create_enrollment_token(
        tenant_id="local", allowed_capabilities=["node:inspect"], ttl_seconds=0
    )
    with pytest.raises(NodeAuthorizationError):
        asyncio.run(
            authority.enroll(
                token=token, node_id="expired", tenant_id="local",
                advertised_capabilities=["node:inspect"], credential_store=credentials,
            )
        )


def test_untrusted_and_revoked_nodes_are_rejected(node_env):
    authority, _, credentials = node_env
    _enroll(authority, credentials)
    with pytest.raises(NodeAuthorizationError, match="not trusted"):
        authority.trusted_node("node-01", "local")
    authority.store.trust_node("node-01")
    assert authority.trusted_node("node-01", "local")["node_id"] == "node-01"
    authority.store.revoke_node("node-01")
    with pytest.raises(NodeAuthorizationError, match="not trusted"):
        authority.trusted_node("node-01", "local")


def test_node_cannot_grant_itself_capabilities(node_env):
    authority, _, credentials = node_env
    token = authority.store.create_enrollment_token(
        tenant_id="local", allowed_capabilities=["node:inspect"]
    )
    asyncio.run(
        authority.enroll(
            token=token, node_id="node-01", tenant_id="local",
            advertised_capabilities=["node:inspect", "fs:write"],
            credential_store=credentials,
        )
    )
    authority.store.trust_node("node-01")
    node = authority.trusted_node("node-01", "local")
    assert node["authorized_capabilities"] == ["node:inspect"]
    assert "fs:write" in node["advertised_capabilities"]
    with pytest.raises(NodeAuthorizationError, match="delegated capabilities"):
        authority.authorize_dispatch(
            principal_capabilities=("node:inspect", "fs:write"),
            tenant_id="local",
            node=node,
            action_capabilities=("fs:write",),
            delegated_scope=("fs:write",),
        )


def test_cross_tenant_node_selection_is_refused(node_env):
    authority, _, credentials = node_env
    _enroll(authority, credentials, node_id="foreign", tenant="tenant-b")
    authority.store.trust_node("foreign")
    with pytest.raises(NodeAuthorizationError):
        authority.select_node(
            tenant_id="local",
            required_capabilities=["node:inspect"],
            deadline=datetime.now(UTC).isoformat(),
        )


def _receipt(authority, store, node_id, *, key, evidence=None, generation=1):
    receipt = {
        "invocation_id": "inv-1",
        "node_id": node_id,
        "fencing_generation": generation,
        "action_key": "node/system.inspect",
        "params_fingerprint": "fp",
        "status": "success",
        "result": {"uptime_seconds": 1.0},
        "evidence": evidence if evidence is not None else {
            "result_digest": "abc",
            "action_key": "node/system.inspect",
            "executed_at": datetime.now(UTC).isoformat(),
        },
        "executed_at": datetime.now(UTC).isoformat(),
    }
    receipt["receipt_hmac"] = NodeRuntimeStore.receipt_hmac(key, receipt)
    return receipt


def test_forged_receipt_is_rejected(node_env):
    authority, _, credentials = node_env
    enrollment = _enroll(authority, credentials)
    authority.store.trust_node("node-01")
    receipt = _receipt(authority, authority.store, "node-01", key="wrong-key")
    with pytest.raises(NodeAuthorizationError, match="signature|bound"):
        asyncio.run(
            authority.verify_receipt(
                invocation_id="inv-1", node_id="node-01", tenant_id="local",
                receipt=receipt, credential_store=credentials,
            )
        )


def test_receipt_without_required_evidence_is_unverified(node_env):
    authority, _, credentials = node_env
    enrollment = _enroll(authority, credentials)
    authority.store.trust_node("node-01")
    key = enrollment["receipt_key"]
    receipt = _receipt(authority, authority.store, "node-01", key=key, evidence={})
    decision, observation = asyncio.run(
        authority.verify_receipt(
            invocation_id="inv-1", node_id="node-01", tenant_id="local",
            receipt=receipt, credential_store=credentials,
        )
    )
    assert decision.decision == "needs_manual"
    assert observation.verification_status == "unverifiable"
    assert decision.manual_review_required is True


def test_dispatch_completion_is_single_use(node_env):
    authority, _, credentials = node_env
    _enroll(authority, credentials)
    now = datetime.now(UTC).isoformat()
    dispatch = authority.store.create_dispatch(
        {
            "invocation_id": "inv-replay", "task_id": "t", "tenant_id": "local",
            "node_id": "node-01", "action_key": "node/system.inspect",
            "params_fingerprint": "fp", "delegated_capabilities": ["node:inspect"],
            "deadline": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
            "idempotency_key": "key", "trace_id": None,
        },
        fencing_generation=1,
    )
    assert dispatch["status"] == "pending"
    assert authority.store.complete_dispatch(
        "inv-replay", status="succeeded", receipt={"r": 1}, result={"ok": True}
    ) is True
    assert authority.store.complete_dispatch(
        "inv-replay", status="succeeded", receipt={"r": 2}, result={"ok": False}
    ) is False
    assert authority.store.get_dispatch("inv-replay")["receipt"] == {"r": 1}


def test_dispatch_token_is_action_scoped_and_forgery_resistant(node_env):
    authority, store, credentials = node_env
    enrollment = _enroll(authority, credentials)
    key = enrollment["receipt_key"]
    dispatch = {
        "invocation_id": "inv-token",
        "node_id": "node-01",
        "tenant_id": "local",
        "action_key": "node/system.inspect",
        "params_fingerprint": "fp",
        "delegated_capabilities": ["node:inspect"],
        "deadline": "2026-01-01T00:00:00+00:00",
        "idempotency_key": "key",
        "fencing_generation": 3,
    }
    token = store.dispatch_token(key, dispatch)
    assert store.verify_dispatch_token(key, dispatch, token) is True
    assert store.verify_dispatch_token(key, {**dispatch, "action_key": "node/write"}, token) is False
    assert store.verify_dispatch_token(key, {**dispatch, "fencing_generation": 4}, token) is False
    assert store.verify_dispatch_token("wrong-key", dispatch, token) is False


def test_poll_waits_until_dispatch_has_its_delegation_token(node_env):
    _, store, _ = node_env
    dispatch = store.create_dispatch({
        "invocation_id": "signing", "task_id": "task", "node_id": "node-01",
        "tenant_id": "local", "action_key": "node/system.inspect",
        "delegated_capabilities": ["node:inspect"], "params_fingerprint": "fp",
        "deadline": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        "idempotency_key": "signing",
    }, fencing_generation=1)
    # A node can poll while the core is still resolving its credential.
    assert store.poll_dispatch("node-01") is None
    assert store.get_dispatch("signing")["status"] == "pending"
    token = store.dispatch_token("test-key", dispatch)
    store.set_dispatch_token("signing", token)
    claimed = store.poll_dispatch("node-01")
    assert store.verify_dispatch_token("test-key", claimed, claimed["delegated_token"])
    assert store.poll_dispatch("node-01") is None


def test_scheduler_skips_nodes_at_capacity(node_env):
    authority, store, credentials = node_env
    for node_id in ("node-a", "node-b"):
        token = store.create_enrollment_token(
            tenant_id="local", allowed_capabilities=["node:inspect"]
        )
        asyncio.run(
            authority.enroll(
                token=token, node_id=node_id, tenant_id="local",
                advertised_capabilities=["node:inspect"],
                credential_store=credentials, max_concurrent=1,
            )
        )
        store.trust_node(node_id)
    now = datetime.now(UTC)
    store.create_dispatch(
        {
            "invocation_id": "busy", "task_id": "t", "tenant_id": "local",
            "node_id": "node-a", "action_key": "node/system.inspect",
            "params_fingerprint": "fp", "delegated_capabilities": ["node:inspect"],
            "deadline": (now + timedelta(minutes=1)).isoformat(),
            "idempotency_key": "busy", "trace_id": None,
        },
        fencing_generation=1,
    )
    chosen = authority.select_node(
        tenant_id="local",
        required_capabilities=["node:inspect"],
        deadline=now.isoformat(),
    )
    assert chosen["node_id"] == "node-b"


def test_protocol_rejects_incompatible_version_and_oversized_messages():
    with pytest.raises(ProtocolError):
        decode(b'{"protocol_version":"9.9"}')
    with pytest.raises(ProtocolError):
        encode({"protocol_version": PROTOCOL_VERSION, "blob": "x" * 300_000})




