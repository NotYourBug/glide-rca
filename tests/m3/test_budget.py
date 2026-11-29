from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import time

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from gala import app_config
from gala.llm import budget, provider
from gala.storage import agent_models as agent, models as core, repository as r
from gala.storage.db import Database, now_ms

SNAPSHOT = "a" * 64
DIGEST = "b" * 64
SOURCE_PROFILE = "c" * 64
PHASE = "investigation"


def setup_db(path, *, limits=None, probe=False, initialize=True):
    config_path = path / "app.local.json"
    profile_path = path / "model.local.json"
    today = datetime.now(timezone.utc).date()
    profile_path.write_text(json.dumps({
        "enabled": True, "experiment_id": "test", "allow_synthetic_probe": probe,
        "sources": [{"kind": "demo", "profile_hash": SOURCE_PROFILE}],
        "price": {"starts_on": str(today - timedelta(days=1)), "expires_on": str(today + timedelta(days=2)),
                  "uncached_input_microusd_per_million": 300000, "cached_input_microusd_per_million": 6000,
                  "output_microusd_per_million": 1200000},
        "budget": dict.fromkeys(["day_microusd", "batch_microusd", "total_microusd"], 1_000_000) | (limits or {}),
    }), encoding="utf-8")
    config_path.write_text(json.dumps({"root": str(path / "runtime"),
                                      "m1_config": str(Path("configs/m1.example.json").absolute()),
                                      "alert_rules": str(Path("configs/m2.alert-rules.json").absolute()),
                                      "model_profile": str(profile_path)}), encoding="utf-8")
    config = app_config.load(config_path)
    db = Database(config)
    if initialize:
        db.initialize()
    return db


def make_run(db, *, phase=PHASE, source=True, probe=False):
    with db.write() as conn:
        now = now_ms(conn)
        conn.execute(core.incidents.insert().values(id="incident", environment_id="glide-demo", source="manual",
                     incident_time_ns=1, created_at_ns=1, alert_state="none"))
        conn.execute(core.snapshots.insert().values(snapshot_id=SNAPSHOT, content_digest=DIGEST,
                     relative_path="snapshots/mock", manifest_sha256="e" * 64, window={}, incident={},
                     validated_at_ns=1, all_sources_unavailable=False, quality_degraded=False, registered=False))
        conn.execute(core.runs.insert().values(id="run", incident_id="incident", trigger="manual", state="queued",
                     input_json={}, window_json={}, config_hash=SOURCE_PROFILE, snapshot_id=SNAPSHOT, report_id="report",
                     ready_at_ms=now, created_at_ns=1))
        conn.execute(core.reports.insert().values(id="report", run_id="run", snapshot_id=SNAPSHOT,
                     relative_path="reports/mock", files={"report.json": {"sha256": "d" * 64}},
                     execution_id="mock", status="provisional", top_candidates=[]))
        conn.execute(agent.agent_runs.insert().values(run_id="run", variant="full", phase=phase,
                     profile_hash=db.config.model.digest, seed=11, baseline_hash="d" * 64, deadline_ms=now + 300000,
                     data={"probe": probe}))
        if source:
            budget.register_source(conn, SNAPSHOT, DIGEST, "synthetic_probe" if probe else "demo",
                                   budget.PROBE_SOURCE_HASH if probe else SOURCE_PROFILE)
        claimed = r.claim(conn, "owner")
        assert r.start_stage(conn, claimed, "job", 300)
    return budget.Binding("run", "owner", claimed["token"], "job", time.monotonic() + 300,
                          SNAPSHOT, DIGEST, "d" * 64)


@pytest.fixture
def ready_db(tmp_path):
    db = setup_db(tmp_path)
    binding = make_run(db)
    budget.set_authorization(db, True)
    return db, binding


def reserve(db, binding, key, phase=PHASE, input_tokens=1000, output_tokens=128):
    return budget.reserve(db, binding, phase, input_tokens, output_tokens, request_key=key)


