from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Final

PROTOCOL_VERSION: Final[str] = "1.0"

from .rollback_manager import RollbackManager

logger = logging.getLogger(__name__)


class FaultTolerance:
    """Restore explicitly selected state when the wrapped operation fails."""
    protocol_version: str = "1.0"

    def __init__(
        self,
        rollback_manager: RollbackManager,
        *,
        snapshot_path: str | None = None,
        restore_state: Callable[[dict], Awaitable[None]] | None = None,
    ) -> None:
        if (snapshot_path is None) != (restore_state is None):
            raise ValueError("snapshot_path and restore_state must be configured together")
        self._rm = rollback_manager
        self._snapshot_path = snapshot_path
        self._restore_state = restore_state

    def __call__(self, coro: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., Coroutine[Any, Any, Any]]:
        @functools.wraps(coro)
        async def wrapper(*args, **kwargs):
            try:
                return await coro(*args, **kwargs)
            except Exception as exc:
                if self._snapshot_path is not None and self._restore_state is not None:
                    try:
                        state = await self._rm.rollback_to(self._snapshot_path)
                        await self._restore_state(state)
                    except Exception as rollback_error:
                        logger.exception("State restoration failed")
                        exc.add_note(f"State restoration failed: {rollback_error}")
                    else:
                        logger.info("Restored state after a failed operation")
                raise
        return wrapper
