"""Test helper that approves a pending action and retries the original request.

Only used by tests covering routes that were migrated behind InvocationService.
It never bypasses authorization: the request is retried through the real gate
with the server-issued approval id.
"""

from __future__ import annotations

from typing import Any


class LocalTrainingSandbox:
    """Controlled local executor adapter for tests; never a production sandbox."""

    backend_id = "test_local_adapter"

    def available(self) -> bool:
        return True

    async def run(self, contract):
        import asyncio
        import json
        from pathlib import Path

        from synapse.training.sandbox import SandboxResult

        cancel_event = getattr(contract, "cancel_event", None)
        if cancel_event is not None:
            for _ in range(500):
                if cancel_event.is_set():
                    return SandboxResult(
                        False,
                        None,
                        "cancelled",
                        evidence={"backend": self.backend_id, "production_isolation": False},
                    )
                await asyncio.sleep(0.02)
        output = Path(contract.output_dir)
        output.mkdir(parents=True, exist_ok=True)
        (output / "training_result.json").write_text(
            json.dumps({"contract_id": contract.execution_id, "tenant_id": contract.tenant_id}),
            encoding="utf-8",
        )
        return SandboxResult(
            success=True,
            exit_code=0,
            status="completed",
            artifacts=[{"verified": True, "path": str(output / "training_result.json")}],
            artifacts_verified=True,
            evidence={"backend": self.backend_id, "production_isolation": False},
        )


class GatedClient:
    def __init__(self, client: Any, service: Any, training_sandbox: Any = None):
        self._client = client
        self._service = service
        if training_sandbox is not None:
            service.training_sandbox = training_sandbox

    def post(self, path: str, **kwargs: Any):
        response = self._client.post(path, **kwargs)
        return self._maybe_retry("post", path, response, kwargs)

    def put(self, path: str, **kwargs: Any):
        response = self._client.put(path, **kwargs)
        return self._maybe_retry("put", path, response, kwargs)

    def delete(self, path: str, **kwargs: Any):
        response = self._client.delete(path, **kwargs)
        return self._maybe_retry("delete", path, response, kwargs)

    def get(self, path: str, **kwargs: Any):
        return self._client.get(path, **kwargs)

    def _maybe_retry(self, method: str, path: str, response, kwargs):
        if response.status_code != 403:
            return response
        detail = response.json().get("detail")
        if not isinstance(detail, dict) or not detail.get("requires_approval"):
            return response
        approval_id = detail.get("approval_id")
        if not approval_id or self._service.approvals.approve(approval_id) is None:
            return response
        params = dict(kwargs.get("params") or {})
        params["approval_id"] = approval_id
        kwargs["params"] = params
        return getattr(self._client, method)(path, **kwargs)
