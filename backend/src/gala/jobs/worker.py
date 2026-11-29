"""Single supervisor for durable tasks and fenced artifact publication."""
import hashlib
import json
import os
import time
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from .. import agent_runtime, artifacts
from ..snapshot import _contained, _safe_path, _write, canonical_bytes
from ..storage import agent_models as a, models as m, repository as r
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
            from ..llm import budget

            budget.recover_attempts(conn, row["id"])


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


def _lease(db, claimed, *, preparing=False):
    heartbeat = time.monotonic() + 5

    def alive():
        nonlocal heartbeat
        now = time.monotonic()
        if now >= heartbeat:
            with db.write() as conn:
                ok = r.renew(conn, claimed)
            heartbeat = now + 5
            return ok
        if preparing:
            return True
        with db.read() as conn:
            return r.fence(conn, claimed)

    return alive


def _prepare_progress(db, claimed, deadline):
    alive = _lease(db, claimed, preparing=True)

    def check():
        if time.monotonic() >= deadline:
            raise ExecutionError("deadline_exceeded")
        if not alive():
            raise ExecutionError("execution_revoked")

    check()
    return check


def _stage(config, db, claimed, folder, snap, *, total=None, limit=None, evaluation=False):
    run_id, token = claimed["id"], claimed["token"]
    collect = claimed["state"] == "collecting"
    seconds = 240 if collect else 60
    deadline = time.monotonic() + seconds
    if total is not None:
        deadline = min(deadline, total - 5)
    if limit is not None:
        deadline = min(deadline, limit)
    progress = _prepare_progress(db, claimed, deadline)
    operation = "collect" if collect else "diagnose"
    name = job_name(config.store, run_id, token)
    root = _safe_path(config.state / "jobs" / run_id / str(token))
    root.mkdir(parents=True, exist_ok=True)
    quota = min(artifacts.available_bytes(config, evaluation=evaluation, deadline=deadline, progress=progress),
                5 * 1024**3)
    if quota <= 0:
        raise ExecutionError("storage_limit")
    output = folder / ("snapshots" if collect else "report")
    spec = {"operation": operation, "output_path": str(output), "quota_bytes": quota,
            "result_path": str(root / (operation + "-result.json"))}
    if collect:
        spec.update(config=_config(config, claimed["config_hash"]), incident=claimed["input_json"])
    else:
        spec.update(snapshot_path=str(artifacts.snapshot_path(config, snap, deadline=deadline, progress=progress)),
                    manifest_sha256=snap["manifest_sha256"])
    job_file = root / (operation + ".json")
    _write(job_file, canonical_bytes(spec))
    progress()
    demo = collect and agent_runtime.demo_collection(claimed["config_hash"])
    with db.write() as conn:
        if not r.start_stage(conn, claimed, name, max(0, deadline - time.monotonic())):
            raise ExecutionError("execution_revoked")

    outcome = execute(job_file, name, deadline, _lease(db, claimed))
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
                "relative_path": artifacts.artifact_relative(config, path, evaluation=evaluation), "registered": False,
                "validated_at_ns": time.time_ns()})
            if published and demo:
                from ..llm.budget import register_source

                register_source(conn, row["snapshot_id"], row["content_digest"], "demo", claimed["config_hash"])
        else:
            if outcome["snapshot_id"] != snap["snapshot_id"] or outcome["content_digest"] != snap["content_digest"]:
                raise ExecutionError("artifact_corrupt")
            report = {"id": uuid4().hex, "run_id": run_id, "snapshot_id": snap["snapshot_id"],
                      "relative_path": artifacts.artifact_relative(config, output, evaluation=evaluation),
                      **{k: outcome[k] for k in ("files", "execution_id", "status", "top_candidates")}}
            if total is not None:
                published = agent_runtime.index_baseline(conn, claimed, snap, report, reused=False)
            else:
                agent_runtime.record_baseline(conn, claimed, snap, False)
                published = r.finish(conn, claimed, "partial" if snap["quality_degraded"] else "completed",
                                     elapsed=outcome["elapsed_seconds"], report=report,
                                     metrics={"peak_job_bytes": outcome["peak_job_bytes"]})
        if not published:
            raise ExecutionError("execution_revoked")
        r.execution_stopped(conn, run_id, name)


