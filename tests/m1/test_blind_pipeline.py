import errno
import hashlib
import io
import json
import os
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from gala.adapters import rcaeval
from gala.adapters.rcaeval import read_case
from gala.evaluation.prepare import prepare_cases
from gala.evaluation.score import calculate_scores, score_reports
from gala.report import diagnose_snapshot

ROOT = Path(__file__).resolve().parents[2]


def parquet(rows):
    handle = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), handle)
    handle.seek(0)
    return handle


def test_rcaeval_units_kind_and_opaque_locators():
    t = 1_700_000_000
    handles = {"metrics": parquet([{"time": t, "worker_cpu": 1.0}]),
               "logs": parquet([{"timestamp": t, "container_name": "worker", "message": "failed"}]),
               "traces": parquet([{"traceID": "a" * 32, "spanID": "b" * 16, "parentSpanID": "", "serviceName": "worker",
                  "startTime": t * 10**6, "startTimeMillis": t * 1000, "duration": 123, "statusCode": 0,
                  "operationName": "Handle"}])}
    window = {"baseline_start_ns": (t - 600) * 10**9, "baseline_end_ns": (t - 120) * 10**9,
              "anomaly_start_ns": t * 10**9, "as_of_ns": (t + 30) * 10**9}
    mapping = {"version": "fixture", "environment_id": "test", "default_namespace": "default",
               "entries": [{"source_name": "worker", "service_name": "worker", "source_kind": kind}
                           for kind in ("service", "container")]}
    result = read_case(handles, window, mapping)
    assert result["spans"][0]["kind"] == "UNKNOWN"
    assert result["spans"][0]["duration_ns"] == 123_000
    assert result["logs"][0]["event_time_ns"] == t * 10**9
    assert result["logs"][0]["source_resolution_ns"] == 10**9
    assert result["logs"][0]["source_payload"]["timestamp"] == t
    assert result["metrics"][0]["unit"] == "unknown"
    assert "worker_cpu" not in result["metrics"][0]["source_locator"].get("file_id", "")


def test_wrong_log_timestamp_unit_is_not_guessed():
    t = 1_700_000_000
    handles = {"metrics": parquet([{"time": t, "worker_cpu": 1.0}]),
               "logs": parquet([{"timestamp": t * 10**9, "container_name": "worker", "message": "failed"}]),
               "traces": parquet([{"traceID": "a" * 32, "spanID": "b" * 16, "parentSpanID": "", "serviceName": "worker",
                  "startTime": t * 10**6, "startTimeMillis": t * 1000, "duration": 123, "statusCode": 0,
                  "operationName": "Handle"}])}
    window = {"baseline_start_ns": (t - 600) * 10**9, "baseline_end_ns": (t - 120) * 10**9,
              "anomaly_start_ns": t * 10**9, "as_of_ns": (t + 30) * 10**9}
    mapping = {"version": "fixture", "environment_id": "test", "entries": []}
    with pytest.raises(ValueError, match="timestamp"):
        read_case(handles, window, mapping)


def test_missing_required_schema_is_rejected():
    handles = {"metrics": parquet([{"not_time": 1}]), "logs": parquet([{"x": 1}]), "traces": parquet([{"x": 1}])}
    with pytest.raises(ValueError, match="schema"):
        read_case(handles, {}, {"environment_id": "test"})


def test_adapter_cannot_open_source_paths(tmp_path):
    raw = tmp_path / "metrics.parquet"
    raw.write_bytes(parquet([{"time": 1_700_000_000, "worker_cpu": 1.0}]).getvalue())
    with pytest.raises(ValueError, match="opened streams"):
        read_case({"metrics": raw, "logs": raw, "traces": raw}, {}, {"environment_id": "test"})


def test_fixed_denominator_uses_list_position_and_missing_cases_zero():
    labels = [{"case_id": str(i), "root_service": "b", "environment_id": "test"} for i in range(6)]

    def ent(service):
        return {"environment_id": "test", "service_namespace": "default", "service_name": service}

    reports = [{"case_id": "0", "methods": {"deterministic_rrf_v1": {"ranking": [
        {"entity": ent("a"), "rank": 1}, {"entity": ent("b"), "rank": 1}]}}}]
    scores = calculate_scores(reports, labels)
    method = scores["methods"]["deterministic_rrf_v1"]
    assert scores["denominator"] == 6
    assert method["ac_at_1"] == 0
    assert method["ac_at_3"] == pytest.approx(1 / 6)
    assert method["mrr"] == pytest.approx(0.5 / 6)

    refused = [{"case_id": "0", "methods": {"deterministic_rrf_v1": {
        "status": "insufficient_evidence", "ranking": [{"entity": ent("b"), "rank": 1}],
    }}}]
    assert calculate_scores(refused, labels)["methods"]["deterministic_rrf_v1"]["mrr"] == 0


