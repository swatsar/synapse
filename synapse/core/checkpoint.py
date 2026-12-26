"""Checkpoint System.

Provides checkpoint creation and state management for rollback.
"""
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import BaseModel, Field

PROTOCOL_VERSION: str = "1.0"
SPEC_VERSION: str = "3.1"


class Checkpoint(BaseModel):
    """Checkpoint for state capture and rollback.
    
    v3.1 Fix: Uses is_active column, is_fresh() method (no ORM conflict).
    v3.1 Addition: security_hash for integrity verification.
    """
    
    # Class-level protocol version (for hasattr check)
    protocol_version: ClassVar[str] = "1.0"
    
    # Instance fields
    checkpoint_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    agent_id: str = "default"
    session_id: str = "default"
    task_id: str | None = None
    run_id: str | None = None
    state: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=lambda: datetime.now(UTC).timestamp())
    is_active: bool = True
    security_hash: str = ""  # v3.1: Security hash for integrity verification
    _instance_protocol_version: str = "1.0"
    _original_state: dict[str, Any] = None  # Store original state for rollback
    
    def __init__(self, **data):
        super().__init__(**data)
        self._instance_protocol_version = "1.0"
        # Generate security hash if not provided
        if not self.security_hash and self.state:
            self.security_hash = self._compute_hash(self.state)
    
    def _compute_hash(self, state: dict[str, Any]) -> str:
        """Compute SHA-256 hash of state for integrity verification."""
        state_json = json.dumps(state, sort_keys=True, default=str)
        return hashlib.sha256(state_json.encode()).hexdigest()
    
    @property
    def id(self) -> uuid.UUID:
        """Get checkpoint ID as UUID."""
        return uuid.UUID(self.checkpoint_id)
    
    def is_fresh(self, max_age_seconds: float = 3600.0) -> bool:
        """Check if checkpoint is fresh (not too old).
        
        Args:
            max_age_seconds: Maximum age in seconds
            
        Returns:
            True if checkpoint is fresh
        """
        now = datetime.now(UTC).timestamp()
        return (now - self.created_at) < max_age_seconds
    
    def verify_integrity(self) -> bool:
        """Verify checkpoint integrity using security hash.
        
        Returns:
            True if integrity is valid
        """
        if not self.security_hash:
            return True  # No hash to verify
        expected_hash = self._compute_hash(self.state)
        return self.security_hash == expected_hash
    
    def to_dict(self) -> dict[str, Any]:
        """Convert checkpoint to dictionary.
        
        Returns:
            Dictionary representation
        """
        return {
            "checkpoint_id": self.checkpoint_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "state": self.state,
            "created_at": self.created_at,
            "is_active": self.is_active,
            "security_hash": self.security_hash,
            "protocol_version": self._instance_protocol_version
        }
    
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Checkpoint":
        """Create checkpoint from dictionary.
        
        Args:
            data: Dictionary data
            
        Returns:
            Checkpoint instance
        """
        return cls(**data)