def test_authority_source_and_registration_are_required(tmp_path):
    db = setup_db(tmp_path)
    binding = make_run(db, source=False)
    with pytest.raises(budget.BudgetError, match="model_not_authorized"):
        reserve(db, binding, "S001")
    budget.set_authorization(db, True)
    with pytest.raises(budget.BudgetError, match="model_source_unverified"):
        reserve(db, binding, "S001")
    with db.write() as conn:
        budget.register_source(conn, SNAPSHOT, DIGEST, "demo", "d" * 64)
    with pytest.raises(budget.BudgetError, match="model_source_not_authorized"):
        reserve(db, binding, "S001")
    with db.write() as conn, pytest.raises(budget.BudgetError, match="model_source_conflict"):
        budget.register_source(conn, SNAPSHOT, DIGEST, "demo", SOURCE_PROFILE)
    assert budget.status(db)["authorized"]
    copied_root = tmp_path / "restored"
    copied = Database(replace(db.config, root=copied_root))
    copied.config.state.mkdir(parents=True)
    shutil.copy2(db.config.db_path, copied.config.db_path)
    assert not budget.status(copied)["authorized"]


def test_atomic_parallel_reservation_and_distinct_single_use_requests(ready_db):
    db, binding = ready_db

    def try_reserve(index):
        try:
            return reserve(db, binding, f"S{index:03}")
        except budget.BudgetError as error:
            return error.code

    with ThreadPoolExecutor(5) as executor:
        result = list(executor.map(try_reserve, range(5)))
    assert result.count("model_concurrency_limit") == 2
    permits = [permit for permit in result if isinstance(permit, budget.Permit)]
    assert len({permit.id for permit in permits}) == 3
    assert 0 < permits[0].begin(PHASE, 1000, 128) - time.monotonic() <= 45
    with pytest.raises(budget.BudgetError, match="model_permit_invalid"):
        permits[0].begin(PHASE, 1000, 128)
    permits[0].settle(provider.Usage(17, 5, 10), None, 10, metadata={"secret": "private", "fingerprint": "fp1"})
    assert reserve(db, binding, "S006")
    with db.read() as conn:
        row = r.one(conn, agent.llm_call_attempts, permits[0].id)
        assert row["charged_microusd"] == 9
        assert row["status"] == "verified"
        assert row["data"]["fingerprint"] == "fp1" and "secret" not in row["data"]


def test_fence_deadline_and_revocation_between_reserve_and_send(ready_db):
    db, binding = ready_db
    for change in ({"job_name": "old"}, {"token": binding.token + 1}, {"owner": "stale"},
                   {"snapshot_id": "f" * 64}, {"baseline_hash": "f" * 64}):
        with pytest.raises(budget.BudgetError, match="model_execution_revoked"):
            reserve(db, replace(binding, **change), "S001")
    with pytest.raises(budget.BudgetError, match="model_source_unverified"):
        reserve(db, replace(binding, snapshot_digest="f" * 64), "S001")
    with pytest.raises(budget.BudgetError, match="model_deadline"):
        reserve(db, replace(binding, deadline_monotonic=time.monotonic() + 99), "S001")
    permit = reserve(db, binding, "S001")
    budget.set_authorization(db, False)
    budget.set_authorization(db, True)
    with pytest.raises(budget.BudgetError, match="model_not_authorized"):
        permit.begin(PHASE, 1000, 128)
    second = reserve(db, binding, "S002")
    with db.write() as conn:
        conn.execute(update(core.worker_state).values(lease_expires_ms=0))
    with pytest.raises(budget.BudgetError, match="model_execution_revoked"):
        second.begin(PHASE, 1000, 128)


