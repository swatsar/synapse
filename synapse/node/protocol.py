"""Versioned, strictly validated messages for the Synapse Node protocol."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "1.0"
MAX_MESSAGE_BYTES = 256_000


class ProtocolError(ValueError):
    pass


def encode(message: dict[str, Any]) -> bytes:
    raw = json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("node protocol message exceeds size limit")
    return raw


def decode(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("node protocol message exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError("invalid node protocol message") from exc
    if not isinstance(payload, dict):
        raise ProtocolError("node protocol message must be an object")
    if payload.get("protocol_version") != PROTOCOL_VERSION:
        raise ProtocolError(
            f"incompatible node protocol version: {payload.get('protocol_version')!r}"
        )
    return payload


@dataclass(frozen=True)
class NodeHello:
    node_id: str
    tenant_id: str
    advertised_capabilities: tuple[str, ...]
    enrollment_token: str
    max_concurrent: int = 2
    protocol_version: str = PROTOCOL_VERSION


@dataclass(frozen=True)
class NodeHeartbeat:
    node_id: str
    tenant_id: str
    status: str = "available"
    protocol_version: str = PROTOCOL_VERSION


@dataclass(frozen=True)
class DispatchRequest:
    invocation_id: str
    task_id: str
    tenant_id: str
    node_id: str
    action_key: str
    params_fingerprint: str
    delegated_capabilities: tuple[str, ...]
    deadline: str
    idempotency_key: str
    fencing_generation: int
    trace_id: str | None = None
    protocol_version: str = PROTOCOL_VERSION


@dataclass(frozen=True)
class DispatchAcknowledgment:
    invocation_id: str
    node_id: str
    fencing_generation: int
    accepted: bool
    reason: str = ""
    protocol_version: str = PROTOCOL_VERSION


@dataclass(frozen=True)
class ExecutionReceiptMessage:
    invocation_id: str
    node_id: str
    fencing_generation: int
    action_key: str
    params_fingerprint: str
    status: str
    result: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    executed_at: str = ""
    receipt_hmac: str = ""
    protocol_version: str = PROTOCOL_VERSION


@dataclass(frozen=True)
class NodeError:
    invocation_id: str | None
    node_id: str
    code: str
    message: str
    protocol_version: str = PROTOCOL_VERSION
