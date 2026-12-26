"""Core-side authorization for remote node dispatch and receipt verification."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Any

from synapse.core.invocation import (
    ExecutionObservation,
    ExecutionReceipt,
    ReconciliationDecision,
)
from synapse.node.store import NodeRuntimeStore


class NodeAuthorizationError(PermissionError):
    pass


class NodeAuthority:
    def __init__(self, store: NodeRuntimeStore, ca_key=None, ca_cert=None):
        self.store = store
        self.ca_key = ca_key
        self.ca_cert = ca_cert

    @staticmethod
    def _parse_time(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    async def enroll(
        self,
        *,
        token: str,
        node_id: str,
        tenant_id: str,
        advertised_capabilities: list[str],
        display_name: str = "",
        credential_store=None,
        max_concurrent: int = 2,
    ) -> dict[str, Any]:
        claim = self.store.consume_enrollment_token(token)
        if claim is None:
            raise NodeAuthorizationError("enrollment token is invalid, expired or already used")
        if claim["tenant_id"] != tenant_id:
            raise NodeAuthorizationError("enrollment token belongs to a different tenant")
        caps = set(claim["allowed_capabilities"])
        advertised = set(advertised_capabilities)
        authorized = sorted(caps & advertised)  # never grant more than policy allows
        if not authorized:
            raise NodeAuthorizationError("node advertised no policy-authorized capability")
        receipt_key = secrets.token_urlsafe(32)
        if credential_store is not None:
            await credential_store.store(
                f"secret://db/nodes/{node_id}/receipt_key",
                receipt_key,
                {"node_id": node_id, "tenant_id": tenant_id},
            )
        if self.ca_key is None or self.ca_cert is None:
            raise NodeAuthorizationError("node certificate authority is not configured")
        from synapse.node.certs import fingerprint, issue_leaf

        cert_pem, key_pem = issue_leaf(
            self.ca_key,
            self.ca_cert,
            common_name=node_id,
            tenant_id=tenant_id,
            client=True,
        )
        record = self.store.register_node(
            node_id=node_id,
            tenant_id=tenant_id,
            display_name=display_name or node_id,
            certificate_fingerprint=fingerprint(cert_pem),
            authorized_capabilities=authorized,
            advertised_capabilities=sorted(advertised),
            receipt_key=receipt_key,
            max_concurrent=max_concurrent,
        )
        return {
            "node_id": node_id,
            "tenant_id": tenant_id,
            "authorized_capabilities": authorized,
            "client_cert": cert_pem,
            "client_key": key_pem,
            "receipt_key": receipt_key,
            "protocol_version": "1.0",
        }

    def trusted_node(self, node_id: str, tenant_id: str) -> dict[str, Any]:
        node = self.store.get_node(node_id)
        if node is None:
            raise NodeAuthorizationError("unknown node")
        if node["trust_state"] != "trusted":
            raise NodeAuthorizationError("node is not trusted")
        if node["tenant_id"] != tenant_id:
            raise NodeAuthorizationError("node belongs to a different tenant")
        if self._parse_time(node["credential_expires_at"]) <= datetime.now(UTC):
            raise NodeAuthorizationError("node credential has expired")
        return node

    def select_node(
        self,
        *,
        tenant_id: str,
        required_capabilities: list[str],
        deadline: str,
        affinity_node_id: str | None = None,
    ) -> dict[str, Any]:
        candidates = [
            node
            for node in self.store.list_nodes(tenant_id=tenant_id)
            if node["trust_state"] == "trusted"
            and self._parse_time(node["credential_expires_at"]) > datetime.now(UTC)
            and set(required_capabilities) <= set(node["authorized_capabilities"])
            and self.store.active_dispatches(node["node_id"]) < node.get("max_concurrent", 2)
        ]
        if affinity_node_id:
            candidates = [node for node in candidates if node["node_id"] == affinity_node_id]
        if not candidates:
            existing = self.store.list_nodes(tenant_id=tenant_id)
            if existing and all(node["trust_state"] != "trusted" for node in existing):
                raise NodeAuthorizationError("no trusted node is available for this tenant")
            raise NodeAuthorizationError("no authorized node can execute this action")
        # Reuse the existing deterministic scheduler for stable ordering without
        # replacing node selection policy.
        from synapse.control_plane.tenant_scheduler import (
            SchedulingRequest,
            TenantScheduler,
            TenantContext,
        )

        scheduler = TenantScheduler()
        scheduler.register_tenant(
            TenantContext(
                tenant_id=tenant_id,
                tenant_hash=hashlib.sha256(tenant_id.encode()).hexdigest(),
                capabilities=sorted({cap for node in candidates for cap in node["authorized_capabilities"]}),
                resource_quota={},
                created_at=datetime.now(UTC).isoformat(),
            )
        )
        request = SchedulingRequest(
            request_id=f"{tenant_id}:{','.join(sorted(required_capabilities))}:{deadline}",
            tenant_id=tenant_id,
            task_type="node.inspect",
            priority=1,
            required_capabilities=sorted(required_capabilities),
            execution_seed=0,
            timestamp=datetime.now(UTC).isoformat(),
        )
        decision = scheduler.schedule(request)
        loads = [self.store.active_dispatches(item["node_id"]) for item in candidates]
        minimum = min(loads)
        eligible = [node for node, load in zip(candidates, loads) if load == minimum]
        chosen = eligible[
            int(decision.decision_hash, 16) % len(eligible)
        ]
        return chosen

    def authorize_dispatch(
        self,
        *,
        principal_capabilities: tuple[str, ...],
        tenant_id: str,
        node: dict[str, Any],
        action_capabilities: tuple[str, ...],
        delegated_scope: tuple[str, ...],
    ) -> tuple[str, ...]:
        allowed = (
            set(principal_capabilities)
            & set(node["authorized_capabilities"])
            & set(action_capabilities)
            & set(delegated_scope)
        )
        if not set(action_capabilities) <= allowed:
            raise NodeAuthorizationError("delegated capabilities do not authorize this action")
        return tuple(sorted(allowed))

    async def verify_receipt(
        self,
        *,
        invocation_id: str,
        node_id: str,
        tenant_id: str,
        receipt: dict[str, Any],
        credential_store=None,
    ) -> tuple[ReconciliationDecision, ExecutionObservation]:
        node = self.trusted_node(node_id, tenant_id)
        if credential_store is None:
            raise NodeAuthorizationError("credential store is not configured")
        from synapse.llm.credentials.protocol import SecretError

        try:
            secret = await credential_store.resolve(
                f"secret://db/nodes/{node_id}/receipt_key"
            )
            key = secret.reveal()
        except SecretError as exc:
            raise NodeAuthorizationError("receipt signing key is unavailable") from exc
        if not hmac.compare_digest(
            hashlib.sha256(key.encode()).hexdigest(), node["receipt_key_hash"]
        ):
            raise NodeAuthorizationError("receipt signing key is not bound to this node")
        expected = NodeRuntimeStore.receipt_hmac(key, receipt)
        if not hmac.compare_digest(expected, receipt.get("receipt_hmac", "")):
            raise NodeAuthorizationError("receipt signature is invalid")
        if receipt.get("invocation_id") != invocation_id or receipt.get("node_id") != node_id:
            raise NodeAuthorizationError("receipt does not match the dispatched invocation")
        fingerprint = receipt.get("params_fingerprint")
        evidence = receipt.get("evidence") or {}
        verified = bool(
            evidence.get("result_digest")
            and evidence.get("action_key")
            and evidence.get("executed_at")
            and receipt.get("executed_at")
        )
        observation = ExecutionObservation(
            invocation_id=invocation_id,
            observed_external_state={
                "node_id": node_id,
                "status": receipt.get("status"),
                "result_digest": evidence.get("result_digest"),
                "node_reported_uptime_seconds": (receipt.get("result") or {}).get("uptime_seconds"),
            },
            evidence={
                "receipt_hmac": receipt.get("receipt_hmac"),
                "certificate_fingerprint": node["certificate_fingerprint"],
                "params_fingerprint": fingerprint,
            },
            verification_status="verified" if verified else "unverifiable",
            confidence=0.9 if verified else 0.0,
        )
        decision = ReconciliationDecision(
            invocation_id=invocation_id,
            decision="confirmed_success" if verified and receipt.get("status") == "success" else (
                "confirmed_failure" if verified else "needs_manual"
            ),
            reason="node receipt verified" if verified else "required evidence is missing",
            verification_status=observation.verification_status,
            confidence=observation.confidence,
            manual_review_required=not verified,
        )
        return decision, observation
