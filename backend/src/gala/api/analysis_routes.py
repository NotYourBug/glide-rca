"""Local M3 workbench endpoints. Only indexed, verified artifacts are visible."""
import io
import json
import time
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter
from starlette.responses import Response

from .. import artifacts, incidents
from ..storage import agent_models as a, models as m, repository as r
from .routes import Key, Size, _artifact, _maybe_recover, _public
from .schemas import EvidenceId, Feedback, Input, RunId


def router(config, db):
    api = APIRouter(prefix="/api/v1")

    @api.post("/runs/{run_id}/analyze", status_code=202)
    def analyze(run_id: RunId, key: Key, body: Input | None = None):
        return incidents.retry(config, db, key, run_id, analyze=True)

    def target(run_id):
        _maybe_recover(db)
        with db.read() as conn:
            run = r.one(conn, m.runs, run_id)
            if not run:
                raise incidents.Missing("run_not_found")
            row = r.one(conn, a.agent_reports, run_id)
            snapshot = r.one(conn, m.snapshots, run["snapshot_id"]) if run["snapshot_id"] else None
            if not row or not snapshot:
                raise incidents.Conflict("analysis_not_ready", state=run["state"])
        _artifact(lambda: artifacts.snapshot_path(config, snapshot))
        return row

    @api.get("/runs/{run_id}/analysis")
    def analysis(run_id: RunId):
        row = target(run_id)
        return Response(_artifact(lambda: artifacts.read_analysis(config, row)), media_type="application/json")

    @api.get("/runs/{run_id}/analysis/facts/{fact_id}")
    def fact(run_id: RunId, fact_id: EvidenceId):
        row = target(run_id)
        raw = _artifact(lambda: artifacts.read_analysis(config, row, "facts.jsonl"))
        for line in raw.splitlines():
            item = _artifact(lambda line=line: json.loads(line))
            if item["fact_id"] == fact_id:
                return item
        raise incidents.Missing("fact_not_found")

    @api.get("/runs/{run_id}/analysis/export")
    def export(run_id: RunId, format: Literal["json", "markdown", "zip"] = "json"):
        row = target(run_id)
        if format == "zip":
            output = io.BytesIO()
            with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                for filename in artifacts.ANALYSIS_FILES:
                    archive.writestr(filename, _artifact(lambda: artifacts.read_analysis(config, row, filename)))
            content, name, media = output.getvalue(), "analysis.zip", "application/zip"
        else:
            name, media = (("analysis.md", "text/markdown; charset=utf-8") if format == "markdown"
                           else ("analysis.json", "application/json"))
            content = _artifact(lambda: artifacts.read_analysis(config, row, name))
        return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @api.post("/runs/{run_id}/feedback", status_code=201)
    def feedback(run_id: RunId, body: Feedback, key: Key):
        operation = "feedback:" + run_id
        payload = body.model_dump(exclude_none=True)
        with db.write() as conn:
            digest, original = incidents.find_receipt(conn, operation, key, payload)
            if original:
                return original
            if not r.one(conn, m.runs, run_id):
                raise incidents.Missing("run_not_found")
            if not r.one(conn, a.agent_reports, run_id):
                raise incidents.Conflict("analysis_not_ready")
            accepted = payload | {"run_id": run_id, "created_at_ns": str(time.time_ns())}
            conn.execute(a.feedback.insert().values(run_id=run_id, replay_key=key, data=accepted))
            return incidents._remember(conn, operation, key, digest, accepted)

    @api.get("/model-status")
    def model_status():
        from ..llm.budget import status

        return _public(status(db))

    @api.get("/evaluations")
    def evaluations(cursor: str | None = None, page_size: Size = 20):
        from ..evaluation.m3_batch import public_batches

        with db.read() as conn:
            return _public(public_batches(conn, cursor=cursor, page_size=page_size))

    @api.get("/evaluations/{batch_id}")
    def evaluation(batch_id: RunId, cursor: str | None = None, page_size: Size = 20):
        from ..evaluation.m3_batch import public_batch

        with db.read() as conn:
            try:
                result = public_batch(conn, batch_id, cursor=cursor, page_size=page_size)
            except ValueError as exc:
                if str(exc) == "evaluation_batch_not_found":
                    raise incidents.Missing("evaluation_not_found") from None
                raise
        return _public(result)

    return api
