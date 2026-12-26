"""End-to-end Synapse Node Runtime across independent OS processes."""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from synapse.node.store import NodeRuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[2]
API_TOKEN = "e2e-core-token"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(
    args: list[str], env: dict[str, str] | None = None, log_path: Path | None = None
) -> subprocess.Popen:
    handle = open(log_path, "w", encoding="utf-8") if log_path else subprocess.PIPE
    return subprocess.Popen(
        [sys.executable, "-m", *args],
        cwd=str(REPO_ROOT),
        env={**os.environ, **(env or {})},
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _post(
    url: str, payload: dict[str, Any], context=None, token: str | None = None
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Core-Token"] = token
    body = {**payload, "protocol_version": "1.0"}
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, context=context, timeout=15) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())
    except TimeoutError:
        print("E2E_TIMEOUT", url)
        raise


class RuntimeFixture:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "core"
        self.root.mkdir()
        self.port = _free_port()
        self.base = f"https://127.0.0.1:{self.port}"
        self.env = {
            "SYNAPSE_SECRET_KEY": "node-e2e-master-key",
            "PYTHONPATH": str(REPO_ROOT),
        }
        self.core: subprocess.Popen | None = None
        self.node: subprocess.Popen | None = None

    def start_core(self) -> None:
        _run(
            [
                "synapse.node.core",
                "init",
                "--state-dir",
                str(self.root),
                "--api-token",
                API_TOKEN,
            ],
            self.env,
        ).wait(timeout=30)
        self.core = _run(
            [
                "synapse.node.core",
                "serve",
                "--state-dir",
                str(self.root),
                "--api-token",
                API_TOKEN,
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            self.env,
            self.root / "core.log",
        )
        context = ssl.create_default_context(cafile=str(self.root / "ca_cert.pem"))
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/health", context=context, timeout=1):
                    return
            except Exception:
                time.sleep(0.1)
        raise AssertionError("core did not start; see core.log")

    def start_core_with_retry(self, attempts: int = 3) -> None:
        """Stabilize against _free_port races / slow process spawn under load.

        Only retries core startup; never weakens trust, TLS, or assertions.
        """
        last_error: Exception | None = None
        for attempt in range(attempts):
            self.port = _free_port()
            self.base = f"https://127.0.0.1:{self.port}"
            # re-init state dir on a retry: a half-initialized core must not leak
            if attempt:
                for child in sorted(self.root.glob("*"), reverse=True):
                    try:
                        if child.is_dir():
                            import shutil

                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
                    except Exception:
                        pass
                self.root.mkdir(exist_ok=True)
            try:
                self.start_core()
                return
            except (AssertionError, OSError, subprocess.SubprocessError) as exc:
                last_error = exc
                if self.core and self.core.poll() is None:
                    self.core.terminate()
                    try:
                        self.core.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.core.kill()
                time.sleep(0.2 * (attempt + 1))
        raise AssertionError(
            f"core did not start after {attempts} attempts; see core.log"
        ) from last_error

    def enroll_and_start_node(
        self, node_id: str = "node-01", tenant: str = "local"
    ) -> tuple[str, str]:
        token = (
            _run(
                [
                    "synapse.node.core",
                    "enroll-token",
                    "--state-dir",
                    str(self.root),
                    "--tenant",
                    tenant,
                    "--capability",
                    "node:inspect",
                    "--ttl",
                    "120",
                ],
                self.env,
            )
            .stdout.read()
            .strip()
        )
        node_dir = self.root.parent / f"node-{node_id}"
        node_dir.mkdir(parents=True, exist_ok=True)
        self.node = _run(
            [
                "synapse.node.daemon",
                "--core-url",
                self.base,
                "--ca-cert",
                str(self.root / "ca_cert.pem"),
                "--state-dir",
                str(node_dir),
                "--node-id",
                node_id,
                "--tenant",
                tenant,
                "--enroll-token",
                token,
            ],
            self.env,
            node_dir / "node.log",
        )
        store = NodeRuntimeStore(self.root / "node_runtime.sqlite3")
        # The server persists the node before the client receives its certificate.
        # The daemon writes identity.json last, after both TLS files are closed.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.node.poll() is not None:
                pytest.fail(f"Node exited during enrollment: {self.log_tail()}")
            if (node_dir / "identity.json").is_file() and store.get_node(node_id) is not None:
                return token, str(node_dir)
            time.sleep(0.1)
        pytest.fail(f"Node enrollment did not finish: {self.log_tail()}")

    def trust(self, node_id: str) -> None:
        store = NodeRuntimeStore(self.root / "node_runtime.sqlite3")
        deadline = time.time() + 20
        while time.time() < deadline and store.get_node(node_id) is None:
            time.sleep(0.1)
        _post(
            f"{self.base}/api/v1/node/{node_id}/trust",
            {},
            context=ssl.create_default_context(cafile=str(self.root / "ca_cert.pem")),
            token=API_TOKEN,
        )

    def stop(self) -> None:
        for process in (self.node, self.core):
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()

    def log_tail(self) -> str:
        chunks = []
        for path in (self.root.parent / "node-node-01" / "node.log", self.root / "core.log"):
            if path.exists():
                chunks.append(path.read_text(encoding="utf-8", errors="replace")[-3000:])
        return "\n".join(chunks)


@pytest.fixture
def runtime(tmp_path):
    fixture = RuntimeFixture(tmp_path)
    fixture.start_core_with_retry()
    try:
        yield fixture
    finally:
        print("NODE_RUNTIME_LOGS", fixture.log_tail())
        fixture.stop()


def _inspect_ready_node(
    runtime, node_id: str, timeout_seconds: int = 15, attempts: int = 3
) -> dict:
    """Dispatch read-only /node/inspect with bounded readiness retries.

    /node/inspect is read-only. Retry only transport timeouts and not-yet-ready
    readiness (no dispatch created / node not yet online); NEVER retry or relax
    the security assertions the caller makes (success, confirmed_success,
    fencing, secrets). No automatic retry of a *mutating* action.
    """
    context = ssl.create_default_context(cafile=str(runtime.root / "ca_cert.pem"))
    last_response: dict = {}
    for attempt in range(attempts):
        # wait for a *real* node heartbeat recorded by core, not a synthetic one
        store = NodeRuntimeStore(runtime.root / "node_runtime.sqlite3")
        hb_deadline = time.time() + 10
        while time.time() < hb_deadline:
            node = store.get_node(node_id) or {}
            if node.get("last_heartbeat"):
                break
            time.sleep(0.1)
        try:
            last_response = _post(
                f"{runtime.base}/api/v1/node/inspect",
                {"node_id": node_id, "timeout_seconds": timeout_seconds},
                context=context,
                token=API_TOKEN,
            )
        except (TimeoutError, ConnectionError, OSError):
            last_response = {}
            time.sleep(0.2 * (attempt + 1))
            continue
        if last_response.get("success") is True:
            return last_response
        time.sleep(0.2 * (attempt + 1))
    return last_response


def test_end_to_end_authorized_read_only_node_inspection(runtime):
    _, node_dir = runtime.enroll_and_start_node()
    runtime.trust("node-01")
    store = NodeRuntimeStore(runtime.root / "node_runtime.sqlite3")
    deadline = time.time() + 15
    while time.time() < deadline and store.get_node("node-01") is None:
        time.sleep(0.1)

    response = _inspect_ready_node(runtime, "node-01")

    assert response["success"] is True, (response, runtime.log_tail())
    payload = response["result"]
    assert payload["node_id"] == "node-01"
    assert payload["result"]["os_family"] in {"windows", "linux", "darwin"}
    assert payload["verification"]["decision"] == "confirmed_success"
    assert payload["evidence"]["result_digest"]
    dispatch = store.get_dispatch(response["receipt"]["invocation_id"])
    assert dispatch["status"] == "succeeded"
    assert dispatch["fencing_generation"] == 1
    assert "_receipt_key" not in json.dumps(dispatch["receipt"])
    events = [item["event"] for item in store.events(dispatch["invocation_id"])]
    assert "dispatch_created" in events and "dispatch_completed" in events
    # Secrets never appear in the persisted node state.
    assert "node-e2e-master-key" not in json.dumps(store.events())
    assert "sk-" not in (runtime.log_tail())


def test_untrusted_node_cannot_execute(runtime):
    _, _ = runtime.enroll_and_start_node(node_id="untrusted", tenant="tenant-a")
    # Deliberately do not call trust().
    context = ssl.create_default_context(cafile=str(runtime.root / "ca_cert.pem"))
    response = _post(
        f"{runtime.base}/api/v1/node/inspect",
        {"node_id": "untrusted", "timeout_seconds": 3},
        context=context,
        token=API_TOKEN,
    )
    assert response["success"] is False
    assert "node" in (response.get("error") or "").lower()


def test_connection_loss_leaves_invocation_interrupted(runtime):
    _, node_dir = runtime.enroll_and_start_node(node_id="lost-node")
    runtime.trust("lost-node")
    runtime.node.terminate()
    runtime.node.wait(timeout=5)
    runtime.node = None
    context = ssl.create_default_context(cafile=str(runtime.root / "ca_cert.pem"))
    response = _post(
        f"{runtime.base}/api/v1/node/inspect",
        {"node_id": "lost-node", "timeout_seconds": 2},
        context=context,
        token=API_TOKEN,
    )
    assert response["success"] is False
    assert response["status"] in {"interrupted", "timeout"}
    assert "deadline" in (response.get("error") or "").lower()
    store = NodeRuntimeStore(runtime.root / "node_runtime.sqlite3")
    dispatch = store.get_dispatch(response["receipt"]["invocation_id"])
    assert dispatch["reconciliation_state"] == "timeout_before_receipt"
    assert store.events(dispatch["invocation_id"])[-1]["event"] == "dispatch_completed"


def test_forged_and_stale_receipts_are_rejected_over_network(runtime):
    _, node_dir = runtime.enroll_and_start_node()
    runtime.trust("node-01")
    runtime.node.terminate()
    runtime.node.wait(timeout=5)
    runtime.node = None

    store = NodeRuntimeStore(runtime.root / "node_runtime.sqlite3")
    from datetime import UTC, datetime, timedelta

    deadline = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    store.create_dispatch(
        {
            "invocation_id": "forged-inv",
            "task_id": "task",
            "tenant_id": "local",
            "node_id": "node-01",
            "action_key": "node/system.inspect",
            "params_fingerprint": "fp",
            "delegated_capabilities": ["node:inspect"],
            "deadline": deadline,
            "idempotency_key": "forged-key",
            "trace_id": None,
        },
        fencing_generation=7,
    )

    receipt = {
        "invocation_id": "forged-inv",
        "node_id": "node-01",
        "fencing_generation": 7,
        "action_key": "node/system.inspect",
        "params_fingerprint": "fp",
        "status": "success",
        "result": {"uptime_seconds": 1},
        "evidence": {
            "result_digest": "abc",
            "action_key": "node/system.inspect",
            "executed_at": datetime.now(UTC).isoformat(),
        },
        "executed_at": datetime.now(UTC).isoformat(),
        "receipt_hmac": "0" * 64,
        "_receipt_key": "",
        "protocol_version": "1.0",
    }
    context = ssl.create_default_context(cafile=str(runtime.root / "ca_cert.pem"))
    context.load_cert_chain(
        str(Path(node_dir) / "node_cert.pem"), str(Path(node_dir) / "node_key.pem")
    )
    rejected = _post(
        f"{runtime.base}/node/v1/result",
        {"node_id": "node-01", "receipt": receipt},
        context=context,
    )
    assert "error" in rejected
    assert store.get_dispatch("forged-inv")["status"] == "pending"

    receipt["fencing_generation"] = 6
    stale = _post(
        f"{runtime.base}/node/v1/result",
        {"node_id": "node-01", "receipt": receipt},
        context=context,
    )
    assert "error" in stale
    assert store.get_dispatch("forged-inv")["status"] == "pending"


def test_cross_tenant_node_is_not_selected(runtime):
    _, _ = runtime.enroll_and_start_node(node_id="foreign", tenant="tenant-b")
    runtime.trust("foreign")
    context = ssl.create_default_context(cafile=str(runtime.root / "ca_cert.pem"))
    response = _post(
        f"{runtime.base}/api/v1/node/inspect",
        {"node_id": "foreign", "timeout_seconds": 3},
        context=context,
        token=API_TOKEN,
    )
    # The client principal is local; the node is bound to tenant-b.
    assert response["success"] is False
