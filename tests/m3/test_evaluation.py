import hashlib
import json
from decimal import Decimal
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select, update

from gala.adapters.rcaeval import REVISION
from gala.alerts.rules import error_observation, latency_observation
from gala.evaluation import alert_replay, m3_batch, m3_prepare, m3_score
from gala.jobs import worker
from gala.snapshot import _digest
from gala.storage import agent_models as a, models as m
from gala.time_policy import SECOND


def _inputs(tmp_path):
    cache = tmp_path / "raw" / REVISION / "m3-eval"
    case = "re2ob_checkoutservice_cpu_2"
    source = cache / case
    source.mkdir(parents=True)
    inject = 1_700_000_000
    (source / "inject_time.txt").write_text(str(inject), encoding="ascii")
    pq.write_table(pa.table({"time": [inject - 600, inject - 120, inject, inject + 15, inject + 100],
                             "checkoutservice_cpu": [1, 1, 10, 10, 1000]}), source / "metrics.parquet")
    pq.write_table(pa.table({"timestamp": [inject], "container_name": ["checkoutservice"],
                             "message": ["synthetic timeout"]}), source / "logs.parquet")
    traces = {name: pa.array([], type=pa.int64()) for name in ("startTime", "startTimeMillis", "duration", "statusCode")}
    traces.update({name: pa.array([], type=pa.string()) for name in ("traceID", "spanID", "parentSpanID",
                                                                   "serviceName", "operationName")})
    pq.write_table(pa.table(traces), source / "traces.parquet")
    catalog = {f"{name}/{file}": {"bytes": 1, "sha256": "0" * 64} for name in m3_prepare.SOURCE_CASES
               for file in m3_prepare.FILES}
    for file in source.iterdir():
        raw = file.read_bytes()
        digest = (hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() if file.suffix == ".txt"
                  else hashlib.sha256(raw).hexdigest())
        catalog[f"{case}/{file.name}"] = {"bytes": len(raw),
                                        "git_blob_sha1" if file.suffix == ".txt" else "sha256": digest}
    return catalog, case


@pytest.fixture
def prepared(runtime, tmp_path, monkeypatch):
    config, db = runtime
    catalog, source = _inputs(tmp_path)
    monkeypatch.setattr(m3_prepare, "_catalog", lambda *args: catalog)
    bind = (config, db, tmp_path / "raw", config.eval_root / "blind", tmp_path / "labels")
    result = m3_prepare.prepare_m3(*bind)
    return result, bind, source


def test_fixed_prepare_and_zero_firing_preserve_denominators(prepared, tmp_path):
    result, bind, source = prepared
    config, db, _, _, labels = bind
    manifest_path = result["manifest"]
    assert result["cases"] == 60
    assert result["known_onset_eligible"] == 1
    assert result["alert_replay_available"] == result["alert_replay_firings"] == 0
    assert source.encode() not in manifest_path.read_bytes()
    assert b"injection_ns" not in manifest_path.read_bytes()
    assert source.encode() in (labels / "labels.json").read_bytes()
    assert m3_prepare.prepare_m3(*bind) == result
    assert m3_prepare.load_protocol()["source_bytes"] == 617_517_331
    plan = m3_batch.evaluate_m3(config, db, manifest_path)
    assert plan["preflight"]["model_slots"] == 360
    assert plan["preflight"]["eligible_model_slots"] == 6
    assert plan["preflight"]["planned_model_reserve_microusd"] == 16_416_000
    assert plan["counts"]["source_unavailable"] == 59 * 7
    assert plan["counts"]["planned"] == 7
    with db.read() as conn:
        assert not conn.execute(select(m.runs)).first()
        assert not conn.execute(select(a.llm_call_attempts)).first()
    seal = m3_batch.seal_batch(config, db, plan["batch_id"], config.eval_root / "batches" / "sealed.json")
    scores = m3_score.score_m3(seal, labels, tmp_path / "scores.json")
    result = json.loads(scores.read_bytes())
    assert result["known_onset"]["end_to_end"]["full.1"]["denominator"] == 60
    assert result["alert_replay"]["coverage"] == {"unavailable": 60}
    assert result["alert_replay"]["trigger_conditional"] is None
    assert result["alert_replay"]["end_to_end"]["end_to_end"]["full.1"]["ac_at_1"] == 0
    with pytest.raises(ValueError, match="sealed_or_model_release_changed"):
        m3_batch.evaluate_m3(config, db, manifest_path, enqueue=True)


