"""Workbench routes. Transactions never contain network or artifact reads."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query
import httpx
from sqlalchemy import and_, or_, select
from starlette.responses import Response

from .. import artifacts, incidents
from ..snapshot import canonical_bytes
from ..storage import agent_models as a, models as m, repository as r
from ..storage.db import now_ms
from ..time_policy import format_ns
from .schemas import Create, EvidenceId, Refresh, Retry, RunId

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]
Size = Annotated[int, Query(ge=1, le=100)]


def _present_run(conn, row):
    from ..agent_runtime import usage_summary

    report = r.one(conn, m.reports, row["report_id"]) if row["report_id"] else None
    snapshot = r.one(conn, m.snapshots, row["snapshot_id"]) if row["snapshot_id"] else None
    timestamp = int(row["window_json"]["ready_at_ns"])
    result = {**{k: row[k] for k in ("id", "incident_id", "state", "trigger", "parent_run_id", "reason",
                                   "elapsed_seconds", "snapshot_id")},
            "window": row["window_json"], "ready_at_ns": str(timestamp), "ready_at": format_ns(timestamp),
            "stop_pending": row["state"] in ("cancelled", "interrupted") and row["execution_job_name"] is not None,
            "report_status": report["status"] if report else None,
            "quality": {k: snapshot[k] for k in ("quality_degraded", "all_sources_unavailable")}
            if snapshot else None, "top_candidates": report["top_candidates"] if report else []}
    agent = r.one(conn, a.agent_runs, row["id"])
    if agent:
        result.update(diagnosis_mode="agent", phase=agent["phase"], model_status=agent["model_status"],
                      model_usage=usage_summary(conn, row["id"]), mock=agent["data"].get("mock", False))
    return result


def _present_incident(row):
    return {**row, "incident_time": format_ns(row["incident_time_ns"])}


def _public(value):
    return json.loads(canonical_bytes(value))


def _unknown(error_code):
    raise incidents.Missing(error_code)


def _probe_sources(config, db):
    paths = {"prometheus": "/-/ready", "opensearch": "/_cluster/health?local=true", "jaeger": "/services"}
    with db.read() as conn:
        recent = {row["key"] for row in conn.execute(select(m.runtime_status).where(
            m.runtime_status.c.checked_at_ns > time.time_ns() - 30 * 10**9)).mappings()}
    due = [(name, config.m1["endpoints"][name] + path) for name, path in paths.items()
           if "source:" + name not in recent]
    if not due:
        return

    def probe(pair):
        name, url = pair
        try:
            with httpx.stream("GET", url, trust_env=False, follow_redirects=False, timeout=2) as reply:
                code = reply.status_code
            return name, "ok" if code == 200 else "unavailable", None if code == 200 else f"http_{code}"
        except httpx.HTTPError:
            return name, "unavailable", "transport"

    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(probe, due))
    with db.write() as conn:
        for name, status, reason in results:
            r.status(conn, "source:" + name, status, reason)


def _maybe_recover(db):
    q = select(m.runs.c.id).where(m.runs.c.state.in_(r.EXECUTING))
    with db.read() as conn:
        expired = conn.execute(q.where(m.runs.c.lease_expires_ms <= now_ms(conn)).limit(1)).first()
    if expired:
        with db.write() as conn:
            r.recover(conn)


def _artifact(operation):
    try:
        return operation()
    except ValueError as exc:
        if str(exc) == "invalid_cursor":
            raise
        raise incidents.Conflict("artifact_corrupt") from None
    except (OSError, KeyError, TypeError, IndexError):
        raise incidents.Conflict("artifact_corrupt") from None


def router(config, db):
    api = APIRouter(prefix="/api/v1")

    @api.get("/health/live")
    def live():
        return {"status": "ok"}

    @api.get("/health/ready")
    def ready():
        with db.read() as conn:
            db.check(conn)
            rows = {row["key"]: dict(row) for row in conn.execute(select(m.runtime_status)).mappings()
                    if row["key"] in ("worker", "poller") or row["key"].startswith("source:")}
            lease = r.one(conn, m.worker_state, 1)
            current_ms = now_ms(conn)
        now = time.time_ns()
        worker = rows.get("worker", {"status": "stopped"})
        if lease["owner"]:
            worker["checked_at_ns"] = lease["heartbeat_ms"] * 10**6
            if lease["lease_expires_ms"] <= current_ms:
                worker.update(status="stale", reason="lease_expired")
        else:
            worker.update(status="stopped")
        poller = rows.get("poller", {"status": "stopped"})
        if "checked_at_ns" in poller and now - poller["checked_at_ns"] > 65 * 10**9:
            poller.update(status="stale", reason="probe_stale")
        web = (config.frontend / "index.html").is_file()
        sources = {}
        for key in ("prometheus", "opensearch", "jaeger"):
            source = rows.get("source:" + key, {"status": "unavailable", "reason": "not_probed"})
            if "checked_at_ns" in source and now - source["checked_at_ns"] > 65 * 10**9:
                source.update(status="stale", reason="probe_stale")
            sources[key] = source
        healthy = worker["status"] == poller["status"] == "ok" and web and all(
            row["status"] == "ok" for row in sources.values())
        return _public({"status": "ok" if healthy else "degraded",
                        "database": "ok", "frontend": "ok" if web else "unbuilt",
                        "config_hash": config.config_hash, "sources": sources,
                        "worker": worker, "poller": poller})

    @api.get("/environments")
    def environments():
        return {"items": [{"id": config.environment_id, "services": config.entities(time.time_ns())}]}

    @api.get("/environments/{environment_id}/capabilities")
    def capabilities(environment_id: str):
        if environment_id != config.environment_id:
            _unknown("environment_not_found")
        _probe_sources(config, db)
        with db.read() as conn:
            rows = [dict(row) for row in conn.execute(select(m.runtime_status)).mappings()]
        now = time.time_ns()
        for row in rows:
            if now - row["checked_at_ns"] > 65 * 10**9:
                row.update(status="stale", reason="probe_stale")
        for source in ("prometheus", "opensearch", "jaeger"):
            if not any(row["key"] == "source:" + source for row in rows):
                rows.append({"key": "source:" + source, "status": "unavailable",
                             "reason": "not_probed", "checked_at_ns": None, "data": {}})
        return _public({"items": rows, "m1_red_cadence_seconds": 60,
                        "alert_profile_hash": config.profile_digest})

    @api.get("/snapshots")
    def snapshots(cursor: str | None = None, page_size: Size = 20):
        table = m.snapshots
        query = select(table).where(table.c.registered.is_(True))
        if cursor:
            values = artifacts.decode_cursor(cursor)
            if len(values) != 2 or values[0] != "snapshots" or not isinstance(values[1], str):
                raise ValueError("invalid_cursor")
            query = query.where(table.c.snapshot_id > values[1])
        with db.read() as conn:
            rows = conn.execute(query.order_by(table.c.snapshot_id).limit(page_size + 1)).mappings().all()
        return _public({"items": [{"snapshot_id": row["snapshot_id"], "protocol": row["incident"]["protocol"],
                                   "window": row["window"], "environment_id": row["incident"]["environment_id"]}
                                  for row in rows[:page_size]],
                        "next_cursor": artifacts.encode_cursor(["snapshots", rows[page_size - 1]["snapshot_id"]])
                        if len(rows) > page_size else None})

    @api.post("/incidents", status_code=202)
    def create(payload: Create, key: Key):
        result = incidents.create(config, db, key, payload.model_dump(exclude_none=True))
        return result

    @api.get("/incidents")
    def list_incidents(cursor: str | None = None, page_size: Size = 20, environment_id: str | None = None,
                       source: str | None = None, alert_state: str | None = None):
        _maybe_recover(db)
        table = m.incidents
        filters = [environment_id, source, alert_state]
        query = select(table)
        for name, value in zip(("environment_id", "source", "alert_state"), filters):
            if value is not None:
                query = query.where(table.c[name] == value)
        if cursor:
            values = artifacts.decode_cursor(cursor)
            if (len(values) != 5 or values[:3] != filters or type(values[3]) is not int
                    or not 0 <= values[3] < 2**63 or not isinstance(values[4], str)):
                raise ValueError("invalid_cursor")
            stamp, identity = values[-2:]
            query = query.where(or_(table.c.created_at_ns < stamp,
                                    and_(table.c.created_at_ns == stamp, table.c.id < identity)))
        with db.read() as conn:
            rows = conn.execute(query.order_by(table.c.created_at_ns.desc(), table.c.id.desc())
                                .limit(page_size + 1)).mappings().all()
            result = []
            for row in rows[:page_size]:
                runs = m.runs
                latest = conn.execute(select(runs).where(runs.c.incident_id == row["id"])
                                      .order_by(runs.c.created_at_ns.desc(), runs.c.id.desc()).limit(1)).mappings().first()
                result.append(_present_incident(row) | {"latest_run": _present_run(conn, latest) if latest else None})
        last = rows[page_size - 1] if len(rows) > page_size else None
        return _public({"items": result, "next_cursor": artifacts.encode_cursor(
            [*filters, last["created_at_ns"], last["id"]]) if last else None})

    @api.get("/incidents/{incident_id}")
    def detail(incident_id: RunId):
        _maybe_recover(db)
        with db.read() as conn:
            row = r.one(conn, m.incidents, incident_id)
            if not row:
                _unknown("incident_not_found")
            rows = conn.execute(select(m.runs).where(m.runs.c.incident_id == incident_id).order_by(
                m.runs.c.created_at_ns.desc(), m.runs.c.id.desc())).mappings().all()
            return _public(_present_incident(row) | {"runs": [_present_run(conn, x) for x in rows]})

    @api.get("/runs/{run_id}")
    def run(run_id: RunId):
        _maybe_recover(db)
        with db.read() as conn:
            row = r.one(conn, m.runs, run_id)
            if not row:
                _unknown("run_not_found")
            result = _present_run(conn, row)
        return _public(result)

    @api.get("/runs/{run_id}/events")
    def events(run_id: RunId, after: Annotated[int, Query(ge=0, lt=2**63)] = 0):
        _maybe_recover(db)
        with db.read() as conn:
            if not r.one(conn, m.runs, run_id):
                _unknown("run_not_found")
            table = m.run_events
            rows = [dict(row) for row in conn.execute(select(table).where(
                table.c.run_id == run_id, table.c.sequence > after).order_by(table.c.sequence).limit(200)).mappings()]
        return _public({"items": rows, "next_after": rows[-1]["sequence"] if rows else after})

    @api.post("/runs/{run_id}/cancel")
    def cancel(run_id: RunId):
        with db.write() as conn:
            row = r.cancel(conn, run_id)
            if not row:
                _unknown("run_not_found")
            return _public(_present_run(conn, row))

    @api.post("/runs/{run_id}/retry", status_code=202)
    def retry(run_id: RunId, key: Key, payload: Retry | None = None):
        return incidents.retry(config, db, key, run_id, payload.model_dump(exclude_none=True) if payload else {})

    @api.post("/incidents/{incident_id}/refresh", status_code=202)
    def refresh(incident_id: RunId, key: Key, payload: Refresh | None = None):
        return incidents.refresh(config, db, key, incident_id, payload.model_dump(exclude_none=True) if payload else {})

    def target(run_id, table, key):
        _maybe_recover(db)
        with db.read() as conn:
            run = r.one(conn, m.runs, run_id)
            if not run:
                _unknown("run_not_found")
            row = r.one(conn, table, run[key]) if run[key] else None
            if not row:
                raise incidents.Conflict("not_ready", state=run["state"])
            return row

    def file_response(run_id, filename, download=False):
        row = target(run_id, m.reports, "report_id")
        # A report must remain bound to the same registered manifest.
        snapshot = target(run_id, m.snapshots, "snapshot_id")
        _artifact(lambda: artifacts.snapshot_path(config, snapshot))
        content = _artifact(lambda: artifacts.read_report(config, row, filename))
        mime = "text/markdown; charset=utf-8" if filename.endswith(".md") else "application/json"
        headers = {"Content-Disposition": f'attachment; filename="{filename}"'} if download else {}
        return Response(content, media_type=mime, headers=headers)

    @api.get("/runs/{run_id}/report")
    def report(run_id: RunId):
        return file_response(run_id, "report.json")

    @api.get("/runs/{run_id}/graph")
    def graph(run_id: RunId, download: bool = False):
        return file_response(run_id, "graph.json", download)

    @api.get("/runs/{run_id}/export")
    def export(run_id: RunId, format: Literal["json", "markdown"] = "json"):
        return file_response(run_id, "report.md" if format == "markdown" else "report.json", True)

    @api.get("/runs/{run_id}/evidence")
    def evidence(run_id: RunId, entity_key: Annotated[str | None, Query(max_length=512)] = None,
                 modality: Literal["metrics", "logs", "traces"] | None = None, cursor: str | None = None,
                 page_size: Annotated[int, Query(ge=1, le=200)] = 50):
        snapshot = target(run_id, m.snapshots, "snapshot_id")
        return _artifact(lambda: artifacts.list_evidence(
            config, snapshot, entity=entity_key, modality=modality, cursor=cursor, limit=page_size))

    @api.get("/runs/{run_id}/evidence/{evidence_id}")
    def evidence_item(run_id: RunId, evidence_id: EvidenceId):
        snapshot = target(run_id, m.snapshots, "snapshot_id")
        item = _artifact(lambda: artifacts.get_evidence(config, snapshot, evidence_id))
        if not item:
            _unknown("evidence_not_found")
        return item

    @api.post("/webhooks/alertmanager")
    def webhook(payload: dict):
        from ..alerts.webhook import ingest
        return ingest(config, db, payload)

    return api