def test_dispatch_binds_the_exact_projected_request(ready_db):
    db, binding = ready_db
    selected = provider.Request(PHASE, "Return JSON.", {"entity": "S001"})
    altered = provider.Request(PHASE, "Return JSON.", {"entity": "S002"})
    assert selected.input_estimate == altered.input_estimate
    permit = budget.reserve(db, binding, PHASE, selected.input_estimate, selected.max_output,
                            request_key="S001", request_hash=selected.digest)
    with pytest.raises(budget.BudgetError, match="model_permit_invalid"):
        permit.begin(PHASE, selected.input_estimate, selected.max_output, request_hash=altered.digest)
    permit.begin(PHASE, selected.input_estimate, selected.max_output, request_hash=selected.digest)


@pytest.mark.parametrize("scope", ["day", "batch", "total"])
def test_currency_scope_intersection_and_conservative_unknown(tmp_path, scope):
    db = setup_db(tmp_path, limits={scope + "_microusd": 500})
    binding = make_run(db, phase="remediation")
    budget.set_authorization(db, True)
    permit = reserve(db, binding, "S001", "remediation")
    permit.begin("remediation", 1000, 128)
    permit.settle(None, "provider_timeout", 200, retry_after=0)
    with pytest.raises(budget.BudgetError, match=f"model_{scope}_budget_limit"):
        reserve(db, binding, "S001", "remediation")
    with db.read() as conn:
        summary = budget.run_summary(conn, "run")
        assert summary["charged_microusd"] == 454
        assert (summary["verified"], summary["unknown"]) == (0, 1)


def test_same_key_repair_once_and_overshoot_blocks_new_send(ready_db):
    db, binding = ready_db
    first = reserve(db, binding, "S001")
    first.begin(PHASE, 1000, 128)
    first.settle(provider.Usage(10, 5, None), None, 10)
    with pytest.raises(budget.BudgetError, match="model_retry_limit"):
        reserve(db, binding, "S001")
    first.reject_output()
    second = reserve(db, binding, "S001")
    second.begin(PHASE, 1000, 128)
    second.settle(None, "provider_unavailable", 5)
    with pytest.raises(budget.BudgetError, match="model_retry_limit"):
        reserve(db, binding, "S001")
    third = reserve(db, binding, "S002")
    fourth = reserve(db, binding, "S003")
    third.begin(PHASE, 1000, 128)
    third.settle(provider.Usage(1001, 1, None), None, 50)
    with pytest.raises(budget.BudgetError, match="model_budget_overshoot"):
        fourth.begin(PHASE, 1000, 128)


def test_recover_without_refund_and_late_usage_does_not_change_terminal_state(ready_db):
    db, binding = ready_db
    started, unstarted = (reserve(db, binding, key) for key in ("S001", "S002"))
    started.begin(PHASE, 1000, 128)
    with db.write() as conn:
        r.cancel(conn, "run")
        assert budget.recover_attempts(conn, "run") == 2
    started.settle(provider.Usage(200, 5, None), None, 88)
    unstarted.settle(provider.Usage(200, 5, None), None, 88)
    with db.read() as conn:
        assert r.one(conn, core.runs, "run")["state"] == "cancelled"
        assert r.one(conn, agent.llm_call_attempts, started.id)["charged_microusd"] == 66
        assert r.one(conn, agent.llm_call_attempts, unstarted.id)["charged_microusd"] == 454


def test_case_call_cap_holds_slots_for_synthesis_and_remediation(ready_db):
    db, binding = ready_db
    for index in range(16):
        permit = reserve(db, binding, f"S{index:03}")
        permit.begin(PHASE, 1000, 128)
        permit.settle(provider.Usage(10, 1, None), None, 5)
    with pytest.raises(budget.BudgetError, match="model_run_attempt_limit"):
        reserve(db, binding, "S016")
    for phase in ("synthesis", "remediation"):
        with db.write() as conn:
            conn.execute(update(agent.agent_runs).values(phase=phase))
        permit = reserve(db, binding, phase, phase)
        permit.begin(phase, 1000, 128)
        permit.settle(provider.Usage(10, 1, None), None, 5)
    with pytest.raises(budget.BudgetError, match="model_run_attempt_limit"):
        reserve(db, binding, "another", "remediation")


