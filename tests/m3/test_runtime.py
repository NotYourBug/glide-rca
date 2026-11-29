import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

from gala import artifacts
from gala.incidents import retry
from gala.jobs import worker
from gala.jobs.executor import ExecutionError
from gala.storage import agent_models as a, models as m, repository as r

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job integration")


def test_named_agent_job_reuses_and_preserves_baseline(runtime, baseline_run, monkeypatch):
    config, db = runtime
    owner = uuid4().hex
    assert worker.step(config, db, owner)
    first = baseline_run["run_id"]
    accepted = retry(config, db, "mock-1", first, {"mock": True}, analyze=True, mock=True)
    assert accepted["window"] == baseline_run["window"]
    assert worker.step(config, db, owner)
    run_id = accepted["run_id"]
    with db.read() as conn:
        row = r.one(conn, m.runs, run_id)
        original_run = r.one(conn, m.runs, first)
        report = r.one(conn, m.reports, row["report_id"])
        original = r.one(conn, m.reports, original_run["report_id"])
        analysis = r.one(conn, a.agent_reports, run_id)
        events = conn.execute(select(m.run_events).where(m.run_events.c.run_id == run_id)).mappings().all()
        worked = conn.execute(select(a.llm_call_attempts)).all()
    assert row["state"] == "completed", row
    assert analysis["model_status"] == "no_candidates"
    assert report["id"] != original["id"]
    assert report["relative_path"] == original["relative_path"]
    assert report["files"] == original["files"]
    assert report["execution_id"] == original["execution_id"]
    assert any(event["details"].get("reused") for event in events)
    assert not worked
    assert b'"mock":true' in artifacts.read_analysis(config, analysis)

    execute = worker.execute

    def simulate_expired_job(path, *args):
        if path.name == "agent.json":
            raise ExecutionError("deadline_exceeded")
        return execute(path, *args)

    monkeypatch.setattr(worker, "execute", simulate_expired_job)
    timed_out = retry(config, db, "mock-2", first, {"mock": True}, analyze=True, mock=True)["run_id"]
    assert worker.step(config, db, owner)
    with db.read() as conn:
        row = r.one(conn, m.runs, timed_out)
        assert row["state"] == "partial"
        assert row["reason"] == "deadline_exceeded"
        assert row["report_id"]
        assert not r.one(conn, a.agent_reports, timed_out)


def test_cancelled_agent_rejects_late_publication(runtime, baseline_run, monkeypatch):
    config, db = runtime
    owner = uuid4().hex
    assert worker.step(config, db, owner)
    run_id = retry(config, db, "mock-cancel", baseline_run["run_id"], {"mock": True},
                   analyze=True, mock=True)["run_id"]
    execute = worker.execute

    def cancel_before_index(path, *args):
        outcome = execute(path, *args)
        if path.name == "agent.json":
            with db.write() as conn:
                r.cancel(conn, run_id)
        return outcome

    monkeypatch.setattr(worker, "execute", cancel_before_index)
    started = time.monotonic()
    assert worker.step(config, db, owner)
    assert time.monotonic() - started < 300
    with db.read() as conn:
        assert r.one(conn, m.runs, run_id)["state"] == "cancelled"
        assert r.one(conn, m.runs, run_id)["report_id"]
        assert r.one(conn, a.agent_runs, run_id)["model_status"] == "cancelled"
        assert not r.one(conn, a.agent_reports, run_id)
