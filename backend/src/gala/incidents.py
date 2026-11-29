"""Shared transaction boundaries for manual and automatic incident intake."""
import hashlib
import re
import time
from uuid import uuid4

from sqlalchemy import func, select

from .app_config import DISK_RESERVE
from .identity import entity_key
from .models import IncidentInput
from .snapshot import canonical_bytes
from .storage import models as m, repository as r
from .time_policy import SECOND, format_ns, parse_ns, resolve_window
import shutil


class Conflict(ValueError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.details = details


class Missing(ValueError):
    pass


def response(row):
    window = row["window_json"]
    return {"schema_version": "glide.api.v1", "incident_id": row["incident_id"], "run_id": row["id"],
            "window": window, "ready_at_ns": str(window["ready_at_ns"]),
            "ready_at": format_ns(int(window["ready_at_ns"]))}


def _new_run(conn, incident_id, request, window, config_hash, *, trigger="initial", parent=None, snapshot=None):
    now = time.time_ns()
    row = dict(id=uuid4().hex, incident_id=incident_id, parent_run_id=parent,
               trigger=trigger, state="queued", input_json=request, window_json=window, config_hash=config_hash,
               snapshot_id=snapshot, ready_at_ms=0 if snapshot else (int(window["ready_at_ns"]) + 999999) // 1000000,
               created_at_ns=now)
    conn.execute(m.runs.insert().values(**row))
    r.event(conn, row["id"], "queued", trigger)
    return response(row)


def _check_entry(config, entry, at_ns):
    if entry is None:
        return None
    wanted = entity_key(entry)
    for entity in config.entities(at_ns):
        if entity_key(entity) == wanted:
            return entity
    raise ValueError("unknown_entry_entity")


def create_online(conn, config, *, incident_time_ns, symptom=None, entry_entity=None,
                  as_of_ns=None, source="manual", created_at_ns=None):
    _space(config)
    now = time.time_ns() if created_at_ns is None else parse_ns(created_at_ns)
    tau = now if incident_time_ns is None else parse_ns(incident_time_ns)
    iid = uuid4().hex
    if symptom is not None and len(symptom) > 2000:
        raise ValueError("invalid_symptom")
    entry = _check_entry(config, entry_entity, tau)
    request = IncidentInput.model_validate(dict(
        incident_id=iid, environment_id=config.environment_id, protocol="online", incident_time_ns=tau,
        created_at_ns=now, symptom=symptom, entry_entity=entry, as_of_ns=as_of_ns)).model_dump()
    window = resolve_window(request, now)
    conn.execute(m.incidents.insert().values(
        id=iid, environment_id=config.environment_id, source=source, incident_time_ns=tau,
        created_at_ns=now, symptom=symptom, entry_entity=entry,
        alert_state="not_applicable" if source == "manual" else "firing"))
    return _new_run(conn, iid, request, window, config.config_hash)


def find_receipt(conn, operation, key, body):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,128}", key):
        raise ValueError("invalid_idempotency_key")
    digest = hashlib.sha256(canonical_bytes(body)).hexdigest()
    table = m.idempotency_keys
    row = conn.execute(select(table).where(
        table.c.operation == operation, table.c.key == key)).mappings().first()
    if row and row["request_hash"] != digest:
        raise Conflict("idempotency_conflict")
    return digest, row["response"] if row else None


def _remember(conn, operation, key, digest, accepted):
    # Persist exactly the JSON representation sent by the HTTP boundary.
    import json
    accepted = json.loads(canonical_bytes(accepted))
    conn.execute(m.idempotency_keys.insert().values(operation=operation, key=key,
                                                  request_hash=digest, response=accepted))
    return accepted


def _space(config):
    if shutil.disk_usage(config.root).free < DISK_RESERVE:
        raise RuntimeError("storage_limit")


def _admit(conn, config, accepted, body, snapshot=None):
    if body.get("diagnosis_mode") == "agent":
        from .agent_runtime import admit_analysis

        admit_analysis(conn, config, run_id=accepted["run_id"], snapshot=snapshot)


def create(config, db, key, body):
    with db.write() as conn:
        digest, original = find_receipt(conn, "create", key, body)
        if original:
            return original
        _space(config)
        snapshot = None
        if body["mode"] == "snapshot":
            snapshot = r.one(conn, m.snapshots, body["snapshot_id"])
            if not snapshot or not snapshot["registered"]:
                raise Missing("snapshot_not_found")
            origin = snapshot["incident"]
            iid = uuid4().hex
            conn.execute(m.incidents.insert().values(
                id=iid, environment_id=origin["environment_id"], source="replay",
                incident_time_ns=int(origin["incident_time_ns"]), created_at_ns=time.time_ns(),
                entry_entity=origin.get("entry_entity"), alert_state="not_applicable"))
            accepted = _new_run(conn, iid, origin, snapshot["window"], config.config_hash,
                                trigger="replay", snapshot=snapshot["snapshot_id"])
        else:
            if body.get("environment_id") != config.environment_id:
                raise Missing("environment_not_found")
            accepted = create_online(conn, config, incident_time_ns=body.get("incident_time_ns"),
                                     symptom=body.get("symptom"), entry_entity=body.get("entry_entity"),
                                     as_of_ns=body.get("as_of_ns"))
        _admit(conn, config, accepted, body, snapshot)
        return _remember(conn, "create", key, digest, accepted)


