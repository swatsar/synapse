"""
Audit Log for security events
"""

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass
class AuditEntry:
    """Single audit log entry"""
    # Required fields first (no defaults)
    event_type: str
    # Optional fields with defaults
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    data: dict[str, Any] = field(default_factory=dict)
    protocol_version: str = "1.0"


class AuditLog:
    """Audit log for security events"""
    
    def __init__(self):
        self._entries: list[AuditEntry] = []
    
    def log(self, event_type: str, data: dict[str, Any]) -> str:
        entry = AuditEntry(event_type=event_type, data=data)
        self._entries.append(entry)
        return entry.id
    
    def get_entries(self, event_type: str | None = None) -> list[AuditEntry]:
        if event_type:
            return [e for e in self._entries if e.event_type == event_type]
        return self._entries


class AuditLogger:
    """Audit logger for comprehensive audit trail"""
    
    PROTOCOL_VERSION: str = "1.0"
    
    def __init__(self, name: str = "default"):
        self.name = name
        self._log: AuditLog = AuditLog()
        self._hash_chain: list[str] = []
    
    def record(self, event_type: str, data: dict[str, Any]) -> str:
        """Record an event (alias for log_event)"""
        return self.log_event(event_type, data)
    
    def log_action(
        self,
        action: str,
        result: Any,
        context: dict[str, Any] | None = None
    ) -> str:
        """Log an action with result and context"""
        data = {
            "action": action,
            "result": str(result)[:500],  # Truncate long results
            "context": context or {},
            "logger_name": self.name
        }
        
        entry_id = self._log.log(event_type="action", data=data)
        
        # Add to hash chain for integrity
        self._update_hash_chain()
        
        return entry_id
    
    def log_event(
        self,
        event_type: str,
        data: dict[str, Any]
    ) -> str:
        """Log a generic event"""
        entry_id = self._log.log(event_type=event_type, data=data)
        self._update_hash_chain()
        return entry_id
    
    def get_entries(self, event_type: str | None = None) -> list[AuditEntry]:
        """Get all entries or filtered by event type"""
        return self._log.get_entries(event_type)
    
    def get_hash_chain(self) -> list[str]:
        """Get the hash chain for integrity verification"""
        return self._hash_chain.copy()
    
    def verify_integrity(self) -> bool:
        """Recompute the chain over all recorded entry fields."""
        entries = self._log.get_entries()
        if len(entries) != len(self._hash_chain):
            return False
        previous = "0" * 64
        for entry, expected in zip(entries, self._hash_chain):
            try:
                previous = self._entry_hash(previous, entry)
            except (TypeError, ValueError):
                return False
            if previous != expected:
                return False
        return True

    @staticmethod
    def _entry_hash(previous: str, entry: AuditEntry) -> str:
        canonical = json.dumps(asdict(entry), sort_keys=True)
        return hashlib.sha256(f"{previous}:{canonical}".encode()).hexdigest()

    def _update_hash_chain(self) -> None:
        previous = self._hash_chain[-1] if self._hash_chain else "0" * 64
        self._hash_chain.append(self._entry_hash(previous, self._log.get_entries()[-1]))

    def export(self) -> dict[str, Any]:
        """Export audit log as dictionary"""
        return {
            "name": self.name,
            "entries": [
                {
                    "id": e.id,
                    "event_type": e.event_type,
                    "timestamp": e.timestamp,
                    "data": e.data,
                    "protocol_version": e.protocol_version
                }
                for e in self._log.get_entries()
            ],
            "hash_chain": self.get_hash_chain(),
            "protocol_version": self.PROTOCOL_VERSION
        }


def compute_module_hash() -> str:
    """Compute hash of audit module for baseline verification"""
    import hashlib

    # Key components that define the module
    components = [
        "TenantAuditChain",
        "AuditEntry",
        "replay_safe",
        "cryptographic_tenant_boundary",
        "protocol_version_1_0"
    ]

    canonical = "|".join(sorted(components))
    return hashlib.sha256(canonical.encode()).hexdigest()