def _agent_stage(config, db, claimed, snap, folder, started, deadline, *, evaluation):
    from ..llm import budget

    with db.read() as conn:
        run = r.one(conn, m.runs, claimed["id"])
        report = r.one(conn, m.reports, run["report_id"])
        agent = r.one(conn, a.agent_runs, run["id"])
    bound = deadline - 5
    progress = _prepare_progress(db, claimed, bound)
    quota = min(artifacts.available_bytes(config, evaluation=evaluation, deadline=bound, progress=progress),
                artifacts.ANALYSIS_LIMIT)
    if quota <= 0:
        raise ExecutionError("storage_limit")
    root = _safe_path(config.state / "jobs" / claimed["id"] / str(claimed["token"]))
    root.mkdir(parents=True, exist_ok=True)
    name = job_name(config.store, claimed["id"], claimed["token"])
    staging = folder / "analysis-stage"
    spec = {"operation": "agent", "run": {key: run[key] for key in (
        "id", "state", "owner", "token", "parent_run_id")}, "agent": agent, "deadline": deadline,
        "job_name": name, "db_path": str(config.db_path), "output_path": str(staging),
        "quota_bytes": quota, "result_path": str(root / "agent-result.json"),
        "snapshot_path": str(artifacts.snapshot_path(config, snap, deadline=bound, progress=progress)),
        "manifest_sha256": snap["manifest_sha256"],
        "baseline_path": str(artifacts.artifact_path(config, report["relative_path"])),
        "baseline_files": report["files"]}
    if not agent["data"]["mock"]:
        spec["profile_path"] = str(config.state / "configs" / (agent["profile_hash"] + ".json"))
    file = root / "agent.json"
    _write(file, canonical_bytes(spec))
    progress()
    with db.write() as conn:
        if not r.start_stage(conn, claimed, name, max(0, deadline - time.monotonic())):
            raise ExecutionError("execution_revoked")
    outcome = execute(file, name, deadline, _lease(db, claimed))
    if outcome["snapshot_id"] != snap["snapshot_id"] or outcome["content_digest"] != snap["content_digest"]:
        raise ExecutionError("artifact_corrupt")
    if {path.name for path in staging.iterdir()} != set(artifacts.ANALYSIS_FILES):
        raise ExecutionError("artifact_corrupt")
    index = {key: outcome[key] for key in ("files", "status", "model_status", "top_candidates")}
    temporary = index | {"relative_path": artifacts.artifact_relative(config, staging, evaluation=evaluation)}
    payload = artifacts.validate_analysis(config, temporary, snap, run_id=claimed["id"],
                                          baseline_hash=agent["baseline_hash"], deadline=deadline)
    final = folder / "analysis"
    model_status = index["model_status"]
    partial = snap["quality_degraded"] or model_status not in ("success", "no_candidates") or payload.get("partial")
    with db.write() as conn:
        if time.monotonic() >= deadline or not r.fence(conn, claimed, deadline=True):
            raise ExecutionError("execution_revoked")
        budget.recover_attempts(conn, claimed["id"])
        os.rename(staging, final)
        if time.monotonic() >= deadline or not agent_runtime.finish(
                conn, claimed, "partial" if partial else "completed", model_status,
                elapsed=time.monotonic() - started,
                report=index | {"relative_path": artifacts.artifact_relative(config, final, evaluation=evaluation)},
                metrics={"peak_job_bytes": outcome["peak_job_bytes"]}):
            raise ExecutionError("execution_revoked")
        r.execution_stopped(conn, claimed["id"], name)


