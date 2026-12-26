"""Short-lived, in-memory handoff for raw secrets entering the gate.

HTTP handlers accept an API key in a request body, but raw secrets must never be
written to invocation params, the SQLite ledger, audit events or HTTP responses.
The handler places the value here and passes only an opaque token through the
invocation; the manifest handler consumes the token once and persists the secret
through the existing encrypted CredentialStore.

Threat model: the token is single-use, process-local and expires quickly. It
does not survive a process restart; a request interrupted before consumption
must be retried with the secret supplied again. An attacker with code execution
inside the server process can still read memory — this is not a defense against
a compromised host.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import time
from secrets import token_urlsafe
from threading import Lock
from typing import Any

_DEFAULT_TTL_SECONDS = 120.0
_pending: dict[str, tuple[float, str, dict[str, Any]]] = {}
_lock = Lock()


def store_pending(value: str, meta: dict[str, Any] | None = None) -> str:
    token = token_urlsafe(32)
    with _lock:
        _pending[token] = (time.monotonic() + _DEFAULT_TTL_SECONDS, value, dict(meta or {}))
    return token


def consume_pending(token: str | None) -> tuple[str | None, dict[str, Any]]:
    if not token:
        return None, {}
    with _lock:
        entry = _pending.pop(token, None)
    if entry is None or entry[0] < time.monotonic():
        return None, {}
    return entry[1], entry[2]


def discard_pending(token: str | None) -> None:
    if not token:
        return
    with _lock:
        _pending.pop(token, None)
