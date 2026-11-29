from io import BytesIO
import os
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from gala.api.app import create_app
from gala.incidents import retry
from gala.jobs.worker import step
from gala.storage import agent_models as a, models as m, repository as r

ORIGIN = "http://127.0.0.1:18080"


def test_default_mode_and_explicit_disabled_agent_mutations(runtime):
    config, db = runtime
    client = TestClient(create_app(config, db), base_url=ORIGIN)
    headers = {"Origin": ORIGIN, "Idempotency-Key": "create"}
    payload = {"mode": "online", "environment_id": config.environment_id}
    assert client.get("/api/v1/model-status").json()["authorized"] is False
    rejected = client.post("/api/v1/incidents", json=payload | {"diagnosis_mode": "agent"}, headers=headers)
    assert rejected.status_code == 409
    assert "model_disabled" in rejected.text
    accepted = client.post("/api/v1/incidents", json=payload, headers=headers)
    assert accepted.status_code == 202
    run_id = accepted.json()["run_id"]
    with db.read() as conn:
        assert not r.one(conn, a.agent_runs, run_id)
        assert r.one(conn, m.runs, run_id)["state"] == "queued"
    path = f"/api/v1/runs/{run_id}"
    assert client.post(f"{path}/analyze", headers=headers).status_code == 409
    assert client.post(f"{path}/analyze", headers=headers, json={"path": "anything"}).status_code == 422
    assert client.post(f"{path}/analyze", headers=headers | {"Origin": "http://example.org"}).status_code == 403
    assert client.get(f"{path}/analysis").status_code == 409


@pytest.mark.skipif(os.name != "nt", reason="Windows Job integration")
def test_analysis_feedback_and_zip_through_api(runtime, baseline_run):
    config, db = runtime
    owner = uuid4().hex
    assert step(config, db, owner)
    first = baseline_run["run_id"]
    run_id = retry(config, db, "mock", first, {"mock": True}, analyze=True, mock=True)["run_id"]
    assert step(config, db, owner)
    client = TestClient(create_app(config, db), base_url=ORIGIN)
    path = f"/api/v1/runs/{run_id}"
    status = client.get(path).json()
    assert status["model_status"] == "no_candidates"
    assert status["model_usage"]["attempts"] == 0
    analysis = client.get(f"{path}/analysis").json()
    assert analysis["mock"] is True
    assert analysis["parent_run_id"] == first
    assert client.get(f"{path}/report").content == client.get(f"/api/v1/runs/{first}/report").content
    assert client.get(f"{path}/analysis/facts/{'a' * 64}").status_code == 404
    export = client.get(f"{path}/analysis/export?format=zip")
    assert export.status_code == 200
    with ZipFile(BytesIO(export.content)) as zipped:
        assert set(zipped.namelist()) == {"analysis.json", "analysis.md", "facts.jsonl", "manifest.json"}
    headers = {"Origin": ORIGIN, "Idempotency-Key": "evaluation-feedback"}
    payload = {"status": "insufficient", "note": "no eligible seed"}
    recorded = client.post(f"{path}/feedback", headers=headers, json=payload)
    assert recorded.status_code == 201
    assert client.post(f"{path}/feedback", headers=headers, json=payload).json() == recorded.json()
    assert client.post(f"{path}/feedback", headers=headers, json={"status": "correct"}).status_code == 409
