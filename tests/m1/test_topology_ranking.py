from copy import deepcopy
from hashlib import sha256

import networkx as nx
import pytest

from gala.ranking import fuse, rank_metrics, rank_traces
from gala.normalize import normalize_data
from gala.topology import build_graph

NS = 1_000_000_000
WINDOW = {
    "baseline_start_ns": 0,
    "baseline_end_ns": 480 * NS,
    "incident_time_ns": 600 * NS,
    "anomaly_start_ns": 600 * NS,
    "as_of_ns": 640 * NS,
}


def entity(name):
    return {"environment_id": "fixture", "service_namespace": "default", "service_name": name}


def name(row):
    return row["entity"]["service_name"]


def data(*names, metrics=(), spans=()):
    return {
        "incident": {"environment_id": "fixture", "protocol": "manual"},
        "window": WINDOW,
        "entities": [entity(item) for item in names],
        "metrics": list(metrics),
        "spans": list(spans),
        "quality": [],
    }


def series(service, anomaly, *, baseline=None, semantic_type="cpu", unit="percent", counts=None):
    baseline = [i % 4 for i in range(48)] if baseline is None else baseline
    values = dict(zip(range(0, 480, 10), baseline, strict=False)) | {
        600 + i * 10: value for i, value in enumerate(anomaly)
    }
    return {
        "series_id": f"{service}-{semantic_type}",
        "entity": entity(service),
        "name": f"{service}_{'mem' if semantic_type == 'memory' else semantic_type}",
        "semantic_type": semantic_type,
        "unit": unit,
        "source_unit": unit,
        "native_cadence_ns": 10 * NS,
        "lookback_ns": 0,
        "points": [
            {
                "timestamp_ns": time * NS,
                "value": value,
                "source_timestamps": [time * NS],
                "request_count": counts if time >= 600 else None,
                "evidence_id": f"{service}-{semantic_type}-{time}",
            }
            for time, value in values.items()
            if value is not None
        ],
    }


def span(service, trace, span_id, start, duration, *, kind="SERVER", parent=None, **extra):
    return {
        "entity": entity(service) if service else None,
        "trace_id": trace,
        "span_id": span_id,
        "parent_span_id": parent,
        "kind": kind,
        "start_time_ns": start,
        "end_time_ns": start + duration,
        "source_resolution_ns": 1_000,
        "status_code": 0,
        "status_encoding": "otlp",
        "attributes": {},
        "links": [],
        "trace_complete": True,
        "instrumentation_verified": True,
        "population_complete": True,
        "evidence_only": False,
        "evidence_id": f"{trace}-{span_id}",
    } | extra


def test_metric_bucket_mean_comparison_and_future_exclusion():
    metric = series("alpha", [12, 12, 12, 12])
    metric["points"].extend([
        {"timestamp_ns": 601 * NS, "value": 8, "source_timestamps": [601 * NS],
         "request_count": None, "evidence_id": "same-bucket"},
        {"timestamp_ns": 640 * NS, "value": 9e9, "source_timestamps": [640 * NS],
         "request_count": None, "evidence_id": "on-cutoff"},
    ])
    result = rank_metrics(data("alpha", metrics=[metric]))
    assert result["ranking"][0]["score"] == pytest.approx((12 - 1.5) / 1.5)
    assert "same-bucket" in result["ranking"][0]["evidence_ids"]
    assert "on-cutoff" not in result["ranking"][0]["evidence_ids"]
    comparison = result["reference"]
    assert comparison["method"] == "baro_rcaeval_pinned"
    assert comparison["ranking"][0]["score"] == pytest.approx((12 - 1.5) / 1.5)


def test_metric_coverage_continuity_constant_and_priority():
    metrics = [
        series("constant", [12, 13, 14], baseline=[0] * 48),
        series("gap", [12, None, 12, 12]),
        series("sparse", [12, 12, 12], baseline=[i % 4 for i in range(38)]),
        series("relative", [12, 12, 12]),
        series("error", [.051, .052, .053], baseline=[0] * 48,
               semantic_type="error_ratio", unit="ratio", counts=20),
        series("unknown-count", [.051, .052, .053], baseline=[0] * 48,
               semantic_type="error_ratio", unit="ratio", counts=None),
        series("equal-threshold", [.05, .05, .05], baseline=[0] * 48,
               semantic_type="error_ratio", unit="ratio", counts=20),
    ]
    result = rank_metrics(data(*(m["entity"]["service_name"] for m in metrics), metrics=metrics))
    assert [(name(row), row["rank"]) for row in result["ranking"]] == [
        ("error", 1), ("relative", 2)
    ]
    assert result["ranking"][0]["basis"] == "absolute_threshold"
    assert result["reference"]["ranking"] == []
    assert result["reference"]["diagnostics"]["dropped_columns"]


def test_reference_memory_transform_preserves_upstream_scaler_zero_iqr_handling():
    metric = series("alpha", [3e6, 4e6, 5e6], baseline=[0] * 47 + [1e6],
                    semantic_type="memory", unit="bytes")
    result = rank_metrics(data("alpha", metrics=[metric]))
    assert result["ranking"] == []
    assert result["reference"]["ranking"][0]["score"] == pytest.approx(5.0)


