"""Regression tests for Linux CI and host/worker data boundaries."""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


def test_coding_requires_daemon_default_seccomp(monkeypatch):
    from synapse.api.coding_sandbox import DockerCodingSandbox

    sandbox = DockerCodingSandbox(image="python@sha256:" + "a" * 64)
    monkeypatch.setattr(sandbox, "docker_binary", lambda: "docker")
    monkeypatch.delenv("SYNAPSE_CODING_SANDBOX_ALLOWED_IMAGES", raising=False)
    result = SimpleNamespace(returncode=0, stdout='["name=apparmor"]')
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
    assert not sandbox.available()
    result.stdout = '["name=seccomp,profile=builtin"]'
    assert sandbox.available()


@pytest.mark.parametrize("adapter_name", ["LinuxAdapter", "WindowsAdapter"])
async def test_environment_passes_literal_arguments(adapter_name, monkeypatch):
    from synapse.core import environment

    def run(command, **kwargs):
        assert not kwargs.get("shell", False)
        assert command == ["tool", "two words", "a&b"]
        return subprocess.CompletedProcess(command, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", run)
    adapter = getattr(environment, adapter_name)()
    result = await adapter.execute_command('tool "two words" "a&b"')
    assert result["success"], result


async def test_generated_handler_runs_only_in_worker():
    import os
    from synapse.agents.developer import DeveloperAgent, GeneratedSkill

    agent = DeveloperAgent()
    code = """
class ExampleSkill:
    async def execute(self, context, **kwargs):
        return {"answer": kwargs["x"] * 2}
"""
    skill = GeneratedSkill(name="example", code=code, passed_ast_scan=True)
    handler = agent._build_handler(skill)
    result = await handler(context=None, x=21)
    assert result["answer"] == 42
    assert result["worker_pid"] != os.getpid()

    from synapse.runtime.worker_backend import IsolatedWorkerBackend

    via_registry = await IsolatedWorkerBackend.run_skill(
        target_type="callable", handler_callable=handler, params={"x": 7}
    )
    assert via_registry["answer"] == 14
    assert via_registry["worker_pid"] != os.getpid()


async def test_process_sandbox_executes_in_child():
    import os
    from synapse.runtime.sandbox_interface import ExecutionContract, ProcessSandbox

    contract = ExecutionContract.create("tenant", [], "local", {"cpu_seconds": 30}, 1)
    result = await ProcessSandbox().execute(contract, "import os\nresult = os.getpid()", {})
    assert result.success, result.error
    assert result.output != os.getpid()


async def test_importable_callable_in_worker():
    from synapse.runtime.worker_backend import IsolatedWorkerBackend

    result = await IsolatedWorkerBackend.run_skill(
        handler_callable=json.loads, params={"s": '{"answer": 42}'}
    )
    assert result["answer"] == 42


def test_worker_returns_plain_json(tmp_path):
    from synapse.runtime.worker_backend import _WORKER_RUNNER_CODE

    payload = tmp_path / "payload"
    payload.write_text(
        json.dumps(
            {
                "target_type": "source",
                "source_code": "def handler(): return {'answer': [42, 'тест']}",
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", _WORKER_RUNNER_CODE, str(payload)],
        check=True,
        cwd=tmp_path,
        timeout=30,
    )
    result = json.loads((tmp_path / "payload.out").read_bytes())
    assert result["success"] and result["result"]["answer"] == [42, "тест"]


def test_leaf_certificate_names_and_usage(tmp_path):
    from ipaddress import ip_address

    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    from synapse.node.certs import generate_ca, issue_leaf

    ca = generate_ca(tmp_path / "ca.pem")

    def issue(client, hosts=()):
        pem, _ = issue_leaf(*ca, common_name="node", tenant_id="tenant", client=client, hosts=hosts)
        return x509.load_pem_x509_certificate(pem.encode()).extensions

    client = issue(True)
    with pytest.raises(x509.ExtensionNotFound):
        client.get_extension_for_class(x509.SubjectAlternativeName)
    assert list(client.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.CLIENT_AUTH
    ]
    server = issue(False, ("localhost", "127.0.0.1", "::1"))
    names = server.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["localhost"]
    assert names.get_values_for_type(x509.IPAddress) == [ip_address("127.0.0.1"), ip_address("::1")]
    assert list(server.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.SERVER_AUTH
    ]


def test_node_rejects_non_https_before_io(monkeypatch):
    import ssl
    from synapse.node import daemon

    monkeypatch.setattr(daemon.httpx, "post", lambda *a, **kw: pytest.fail("unexpected I/O"))
    with pytest.raises(ValueError, match="HTTPS"):
        daemon._post("http://localhost/api", {}, ssl.create_default_context())


def test_experiment_cache_rejects_local_urls(tmp_path):
    from synapse.neural_core.experiments import _download_to_cache

    with pytest.raises(ValueError, match="HTTPS"):
        _download_to_cache("file:///invalid", tmp_path / "cache")
