import json
import time

from fastapi.testclient import TestClient

from gala.api.app import create_app
from gala.artifacts import register
from gala.snapshot import load_snapshot, publish_snapshot
from tests.m1.test_snapshot import sample_data

BASE = "http://127.0.0.1:18080"
HEADERS = {"Origin": BASE, "Idempotency-Key": "once"}
PAYLOAD = {"mode": "online", "environment_id": "glide-demo"}


def test_same_origin_persisted_intake_and_restart(m2):
    cfg, db = m2
    with TestClient(create_app(cfg, db), base_url=BASE) as client:
        assert client.post("/api/v1/incidents", json=PAYLOAD).status_code == 403
        first = client.post("/api/v1/incidents", json=PAYLOAD, headers=HEADERS)
        assert first.status_code == 202
        accepted = first.json()
        assert isinstance(accepted["window"]["as_of_ns"], str)
        assert client.post("/api/v1/incidents", json=PAYLOAD, headers=HEADERS).json() == accepted
        assert client.post("/api/v1/incidents", json=PAYLOAD | {"symptom": "different"},
                           headers=HEADERS).status_code == 409
        assert client.get("/api/v1/health/live", headers={"Host": "example.com"}).status_code == 403
    with TestClient(create_app(cfg, db), base_url=BASE) as client:
        run = client.get("/api/v1/runs/" + accepted["run_id"]).json()
        assert run["state"] == "queued"
        assert run["window"] == accepted["window"]
        assert client.get("/api/v1/runs/" + accepted["run_id"] + "/report").status_code == 409


def test_no_input_echo_and_size_limit(m2):
    cfg, db = m2
    with TestClient(create_app(cfg, db), base_url=BASE) as client:
        hidden = "SECRET-CHECK-321"
        response = client.post("/api/v1/incidents", json=PAYLOAD | {"key": hidden}, headers=HEADERS)
        assert response.status_code == 422 and hidden not in response.text
        assert client.post("/api/v1/incidents", content=b"x" * 65537, headers=HEADERS).status_code == 413
        assert client.get("/api/v1/incidents", headers={"Origin": "http://example.com"}).status_code == 403


def test_registered_evidence_is_bound_to_snapshot(m2, tmp_path):
    cfg, db = m2
    snap = publish_snapshot(sample_data(), tmp_path / "blind")
    data = load_snapshot(snap)
    register(cfg, db, snap)
    with TestClient(create_app(cfg, db), base_url=BASE) as client:
        run = client.post("/api/v1/incidents", headers=HEADERS,
                          json={"mode": "snapshot", "snapshot_id": data["snapshot_id"]}).json()["run_id"]
        endpoint = f"/api/v1/runs/{run}/evidence"
        row = client.get(endpoint + "?modality=logs").json()["items"][0]
        record = client.get(endpoint + "/" + row["evidence_id"]).json()
        assert record["source"]["body"] == "business request failed"
        assert json.loads(client.get(endpoint + "/" + "1" * 64).text)["code"] == "evidence_not_found"


def test_readiness_uses_supervisor_lease_for_busy_worker(m2):
    from sqlalchemy import update
    from gala.storage import models as m, repository as r

    cfg, db = m2
    with db.write() as conn:
        assert r.lease_worker(conn, "active-worker")
        r.status(conn, "worker", "ok")
        conn.execute(update(m.runtime_status).where(m.runtime_status.c.key == "worker").values(
            checked_at_ns=time.time_ns() - 90 * 10**9))
    with TestClient(create_app(cfg, db), base_url=BASE) as client:
        health = client.get("/api/v1/health/ready").json()
        assert health["worker"]["status"] == "ok"
        assert health["status"] == "degraded"
        assert health["sources"]["jaeger"]["reason"] == "not_probed"
