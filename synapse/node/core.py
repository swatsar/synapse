"""Core-side HTTPS server for the first Synapse Node Runtime slice.

One transport only: authenticated HTTPS with mutual TLS for all node endpoints.
Node-initiated polling avoids inbound administrative ports on node machines.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from synapse.core.invocation import InvocationRequest, Principal
from synapse.node.authority import NodeAuthorizationError, NodeAuthority
from synapse.node.protocol import MAX_MESSAGE_BYTES, ProtocolError, decode, encode
from synapse.node.store import NodeRuntimeStore


def _fingerprint_der(raw: bytes | None) -> str:
    return hashlib.sha256(raw or b"").hexdigest()


def build_core_service(state_dir: Path, authority: NodeAuthority, credential_store):
    from synapse.api.invocation_service import InvocationService
    from synapse.api.platform_actions import register_platform_actions
    from synapse.api.workspace_store import WorkspaceStore
    from synapse.core.invocation_store import SqliteInvocationStore
    from synapse.security.approval_authority import ApprovalAuthority
    from synapse.security.capability_manager import CapabilityManager
    from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    workspace = WorkspaceStore(state_dir / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=state_dir,
        store=SqliteInvocationStore(state_dir / "invocations.sqlite3"),
        approvals=ApprovalAuthority(workspace),
    )
    service.node_authority = authority
    service.credential_store = credential_store
    register_platform_actions(service)
    return service


class NodeCoreHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SynapseNodeCore/1.0"

    @property
    def runtime(self) -> "NodeCoreServer":
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args) -> None:
        if self.runtime.verbose:
            super().log_message(fmt, *args)

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = encode(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_MESSAGE_BYTES:
            raise ProtocolError("invalid message size")
        return decode(self.rfile.read(length))

    def _authenticated_node(self, node_id: str) -> dict[str, Any]:
        raw = self.connection.getpeercert(binary_form=True)
        fingerprint = _fingerprint_der(raw)
        node = self.runtime.authority.trusted_node(
            node_id, self.runtime.authority.store.get_node(node_id)["tenant_id"]
        )
        if not fingerprint == node["certificate_fingerprint"]:
            raise NodeAuthorizationError("client certificate does not match node identity")
        return node

    def _handle(self, method: str) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/node/v1/enroll" and method == "POST":
                body = self._read()
                result = asyncio.run(
                    self.runtime.authority.enroll(
                        token=body["enrollment_token"],
                        node_id=body["node_id"],
                        tenant_id=body["tenant_id"],
                        advertised_capabilities=list(body.get("advertised_capabilities") or []),
                        display_name=body.get("display_name", ""),
                        credential_store=self.runtime.credential_store,
                        max_concurrent=int(body.get("max_concurrent", 2)),
                    )
                )
                self._send(200, {"enrollment": result, "protocol_version": "1.0"})
                return

            if path in {"/node/v1/heartbeat", "/node/v1/poll", "/node/v1/result"} and method == "POST":
                body = self._read()
                node_id = body["node_id"]
                node = self._authenticated_node(node_id)
                if path == "/node/v1/heartbeat":
                    self.runtime.authority.store.heartbeat(node_id)
                    self._send(200, {
                        "status": "ok",
                        "node_id": node_id,
                        "server_time": datetime.now(UTC).isoformat(),
                        "protocol_version": "1.0",
                    })
                    return
                if path == "/node/v1/poll":
                    dispatch = self.runtime.authority.store.poll_dispatch(node_id)
                    self._send(200, {"dispatch": dispatch, "protocol_version": "1.0"})
                    return
                receipt = dict(body["receipt"])
                invocation_id = receipt.get("invocation_id", "")
                dispatch = self.runtime.authority.store.get_dispatch(invocation_id)
                if dispatch is None or dispatch["node_id"] != node_id:
                    raise NodeAuthorizationError("receipt does not match assigned node")
                if receipt.get("fencing_generation") != dispatch["fencing_generation"]:
                    raise NodeAuthorizationError("stale fencing generation")
                # The raw key is explicitly removed before persistence.
                receipt.pop("_receipt_key", None)
                decision, observation = asyncio.run(
                    self.runtime.authority.verify_receipt(
                        invocation_id=invocation_id,
                        node_id=node_id,
                        tenant_id=node["tenant_id"],
                        receipt=receipt,
                        credential_store=self.runtime.credential_store,
                    )
                )
                status = "succeeded" if decision.decision == "confirmed_success" else "failed"
                self.runtime.authority.store.complete_dispatch(
                    invocation_id,
                    status=status,
                    receipt=receipt,
                    result=receipt.get("result"),
                    reconciliation_state=decision.decision,
                )
                self._send(200, {"accepted": True, "decision": decision.decision, "protocol_version": "1.0"})
                return

            if path.startswith("/api/v1/node/") and method == "POST" and (
                path.endswith("/trust") or path.endswith("/revoke")
            ):
                if self.headers.get("X-Core-Token") != self.runtime.api_token:
                    raise NodeAuthorizationError("invalid core api token")
                node_id = path.split("/")[4]
                changed = (
                    self.runtime.authority.store.trust_node(node_id)
                    if path.endswith("/trust")
                    else self.runtime.authority.store.revoke_node(node_id)
                )
                self._send(200 if changed else 404, {
                    "node_id": node_id,
                    "changed": changed,
                    "protocol_version": "1.0",
                })
                return

            if path == "/api/v1/node/inspect" and method == "POST":
                if self.headers.get("X-Core-Token") != self.runtime.api_token:
                    raise NodeAuthorizationError("invalid core api token")
                body = self._read()
                manager = self.runtime.service.capability_manager
                principal = Principal(
                    principal_id="api-operator",
                    capabilities=tuple(manager.granted_capabilities()),
                    workspace_root=self.runtime.state_dir,
                    role="operator",
                )
                result = asyncio.run(
                    self.runtime.service.invoke(
                        InvocationRequest(
                            principal=principal,
                            action_type="node",
                            action_name="inspect",
                            params={"node_id": body.get("node_id")} if body.get("node_id") else {},
                            deadline=datetime.now(UTC) + timedelta(seconds=float(body.get("timeout_seconds", 20))),
                            idempotency_key=body.get("idempotency_key"),
                        )
                    )
                )
                self._send(200 if result.success else 403, result.to_dict())
                return

            self._send(404, {"error": "not found", "protocol_version": "1.0"})
        except (NodeAuthorizationError, ProtocolError) as exc:
            self._send(403, {"error": str(exc), "protocol_version": "1.0"})
        except Exception as exc:  # never leak secrets in errors
            self._send(500, {"error": f"{type(exc).__name__}: {str(exc)[:300]}", "protocol_version": "1.0"})

    def do_POST(self) -> None:
        self._handle("POST")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._send(200, {"status": "ok", "protocol_version": "1.0"})
        else:
            self._send(404, {"error": "not found", "protocol_version": "1.0"})


class NodeCoreServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        state_dir: Path,
        *,
        host: str,
        port: int,
        api_token: str,
        ca_key,
        ca_cert,
        credential_store,
        verbose: bool = False,
    ):
        self.state_dir = state_dir.resolve()
        self.api_token = api_token
        self.verbose = verbose
        self.store = NodeRuntimeStore(self.state_dir / "node_runtime.sqlite3")
        self.authority = NodeAuthority(self.store, ca_key=ca_key, ca_cert=ca_cert)
        self.credential_store = credential_store
        self.service = build_core_service(self.state_dir, self.authority, credential_store)
        super().__init__((host, port), NodeCoreHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            self.state_dir / "core_cert.pem", self.state_dir / "core_key.pem"
        )
        context.verify_mode = ssl.CERT_OPTIONAL
        context.load_verify_locations(cafile=str(self.state_dir / "ca_cert.pem"))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.socket = context.wrap_socket(self.socket, server_side=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser("synapse-node-core")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--state-dir", required=True)
    init.add_argument("--api-token", required=True)
    init.add_argument("--host", default="127.0.0.1")
    enroll = sub.add_parser("enroll-token")
    enroll.add_argument("--state-dir", required=True)
    enroll.add_argument("--tenant", required=True)
    enroll.add_argument("--capability", action="append", default=[])
    enroll.add_argument("--ttl", type=int, default=300)
    serve = sub.add_parser("serve")
    serve.add_argument("--state-dir", required=True)
    serve.add_argument("--api-token", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, required=True)
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir).expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)

    if args.command == "init":
        from synapse.node.certs import generate_ca, issue_leaf

        ca_key, ca_cert = generate_ca(state_dir / "ca_cert.pem")
        cert, key = issue_leaf(
            ca_key, ca_cert,
            common_name="synapse-core",
            tenant_id="core",
            client=False,
            hosts=(args.host, "localhost", "127.0.0.1"),
            hours=24 * 30,
        )
        (state_dir / "core_cert.pem").write_text(cert, encoding="utf-8")
        (state_dir / "core_key.pem").write_text(key, encoding="utf-8")
        (state_dir / "api_token.txt").write_text(args.api_token, encoding="utf-8")
        NodeRuntimeStore(state_dir / "node_runtime.sqlite3")
        print(state_dir / "ca_cert.pem")
        return 0

    if args.command == "enroll-token":
        store = NodeRuntimeStore(state_dir / "node_runtime.sqlite3")
        token = store.create_enrollment_token(
            tenant_id=args.tenant,
            allowed_capabilities=args.capability or ["node:inspect"],
            ttl_seconds=args.ttl,
        )
        print(token)
        return 0

    from synapse.llm.credentials.store import create_default_credential_store
    from synapse.node.certs import load_ca

    ca_key, ca_cert = load_ca(state_dir / "ca_cert.pem")
    credentials = create_default_credential_store()
    if "db" not in credentials.list_backends():
        from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend

        credentials.register_backend(
            EncryptedDatabaseSecretBackend(str(state_dir / "credentials.sqlite3")),
            make_default=True,
        )
    server = NodeCoreServer(
        state_dir,
        host=args.host,
        port=args.port,
        api_token=args.api_token,
        ca_key=ca_key,
        ca_cert=ca_cert,
        credential_store=credentials,
    )
    print(f"serving {args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        asyncio.run(credentials.close())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
