"""Capability Manager.

Manages capability tokens and access control with path traversal protection.
"""
import re
from datetime import UTC, datetime
from fnmatch import fnmatch

PROTOCOL_VERSION: str = "1.0"
SPEC_VERSION: str = "3.1"

from synapse.observability.logger import audit


class CapabilityError(Exception):
    """Exception raised when capability check fails."""
    
    def __init__(self, required: str | None = None, message: str | None = None):
        self.required = required
        self.message = message or f"Missing required capability: {required}"
        super().__init__(self.message)


class CapabilityCheckResult:
    """Result of capability check."""
    
    def __init__(self, approved: bool, granted: list[str], denied: list[str]):
        self.approved = approved
        self.granted = granted
        self.denied = denied
        self.blocked_capabilities = denied


class SecurityCheckResult:
    """Result of security check (alias for compatibility)."""
    
    def __init__(self, approved: bool, granted: list[str] | None = None, denied: list[str] | None = None):
        self.approved = approved
        self.granted = granted or []
        self.denied = denied or []
        self.blocked_capabilities = self.denied


class CapabilityManager:
    """Manages capability-based access control with path traversal protection."""
    
    protocol_version: str = "1.0"
    
    def __init__(self):
        self.protocol_version = "1.0"
        self._granted_capabilities: set[str] = set()
    
    def grant(self, capability: str) -> None:
        """Grant a capability."""
        self._granted_capabilities.add(capability)
        audit({"event": "capability_granted", "capability": capability})
    
    def grant_capability(self, capability: str) -> None:
        """Alias for grant() method."""
        self.grant(capability)
    
    def revoke(self, capability: str) -> None:
        """Revoke a capability."""
        self._granted_capabilities.discard(capability)
        audit({"event": "capability_revoked", "capability": capability})

    def granted_capabilities(self) -> tuple[str, ...]:
        """Return a read-only snapshot of explicitly granted capabilities.

        Callers must never mutate this to widen their own access; it exists so
        the invocation pipeline can resolve a principal from server state
        instead of trusting a request body.
        """
        return tuple(sorted(self._granted_capabilities))
    
    async def check_capability(self, context=None, required=None, capabilities=None):
        """Check if context has required capability."""
        audit(event="capability_check_started", required=str(required) if required else None, protocol_version=PROTOCOL_VERSION)
        
        if isinstance(context, list):
            for cap in context:
                if not self._has_capability(cap):
                    audit(event="capability_check_failed", missing_capability=cap, protocol_version=PROTOCOL_VERSION)
                    raise CapabilityError(f"Missing capability: {cap}")
            audit(event="capability_check_passed", capabilities=str(context), protocol_version=PROTOCOL_VERSION)
            return True
        
        if capabilities:
            return self._check_capabilities_list(capabilities)
        
        if required and context is None:
            if isinstance(required, list):
                for cap in required:
                    if not self._has_capability(cap):
                        audit(event="capability_check_failed", missing_capability=cap, protocol_version=PROTOCOL_VERSION)
                        raise CapabilityError(f"Missing capability: {cap}")
                audit(event="capability_check_passed", capabilities=str(required), protocol_version=PROTOCOL_VERSION)
                return True
            
            approved = self._has_capability(required) or "*" in self._granted_capabilities
            return SecurityCheckResult(approved=approved, granted=[required] if approved else [], denied=[] if approved else [required])
        
        if required and context is not None:
            return await self._check_single_capability(context, required)
        
        if context is not None:
            caps = getattr(context, "capabilities", [])
            return SecurityCheckResult(approved=len(caps) > 0, granted=caps, denied=[])
        
        return SecurityCheckResult(approved=True, granted=[], denied=[])
    
    def _has_capability(self, required: str) -> bool:
        """Check if a capability is granted."""
        if "*" in self._granted_capabilities:
            return True
        for cap in self._granted_capabilities:
            if self._matches(cap, required):
                return True
        return False
    
    async def _check_single_capability(self, context, required: str) -> bool:
        """Check a single capability against context."""
        if getattr(context, "is_expired", False):
            audit({"event": "capability_check", "required": required, "result": "denied", "reason": "expired"})
            return False

        expires_at = getattr(context, "expires_at", None)
        if expires_at is not None:
            now = datetime.now(UTC)
            if hasattr(expires_at, "tzinfo") and expires_at.tzinfo is None:
                from datetime import timezone
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now > expires_at:
                audit({"event": "capability_check", "required": required, "result": "denied", "reason": "expired"})
                return False

        # Authorization is the intersection of two independent sources:
        #
        # 1. The manager's explicit grant is mandatory. A context capability
        #    list is caller/delegation supplied (the orchestrator builds it
        #    from an LLM plan), so it must never be able to mint a capability
        #    the manager does not hold. This also keeps a revocation effective.
        # 2. A non-empty context list is a delegation restriction on top of
        #    the manager grant: the context may only use what it lists.
        #
        # An empty/absent context list means "no additional restriction", not
        # "trust anything" — the manager grant above is still required.
        if not self._has_capability(required):
            audit({"event": "capability_check", "required": required, "result": "denied", "reason": "not_granted"})
            return False

        context_caps = getattr(context, "capabilities", None)
        if context_caps is None and isinstance(context, dict):
            context_caps = context.get("capabilities", None)

        if context_caps:
            if "*" in context_caps:
                audit({"event": "capability_check", "required": required, "result": "granted", "reason": "context_wildcard"})
                return True
            for cap in context_caps:
                if self._matches(cap, required):
                    audit({"event": "capability_check", "required": required, "granted_by": cap, "result": "granted", "reason": "context_scope"})
                    return True
            audit({"event": "capability_check", "required": required, "result": "denied", "reason": "not_in_context"})
            return False

        audit({"event": "capability_check", "required": required, "result": "granted", "reason": "manager_grant"})
        return True
    
    def _check_capabilities_list(self, capabilities: list[str]) -> SecurityCheckResult:
        """Check a list of capabilities."""
        granted = []
        denied = []
        for cap in capabilities:
            if self._has_capability(cap) or "*" in self._granted_capabilities:
                granted.append(cap)
            else:
                denied.append(cap)
        return SecurityCheckResult(approved=len(denied) == 0, granted=granted, denied=denied)
    
    def _normalize_path(self, capability_or_path: str) -> str:
        """Normalize a capability string or path segment (no filesystem calls).

        Path-capability strings (``fs:``/``file:``/``path:`` prefixes) keep their
        ``namespace:action`` prefix intact while their path segment is normalized
        to forward slashes, so Windows paths (``C:\\\\dir\\\\file``) match
        POSIX-style grants (``C:/dir/**``).
        """
        if not capability_or_path:
            return ""

        value = capability_or_path.strip()

        if self._is_path_capability(value):
            parts = value.split(":", 2)
            if len(parts) < 3:
                return value
            namespace_action = f"{parts[0]}:{parts[1]}"
            path_part = re.sub(r"/+", "/", parts[2].replace("\\", "/"))
            return f"{namespace_action}:{path_part}"

        if ":" in value:
            # Non-path capability (e.g. process:spawn) — no path semantics.
            return value

        normalized = re.sub(r"/+", "/", value.replace("\\", "/"))
        return normalized.rstrip("/") or "/"
    
    def _is_path_traversal_attempt(self, path: str) -> bool:
        """Check if a path contains traversal patterns."""
        traversal_patterns = ["..", "%2e%2e", "%252e", "..%2f", "%2e%2e%2f"]
        path_lower = path.lower()
        return any(pattern in path_lower for pattern in traversal_patterns)
    
    def _is_path_capability(self, capability: str) -> bool:
        """Check if a capability string is path-based."""
        return any(capability.startswith(prefix) for prefix in ["fs:", "file:", "path:"])
    
    def _validate_path_boundary(self, pattern: str, value: str) -> bool:
        """Validate path scope: extract path part from both pattern and value."""
        pattern_parts = pattern.split(":", 2)
        value_parts = value.split(":", 2)
        if len(pattern_parts) < 3:
            return True
        pattern_path = pattern_parts[2]
        # Extract path from value (same ns:action:path format)
        value_path = value_parts[2] if len(value_parts) >= 3 else value
        if pattern_path.endswith("/**"):
            prefix = pattern_path[:-3]
            if not value_path.startswith(prefix):
                return False
        elif pattern_path.endswith("/*"):
            prefix = pattern_path[:-2]
            # single-level wildcard: value must be directly under prefix
            if not value_path.startswith(prefix):
                return False
        return True
    
    def _safe_wildcard_match(self, pattern: str, value: str) -> bool:
        """Safely match wildcards on capability strings (e.g. fs:read:/workspace/**)."""
        import re as _re
        # Escape special regex chars, then restore our wildcard markers
        escaped = _re.escape(pattern)
        # re.escape turns * into \*, ** into \*\*
        regex = escaped.replace("\\*\\*", "DBLSTAR").replace("\\*", "SGLSTAR")
        regex = regex.replace("DBLSTAR", ".*").replace("SGLSTAR", "[^/]*")
        try:
            return bool(_re.fullmatch(regex, value))
        except _re.error:
            return fnmatch(value, pattern)
    
    def _matches(self, pattern: str, value: str) -> bool:
        """Check if capability pattern matches value with path traversal protection."""
        # SECURITY: Check for path traversal attempts
        if self._is_path_traversal_attempt(value):
            audit({"event": "path_traversal_detected", "value": value, "protocol_version": PROTOCOL_VERSION})
            raise ValueError(f"Path traversal attempt detected: {value}")
        if self._is_path_traversal_attempt(pattern):
            audit({"event": "path_traversal_detected", "pattern": pattern, "protocol_version": PROTOCOL_VERSION})
            raise ValueError(f"Path traversal attempt in pattern: {pattern}")
        
        # Normalize paths
        try:
            normalized_pattern = self._normalize_path(pattern)
            normalized_value = self._normalize_path(value)
        except ValueError:
            return False
        
        # Exact match
        if normalized_pattern == normalized_value:
            return True
        
        # Wildcard match with boundary validation
        if "*" in pattern:
            if self._is_path_capability(pattern):
                if not self._validate_path_boundary(normalized_pattern, normalized_value):
                    audit({"event": "path_boundary_violation", "pattern": normalized_pattern, "value": normalized_value, "protocol_version": PROTOCOL_VERSION})
                    return False
                return self._safe_wildcard_match(normalized_pattern, normalized_value)
        
        # Prefix match
        return bool(normalized_value.startswith(normalized_pattern))
    
    def check_capabilities(self, context, required: list[str]) -> CapabilityCheckResult:
        """Check multiple capabilities."""
        audit(event="capabilities_check_started", required_count=len(required) if required else 0, protocol_version=PROTOCOL_VERSION)
        granted = []
        denied = []
        for cap in required:
            has_cap = self._sync_check(context, cap)
            if has_cap:
                granted.append(cap)
            else:
                denied.append(cap)
        return CapabilityCheckResult(approved=len(denied) == 0, granted=granted, denied=denied)
    
    def _sync_check(self, context, required: str) -> bool:
        """Synchronous capability check."""
        capabilities = getattr(context, "capabilities", [])
        if "*" in capabilities:
            return True
        for cap in capabilities:
            if self._matches(cap, required):
                return True
        for cap in self._granted_capabilities:
            if self._matches(cap, required):
                return True
        return False
    
    async def validate_capabilities(self, skill_name: str, required_capabilities: list[str]) -> bool:
        """Validate that all required capabilities are available."""
        audit(event="capabilities_validation_started", skill_name=skill_name, capabilities_count=len(required_capabilities), protocol_version=PROTOCOL_VERSION)
        for cap in required_capabilities:
            if not self._is_valid_capability(cap):
                audit(event="capability_check_failed", missing_capability=cap, protocol_version=PROTOCOL_VERSION)
                raise CapabilityError(f"Invalid capability: {cap}")
        audit(event="capabilities_validation_completed", skill_name=skill_name, valid_count=len(required_capabilities), protocol_version=PROTOCOL_VERSION)
        return True
    
    def _is_valid_capability(self, capability: str) -> bool:
        """Check if a capability string is valid."""
        if ":" not in capability:
            return False
        return not self._is_path_traversal_attempt(capability)
