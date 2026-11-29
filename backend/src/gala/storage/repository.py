"""Durable queue transitions. Call mutators inside Database.write()."""
import time

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert

from . import agent_models as a, models as m
from .db import now_ms

EXECUTING = ("collecting", "ranking")
ACTIVE = ("queued", *EXECUTING)
TERMINAL = ("completed", "partial", "failed", "cancelled", "interrupted")
LEASE_MS = 30000


def one(conn, table, identity):
    row = conn.execute(select(table).where(next(iter(table.primary_key.columns)) == identity)).mappings().first()
    return dict(row) if row else None


def status(conn, key, status, reason=None, data=None):
    values = dict(key=key, status=status, reason=reason, checked_at_ns=time.time_ns(), data=data or {})
    conn.execute(insert(m.runtime_status).values(**values).on_conflict_do_update(
        index_elements=[m.runtime_status.c.key], set_=values))


def event(conn, run_id, stage, code, **details):
    rows = m.run_events
    sequence = conn.execute(select(func.coalesce(func.max(rows.c.sequence), 0)).where(
        rows.c.run_id == run_id)).scalar_one() + 1
    conn.execute(rows.insert().values(run_id=run_id, sequence=sequence, created_at_ns=time.time_ns(),
                                     stage=stage, event_code=code, details=details))


def recover(conn):
    now = now_ms(conn)
    expired = conn.execute(select(m.runs.c.id).where(
        m.runs.c.state.in_(EXECUTING), m.runs.c.lease_expires_ms <= now)).scalars().all()
    for identity in expired:
        conn.execute(update(m.runs).where(m.runs.c.id == identity).values(
            state="interrupted", reason="lease_expired"))
        event(conn, identity, "interrupted", "lease_expired")
        conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == identity).values(
            phase="terminal", model_status="interrupted"))
    return len(expired)


def lease_worker(conn, owner):
    now = now_ms(conn)
    slot = one(conn, m.worker_state, 1)
    if slot["lease_expires_ms"] > now and slot["owner"] != owner:
        return False
    if slot["owner"] == owner and slot["lease_expires_ms"] <= now:
        # An expired owner must obtain a new identity.
        return False
    conn.execute(update(m.worker_state).where(m.worker_state.c.slot == 1).values(
        owner=owner, heartbeat_ms=now, lease_expires_ms=now + LEASE_MS))
    return True


def claim(conn, owner):
    recover(conn)
    if not lease_worker(conn, owner):
        return None
    if conn.execute(select(m.runs.c.id).where(m.runs.c.state.in_(EXECUTING)).limit(1)).first():
        return None
    now = now_ms(conn)
    table = m.runs
    row = conn.execute(select(table).where(table.c.state == "queued", table.c.ready_at_ms <= now)
                       .order_by(table.c.ready_at_ms, table.c.created_at_ns, table.c.id).limit(1)).mappings().first()
    if row is None:
        return None
    slot = one(conn, m.worker_state, 1)
    token = slot["token"] + 1
    stage = "ranking" if row["snapshot_id"] is not None else "collecting"
    values = dict(state=stage, owner=owner, token=token, lease_expires_ms=now + LEASE_MS)
    conn.execute(update(table).where(table.c.id == row["id"]).values(**values))
    conn.execute(update(m.worker_state).where(m.worker_state.c.slot == 1).values(
        token=token, active_run_id=row["id"]))
    event(conn, row["id"], stage, "claimed")
    return dict(row) | values


def fence(conn, claimed, now=None, *, deadline=False):
    now = now_ms(conn) if now is None else now
    row = one(conn, m.runs, claimed["id"])
    slot = one(conn, m.worker_state, 1)
    allowed = (row and row["state"] == claimed["state"] and row["state"] in EXECUTING
               and row["token"] == claimed["token"] == slot["token"]
               and row["owner"] == claimed["owner"] == slot["owner"]
               and row["id"] == slot["active_run_id"]
               and min(row["lease_expires_ms"], slot["lease_expires_ms"]) > now)
    return bool(allowed and (not deadline or row["deadline_ms"] is not None and row["deadline_ms"] > now))


def renew(conn, claimed):
    now = now_ms(conn)
    if not fence(conn, claimed, now):
        return False
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(lease_expires_ms=now + LEASE_MS))
    conn.execute(update(m.worker_state).where(m.worker_state.c.slot == 1).values(
        heartbeat_ms=now, lease_expires_ms=now + LEASE_MS))
    return True


def start_stage(conn, claimed, job_name, seconds):
    now = now_ms(conn)
    if not fence(conn, claimed, now):
        return False
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(
        execution_job_name=job_name, deadline_ms=now + int(seconds * 1000)))
    event(conn, claimed["id"], claimed["state"], "started")
    return True


def attach_snapshot(conn, claimed, snapshot):
    if not fence(conn, claimed, deadline=True):
        return False
    conn.execute(m.snapshots.insert().values(**snapshot))
    terminal = snapshot["all_sources_unavailable"]
    stage = "failed" if terminal else "ranking"
    reason = "all_sources_unavailable" if terminal else None
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(
        state=stage, snapshot_id=snapshot["snapshot_id"], reason=reason, deadline_ms=None))
    event(conn, claimed["id"], stage, reason or "snapshot_indexed", snapshot_id=snapshot["snapshot_id"])
    return True


def finish(conn, claimed, state, *, reason=None, elapsed=None, report=None, metrics=None):
    if state not in TERMINAL or not fence(conn, claimed, deadline=report is not None):
        return False
    if report is not None:
        conn.execute(m.reports.insert().values(**report))
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(
        state=state, report_id=report["id"] if report else None, reason=reason, elapsed_seconds=elapsed))
    event(conn, claimed["id"], state, reason or "report_indexed", **(metrics or {}))
    return True


def execution_stopped(conn, run_id, name):
    rows = m.runs
    conn.execute(update(rows).where(rows.c.id == run_id, rows.c.execution_job_name == name)
                 .values(execution_job_name=None))


def cancel(conn, identity):
    recover(conn)
    row = one(conn, m.runs, identity)
    if row and row["state"] in ACTIVE:
        conn.execute(update(m.runs).where(m.runs.c.id == identity).values(state="cancelled", reason="user_cancelled"))
        event(conn, identity, "cancelled", "user_cancelled")
        conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == identity).values(
            phase="terminal", model_status="cancelled"))
        row = one(conn, m.runs, identity)
    return row
