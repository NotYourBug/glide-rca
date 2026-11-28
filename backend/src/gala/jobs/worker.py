"""Single supervisor for durable tasks and fenced artifact publication."""
import hashlib
import json
import time
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from .. import artifacts
from ..snapshot import _contained, _safe_path, _write, canonical_bytes
from ..storage import models as m, repository as r
from ..storage.db import file_lock, log_event, now_ms, sqlite_busy
from .executor import ExecutionError, execute, reap
from .windows_job import job_name


def _old_jobs(config, db):
    with db.write() as conn:
        r.recover(conn)
        rows = conn.execute(select(m.runs).where(m.runs.c.execution_job_name.is_not(None))).mappings().all()
    for row in rows:
        name = row["execution_job_name"]
        if row["state"] in r.EXECUTING or name != job_name(config.store, row["id"], row["token"]):
            raise ExecutionError("execution_blocked")
        reap(name)
        _clean_publish_lock(config, row)
        with db.write() as conn:
            r.execution_stopped(conn, row["id"], name)


def _clean_publish_lock(config, row):
    # The named Job is already empty. Compare the exact old capture PID and attempt.
    run, token = row["id"], str(row["token"])
    try:
        path = _safe_path(config.store / "attempts" / run / token / "snapshots" / ".publish.lock")
        if not path.exists():
            return
        recorded = _safe_path(config.state / "jobs" / run / token / "collect.pid")
        with path.open("rb") as lock, recorded.open("rb") as owner:
            body, pid = lock.read(21), owner.read(21)
        if not 0 < len(pid) <= 20 or not pid.isdigit() or body != pid:
            raise ValueError("lock owner mismatch")
        path.unlink()
    except (OSError, ValueError) as exc:
        raise ExecutionError("storage_blocked") from exc


def _config(config, digest):
    if not isinstance(digest, str) or len(digest) != 64 or not digest.isalnum():
        raise ValueError("config_unavailable")
    path = _contained(_safe_path(config.state / "configs"), digest + ".json")
    try:
        with path.open("rb") as stream:
            raw = stream.read(1024**2 + 1)
        if hashlib.sha256(raw).hexdigest() != digest or len(raw) > 1024**2:
            raise ValueError("config hash mismatch")
        return json.loads(raw)
    except (OSError, ValueError):
        raise ValueError("config_unavailable") from None


def _stage(config, db, claimed, folder, snap):
    run_id, token = claimed["id"], claimed["token"]
    collect = claimed["state"] == "collecting"
    seconds = 240 if collect else 60
    operation = "collect" if collect else "diagnose"
    name = job_name(config.store, run_id, token)
    root = _safe_path(config.state / "jobs" / run_id / str(token))
    root.mkdir(parents=True, exist_ok=True)
    quota = artifacts.available_bytes(config)
    if quota <= 0:
        raise ExecutionError("storage_limit")
    output = folder / ("snapshots" if collect else "report")
    spec = {"operation": operation, "output_path": str(output), "quota_bytes": quota,
            "result_path": str(root / (operation + "-result.json"))}
    if collect:
        spec.update(config=_config(config, claimed["config_hash"]), incident=claimed["input_json"])
    else:
        spec.update(snapshot_path=str(artifacts.snapshot_path(config, snap)), manifest_sha256=snap["manifest_sha256"])
    job_file = root / (operation + ".json")
    _write(job_file, canonical_bytes(spec))
    deadline = time.monotonic() + seconds
    with db.write() as conn:
        if not r.start_stage(conn, claimed, name, seconds):
            raise ExecutionError("execution_revoked")
    heartbeat = time.monotonic() + 5

    def alive():
        nonlocal heartbeat
        now = time.monotonic()
        if now >= heartbeat:
            with db.write() as conn:
                ok = r.renew(conn, claimed)
            heartbeat = now + 5
            return ok
        with db.read() as conn:
            return r.fence(conn, claimed)

    outcome = execute(job_file, name, deadline, alive)
    log_event(run_id=run_id, stage=claimed["state"], elapsed_seconds=outcome["elapsed_seconds"])
    if time.monotonic() >= deadline:
        raise ExecutionError("deadline_exceeded")
    with db.write() as conn:
        if time.monotonic() >= deadline:
            raise ExecutionError("deadline_exceeded")
        if collect:
            path = _contained(output, outcome["relative_path"])
            if outcome["snapshot_id"] != path.name or outcome["window"] != claimed["window_json"]:
                # M1 serializes ns integers as decimal strings.
                if outcome["snapshot_id"] != path.name or canonical_bytes(outcome["window"]) != canonical_bytes(
                        claimed["window_json"]):
                    raise ExecutionError("artifact_corrupt")
            row = {k: outcome[k] for k in ("snapshot_id", "content_digest", "manifest_sha256", "incident",
                                          "window", "all_sources_unavailable", "quality_degraded")}
            published = r.attach_snapshot(conn, claimed, row | {
                "relative_path": path.relative_to(config.store).as_posix(), "registered": False,
                "validated_at_ns": time.time_ns()})
        else:
            if outcome["snapshot_id"] != snap["snapshot_id"] or outcome["content_digest"] != snap["content_digest"]:
                raise ExecutionError("artifact_corrupt")
            report = {"id": uuid4().hex, "run_id": run_id, "snapshot_id": snap["snapshot_id"],
                      "relative_path": output.relative_to(config.store).as_posix(),
                      **{k: outcome[k] for k in ("files", "execution_id", "status", "top_candidates")}}
            published = r.finish(conn, claimed, "partial" if snap["quality_degraded"] else "completed",
                                 elapsed=outcome["elapsed_seconds"], report=report,
                                 metrics={"peak_job_bytes": outcome["peak_job_bytes"]})
        if not published:
            raise ExecutionError("execution_revoked")
        r.execution_stopped(conn, run_id, name)


