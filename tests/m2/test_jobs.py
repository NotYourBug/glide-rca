import time
from uuid import uuid4
import os
import subprocess
import sys

import pytest
from sqlalchemy import update

from gala.artifacts import get_evidence, register
from gala.incidents import Conflict, create, refresh, retry
from gala.jobs.worker import step
from gala.snapshot import load_snapshot, publish_snapshot
from gala.storage import models as m, repository as r
from gala.storage.db import file_lock
from tests.m1.test_snapshot import sample_data


def test_queued_waiting_run_can_be_refreshed_only_to_later_cutoff(m2):
    cfg, db = m2
    tau = time.time_ns() - 120 * 10**9
    first = create(cfg, db, "new", {"mode": "online", "environment_id": cfg.environment_id,
                                     "incident_time_ns": str(tau), "as_of_ns": str(tau + 90 * 10**9)})
    with pytest.raises(Conflict, match="active_run"):
        refresh(cfg, db, "refresh", first["incident_id"], {})
    with db.write() as conn:
        r.cancel(conn, first["run_id"])
    with pytest.raises(Conflict, match="cutoff_not_advanced"):
        refresh(cfg, db, "refresh", first["incident_id"], {"as_of_ns": str(tau + 90 * 10**9)})
    second = refresh(cfg, db, "refresh", first["incident_id"], {})
    assert second["run_id"] != first["run_id"]
    assert int(second["window"]["as_of_ns"]) > int(first["window"]["as_of_ns"])


def test_lease_recovery_does_not_bypass_held_execution_lock(m2):
    cfg, db = m2
    first = create(cfg, db, "new", {"mode": "online", "environment_id": cfg.environment_id,
                                     "incident_time_ns": str(time.time_ns() - 180 * 10**9)})
    second = create(cfg, db, "new-again", {"mode": "online", "environment_id": cfg.environment_id,
                                            "incident_time_ns": str(time.time_ns() - 90 * 10**9)})
    with file_lock(cfg.state / "store.lock"):
        with db.write() as conn:
            assert r.claim(conn, "worker-a")["id"] == first["run_id"]
            conn.execute(update(m.worker_state).values(lease_expires_ms=0))
            conn.execute(update(m.runs).where(m.runs.c.id == first["run_id"]).values(lease_expires_ms=0))
        assert not step(cfg, db, "worker-b")
        with db.read() as conn:
            assert r.one(conn, m.runs, first["run_id"])["state"] == "interrupted"
            assert r.one(conn, m.runs, second["run_id"])["state"] == "queued"


def test_registered_snapshot_runs_to_indexed_report_and_existing_evidence(m2, tmp_path):
    cfg, db = m2
    snap = publish_snapshot(sample_data(), tmp_path / "offline")
    item = register(cfg, db, snap)
    accepted = create(cfg, db, "replay", {"mode": "snapshot", "snapshot_id": item["snapshot_id"]})
    assert step(cfg, db, uuid4().hex)
    with db.read() as conn:
        row = r.one(conn, m.runs, accepted["run_id"])
        report = r.one(conn, m.reports, row["report_id"])
        snapshot = r.one(conn, m.snapshots, item["snapshot_id"])
    assert row["state"] == "completed"
    assert report["status"] == "insufficient_evidence"
    assert row["execution_job_name"] is None
    eid = load_snapshot(snap)["evidence"][0]["evidence_id"]
    assert get_evidence(cfg, snapshot, eid)["normalized"]["body"] == "business request failed"


def test_live_second_worker_waits_for_paused_supervisor(m2, tmp_path):
    cfg, db = m2
    snap = register(cfg, db, publish_snapshot(sample_data(), tmp_path / "reference"))
    body = {"mode": "snapshot", "snapshot_id": snap["snapshot_id"]}
    first, second = [create(cfg, db, key, body)["run_id"] for key in ("one", "two")]
    beat, resume = tmp_path / "alive", tmp_path / "resume"
    program = """
import sys, time
from pathlib import Path
from gala.app_config import load
from gala.jobs import executor, worker
from gala.storage.db import Database
config = load(Path(sys.argv[1]))
beat, resume = map(Path, sys.argv[2:4])
original = worker.execute
def with_paused_supervisor(path, name, deadline, alive):
    def paused():
        while beat.exists() and not resume.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        return alive()
    return original(path, name, deadline, paused)
worker.execute = with_paused_supervisor
executor._child_args = lambda _: ["-c", sys.argv[4], str(beat)]
worker.run(config, Database(config))
"""
    busy_child = """
import sys, time
from pathlib import Path
from gala.jobs.child import await_start
if not await_start():
    raise SystemExit(1)
marker = Path(sys.argv[1])
while True:
    marker.touch()
    time.sleep(.05)
"""
    config_file = str(tmp_path / "glide.local.json")
    env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable)

    def wait_for(check, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(.2)
        pytest.fail("Expected worker state was not reached")

    def states():
        with db.read() as conn:
            return [r.one(conn, m.runs, identity)["state"] for identity in (first, second)]

    def blocked():
        with db.read() as conn:
            value = r.one(conn, m.runtime_status, "worker")
            return value and value["reason"] == "execution_slot_busy"

    processes = []
    try:
        processes.append(subprocess.Popen(
            [sys._base_executable, "-c", program, config_file, str(beat), str(resume), busy_child],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        wait_for(beat.is_file)
        processes.append(subprocess.Popen(
            [sys._base_executable, "-m", "gala.cli", "worker", "--config", config_file],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        started = time.monotonic()
        wait_for(lambda: states() == ["interrupted", "queued"] and blocked(), seconds=40)
        assert 28 <= time.monotonic() - started < 40
        assert time.time_ns() - beat.stat().st_mtime_ns < 2 * 10**9
        resume.touch()
        wait_for(lambda: states() == ["interrupted", "completed"], seconds=18)
        assert time.time_ns() - beat.stat().st_mtime_ns > 0.5 * 10**9
    finally:
        resume.touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def test_retry_of_interrupted_run_checks_snapshot_integrity(m2, tmp_path):
    cfg, db = m2
    item = register(cfg, db, publish_snapshot(sample_data(), tmp_path / "input"))
    run = create(cfg, db, "replay", {"mode": "snapshot", "snapshot_id": item["snapshot_id"]})["run_id"]
    with db.write() as conn:
        claimed = r.claim(conn, "stopped-owner")
        assert claimed["id"] == run and claimed["state"] == "ranking"
        conn.execute(update(m.runs).where(m.runs.c.id == run).values(lease_expires_ms=0))
        relative = r.one(conn, m.snapshots, item["snapshot_id"])["relative_path"]
    (cfg.store / relative / "logs.jsonl").write_text('{}', encoding="utf-8")
    with pytest.raises(Conflict, match="artifact_corrupt"):
        retry(cfg, db, "retry-damaged", run)
    with db.read() as conn:
        assert r.one(conn, m.runs, run)["state"] == "interrupted"
