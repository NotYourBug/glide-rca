import hashlib
import json
import os
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from gala.jobs import executor
from gala.snapshot import publish_snapshot
from tests.m1.test_snapshot import sample_data

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Windows Job Objects")


def _job(root, operation, **request):
    job = root / f"{operation}.json"
    result = root / f"{operation}.result.json"
    job.write_text(json.dumps({"operation": operation, "result_path": str(result), **request}), encoding="utf-8")
    return job


def _name(root):
    return executor.job_name(root, uuid4().hex, 1)


def test_verify_blind_snapshot_returns_bounded_metadata(tmp_path):
    snapshot = publish_snapshot(sample_data(), tmp_path / "source")
    job = _job(tmp_path, "verify", snapshot_path=str(snapshot))
    result = executor.execute(job, _name(tmp_path), time.monotonic() + 10, lambda: True)
    assert result["relative_path"] == "."
    assert result["snapshot_id"] == snapshot.name
    assert result["manifest_sha256"] == hashlib.sha256((snapshot / "manifest.json").read_bytes()).hexdigest()
    assert result["window"]["incident_time_ns"] == 1_700_000_000_000_000_000
    assert result["all_sources_unavailable"] is False
    assert result["peak_job_bytes"] > 0
    assert {"metrics", "logs", "spans", "evidence"}.isdisjoint(result)


@pytest.mark.parametrize("metric_status", ["error", "empty"])
def test_verify_distinguishes_failed_sources_from_valid_empty_results(tmp_path, metric_status):
    data = sample_data()
    data["logs"] = []
    data["quality"] = [
        {"source": source, "modality": modality, "status": status, "completeness": "unknown"}
        for source, modality, status in (("prometheus", "metrics", metric_status),
                                         ("opensearch", "logs", "unsupported"), ("jaeger", "traces", "error"))
    ]
    snapshot = publish_snapshot(data, tmp_path / "source")
    job = _job(tmp_path, "verify", snapshot_path=str(snapshot))
    result = executor.execute(job, _name(tmp_path), time.monotonic() + 10, lambda: True)
    assert result["all_sources_unavailable"] is (metric_status == "error")
    assert result["quality_degraded"] is True


@pytest.mark.parametrize("damage", ["hash", "extra-file"])
def test_verify_rejects_invalid_snapshot(tmp_path, damage):
    snapshot = publish_snapshot(sample_data(), tmp_path / "source")
    if damage == "hash":
        (snapshot / "logs.jsonl").write_text("{}", encoding="utf-8")
    else:
        (snapshot / "labels.json").write_text("[]", encoding="utf-8")
    job = _job(tmp_path, "verify", snapshot_path=str(snapshot))
    with pytest.raises(executor.ExecutionError) as failure:
        executor.execute(job, _name(tmp_path), time.monotonic() + 10, lambda: True)
    assert failure.value.code == "artifact_corrupt"


def test_child_exits_without_permission(tmp_path):
    job = _job(tmp_path, "verify", snapshot_path=str(tmp_path / "unused"))
    started = time.monotonic()
    with subprocess.Popen([sys.executable, "-m", "gala.jobs.child", str(job)], stdin=subprocess.PIPE) as child:
        try:
            assert child.wait(timeout=8) == 15
        finally:
            child.kill()
    assert 4.5 <= time.monotonic() - started <= 8
    assert not (tmp_path / "verify.result.json").exists()


_START_CPU_TREE = """
import subprocess, sys
from gala.jobs.child import await_start
if not await_start():
    raise SystemExit(1)
subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL)
while True:
    pass
"""
_HEARTBEAT = """
from pathlib import Path
import sys, time
while True:
    Path(sys.argv[1]).touch()
    time.sleep(0.03)
"""


def _assert_stopped(heartbeat):
    last_beat = heartbeat.stat().st_mtime_ns
    time.sleep(0.15)
    assert heartbeat.stat().st_mtime_ns == last_beat


@pytest.mark.parametrize("cancel", [False, True])
def test_supervisor_stops_cpu_child_and_descendants(tmp_path, monkeypatch, cancel):
    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(executor, "_child_args", lambda _path: ["-c", _START_CPU_TREE, _HEARTBEAT, str(beat)])
    job = _job(tmp_path, "verify", snapshot_path=str(tmp_path / "unused"))
    name = _name(tmp_path)
    with pytest.raises(executor.ExecutionError) as failure:
        executor.execute(job, name, time.monotonic() + 3, lambda: not cancel or not beat.exists())
    assert failure.value.code == ("execution_revoked" if cancel else "deadline_exceeded")
    if not cancel:
        assert 0 <= failure.value.metrics["stop_delay_seconds"] <= 2
    assert failure.value.metrics["cleanup_seconds"] <= 5
    _assert_stopped(beat)
    executor.reap(name)


def test_supervisor_death_stops_entire_job(tmp_path):
    beat = tmp_path / "heartbeat"
    job = _job(tmp_path, "verify", snapshot_path=str(tmp_path / "unused"))
    name = _name(tmp_path)
    script = """
import sys, time
from pathlib import Path
from gala.jobs import executor
executor._child_args = lambda _path: ["-c", *sys.argv[3:]]
executor.execute(Path(sys.argv[1]), sys.argv[2], time.monotonic() + 30, lambda: True)
"""
    with subprocess.Popen(
        [sys._base_executable, "-c", script, str(job), name, _START_CPU_TREE, _HEARTBEAT, str(beat)],
        env=dict(os.environ, __PYVENV_LAUNCHER__=sys.executable), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as launcher:
        try:
            end = time.monotonic() + 10
            while not beat.exists() and launcher.poll() is None and time.monotonic() < end:
                time.sleep(0.03)
            assert beat.exists()
            launcher.kill()
            launcher.wait(timeout=5)
            _assert_stopped(beat)
        finally:
            launcher.kill()
            executor.reap(name)


def test_deadline_stops_job_while_lease_check_is_blocked(tmp_path, monkeypatch):
    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(executor, "_child_args", lambda _path: ["-c", _START_CPU_TREE, _HEARTBEAT, str(beat)])
    job = _job(tmp_path, "verify", snapshot_path=str(tmp_path / "unused"))
    checked = False

    def alive():
        nonlocal checked
        if beat.exists() and not checked:
            checked = True
            time.sleep(3)
            assert time.time() - beat.stat().st_mtime > 0.6
        return True

    with pytest.raises(executor.ExecutionError) as failure:
        executor.execute(job, _name(tmp_path), time.monotonic() + 2, alive)
    assert checked
    assert failure.value.code == "deadline_exceeded"
    assert 0 <= failure.value.metrics["stop_delay_seconds"] <= 2


def test_memory_limit_rejects_allocation(tmp_path, monkeypatch):
    script = """
from gala.jobs.child import await_start
import ctypes
if not await_start():
    raise SystemExit(1)
allocate = ctypes.WinDLL('kernel32').VirtualAlloc
allocate.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong, ctypes.c_ulong]
allocate.restype = ctypes.c_void_p
if not allocate(None, 2 * 1024**3, 0x3000, 0x04):
    raise SystemExit(12)
"""
    monkeypatch.setattr(executor, "_child_args", lambda _path: ["-c", script])
    job = _job(tmp_path, "verify", snapshot_path=str(tmp_path / "unused"))
    with pytest.raises(executor.ExecutionError) as failure:
        executor.execute(job, _name(tmp_path), time.monotonic() + 10, lambda: True)
    assert failure.value.code == "resource_limit"