def test_trace_quota_skips_the_whole_group_across_phases(monkeypatch):
    t = 1_700_000_000

    def trace(id_, span_id, start):
        return {"traceID": id_ * 32, "spanID": span_id * 16, "parentSpanID": "", "serviceName": "worker",
                "startTime": start * 10**6, "startTimeMillis": start * 1000, "duration": 123,
                "statusCode": 0, "operationName": "Handle"}

    handles = {"metrics": parquet([{"time": t, "worker_cpu": 1.0}]),
               "logs": parquet([{"timestamp": t, "container_name": "worker", "message": "request"}]),
               "traces": parquet([trace("a", "b", t - 300), trace("a", "c", t), trace("a", "d", t + 1),
                                  trace("e", "f", t + 2)])}
    window = {"baseline_start_ns": (t - 600) * 10**9, "baseline_end_ns": (t - 120) * 10**9,
              "anomaly_start_ns": t * 10**9, "as_of_ns": (t + 30) * 10**9}
    mapping = {"version": "fixture", "environment_id": "test",
               "entries": [{"source_name": "worker", "service_name": "worker"}]}
    monkeypatch.setitem(rcaeval.COUNT_LIMITS, "spans", {"baseline": 1, "anomaly": 1})
    result = read_case(handles, window, mapping)
    assert [row["trace_id"] for row in result["spans"]] == ["e" * 32]
    assert sum(row.get("trace_skipped", 0) for row in result["quality"]) == 3


def test_score_fsync_failure_does_not_publish_a_formal_output(tmp_path, monkeypatch):
    reports, labels, output = (tmp_path / name for name in ("reports", "labels", "scores.json"))
    reports.mkdir()
    labels.mkdir()
    (labels / "labels.json").write_text(json.dumps({"schema_version": "glide.labels.v1", "cases": [
        {"case_id": str(i), "root_service": "b", "environment_id": "test"} for i in range(6)
    ]}), encoding="utf-8")

    def fail_fsync(_):
        raise OSError(errno.ENOSPC, "out of space")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", fail_fsync)
        with pytest.raises(OSError, match="out of space"):
            score_reports(reports, labels, output)
    assert not output.exists()
    assert score_reports(reports, labels, output).exists()
    original = output.read_bytes()
    with pytest.raises(FileExistsError):
        score_reports(reports, labels, output)
    assert output.read_bytes() == original


def test_prepare_diagnose_and_score_are_independent(tmp_path):
    catalog = json.loads((ROOT / "benchmarks/m1-catalog.json").read_bytes())
    catalog["mapping"] = str(ROOT / "configs/m1.rcaeval-mapping.json")
    raw = tmp_path / "raw"
    t = 1_700_000_000
    for case in catalog["cases"]:
        path = raw / catalog["revision"] / case["source_case"]
        path.mkdir(parents=True)
        (path / "inject_time.txt").write_bytes(b"0")
    fixture = catalog["cases"][0]
    fixture["root_service"] = "adservice"
    path = raw / catalog["revision"] / fixture["source_case"]
    outputs = {
        "inject_time.txt": str(t).encode(),
        "metrics.parquet": parquet([
            {"time": time, "adservice_cpu": 40.0 if time >= t else float(i % 4)}
            for i, time in enumerate([*range(t - 600, t - 120, 10), t, t + 10, t + 20])
        ]).getvalue(),
        "logs.parquet": parquet([{"timestamp": t, "container_name": "adservice",
                                   "message": "ordinary error"}]).getvalue(),
        "traces.parquet": parquet([{"traceID": "a" * 32, "spanID": "b" * 16, "parentSpanID": "",
                                     "serviceName": "adservice", "startTime": t * 10**6, "startTimeMillis": t * 1000,
                                     "duration": 123, "statusCode": 0, "operationName": "Handle"}]).getvalue(),
    }
    fixture["files"] = {name: {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
                        for name, content in outputs.items()}
    for name, content in outputs.items():
        (path / name).write_bytes(content)
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    blind, labels, reports = (tmp_path / dir_ for dir_ in ("blind", "labels", "reports"))
    result = prepare_cases(catalog_path, raw, blind, labels)
    first, *failed = result["cases"]
    assert first["import_status"] == "ok"
    assert all(row["acquisition_status"] == "error" and row["import_status"] == "not_attempted" for row in failed)
    snapshot = first["snapshot_path"]
    for item in snapshot.rglob("*"):
        if item.is_file():
            assert fixture["source_case"].encode() not in item.read_bytes()
    report = diagnose_snapshot(snapshot, reports / "first")
    score = score_reports(reports, labels, tmp_path / "first-scores.json")
    value = json.loads(score.read_bytes())
    assert value["denominator"] == 6
    assert value["methods"]["deterministic_rrf_v1"]["ac_at_1"] == pytest.approx(1 / 6)
    assert value["methods"]["strix_engineering_v1"]["recall_at_6"] == 0

    private = labels / "labels.json"
    original = json.loads(private.read_bytes())
    original["cases"][0]["root_service"] = "another-service"
    private.write_text(json.dumps(original), encoding="utf-8")
    repeated = diagnose_snapshot(snapshot, reports / "second")
    assert report.read_bytes() == repeated.read_bytes()
    changed = score_reports(reports, labels, tmp_path / "updated-scores.json")
    assert json.loads(changed.read_bytes())["methods"]["deterministic_rrf_v1"]["ac_at_1"] == 0