def test_replay_uses_tick_coverage_and_first_new_firing():
    start = 1020 * SECOND
    requests = Decimal(100)

    def observations(rule, left, tick):
        assert tick - left == 60 * SECOND
        on = tick // SECOND in {1080, 1110, 1230, 1260}
        if rule.service == "frontend" and rule.metric == "latency":
            return latency_observation(requests, Decimal(1100 if on else 500)), False
        if rule.service == "frontend":
            return error_observation(requests, Decimal(20 if on else 2)), False
        return error_observation(requests, None), False

    result = alert_replay.replay_ticks("a" * 32, start, 1350 * SECOND, observations)
    assert result == alert_replay.replay_ticks("a" * 32, start, 1350 * SECOND, observations)
    assert result["status"] == "available"
    assert result["observation_counts"]["unavailable"] > 0
    assert [event["firing_tick_ns"] // SECOND for event in result["events"]] == [1110, 1110, 1260, 1260]
    assert all(event["window_ready"] for event in result["events"])
    chosen, events = m3_score.associate_firings(result["events"], 1170 * SECOND)
    assert chosen["firing_tick_ns"] == 1260 * SECOND
    assert [event["disposition"] for event in events] == ["false_positive", "false_positive", "associated", "duplicate_firing"]
    without_error_series = alert_replay.replay_ticks("a" * 32, start, 1350 * SECOND,
                                                    lambda *args: (error_observation(requests, None), False))
    assert without_error_series["status"] == "unavailable"
    assert without_error_series["events"] == []
    below_minimum = alert_replay.replay_ticks("a" * 32, start, 1350 * SECOND,
                                              lambda *args: (error_observation(Decimal(10), Decimal(1)), False))
    assert below_minimum["status"] == "available"
    assert below_minimum["events"] == []


def test_replay_matrix_has_independent_repeats_and_slots(prepared):
    result, _, _ = prepared
    protocol = m3_prepare.load_protocol()
    manifest = m3_prepare.read_json(result["manifest"])
    case = manifest["cases"][0]
    replay = alert_replay.replay_ticks(case["case_id"], 1020 * SECOND, 1200 * SECOND,
                                      lambda rule, *_: (error_observation(Decimal(50), Decimal(10 if rule.metric == "error" else 0)), False))
    for event in replay["events"]:
        event.pop("window_ready")
        event["status"] = "source_clock_ended"
    case["alert_replay"] = replay
    m3_batch.validate_manifest(manifest, protocol)
    items = m3_batch.matrix(manifest, protocol, "b" * 32)
    assert len(replay["events"]) == 3
    assert len({item["id"] for item in items}) == (60 + 3) * 7
    for event in replay["events"]:
        rows = [item for item in items if item["data"]["event_id"] == event["event_id"]]
        assert len(rows) == 7
        assert {(row["repetition_id"], row["data"]["seed"]) for row in rows} == {(0, None), (1, 11), (2, 23), (3, 37)}


def test_blocked_unpermitted_slot_can_resume_with_same_identity(prepared):
    result, bind, _ = prepared
    config, db, _, _, _ = bind
    path = result["manifest"]
    paid = m3_batch.evaluate_m3(config, db, path, enqueue=True)
    assert paid["counts"]["blocked_unattempted"] == 6
    assert paid["queued_now"] == 1
    first = m3_batch.evaluate_m3(config, db, path, mock=True, enqueue=True)
    assert first["queued_now"] == 7
    with db.write() as conn:
        slot, paid_slot = conn.execute(select(a.evaluation_items)
                                      .where(a.evaluation_items.c.batch_id == first["batch_id"],
                                             a.evaluation_items.c.run_id.is_not(None),
                                             a.evaluation_items.c.variant == "full")
                                      .order_by(a.evaluation_items.c.repetition_id).limit(2)).mappings().all()
        for entry in (slot, paid_slot):
            conn.execute(update(m.runs).where(m.runs.c.id == entry["run_id"]).values(state="partial"))
            conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == entry["run_id"])
                         .values(model_status="baseline_fallback", phase="terminal", data={"block_reason": "model_key_missing"}))
        conn.execute(a.llm_call_attempts.insert().values(id=uuid4().hex, run_id=paid_slot["run_id"], owner=uuid4().hex,
                     token=1, job_name="synthetic", phase="consolidation", request_key="consolidation", ordinal=1,
                     request_day="2026-11-29", batch_id=first["batch_id"], experiment_id="test", profile_hash="mock",
                     price={}, status="reserved", reserved_at_ms=1, deadline_ms=100, input_reserved=1,
                     output_reserved=1, reserved_microusd=1, charged_microusd=1, overshoot=False, data={}))
    resumed = m3_batch.evaluate_m3(config, db, path, batch_id=first["batch_id"], mock=True, enqueue=True)
    assert resumed["queued_now"] == 1
    with db.read() as conn:
        new = conn.execute(select(a.evaluation_items).where(a.evaluation_items.c.id == slot["id"])).mappings().one()
        assert new["run_id"] != slot["run_id"]
        assert new["data"]["prior_runs"] == [slot["run_id"]]
        unchanged = conn.execute(select(a.evaluation_items).where(a.evaluation_items.c.id == paid_slot["id"]))
        assert unchanged.mappings().one()["run_id"] == paid_slot["run_id"]
        assert len(m3_batch.public_batches(conn)["batches"]) == 2
        assert conn.execute(select(a.llm_call_attempts)).mappings().one()["status"] == "reserved"