def _run_claimed(config, db, claimed):
    folder = _safe_path(config.store / "attempts" / claimed["id"] / str(claimed["token"]))
    started = time.monotonic()
    try:
        folder.mkdir(parents=True)
        if claimed["state"] == "collecting":
            _stage(config, db, claimed, folder, None)
        with db.read() as conn:
            claimed = r.one(conn, m.runs, claimed["id"])
            snap = r.one(conn, m.snapshots, claimed["snapshot_id"]) if claimed["snapshot_id"] else None
        if claimed["state"] == "ranking":
            if snap["all_sources_unavailable"]:
                raise ExecutionError("all_sources_unavailable")
            _stage(config, db, claimed, folder, snap)
    except (ExecutionError, OSError, ValueError, KeyError, TypeError) as exc:
        reason = getattr(exc, "code", None)
        if reason is None:
            reason = "config_unavailable" if str(exc) == "config_unavailable" else "artifact_corrupt"
        log_event(run_id=claimed["id"], stage=claimed["state"], error_code=reason,
                  elapsed_seconds=time.monotonic() - started)
        with db.write() as conn:
            r.finish(conn, claimed, "failed", reason=reason, elapsed=time.monotonic() - started,
                     metrics=getattr(exc, "metrics", None))
        if reason in ("execution_blocked", "execution_unavailable"):
            raise
    finally:
        with db.read() as conn:
            row = r.one(conn, m.runs, claimed["id"])
        name = row["execution_job_name"]
        if name:
            if name != job_name(config.store, row["id"], row["token"]):
                raise ExecutionError("execution_blocked")
            reap(name)
            _clean_publish_lock(config, row)
            with db.write() as conn:
                r.execution_stopped(conn, row["id"], name)


def step(config, db, owner):
    try:
        with file_lock(config.state / "store.lock"):
            _old_jobs(config, db)
            with db.write() as conn:
                claimed = r.claim(conn, owner)
                if claimed:
                    r.status(conn, "worker", "ok")
            if claimed:
                _run_claimed(config, db, claimed)
            return claimed is not None
    except BlockingIOError:
        with db.write() as conn:
            r.recover(conn)
            if r.lease_worker(conn, owner):
                r.status(conn, "worker", "degraded", "execution_slot_busy")
        return False


def run(config, db):
    db.record_config()
    owner = uuid4().hex
    wall, monotonic = time.time(), time.monotonic()
    try:
        while True:
            try:
                with db.write() as conn:
                    r.recover(conn)
                    slot = r.one(conn, m.worker_state, 1)
                    if slot["owner"] == owner and slot["lease_expires_ms"] <= now_ms(conn):
                        owner = uuid4().hex
                    registered = r.lease_worker(conn, owner)
                    jumped = abs((time.time() - wall) - (time.monotonic() - monotonic)) > 5
                    if registered:
                        r.status(conn, "worker", "degraded" if jumped else "ok",
                                 "clock_jump" if jumped else None)
                wall, monotonic = time.time(), time.monotonic()
                if jumped:
                    time.sleep(5)
                    continue
                if registered:
                    try:
                        if step(config, db, owner):
                            wall, monotonic = time.time(), time.monotonic()
                            continue
                    except ExecutionError as exc:
                        with db.write() as conn:
                            r.status(conn, "worker", "not_ready" if exc.code == "execution_unavailable"
                                     else "degraded", exc.code)
                        if exc.code == "execution_unavailable":
                            while True:
                                time.sleep(5)
                                with db.write() as conn:
                                    if not r.lease_worker(conn, owner):
                                        return
                                    r.status(conn, "worker", "not_ready", exc.code)
            except OperationalError as exc:
                if not sqlite_busy(exc):
                    raise
                log_event(stage="supervisor", error_code="database_busy")
            time.sleep(1)
    finally:
        with db.write() as conn:
            conn.execute(update(m.worker_state).where(m.worker_state.c.owner == owner).values(
                owner=None, lease_expires_ms=0))
            if r.one(conn, m.worker_state, 1)["owner"] is None:
                r.status(conn, "worker", "stopped")