def _reject_active(conn, incident_id):
    active = conn.execute(select(m.runs.c.id).where(
        m.runs.c.incident_id == incident_id, m.runs.c.state.in_(r.ACTIVE))).scalar()
    if active:
        raise Conflict("active_run", active_run_id=active)


def retry(config, db, key, run_id, body=None, *, analyze=False, mock=False):
    from .artifacts import snapshot_path
    from .snapshot import load_snapshot

    body = body or {}
    operation = ("analyze:" if analyze else "retry:") + run_id
    with db.write() as conn:
        r.recover(conn)
        _, original = find_receipt(conn, operation, key, body)
        if original:
            return original
        previous = r.one(conn, m.runs, run_id)
        if not previous:
            raise Missing("run_not_found")
        if previous["state"] not in r.TERMINAL:
            raise Conflict("run_not_analyzable" if analyze else "run_not_retryable")
        snap = r.one(conn, m.snapshots, previous["snapshot_id"]) if previous["snapshot_id"] else None
        if analyze and (not snap or snap["all_sources_unavailable"]):
            raise Conflict("snapshot_not_available")
    if snap:
        try:
            if load_snapshot(snapshot_path(config, snap))["content_digest"] != snap["content_digest"]:
                raise ValueError("snapshot mismatch")
        except (ValueError, OSError):
            raise Conflict("artifact_corrupt") from None
    with db.write() as conn:
        digest, original = find_receipt(conn, operation, key, body)
        if original:
            return original
        r.recover(conn)
        row = r.one(conn, m.runs, run_id)
        if row["state"] not in r.TERMINAL or row["snapshot_id"] != previous["snapshot_id"]:
            raise Conflict("run_not_retryable")
        _reject_active(conn, row["incident_id"])
        _space(config)
        accepted = _new_run(conn, row["incident_id"], row["input_json"], row["window_json"], row["config_hash"],
                            trigger="analyze" if analyze else "retry", parent=run_id, snapshot=row["snapshot_id"])
        if mock:
            from .agent_runtime import admit_analysis

            admit_analysis(conn, config, run_id=accepted["run_id"], snapshot=snap, mock=True)
        else:
            _admit(conn, config, accepted, {"diagnosis_mode": "agent"} if analyze else body, snap)
        return _remember(conn, operation, key, digest, accepted)


def refresh(config, db, key, incident_id, body):
    operation = "refresh:" + incident_id
    with db.write() as conn:
        digest, original = find_receipt(conn, operation, key, body)
        if original:
            return original
        incident = r.one(conn, m.incidents, incident_id)
        if not incident:
            raise Missing("incident_not_found")
        if incident["source"] == "replay" or incident["environment_id"] != config.environment_id:
            raise Conflict("refresh_not_supported")
        r.recover(conn)
        _reject_active(conn, incident_id)
        rows = m.runs
        previous_max = conn.execute(select(func.max(func.cast(
            func.json_extract(rows.c.window_json, "$.as_of_ns"), m.BigInteger
        ))).where(rows.c.incident_id == incident_id)).scalar_one()
        now = time.time_ns()
        tau = incident["incident_time_ns"]
        request = IncidentInput.model_validate(dict(
            incident_id=incident_id, environment_id=config.environment_id, protocol="online",
            incident_time_ns=tau, created_at_ns=now, entry_entity=incident["entry_entity"],
            symptom=incident["symptom"], as_of_ns=body.get("as_of_ns"))).model_dump()
        window = resolve_window(request, now)
        if window["as_of_ns"] <= previous_max:
            cap = tau + (1800 if body.get("as_of_ns") is not None else 300) * SECOND
            raise Conflict("cutoff_not_advanced", retry_at_ns=str(previous_max + 15 * SECOND + 1)
                           if previous_max < cap else None,
                           allow_historical=previous_max < tau + 1800 * SECOND)
        _space(config)
        accepted = _new_run(conn, incident_id, request, window, config.config_hash, trigger="refresh")
        _admit(conn, config, accepted, body)
        return _remember(conn, operation, key, digest, accepted)