def _run_claimed(config, db, claimed, started, agent):
    with db.read() as conn:
        snap = r.one(conn, m.snapshots, claimed["snapshot_id"]) if claimed["snapshot_id"] else None
    evaluation = bool(claimed["trigger"] == "evaluation" or agent and agent["batch_id"] or
                      snap and snap["relative_path"].startswith(artifacts.EVALUATION_PREFIX))
    store = artifacts.store_root(config, evaluation=evaluation)
    folder = _safe_path(store / "attempts" / claimed["id"] / str(claimed["token"]))
    deadline = started + 300 if agent else None
    try:
        folder.mkdir(parents=True)
        if claimed["state"] == "collecting":
            _stage(config, db, claimed, folder, None, total=deadline, evaluation=evaluation)
        with db.read() as conn:
            claimed = r.one(conn, m.runs, claimed["id"])
            snap = r.one(conn, m.snapshots, claimed["snapshot_id"]) if claimed["snapshot_id"] else None
        if claimed["state"] == "ranking":
            if snap["all_sources_unavailable"]:
                raise ExecutionError("all_sources_unavailable")
            reuse_until = min(time.monotonic() + 60, deadline - 5) if agent else time.monotonic() + 60
            shared = (agent_runtime.verified_baseline(config, db, claimed, snap, reuse_until)
                      if agent or evaluation else None)
            if shared is not None:
                with db.write() as conn:
                    if time.monotonic() >= reuse_until:
                        raise ExecutionError("deadline_exceeded")
                    if agent:
                        indexed = agent_runtime.index_baseline(conn, claimed, snap, shared, reused=True,
                                                               require_deadline=False)
                    else:
                        name = job_name(config.store, claimed["id"], claimed["token"])
                        indexed = r.start_stage(conn, claimed, name, max(0, reuse_until - time.monotonic()))
                        if indexed:
                            indexed = r.finish(conn, claimed, "partial" if snap["quality_degraded"] else "completed",
                                               elapsed=time.monotonic() - started, report=shared)
                            r.execution_stopped(conn, claimed["id"], name)
                    if not indexed:
                        raise ExecutionError("execution_revoked")
            else:
                _stage(config, db, claimed, folder, snap, total=deadline, limit=reuse_until, evaluation=evaluation)
            if agent:
                _agent_stage(config, db, claimed, snap, folder, started, deadline, evaluation=evaluation)
        elif agent and claimed["state"] == "failed":
            with db.write() as conn:
                conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == claimed["id"]).values(
                    phase="terminal", model_status="baseline_fallback"))
    except (ExecutionError, OSError, ValueError, KeyError, TypeError, RuntimeError, StopIteration) as exc:
        reason = getattr(exc, "code", None)
        if reason is None:
            reason = ("deadline_exceeded" if isinstance(exc, TimeoutError) else "config_unavailable"
                      if str(exc) == "config_unavailable" else "artifact_corrupt")
        log_event(run_id=claimed["id"], stage=claimed["state"], error_code=reason,
                  elapsed_seconds=time.monotonic() - started)
        with db.write() as conn:
            if agent:
                row = r.one(conn, m.runs, claimed["id"])
                agent_runtime.finish(conn, claimed, "partial" if row["report_id"] else "failed",
                                     "baseline_fallback", reason=reason, elapsed=time.monotonic() - started,
                                     metrics=getattr(exc, "metrics", None))
            else:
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
                if agent:
                    from ..llm import budget

                    budget.recover_attempts(conn, row["id"])


def step(config, db, owner):
    try:
        with file_lock(config.state / "store.lock"):
            _old_jobs(config, db)
            with db.write() as conn:
                started = time.monotonic()
                claimed = r.claim(conn, owner)
                if claimed:
                    r.status(conn, "worker", "ok")
                    agent = agent_runtime.claimed_deadline(conn, claimed["id"])
            if claimed:
                _run_claimed(config, db, claimed, started, agent)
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
