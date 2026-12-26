PROTOCOL_VERSION: str = "1.0"
import os
import sys
from typing import Any, Optional

from synapse.environment.base import Environment
from synapse.environment.local_os import LocalOS
from synapse.security.capability_manager import CapabilityManager
from synapse.security.execution_guard import ExecutionGuard


class MockDockerEnv(Environment):
    """Test-only mock Docker environment.
    Delegates to LocalOS solely for deterministic unit testing without a Docker daemon.
    Marked explicitly as simulated and cannot be used for production isolation.
    """
    protocol_version: str = "1.0"
    is_simulated: bool = True

    def __init__(self, guard: ExecutionGuard, caps: CapabilityManager):
        self._guard = guard
        self._caps = caps

    async def read_file(self, path: str) -> str:
        return await LocalOS(self._guard, self._caps).read_file(path)

    async def write_file(self, path: str, data: str) -> None:
        await LocalOS(self._guard, self._caps).write_file(path, data)

    async def execute_process(self, command: str, *args) -> Any:
        return await LocalOS(self._guard, self._caps).execute_process(command, *args)

    async def http_request(self, method: str, url: str, **kwargs) -> Any:
        return await LocalOS(self._guard, self._caps).http_request(method, url, **kwargs)


class DockerEnv(Environment):
    """Legacy Docker adapter backed entirely by ``LocalOS``.

    This adapter does not implement container-based Docker execution. File reads
    and writes, subprocess execution, and HTTP requests are all delegated to
    ``LocalOS``; the presence of a Docker daemon never creates or uses a
    container here. Since the execution path is always local, ``is_simulated``
    is reported truthfully as ``True`` in every mode (including ``production``)
    rather than being inferred from daemon availability. Container-backed
    execution is implemented by the separate ``DockerCodingSandbox`` and
    ``DockerTrainingSandbox`` classes, which are intentionally left unchanged.
    """
    protocol_version: str = "1.0"
    is_simulated: bool = True

    def __init__(
        self,
        guard: Optional[ExecutionGuard] = None,
        caps: Optional[CapabilityManager] = None,
        allow_simulation: bool = False,
        mode: Optional[str] = None,
    ):
        """Initialize the legacy adapter.

        ``allow_simulation`` is a legacy keyword kept for caller compatibility;
        it no longer changes behavior because this adapter is always simulated.
        ``mode`` is recorded on the instance but does not change the LocalOS
        execution path.
        """
        self._guard = guard or ExecutionGuard()
        self._caps = caps or CapabilityManager()
        is_test_env = "pytest" in sys.modules or os.getenv("SYNAPSE_ALLOW_DOCKER_SIMULATION", "0") == "1"
        if mode is None:
            mode = "test" if is_test_env else "production"

        self.mode = mode

    async def read_file(self, path: str) -> str:
        return await LocalOS(self._guard, self._caps).read_file(path)

    async def write_file(self, path: str, data: str) -> None:
        await LocalOS(self._guard, self._caps).write_file(path, data)

    async def execute_process(self, command: str, *args) -> Any:
        return await LocalOS(self._guard, self._caps).execute_process(command, *args)

    async def http_request(self, method: str, url: str, **kwargs) -> Any:
        return await LocalOS(self._guard, self._caps).http_request(method, url, **kwargs)
