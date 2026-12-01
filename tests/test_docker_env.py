"""Tests for Docker environment."""
import asyncio

import pytest
from unittest.mock import MagicMock, AsyncMock, patch


class TestDockerEnv:
    """Test Docker environment."""

    @pytest.fixture
    def docker_env(self):
        """Create a Docker environment for testing."""
        from synapse.environment.docker_env import DockerEnv
        from synapse.security.execution_guard import ExecutionGuard
        from synapse.security.capability_manager import CapabilityManager
        from synapse.core.models import ResourceLimits

        caps = CapabilityManager()
        caps.grant_capability("docker:run")
        caps.grant_capability("docker:exec")

        limits = ResourceLimits(
            cpu_seconds=60,
            memory_mb=512,
            disk_mb=100,
            network_kb=1024
        )
        guard = ExecutionGuard(limits=limits)

        return DockerEnv(guard=guard, caps=caps)

    def test_docker_env_creation(self, docker_env):
        """Test Docker environment creation."""
        assert docker_env is not None

    def test_protocol_version(self, docker_env):
        """Test protocol version."""
        assert docker_env.protocol_version == "1.0"

    def test_production_mode_is_simulated_and_delegates_to_local_os(self):
        """Legacy adapter is always simulated and always executes via LocalOS.

        Simulating an available daemon used to leave ``is_simulated`` False in
        production mode even though the subprocess still ran locally. ``create``
        keeps this test valid once daemon probing is removed from the module.
        """
        from synapse.environment import docker_env as docker_env_module
        from synapse.environment.docker_env import DockerEnv

        local_os = MagicMock()
        local_os.execute_process = AsyncMock(return_value="benign stdout")

        with patch.object(
            docker_env_module, "is_docker_available", return_value=True, create=True
        ), patch.object(docker_env_module, "LocalOS", return_value=local_os):
            env = DockerEnv(mode="production")
            assert env.mode == "production"
            assert env.is_simulated is True
            result = asyncio.run(env.execute_process("printf", "benign stdout"))

        assert result == "benign stdout"
        local_os.execute_process.assert_awaited_once_with("printf", "benign stdout")
