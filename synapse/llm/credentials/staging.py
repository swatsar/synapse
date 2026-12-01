"""Durable, multi-worker staging for secrets submitted with configuration changes.

A raw secret is never placed in invocation params or the ledger. The HTTP
handler encrypts it through the existing CredentialStore under a one-time
`secret://db/staging/<token>` reference; only the opaque token travels in
`InvocationRequest.secret_handoff`. A small SQLite claim table makes possession
single-use across independent worker processes.

Threat model: the Fernet master key (`SYNAPSE_SECRET_KEY`) and the credential
database must be protected; staging rows expire and are deleted on consumption.
If an operator rotates the master key, outstanding staged secrets can no longer
be decrypted and the invocation fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from synapse.llm.credentials.protocol import SecretError
from synapse.llm.credentials.store import CredentialStore

PROTOCOL_VERSION = "1.0"
STAGING_BACKEND = "db"
_DEFAULT_TTL_SECONDS = 900
_HMAC_CONTEXT = b"synapse-credential-binding-v1"


def credential_binding(secret: str) -> str:
    """Server-side HMAC of a secret, safe to store in approval records."""
    key = os.getenv("SYNAPSE_SECRET_KEY", "")
    if not key:
        raise SecretError("SYNAPSE_SECRET_KEY is required for credential binding")
    digest = hmac.new(
        key.encode("utf-8"), _HMAC_CONTEXT + secret.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"hmac-sha256:{digest}"


def binding_matches(expected: str | None, actual: str | None) -> bool:
    if not expected or not actual:
        return False
    return hmac.compare_digest(expected, actual)


def _claims_path() -> Path:
    configured = os.getenv("SYNAPSE_STAGING_CLAIMS_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    base = Path(os.getenv("SYNAPSE_CREDENTIALS_DB_PATH", "config/credentials.sqlite3"))
    return base.parent / "staging_claims.sqlite3"


class StagingClaimStore:
    """Single-use claim ledger for staged credentials (not a secret store)."""

    def __init__(self, path: str | Path | None = None):
        self.path = str(Path(path or _claims_path()).expanduser().resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS staging_claims("
                " token TEXT PRIMARY KEY, claimed_at TEXT NOT NULL, purpose TEXT NOT NULL)"
            )
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=15)

    def claim(self, token: str, purpose: str) -> bool:
        with closing(self._connect()) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO staging_claims(token, claimed_at, purpose) "
                "VALUES (?,?,?)",
                (token, datetime.now(UTC).isoformat(), purpose),
            )
            db.commit()
            return cursor.rowcount == 1

    def release(self, token: str) -> None:
        with closing(self._connect()) as db:
            db.execute("DELETE FROM staging_claims WHERE token=?", (token,))
            db.commit()


@dataclass(frozen=True)
class StagedSecret:
    token: str
    ref: str
    credential_binding: str
    expires_at: str


async def stage_secret(
    credentials: CredentialStore,
    secret: str,
    *,
    purpose: str,
    principal_id: str,
    expires_in_seconds: int = _DEFAULT_TTL_SECONDS,
) -> StagedSecret:
    if STAGING_BACKEND not in credentials.list_backends():
        raise SecretError(
            "encrypted credential storage is not configured; set SYNAPSE_SECRET_KEY "
            "and restart before submitting secrets"
        )
    token = f"stg_{uuid.uuid4().hex}"
    expires = (datetime.now(UTC) + timedelta(seconds=expires_in_seconds)).isoformat()
    binding = credential_binding(secret)
    ref = f"secret://{STAGING_BACKEND}/staging/{token}"
    await credentials.store(
        ref,
        secret,
        {
            "purpose": purpose,
            "principal_id": principal_id,
            "expires_at": expires,
            "credential_binding": binding,
            "status": "staged",
        },
    )
    return StagedSecret(token, ref, binding, expires)


async def claim_staged_secret(
    credentials: CredentialStore,
    token: str | None,
    *,
    purpose: str,
    principal_id: str,
    expected_binding: str | None = None,
    claims: StagingClaimStore | None = None,
) -> tuple[str, str] | None:
    """Resolve and consume a staged secret once; never log the value."""
    if not token:
        return None
    claims = claims or StagingClaimStore()
    ref = f"secret://{STAGING_BACKEND}/staging/{token}"
    try:
        value = await credentials.resolve(ref)
    except SecretError:
        return None  # already consumed, expired by cleanup, or never staged
    metadata = value.metadata or {}
    expires = metadata.get("expires_at")
    if expires and datetime.fromisoformat(expires) <= datetime.now(UTC):
        await credentials.delete(ref)
        return None
    if metadata.get("purpose") != purpose or metadata.get("principal_id") != principal_id:
        return None
    fingerprint = metadata.get("credential_binding")
    if expected_binding and not binding_matches(expected_binding, fingerprint):
        return None
    # Claim only after all checks pass, so a rejected request can be retried.
    if not claims.claim(token, purpose):
        return None
    await credentials.delete(ref)
    return value.reveal(), fingerprint


async def discard_staged_secret(
    credentials: CredentialStore, token: str | None, *, claims: StagingClaimStore | None = None
) -> None:
    if not token:
        return
    ref = f"secret://{STAGING_BACKEND}/staging/{token}"
    try:
        await credentials.delete(ref)
    except SecretError:
        pass
    if claims is not None:
        claims.release(token)