def test_rpc_server_duration_wins_and_a_cycle_keeps_both_directions():
    spans = [
        span("a", "one", "root", 601 * NS, NS // 2),
        span("a", "one", "c", 601 * NS + 1, NS // 3, kind="CLIENT", parent="root"),
        span("b", "one", "s", 601 * NS + 2, NS // 4, parent="c"),
        span("b", "two", "root", 611 * NS, NS // 2),
        span("a", "two", "s", 611 * NS + 1, NS // 5, parent="root"),
    ]
    graph = build_graph(data("a", "b", spans=spans + [deepcopy(spans[2])]))
    assert graph["diagnostics"]["duplicate_spans"] == 1
    edges = {(edge["caller"]["service_name"], edge["callee"]["service_name"]): edge
             for edge in graph["edges"]}
    assert set(edges) == {("a", "b"), ("b", "a")}
    edge = edges[("a", "b")]
    assert edge["stats"]["anomaly"]["count"] == 1
    assert edge["stats"]["anomaly"]["mean_ms"] == 250
    assert {"one-c", "one-s"} <= set(edge["evidence_ids"])


def test_unknown_parent_and_client_only_cannot_support_impact():
    spans = [
        span("a", "one", "root", 601 * NS, NS, parent="missing"),
        span("b", "two", "root", 602 * NS, NS),
        span("b", "two", "client", 602 * NS + 1, NS // 2, kind="CLIENT", parent="root",
             peer_entity=entity("c"), peer_verified=True),
        span("a", "three", "unknown", 603 * NS, NS, kind="UNKNOWN"),
    ]
    snapshot = data("a", "b", "c", spans=spans)
    graph = build_graph(snapshot)
    assert graph["edges"][0]["observed_relation"] == ["client_peer"]
    assert graph["edges"][0]["stats"]["anomaly"]["count"] == 0
    out = rank_traces(snapshot, graph)
    assert out["ranking"] == []
    assert all(row["dimensions"]["impact"]["value"] is None
               for row in out["diagnostics"]["dimensions"])


def test_conflicting_spans_and_incomplete_spans_do_not_create_latency_or_a_leaf():
    records = [
        span("a", "conflict", "root", 601 * NS, NS, evidence_id="ambiguous-1"),
        span("b", "conflict", "root", 601 * NS, 2 * NS, evidence_id="ambiguous-2"),
        span("a", "separate", "valid", 601 * NS, NS),
        span("a", "separate", "unfinished", 602 * NS, NS, span_complete=False),
        span("b", "biased", "root", 601 * NS, NS, evidence_only=True),
    ]
    graph = build_graph(data("a", "b", spans=records))
    assert graph["diagnostics"]["conflicting_spans"][0]["evidence_ids"] == ["ambiguous-1", "ambiguous-2"]
    a, b = graph["nodes"]
    assert a["stats"]["anomaly"]["count"] == 1
    assert a["observed_leaf"] is None
    assert b["stats"]["anomaly"]["count"] == 0
    assert not b["used_for_centrality"]


@pytest.mark.parametrize("other_entity", ["a", "b"])
def test_normalized_conflict_invalidates_affected_services_even_without_surviving_trace(other_entity):
    records = []
    for service, duration in (("a", 2 * NS), ("b", 1_200_000_000)):
        for bucket in range(4):
            for index in range(25):
                trace = f"trace-{service}-{bucket}-{index}"
                records.append(span(service, trace, "s", (600 + 10 * bucket) * NS + index, duration))
    records += [span("a", "conflict", "s", 601 * NS, NS),
                span(other_entity, "conflict", "s", 601 * NS, 2 * NS)]
    for i, row in enumerate(records):
        row["trace_id"] = sha256(row["trace_id"].encode()).hexdigest()[:32]
        row["span_id"] = sha256(row["span_id"].encode()).hexdigest()[:16]
        row["source_locator"] = {"source": "fixture", "row": i}
    incident = {"incident_id": "fixture-incident", "environment_id": "fixture", "protocol": "online",
                "incident_time_ns": 600 * NS, "created_at_ns": 655 * NS}
    window = WINDOW | {"environment_id": "fixture", "protocol": "online", "ready_at_ns": 655 * NS}
    snapshot = normalize_data(data("a", "b", spans=records) | {
        "schema_version": "glide.snapshot.v1", "snapshot_id": "test", "logs": [], "policy": {},
        "incident": incident, "window": window,
    })
    assert len(snapshot["spans"]) == 200
    assert {row["entity"]["service_name"] for row in snapshot["quality"] if row.get("conflicting_id", 0)} == {
        "a", other_entity,
    }
    graph = build_graph(snapshot)
    traces = rank_traces(snapshot, graph)
    for node, admission, row in zip(graph["nodes"], traces["diagnostics"]["admission"],
                                    traces["diagnostics"]["dimensions"], strict=True):
        affected = name(node) in {"a", other_entity}
        assert node["observed_leaf"] is (None if affected else True)
        assert (row["dimensions"]["impact"]["value"] is None) == affected
        assert admission["admitted"] != affected


def populated_traces(*, complete=True):
    spans = []
    for bucket in range(4):
        for sample in range(25):
            trace = f"{bucket}-{sample:02d}"
            start = (600 + 10 * bucket) * NS + sample * 1000
            spans.extend([
                span("a", trace, "root", start, 4 * NS if sample == 0 else 2 * NS,
                     population_complete=complete),
                span("a", trace, "client", start + 1, 1_300_000_000, kind="CLIENT",
                     parent="root", population_complete=complete),
                span("b", trace, "server", start + 2, 1_200_000_000, parent="client",
                     population_complete=complete),
            ])
    return spans


def test_three_strix_dimensions_and_internal_rrf():
    snapshot = data("a", "b", spans=populated_traces())
    result = rank_traces(snapshot, build_graph(snapshot))
    matrix = {name(row): row["dimensions"] for row in result["diagnostics"]["dimensions"]}
    assert matrix["a"]["instability"]["value"] == 2
    assert matrix["a"]["centrality"]["value"] == pytest.approx(.350877 / 2, abs=2e-6)
    assert matrix["b"]["centrality"]["value"] == pytest.approx(.649123 * 2, abs=2e-6)
    assert matrix["a"]["impact"]["value"] == pytest.approx(88_000)
    assert matrix["b"]["impact"]["value"] == 120_000
    assert [name(row) for row in result["ranking"]] == ["b", "a"]
    assert result["ranking"][0]["score"] == pytest.approx(2 / 61 + 1 / 62)


def test_pagerank_failure_degrades_and_unknown_population_does_not_admit(monkeypatch):
    def fail(*args, **kwargs):
        raise nx.PowerIterationFailedConvergence(100)

    monkeypatch.setattr(nx, "pagerank", fail)
    snapshot = data("a", "b", spans=populated_traces(complete=False))
    result = rank_traces(snapshot, build_graph(snapshot))
    assert result["diagnostics"]["pagerank"] == "nonconvergent"
    assert result["ranking"] == []
    assert result["diagnostics"]["dimensions"][0]["dimensions"]["instability"]["value"] == 2


def test_status_denominator_and_no_qualification_from_peers_or_equal_dimensions():
    spans = []
    for bucket in range(4):
        for sample in range(20):
            spans.append(span("a", f"a-{bucket}-{sample}", "s", (600 + 10 * bucket) * NS + sample,
                              NS // 10, status_code=2 if sample == 0 else None,
                              attributes={"http.response.status_code": 200}))
    snapshot = data("a", spans=spans)
    result = rank_traces(snapshot, build_graph(snapshot))
    summary = result["diagnostics"]["admission"][0]["buckets"][0]
    assert summary["known_status_count"] == 1
    assert summary["unknown_status_count"] == 19
    assert summary["status_conflicts"][0]["evidence_ids"] == ["a-0-0-s"]
    assert result["ranking"] == []


def test_filter_before_top_six_and_preserve_ties_in_both_rrf_inputs():
    services = [f"service-{i}" for i in range(9)]
    metric = rank_metrics(data(*services, metrics=[series(item, [12, 12, 12]) for item in services]))
    snapshot = data(*services, spans=[
        span(item, f"trace-{i}", "span", 601 * NS, NS, kind="UNKNOWN")
        for i, item in enumerate(services)
    ])
    trace = rank_traces(snapshot, build_graph(snapshot))
    ranked = fuse(metric, trace)
    assert trace["ranking"] == []
    assert [name(row) for row in ranked["ranking"]] == services[:6]
    assert {row["rank"] for row in ranked["ranking"]} == {1}
    assert all(row["score"] == pytest.approx(1 / 61) for row in ranked["ranking"])
    assert ranked["truncated_ties"] == {"metrics": 3, "traces": 0}
    assert ranked["diagnostics"]["modalities"] == ["metrics"]


def test_trace_gating_occurs_before_top_six_and_cross_modal_rrf_uses_missing_as_zero():
    spans = populated_traces()
    distractors = [f"distractor-{i}" for i in range(8)]
    for distractor in distractors:
        for i in range(100):
            spans.append(span(distractor, f"{distractor}-{i}", "s", 601 * NS, 3 * NS,
                              population_complete=False))
    snapshot = data("a", "b", *distractors, spans=spans)
    trace = rank_traces(snapshot, build_graph(snapshot))
    assert [name(row) for row in trace["ranking"]] == ["b", "a"]
    metric = rank_metrics(data("a", "only-metric", metrics=[
        series("a", [12, 12, 12]), series("only-metric", [12, 12, 12]),
    ]))
    fused = fuse(metric, trace)
    assert [(name(row), row["rank"]) for row in fused["ranking"]] == [
        ("a", 1), ("b", 2), ("only-metric", 2)
    ]
    assert fused["ranking"][0]["score"] == pytest.approx(1 / 61 + 1 / 62)