class CheckpointManager:
    """Manager for creating, storing, and restoring checkpoints.
    
    v3.1 Compliant: Uses is_active/is_fresh pattern.
    v3.1 Addition: Security hash generation.
    """
    
    protocol_version: ClassVar[str] = "1.0"
    
    def __init__(self, cap_manager=None, audit=None, store=None):
        """Initialize checkpoint manager.

        Args:
            cap_manager: Capability manager for permission checks
            audit: Audit logger for recording operations
            store: Optional durable store implementing ``save``, ``load`` and
                ``delete``. Without it checkpoints live only in this process.
        """
        self.cap_manager = cap_manager
        self.audit = audit
        self.store = store
        self._checkpoints: dict[str, Checkpoint] = {}

    def _persist(self, checkpoint: Checkpoint) -> None:
        """Write the checkpoint through the configured durable store."""
        if self.store is None:
            return
        self.store.save(
            checkpoint,
            getattr(checkpoint, "_original_state", checkpoint.state),
        )

    def create_checkpoint(
        self,
        state: dict[str, Any],
        agent_id: str = "default",
        session_id: str = "default",
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> Checkpoint:
        """Create a new checkpoint.

        The checkpoint is written to the durable store before it becomes
        visible in memory, so a persistence failure cannot look like success.

        Args:
            state: State to checkpoint
            agent_id: Agent ID
            session_id: Session ID
            task_id: Optional durable task that owns this checkpoint
            run_id: Optional durable run that produced this checkpoint

        Returns:
            Created checkpoint
        """
        import copy
        original = copy.deepcopy(state)
        checkpoint = Checkpoint(
            state=copy.deepcopy(state),
            agent_id=agent_id,
            session_id=session_id,
            task_id=task_id,
            run_id=run_id,
        )
        # Store original state for rollback
        checkpoint._original_state = original
        self._persist(checkpoint)
        self._checkpoints[checkpoint.checkpoint_id] = checkpoint

        if self.audit:
            self.audit.record("checkpoint_created", {
                "checkpoint_id": checkpoint.checkpoint_id,
                "agent_id": agent_id,
                "task_id": task_id,
                "security_hash": checkpoint.security_hash[:16] + "...",  # Partial hash for audit
            })

        return checkpoint

    def get_checkpoint(self, checkpoint_id: uuid.UUID) -> Checkpoint | None:
        """Get a checkpoint from memory, falling back to the durable store.

        Args:
            checkpoint_id: Checkpoint UUID

        Returns:
            Checkpoint if found, None otherwise
        """
        key = str(checkpoint_id)
        checkpoint = self._checkpoints.get(key)
        if checkpoint is not None or self.store is None:
            return checkpoint
        loaded = self.store.load(key)
        if loaded is None:
            return None
        checkpoint, _original_state = loaded
        self._checkpoints[key] = checkpoint
        return checkpoint
    
    def get_state(self, checkpoint_id: uuid.UUID) -> dict[str, Any] | None:
        """Get state from checkpoint.
        
        Args:
            checkpoint_id: Checkpoint UUID
            
        Returns:
            State dict if found, None otherwise
        """
        cp = self.get_checkpoint(checkpoint_id)
        return cp.state if cp else None
    
    def update_state(self, checkpoint_id: uuid.UUID, state: dict[str, Any]) -> bool:
        """Update checkpoint state.
        
        Args:
            checkpoint_id: Checkpoint UUID
            state: New state
            
        Returns:
            True if updated, False if not found
        """
        cp = self.get_checkpoint(checkpoint_id)
        if cp:
            previous_state = cp.state
            previous_hash = cp.security_hash
            cp.state = state
            cp.security_hash = cp._compute_hash(state)  # Update hash
            try:
                self._persist(cp)
            except Exception:
                # Never report an update that the durable store rejected.
                cp.state = previous_state
                cp.security_hash = previous_hash
                return False
            if self.audit:
                self.audit.record("checkpoint_updated", {
                    "checkpoint_id": str(checkpoint_id)
                })
            return True
        return False
    
    def restore(self, checkpoint_id: uuid.UUID) -> dict[str, Any] | None:
        """Restore state from checkpoint to original.
        
        Args:
            checkpoint_id: Checkpoint UUID
            
        Returns:
            Restored state if found, None otherwise
        """
        import copy
        cp = self.get_checkpoint(checkpoint_id)
        if cp and cp.is_active:
            # Verify integrity before restore
            if not cp.verify_integrity():
                if self.audit:
                    self.audit.record("checkpoint_integrity_failed", {
                        "checkpoint_id": str(checkpoint_id)
                    })
                return None
            
            # Restore original state
            if cp._original_state is not None:
                cp.state = copy.deepcopy(cp._original_state)
                # Keep the integrity hash consistent with the restored state.
                cp.security_hash = cp._compute_hash(cp.state)
                try:
                    self._persist(cp)
                except Exception:
                    if self.audit:
                        self.audit.record("checkpoint_restore_persist_failed", {
                            "checkpoint_id": str(checkpoint_id)
                        })
                    return None
            if self.audit:
                self.audit.record("checkpoint_restored", {
                    "checkpoint_id": str(checkpoint_id)
                })
            return cp.state
        return None
    
    def delete_checkpoint(self, checkpoint_id: uuid.UUID) -> bool:
        """Delete a checkpoint.
        
        Args:
            checkpoint_id: Checkpoint UUID
            
        Returns:
            True if deleted, False if not found
        """
        key = str(checkpoint_id)
        persisted = self.store is not None and self.store.delete(key)
        if key in self._checkpoints or persisted:
            self._checkpoints.pop(key, None)
            if self.audit:
                self.audit.record("checkpoint_deleted", {
                    "checkpoint_id": str(checkpoint_id)
                })
            return True
        return False
