"""Synapse Node daemon: authenticated, allow-listed remote execution."""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from synapse.node.actions import NODE_ACTIONS, execute
from synapse.node.protocol import PROTOCOL_VERSION, decode, encode
from synapse.node.store import NodeRuntimeStore


def _post(
    url: str, payload: dict[str, Any], context: ssl.SSLContext, timeout: float = 15.0
) -> dict[str, Any]:
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname:
        raise ValueError("Expected an HTTPS URL with a host")
    data = encode(payload)
    response = httpx.post(
        url,
        content=data,
        headers={"Content-Type": "application/json"},
        verify=context,
        timeout=timeout,
        follow_redirects=False,
    )
    if not response.is_success:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    return decode(response.content)


def _ssl_context(
    ca_cert: Path, cert: Path | None = None, key: Path | None = None
) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(ca_cert))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    if cert and key:
        context.load_cert_chain(str(cert), str(key))
    return context


def enroll(args) -> ssl.SSLContext:
    state = Path(args.state_dir).expanduser().resolve()
    state.mkdir(parents=True, exist_ok=True)
    context = _ssl_context(Path(args.ca_cert))
    response = _post(
        f"{args.core_url}/node/v1/enroll",
        {
            "enrollment_token": args.enroll_token,
            "node_id": args.node_id,
            "tenant_id": args.tenant,
            "advertised_capabilities": list(NODE_ACTIONS["node/system.inspect"]),
            "display_name": args.name or args.node_id,
            "max_concurrent": args.max_concurrent,
            "protocol_version": PROTOCOL_VERSION,
        },
        context,
    )
    enrollment = response["enrollment"]
    if enrollment["protocol_version"] != PROTOCOL_VERSION:
        raise RuntimeError("incompatible core protocol version")
    (state / "node_cert.pem").write_text(enrollment["client_cert"], encoding="utf-8")
    (state / "node_key.pem").write_text(enrollment["client_key"], encoding="utf-8")
    (state / "receipt_key.txt").write_text(enrollment["receipt_key"], encoding="utf-8")
    (state / "identity.json").write_text(
        json.dumps(
            {
                "node_id": enrollment["node_id"],
                "tenant_id": enrollment["tenant_id"],
                "capabilities": enrollment["authorized_capabilities"],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    print(f"enrolled {enrollment['node_id']}", flush=True)
    return _ssl_context(Path(args.ca_cert), state / "node_cert.pem", state / "node_key.pem")


def run(args) -> int:
    state = Path(args.state_dir).expanduser().resolve()
    if not (state / "node_cert.pem").exists():
        context = enroll(args)
    else:
        context = _ssl_context(Path(args.ca_cert), state / "node_cert.pem", state / "node_key.pem")
    identity = json.loads((state / "identity.json").read_text(encoding="utf-8"))
    node_id = identity["node_id"]
    tenant_id = identity["tenant_id"]
    receipt_key = (state / "receipt_key.txt").read_text(encoding="utf-8")
    processed: set[str] = set()
    print(f"node {node_id} started", flush=True)
    while True:
        try:
            _post(
                f"{args.core_url}/node/v1/heartbeat",
                {"node_id": node_id, "tenant_id": tenant_id, "protocol_version": PROTOCOL_VERSION},
                context,
            )
            response = _post(
                f"{args.core_url}/node/v1/poll",
                {"node_id": node_id, "protocol_version": PROTOCOL_VERSION},
                context,
            )
            dispatch = response.get("dispatch")
            if dispatch and dispatch["invocation_id"] not in processed:
                from datetime import datetime

                deadline = datetime.fromisoformat(dispatch["deadline"])
                if deadline.tzinfo is None:
                    import datetime as _dt

                    deadline = deadline.replace(tzinfo=_dt.timezone.utc)
                if deadline <= datetime.now(deadline.tzinfo):
                    processed.add(dispatch["invocation_id"])
                    continue
                if not NodeRuntimeStore.verify_dispatch_token(
                    receipt_key, dispatch, dispatch.get("delegated_token", "")
                ):
                    processed.add(dispatch["invocation_id"])
                    print("invalid dispatch delegation token", file=sys.stderr, flush=True)
                    continue
                if not set(dispatch.get("delegated_capabilities") or []) <= set(
                    identity["capabilities"]
                ):
                    processed.add(dispatch["invocation_id"])
                    print("dispatch exceeds authorized capabilities", file=sys.stderr, flush=True)
                    continue
                processed.add(dispatch["invocation_id"])
                outcome = execute(
                    dispatch["action_key"], {"invocation_id": dispatch["invocation_id"]}
                )
                executed_at = (
                    __import__("datetime")
                    .datetime.now(__import__("datetime").timezone.utc)
                    .isoformat()
                )
                receipt = {
                    "invocation_id": dispatch["invocation_id"],
                    "node_id": node_id,
                    "fencing_generation": dispatch["fencing_generation"],
                    "action_key": dispatch["action_key"],
                    "params_fingerprint": dispatch["params_fingerprint"],
                    "status": outcome.get("status", "failed"),
                    "result": outcome.get("result", {}),
                    "evidence": outcome.get("evidence", {}),
                    "error": outcome.get("error"),
                    "executed_at": outcome.get("evidence", {}).get("executed_at", executed_at),
                    "protocol_version": PROTOCOL_VERSION,
                }
                receipt["receipt_hmac"] = NodeRuntimeStore.receipt_hmac(receipt_key, receipt)
                receipt["_receipt_key"] = receipt_key
                _post(
                    f"{args.core_url}/node/v1/result",
                    {"node_id": node_id, "receipt": receipt, "protocol_version": PROTOCOL_VERSION},
                    context,
                )
        except (httpx.RequestError, TimeoutError) as exc:
            print(f"connection lost: {type(exc).__name__}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(
                f"node error: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr, flush=True
            )
        time.sleep(args.poll_interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser("synapse-node")
    parser.add_argument("--core-url", default="https://127.0.0.1:8443")
    parser.add_argument("--ca-cert", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--node-id", default="node-01")
    parser.add_argument("--tenant", default="local")
    parser.add_argument("--enroll-token", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--poll-interval", type=float, default=0.1)
    parser.add_argument("--max-concurrent", type=int, default=2)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
