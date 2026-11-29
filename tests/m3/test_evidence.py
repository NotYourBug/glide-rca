from copy import deepcopy
from hashlib import sha256

from gala.agent.evidence import build_evidence
from gala.ranking import fuse, rank_metrics, rank_traces
from gala.snapshot import _attach_evidence
from gala.topology import build_graph

SECOND = 1_000_000_000
TAU = 1_750_000_000 * SECOND


def entity(name):
    return {"environment_id": "opaque-fixture", "service_namespace": "test", "service_name": name}


def span(name, trace, span_id, offset, *, kind="SERVER", parent=None, **extra):
    return {
        "entity": entity(name), "trace_id": f"{trace:032x}", "span_id": f"{span_id:016x}",
        "parent_span_id": f"{parent:016x}" if parent else None, "kind": kind,
        "start_time_ns": TAU + offset, "end_time_ns": TAU + offset + SECOND // 2,
        "source_resolution_ns": 1_000, "status_code": 2, "status_encoding": "otlp",
        "attributes": {}, "links": [], "trace_complete": True, "instrumentation_verified": True,
        "population_complete": True, "evidence_only": False,
    } | extra


def snapshot(*, spans=None, unit="percent", anomalous=True):
    series = {
        "series_id": "private-series-id", "entity": entity("first-private"), "name": "container_cpu_time",
        "semantic_type": "cpu", "unit": unit, "source_unit": "ns" if unit != "unknown" else "unknown",
        "conversion_version": "glide.prometheus.v1", "source_query": "cpu_percent", "native_cadence_ns": 10 * SECOND,
        "labels": {"instance": "private-instance"}, "lookback_ns": 0,
        "points": [
            {"timestamp_ns": TAU + time * SECOND, "value": float(
                (time // 10) % 4 if time < 0 or not anomalous else 19),
             "source_timestamps": [TAU + time * SECOND], "request_count": None}
            for time in [*range(-600, -120, 10), 0, 10, 20, 30]
        ],
    }
    default_spans = [
        span("first-private", 1, 1, 2 * SECOND, kind="CLIENT", status_code=0),
        span("second-private", 1, 2, 2 * SECOND + 10, parent=1),
        span("second-private", 2, 3, 4 * SECOND, kind="CLIENT", status_code=0),
        span("third-private", 2, 4, 4 * SECOND + 10, parent=3),
    ]
    data = {
        "snapshot_id": "a" * 32, "content_digest": "b" * 64,
        "incident": {"protocol": "online", "symptom": "private-symptom"},
        "window": {"incident_time_ns": TAU, "baseline_start_ns": TAU - 600 * SECOND,
                   "baseline_end_ns": TAU - 120 * SECOND, "anomaly_start_ns": TAU,
                   "as_of_ns": TAU + 40 * SECOND},
        "entities": [entity(name) for name in ("first-private", "second-private", "third-private")],
        "quality": [], "metrics": [series], "spans": default_spans if spans is None else spans,
        "logs": [{"entity": entity("first-private"), "event_time_ns": TAU + 2 * SECOND,
                  "severity": "ERROR", "attributes": {}, "body": "PRIVATE-RAW-LOG"}],
    }
    _attach_evidence(data)
    graph = build_graph(data)
    metrics, traces = rank_metrics(data), rank_traces(data, graph)
    baseline = {"snapshot_id": data["snapshot_id"], "content_digest": data["content_digest"],
                "window": data["window"], "methods": {result["method"]: result
                for result in (metrics, traces, fuse(metrics, traces))}}
    return data, baseline, graph


def test_same_snapshot_parent_closure_and_strong_signal_independence():
    spans = [span("first-private", 1 + bucket * 20 + sample, 1, (bucket * 10 + 1) * SECOND)
             for bucket in range(3) for sample in range(20)]
    data, baseline, graph = snapshot(spans=spans)
    evidence = build_evidence(data, baseline, graph)
    facts = evidence.entity_facts("S001")
    local = {fact["kind"]: fact for fact in facts}
    assert {"metric_anomaly", "server_anomaly", "observed_server_error"} <= set(local)
    assert local["metric_anomaly"]["values"]["lineage"] == "resource"
    assert local["server_anomaly"]["values"]["lineage"] == "span"
    registered = {ref["evidence_id"]: ref for ref in data["evidence"]}
    for kind in ("metric_anomaly", "server_anomaly", "observed_server_error"):
        fact = local[kind]
        assert len(fact["fact_id"]) == sha256().digest_size * 2
        assert fact["parent_ids"]
        assert all(registered[parent]["start_time_ns"] >= TAU for parent in fact["parent_ids"])
        assert all(registered[parent]["entity"] == entity("first-private") for parent in fact["parent_ids"])
    changed = deepcopy(data)
    changed["snapshot_id"] = "c" * 32
    changed_baseline = dict(baseline, snapshot_id=changed["snapshot_id"])
    assert not build_evidence(changed, changed_baseline, graph).entity_facts("S001")


def test_unknown_resource_unit_and_conflicting_server_error_are_not_strong():
    spans = [span("first-private", 1, 1, SECOND, attributes={"http.response.status_code": 200})]
    evidence = build_evidence(*snapshot(spans=spans, unit="unknown"))
    local = {fact["kind"]: fact for fact in evidence.entity_facts("S001")}
    assert local["metric_anomaly"]["values"]["lineage"] == "unknown"
    assert "observed_server_error" not in local
    assert "server_anomaly" not in local


def test_edge_uses_registered_span_parents_not_unrelated_local_measurements():
    data, baseline, graph = snapshot()
    graph["edges"][0]["evidence_ids"] = [data["metrics"][0]["points"][-1]["evidence_id"]]
    assert "S002" not in build_evidence(data, baseline, graph).neighbors("S001")
