"""Cross-process recovery for training jobs and the training lock.

The unit suite simulates a follower with a second ``TrainingJobs`` instance in
the same interpreter. That shares the module-level ``_JOBS`` registry, so it
cannot prove the on-disk heartbeat/marker protocol between real API processes.
These tests spawn actual child interpreters and exercise the durable contract:

* a follower sees a live owner as ``running`` and cancels it through ``.cancel``;
* a dead owner is reported as ``interrupted`` once its heartbeat goes stale;
* a follower's reconcile never overwrites a terminal result published by the
  owner in the race window;
* the OS training lock is re-acquirable after its owning process dies.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from synapse.training.jobs import TrainingJobs
from synapse.training.locking import TrainingLock

REPO_ROOT = Path(__file__).resolve().parents[2]

_LIVE_OWNER = """
import sys, time
from synapse.training.jobs import TrainingJobs

jobs = TrainingJobs(sys.argv[1], heartbeat_interval=0.2, stale_after=30.0)

def runner(run_id, cancel_event, progress):
    while not cancel_event.is_set():
        time.sleep(0.01)
    return {"training": {"status": "cancelled", "error": "cancelled_by_operator"}}

run_id = jobs.submit(runner)["run_id"]
print(run_id, flush=True)
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline:
    job = jobs.get(run_id)
    if job and job.get("status") in {"cancelled", "completed", "failed", "interrupted"}:
        print(job["status"], flush=True)
        break
    time.sleep(0.01)
else:
    print("timeout", flush=True)
"""

_DYING_OWNER = """
import sys, time
from synapse.training.jobs import TrainingJobs

jobs = TrainingJobs(sys.argv[1], heartbeat_interval=0.05, stale_after=0.2)

def runner(run_id, cancel_event, progress):
    while True:
        time.sleep(0.05)

run_id = jobs.submit(runner)["run_id"]
print(run_id, flush=True)
time.sleep(60)
"""

_LOCK_OWNER = """
import sys, time
from synapse.training.locking import TrainingLock

lock = TrainingLock(sys.argv[1])
if not lock.acquire():
    print("busy", flush=True)
    raise SystemExit(1)
print("locked", flush=True)
time.sleep(60)
"""


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    ).rstrip(os.pathsep)
    return env


def _spawn(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        cwd=REPO_ROOT,
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _terminate(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _wait_for_status(
    jobs: TrainingJobs,
    run_id: str,
    statuses: set[str],
    timeout: float = 10.0,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = jobs.get(run_id)
        if last is not None and last.get("status") in statuses:
            return last
        time.sleep(0.02)
    raise AssertionError(f"job {run_id} never reached {statuses}: {last}")


def _write_job(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _read_job(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_follower_cancels_a_live_owner_job_via_marker(tmp_path):
    """A second process must see ``running`` and cancel through the marker."""
    proc = _spawn(_LIVE_OWNER, str(tmp_path))
    try:
        run_id = proc.stdout.readline().strip()
        assert run_id.startswith("trainjob_"), proc.stderr.read()

        follower = TrainingJobs(tmp_path, stale_after=30.0)
        live = _wait_for_status(follower, run_id, {"running"})
        assert live["cancel_requested"] is False

        marker = tmp_path / ".synapse" / "training_runs" / f"{run_id}.cancel"
        assert follower.cancel(run_id) is True
        assert marker.is_file()
        # The request is visible to every follower immediately, before the
        # owner's watchdog persists its acknowledgement.
        overlay = follower.get(run_id)
        assert overlay is not None
        assert overlay["cancel_requested"] is True

        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert out.strip().splitlines()[-1] == "cancelled", (
            out,
            err,
            _read_job(tmp_path / ".synapse" / "training_runs" / f"{run_id}.json"),
        )

        final = _wait_for_status(follower, run_id, {"cancelled"})
        assert final["error"] == "cancelled_by_operator"
        assert not marker.exists()
        persisted = _read_job(tmp_path / ".synapse" / "training_runs" / f"{run_id}.json")
        assert persisted["status"] == "cancelled"
    finally:
        _terminate(proc)


def test_dead_owner_is_reported_interrupted_after_stale_heartbeat(tmp_path):
    """Killing the owner process must yield a durable ``interrupted`` result."""
    proc = _spawn(_DYING_OWNER, str(tmp_path))
    try:
        run_id = proc.stdout.readline().strip()
        assert run_id.startswith("trainjob_"), proc.stderr.read()

        follower = TrainingJobs(tmp_path, heartbeat_interval=0.05, stale_after=0.2)
        _wait_for_status(follower, run_id, {"running"})

        proc.kill()
        proc.wait(timeout=10)

        job = _wait_for_status(follower, run_id, {"interrupted"})
        assert "process stopped" in job["error"]
        assert follower.cancel(run_id) is False
        marker = tmp_path / ".synapse" / "training_runs" / f"{run_id}.cancel"
        assert not marker.exists()

        persisted = _read_job(tmp_path / ".synapse" / "training_runs" / f"{run_id}.json")
        assert persisted["status"] == "interrupted"
    finally:
        _terminate(proc)


def test_follower_reconcile_does_not_overwrite_terminal_result(tmp_path, monkeypatch):
    """The owner may finish between the follower's read and its stale verdict.

    The follower must re-read the state file before persisting ``interrupted``;
    otherwise a slow/GC-paused follower can clobber a completed run and make it
    look interrupted forever.
    """
    run_id = "trainjob_reconcile_race"
    state_path = tmp_path / ".synapse" / "training_runs" / f"{run_id}.json"
    stale = {
        "run_id": run_id,
        "status": "running",
        "created_at": "2026-01-01T00:00:00+00:00",
        "started_at": "2026-01-01T00:00:01+00:00",
        "heartbeat_at": "2026-01-01T00:00:02+00:00",
        "cancel_requested": False,
        "progress": {"phase": "training"},
    }
    completed = {
        **stale,
        "status": "completed",
        "completed_at": "2026-01-01T00:01:00+00:00",
        "heartbeat_at": "2026-01-01T00:01:00+00:00",
        "progress": {"phase": "done"},
        "training": {"status": "completed", "final_loss": 0.5},
    }
    _write_job(state_path, stale)

    follower = TrainingJobs(tmp_path, heartbeat_interval=0.05, stale_after=0.2)
    original_load = follower._load
    first_read = {"done": False}

    def load_with_owner_publish_between_reads(target: str):
        if not first_read["done"]:
            first_read["done"] = True
            # The follower already read the stale row; the owner publishes its
            # terminal result right after that read, before the verdict write.
            _write_job(state_path, completed)
            return dict(stale)
        return original_load(target)

    monkeypatch.setattr(follower, "_load", load_with_owner_publish_between_reads)

    job = follower.get(run_id)
    assert job is not None
    assert job["status"] == "completed"
    assert job["training"]["final_loss"] == 0.5
    assert _read_job(state_path)["status"] == "completed"


def test_training_lock_is_reacquirable_after_owner_process_dies(tmp_path):
    """A killed lock owner must not leave the workspace permanently blocked."""
    lock_path = tmp_path / ".synapse" / "training.lock"
    probe = TrainingLock(lock_path)
    proc = _spawn(_LOCK_OWNER, str(lock_path))
    try:
        assert proc.stdout.readline().strip() == "locked", proc.stderr.read()
        assert probe.is_held_elsewhere() is True

        proc.kill()
        proc.wait(timeout=10)

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if probe.acquire():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("training lock stayed held after its owner died")
    finally:
        _terminate(proc)
        if probe.held:
            probe.release()