def test_fixed_synthetic_probe_has_independent_explicit_consent(tmp_path):
    db = setup_db(tmp_path, probe=True)
    request = provider.probe_request()
    binding = make_run(db, phase=request.phase, probe=True)
    budget.set_authorization(db, True)
    with db.read() as conn:
        with pytest.raises(budget.BudgetError, match="model_source_not_authorized"):
            budget.require_authorized(conn, db, snapshot_id=SNAPSHOT)
        budget.require_authorized(conn, db, snapshot_id=SNAPSHOT, probe=True)
    with pytest.raises(budget.BudgetError, match="invalid_model_probe"):
        reserve(db, binding, budget.PROBE_REQUEST_KEY, request.phase)
    permit = budget.reserve(db, binding, request.phase, request.input_estimate, request.max_output,
                            request_key=budget.PROBE_REQUEST_KEY, request_hash=request.digest)
    with pytest.raises(budget.BudgetError, match="model_permit_invalid"):
        permit.begin(request.phase, request.input_estimate, request.max_output, request_hash="d" * 64)
    permit.begin(request.phase, request.input_estimate, request.max_output, request_hash=request.digest)
    permit.settle(provider.Usage(23, 1, None), None, 5, metadata={"response_model": "deepseek-flash"})
    with pytest.raises(budget.BudgetError, match="invalid_model_probe"):
        budget.reserve(db, binding, request.phase, request.input_estimate, request.max_output,
                       request_key=budget.PROBE_REQUEST_KEY, request_hash=request.digest)
    assert budget.status(db)["last_probe"]["response_model"] == "deepseek-flash"


@pytest.mark.parametrize("expected", [None, "flash-release-a"])
def test_batch_detects_release_change_and_keeps_usage(ready_db, expected):
    db, binding = ready_db
    with db.write() as conn:
        conn.execute(agent.evaluation_batches.insert().values(id="batch", data={"expected_release": expected}))
        conn.execute(update(agent.agent_runs).values(batch_id="batch"))
    for index, release in enumerate(("flash-release-a", "flash-release-a", "flash-release-b")):
        permit = reserve(db, binding, f"S{index:03}")
        permit.begin(PHASE, 1000, 128)
        assert permit.settle(provider.Usage(10, 1, None), None, 5,
                             metadata={"response_model": release, "fingerprint": f"fp{index}"}) == (
                                 "model_release_changed" if index == 2 else None)
    with pytest.raises(budget.BudgetError, match="model_release_changed"):
        reserve(db, binding, "S003")
    with db.read() as conn:
        assert budget.run_summary(conn, "run")["verified"] == 3


def test_revision_1_upgrade_is_additive_and_failure_is_rolled_back(tmp_path):
    db = setup_db(tmp_path, initialize=False)
    db.config.state.mkdir(parents=True)
    cfg = Config(str(app_config.PROJECT / "alembic.ini"))
    cfg.set_main_option("script_location", str(app_config.PROJECT / "migrations"))
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0001_m2_runtime")
        conn.execute(core.idempotency_keys.insert().values(operation="legacy", key="old", request_hash="old",
                                                           response={"original": True}))
        conn.exec_driver_sql("CREATE TABLE evaluation_batches (id TEXT PRIMARY KEY)")
        conn.commit()
    with pytest.raises(OperationalError):
        db.initialize()
    with db.write() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0001_m2_runtime"
        assert not conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE name = 'agent_runs'").first()
        conn.exec_driver_sql("DROP TABLE evaluation_batches")
    db.initialize()
    with db.read() as conn:
        assert conn.execute(select(core.idempotency_keys.c.response)).scalar_one() == {"original": True}
        db.check(conn)