def test_unrun_demo_preserves_fourteen_windows(runtime, tmp_path):
    config, db = runtime
    selection = {"schema_version": m3_prepare.DEMO_SELECTION_SCHEMA, "environment_id": config.environment_id,
                 "started_at_ns": 1020 * SECOND, "ended_at_ns": 2600 * SECOND,
                 "windows": [{"fault_type": fault, "run_id": None, "injection_ns": None, "warmup_start_ns": None,
                              "restored_ns": None} for fault in
                             [*(list(m3_prepare.DEMO_FAULTS) * 3), *(["healthy"] * 5)]]}
    raw = m3_prepare.publish_json(tmp_path / "selection.json", selection)
    labels = tmp_path / "labels"
    prepared = m3_prepare.prepare_demo_m3(config, db, raw, config.eval_root / "blind" / "demo", labels)
    live_manifest = m3_prepare.read_json(prepared["manifest"])
    observation = {"status": "ok", "snapshot_id": str(uuid4()), "content_digest": "a" * 64}
    live_manifest["cases"][0]["observation"] = observation
    assert m3_batch.validate_manifest(live_manifest, m3_prepare.load_protocol()) == live_manifest
    observation["snapshot_id"] = "bad/path"
    with pytest.raises(ValueError, match="invalid_blind_snapshot_descriptor"):
        m3_batch.validate_manifest(live_manifest, m3_prepare.load_protocol())
    plan = m3_batch.evaluate_m3(config, db, prepared["manifest"])
    assert prepared["demo_main_eligible"] == 0
    assert plan["preflight"]["model_slots"] == 84
    assert plan["preflight"]["planned_model_reserve_microusd"] == 3_830_400
    assert plan["counts"]["source_unavailable"] == 14 * 7
    sealed = m3_batch.seal_batch(config, db, plan["batch_id"], config.eval_root / "batches" / "sealed.json")
    score = m3_score.score_m3(sealed, labels, tmp_path / "score.json")
    assert json.loads(score.read_bytes())["demo_healthy"]["full.1"]["denominator"] == 5


def test_scoring_uses_ranking_position_and_excludes_fallback_from_model_accuracy(prepared):
    result, bind, _ = prepared
    config, db, _, _, labels = bind
    plan = m3_batch.evaluate_m3(config, db, result["manifest"], mock=True)
    path = m3_batch.seal_batch(config, db, plan["batch_id"], config.eval_root / "batches" / "sealed.json")
    sealed = m3_prepare.read_json(path)
    truth = m3_prepare.read_json(labels / "labels.json")
    valid = next(row for row in truth["cases"] if row["injection_ns"] is not None)
    entity = {"environment_id": "re2-ob", "service_namespace": "default", "service_name": valid["root_service"]}
    correct = {"status": "provisional", "ranking": [{"entity": entity}]}
    for item in sealed["items"]:
        if item["case_id"] != valid["case_id"] or item["repetition_id"] > 1:
            continue
        if item["variant"] == "baseline":
            item.update(status="executed_baseline", baseline={m3_score.FUSION: correct})
        elif item["variant"] == "full":
            item.update(status="executed_fallback", analysis=correct | {"model_status": "baseline_fallback"})
        else:
            item.update(status="executed_agent", analysis=correct | {"model_status": "success"})
    metrics = m3_score.calculate_m3_scores(sealed, truth)["known_onset"]
    assert metrics["end_to_end"]["full.1"]["ac_at_1"] == 1 / 60
    assert metrics["end_to_end"]["full.1"]["fallbacks"] == 1
    assert metrics["legal_model_only"]["full.1"]["ac_at_1"] == 0
    assert metrics["legal_model_only"]["no_graph.1"]["ac_at_1"] == 1 / 60
    assert sealed["manifest_hash"] == _digest(sealed["manifest"])


def test_worker_results_seal_with_shared_baseline(prepared):
    result, bind, _ = prepared
    config, db, _, _, labels = bind
    plan = m3_batch.evaluate_m3(config, db, result["manifest"], mock=True, enqueue=True, max_slots=2)
    assert plan["queued_now"] == 2
    owner = uuid4().hex
    assert worker.step(config, db, owner)
    assert worker.step(config, db, owner)
    observed = m3_batch.batch_summary(config, db, plan["batch_id"])
    assert observed["counts"]["executed_baseline"] == 1
    assert observed["counts"]["legal_empty"] == 1
    with db.read() as conn:
        reports = conn.execute(select(m.reports)).mappings().all()
        assert len(reports) == 2
        assert reports[0]["execution_id"] == reports[1]["execution_id"]
        assert reports[0]["relative_path"] == reports[1]["relative_path"]
    path = m3_batch.seal_batch(config, db, plan["batch_id"], config.eval_root / "batches" / "worker.json")
    sealed = m3_prepare.read_json(path)
    score = m3_score.calculate_m3_scores(sealed, m3_prepare.read_json(labels / "labels.json"))
    assert score["known_onset"]["end_to_end"]["full.1"]["abstentions"] == 1
