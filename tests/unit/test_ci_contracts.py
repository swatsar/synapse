"""Regression tests for Linux CI and host/worker data boundaries."""

import json
import pickle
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


def test_worker_returns_plain_json(tmp_path):
    from synapse.runtime.worker_backend import _WORKER_RUNNER_CODE

    payload = tmp_path / "payload"
    payload.write_bytes(
        pickle.dumps(
            {
                "target_type": "source",
                "source_code": "def handler(): return {'answer': [42, 'тест']}",
            }
        )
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
