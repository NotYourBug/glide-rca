"""Deterministic M1 service ranking with independent, per-modality anomaly admission."""

import math
from collections import defaultdict

import networkx as nx
import numpy as np

from . import baro_reference
from .identity import entity_key
from .normalize import metric_view
from .time_policy import BUCKET_NS
from .topology import evidence_ids, span_index, span_phase

RRF_K = 60
FUSION_LIMIT = 6
METRIC_LIMITS = {
    ("cpu", "percent"): (0.01, 1, None),
    ("memory", "bytes"): (1024, 1024**2, None),
    ("error_ratio", "ratio"): (0.0001, 0.01, 0.05),
    ("latency", "ms"): (0.1, 10, 1000),
}
ELEVATED_TYPES = {kind for kind, _ in METRIC_LIMITS}


def _result(method: str, rows: list, diagnostics: dict, truncated_ties: dict | None = None) -> dict:
    return {
        "method": method,
        "status": "provisional" if rows else "insufficient_evidence",
        "ranking": rows,
        "diagnostics": diagnostics,
        "truncated_ties": truncated_ties or {},
    }


def _rank(items: list[dict], grade) -> list[dict]:
    ordered = sorted(items, key=lambda item: entity_key(item["entity"]))
    ordered.sort(key=grade, reverse=True)
    ranked = []
    previous, rank = None, 0
    for i, item in enumerate(ordered, 1):
        value = grade(item)
        if previous != value:
            rank = i
            previous = value
        ranked.append({**item, "rank": rank})
    return ranked


def _longest_run(buckets) -> int:
    longest, count, previous = 0, 0, None
    for bucket in sorted(buckets):
        count = count + 1 if previous is not None and bucket - previous == BUCKET_NS else 1
        longest = max(longest, count)
        previous = bucket
    return longest


def _metric_basis(series: dict, baseline: dict, anomaly: dict) -> dict:
    normal_values = [bucket["value"] for bucket in baseline.values()]
    with np.errstate(over="ignore", invalid="ignore"):
        low, median, high = map(float, np.percentile(normal_values, [25, 50, 75], method="linear"))
    iqr = high - low
    kind, unit = series["semantic_type"], series["unit"]
    limits = METRIC_LIMITS.get((kind, unit))
    if unit == "unknown":
        limits = max(1e-12, abs(median) * 1e-6), 0.01 * max(abs(median), iqr), None
    if limits is None:
        return {"reason": "unsupported_semantic_unit"}
    floor, min_delta, threshold = limits

    reliable_counts = [time for time, bucket in anomaly.items() if bucket["request_count"] is not None]
    abs_run = _longest_run(
        time for time, bucket in anomaly.items()
        if threshold is not None and bucket["value"] > threshold and (bucket["request_count"] or 0) >= 20
    )
    absolute_status = "disabled"
    if threshold is not None:
        absolute_status = "available" if _longest_run(reliable_counts) >= 3 else "unavailable"
    result = {
        "baseline_median": median if math.isfinite(median) else None,
        "baseline_iqr": iqr if math.isfinite(iqr) else None,
        "iqr_floor": floor if math.isfinite(floor) else None,
        "min_delta": min_delta if math.isfinite(min_delta) else None,
        "absolute_threshold": threshold,
        "absolute_threshold_status": absolute_status,
        "absolute_request_count_buckets": len(reliable_counts),
        "absolute_run": abs_run,
    }
    if abs_run >= 3:
        return result | {"basis": "absolute_threshold", "severity": "warning", "score": float(abs_run)}
    if not math.isfinite(iqr) or not math.isfinite(median):
        return result | {"reason": "nonfinite_normal_fit"}
    if iqr <= floor:
        return result | {"reason": "constant_baseline"}

    deltas = {time: bucket["value"] - median for time, bucket in anomaly.items()}
    shifts = {time: delta / iqr for time, delta in deltas.items()}
    if not all(map(math.isfinite, shifts.values())):
        return result | {"reason": "nonfinite_offset"}
    robust_run = _longest_run(time for time, shift in shifts.items() if shift >= 3 and deltas[time] >= min_delta)
    result.update(robust_run=robust_run, maximum_signed_shift=max(shifts.values()))
    if robust_run >= 3:
        return result | {"basis": "robust_shift", "score": result["maximum_signed_shift"]}
    return result | {"reason": "no_sustained_anomaly"}


def _metric_grade(row: dict) -> tuple[bool, float]:
    return row["basis"] == "absolute_threshold", row["score"]


def _service_ranks(by_service: dict, grade, support: dict) -> list[dict]:
    services = []
    for key, eligible in by_service.items():
        eligible.sort(key=grade, reverse=True)
        services.append({
            **eligible[0],
            "series_ids": [row["series_id"] for row in eligible],
            "evidence_ids": sorted(support[key]),
        })
    return _rank(services, grade)


def rank_metrics(data: dict) -> dict:
    """Grade independent 10-second series and reduce qualified metrics to services."""
    diagnostics, dropped = [], []
    candidates, comparison = defaultdict(list), defaultdict(list)
    metric_support, comparison_support = defaultdict(set), defaultdict(set)
    secondary_evidence = defaultdict(set)
    for series in sorted(data["metrics"], key=lambda row: row["series_id"]):
        entity = series["entity"]
        info = {key: series[key] for key in ("series_id", "entity", "name", "semantic_type", "unit")}
        diagnostics.append(info)
        if entity is None:
            info["reason"] = "unresolved_entity"
            continue
        key = entity_key(entity)
        view = metric_view(series, data["window"])
        baseline, anomaly = view["baseline"], view["anomaly"]
        ids = sorted({ref for row in [*baseline.values(), *anomaly.values()] for ref in row["evidence_ids"]})
        info.update(baseline_buckets=len(baseline), anomaly_buckets=len(anomaly), evidence_ids=ids)
        for field in ("baseline_observations", "coverage", "expected_slots", "covered_slots"):
            info[field] = view[field]
        secondary_evidence[key].update(ids)
        if series["semantic_type"] not in ELEVATED_TYPES or (
            series["unit"] != "unknown" and (series["semantic_type"], series["unit"]) not in METRIC_LIMITS
        ):
            info["reason"] = "auxiliary_metric"
            continue
        if (len(baseline) < 20 or len(anomaly) < 3 or view["baseline_observations"] < 20
                or view["coverage"] is None or view["coverage"] < 0.8):
            info["reason"] = "insufficient_metric_coverage"
            continue

        reference_score, reasons = baro_reference.score_column(
            series["name"], [row["value"] for row in baseline.values()],
            [row["value"] for row in anomaly.values()],
        )
        identity = {"entity": entity, "series_id": series["series_id"]}
        if reference_score is None:
            dropped.append(identity | {"name": series["name"], "reasons": reasons})
        else:
            comparison[key].append(identity | {"score": reference_score})
            comparison_support[key].update(ids)
            info["reference_score"] = reference_score

        grade = _metric_basis(series, baseline, anomaly)
        info.update(grade)
        if "basis" in grade:
            candidates[key].append(identity | grade)
            metric_support[key].update(ids)

    ranks = _service_ranks(candidates, _metric_grade, metric_support)
    for row in ranks:
        row["auxiliary_evidence_ids"] = sorted(secondary_evidence[entity_key(row["entity"])] - set(row["evidence_ids"]))
    result = _result("baro_engineering_v1", ranks, {
        "series": diagnostics, "parameters": {"minimum_baseline_points": 20, "minimum_baseline_buckets": 20,
                                              "minimum_coverage": 0.8, "minimum_sustained_buckets": 3,
                                              "minimum_signed_shift": 3, "minimum_bucket_requests": 20},
    })
    reference_rows = _service_ranks(comparison, lambda row: row["score"], comparison_support)
    result["reference"] = _result("baro_rcaeval_pinned", reference_rows, {
        "revision": baro_reference.REVISION,
        "dataset": "re2-ob" if data["incident"]["protocol"] == "known_onset" else "glide-demo",
        "inject_time_ns": data["window"]["incident_time_ns"],
        "dk_select_useful": False, "anomalies": None,
        "format_adaptation": "qualified_10s_bucket_means_per_column_then_service_best",
        "memory_transform": "divide_original_suffix_mem_by_1e6",
        "dropped_columns": dropped,
    })
    return result


def _centrality(graph: dict) -> tuple[dict, dict, str]:
    network = nx.DiGraph()
    centrality_edges = [row for row in graph["edges"] if row["used_for_centrality"]]
    edges = [(entity_key(row["caller"]), entity_key(row["callee"])) for row in centrality_edges]
    nodes = {entity_key(row["entity"]) for row in graph["nodes"] if row["used_for_centrality"]}
    nodes.update(key for edge in edges for key in edge)
    if not nodes:
        return {}, {}, "no_observed_graph"
    network.add_nodes_from(sorted(nodes))
    network.add_edges_from(sorted(edges))
    uniform = dict.fromkeys(network, 1 / len(network))
    try:
        scores = nx.pagerank(network, alpha=.85, weight=None, max_iter=100, tol=1e-6,
                             nstart=uniform, personalization=uniform, dangling=uniform)
    except nx.PowerIterationFailedConvergence:
        return {}, {}, "nonconvergent"
    except TimeoutError:
        return {}, {}, "timeout"

    support = defaultdict(set)
    for edge, (caller, callee) in zip(centrality_edges, edges, strict=True):
        for key in (caller, callee):
            support[key].update(edge["centrality_evidence_ids"])
    result = {key: value * (1 + network.in_degree(key)) / (1 + network.out_degree(key))
              for key, value in scores.items()}
    return result, support, "available"


def _impact(node: dict, outgoing: list[dict]) -> dict:
    own = node["stats"]["anomaly"]
    downstream = [edge["stats"]["anomaly"] for edge in outgoing]
    if (node["trace_completeness"] != "complete" or not own["mean_ms"]
            or any(row["count"] == 0 for row in downstream)
            or (not downstream and not node["observed_leaf"])):
        return {"value": None, "evidence_ids": [], "reason": "incomplete_downstream_or_own_timing"}
    max_mean = max((row["mean_ms"] for row in downstream), default=0.0)
    return {
        "value": own["sum_ms"] * max(0.0, 1 - max_mean / own["mean_ms"]),
        "evidence_ids": sorted({ref for row in [own, *downstream] for ref in row["evidence_ids"]}),
    }


def _instability(node: dict, spans: list[dict]) -> dict:
    stats = node["stats"]["anomaly"]
    if len(spans) < 100:
        return {"value": None, "evidence_ids": [], "reason": "fewer_than_100_server_spans"}
    resolution_ms = max(span["source_resolution_ns"] for span in spans) / 1e6
    if stats["p50_ms"] <= resolution_ms:
        return {"value": None, "evidence_ids": [], "reason": "p50_at_or_below_source_resolution"}
    return {"value": stats["p99_ms"] / stats["p50_ms"], "evidence_ids": stats["evidence_ids"]}


def _status_conflicts(spans: list[dict]) -> list[dict]:
    conflicts = []
    for span in spans:
        reported_error = span["status_code"] == 2
        conflicting_codes = {}
        for field, value in span["attributes"].items():
            if type(value) is not int:
                continue
            if field in {"http.response.status_code", "http.status_code"}:
                indicated_error = 500 <= value < 600
                if not (indicated_error or 200 <= value < 400):
                    continue
            elif field in {"rpc.grpc.status_code", "grpc.status_code"} and 0 <= value <= 16:
                indicated_error = value != 0
            else:
                continue
            if indicated_error != reported_error:
                conflicting_codes[field] = value
        if conflicting_codes:
            conflicts.append({"otlp_status_code": span["status_code"], "business_codes": conflicting_codes,
                              "evidence_ids": evidence_ids([span])})
    return conflicts


def _trace_admission(spans: list[dict], exclusion_reasons: list[str]) -> dict:
    buckets = defaultdict(list)
    for span in spans:
        buckets[span["start_time_ns"] // BUCKET_NS * BUCKET_NS].append(span)

    summary = []
    errors, latency = {}, {}
    complete_population = bool(spans) and not exclusion_reasons and all(span["population_complete"] for span in spans)
    for time, group in sorted(buckets.items()):
        statuses = [span for span in group if span["status_encoding"] == "otlp" and span["status_code"] in (0, 1, 2)]
        count = sum(span["status_code"] == 2 for span in statuses)
        durations = [(span["end_time_ns"] - span["start_time_ns"]) / 1e6 for span in group]
        p95 = float(np.percentile(durations, 95, method="linear"))
        ratio = count / len(statuses) if statuses else None
        summary.append({"bucket_start_ns": time, "sample_count": len(group), "p95_ms": p95,
                        "known_status_count": len(statuses), "unknown_status_count": len(group) - len(statuses),
                        "explicit_error_count": count, "error_ratio": ratio,
                        "unmarked_status_count": len(statuses) - count,
                        "status_conflicts": _status_conflicts(statuses),
                        "evidence_ids": evidence_ids(group)})
        if complete_population and len(statuses) >= 20 and ratio > .05:
            errors[time] = evidence_ids(statuses)
        if complete_population and len(group) >= 20 and p95 > 1000:
            latency[time] = evidence_ids(group)

    runs = {"error_ratio": _longest_run(errors), "p95_latency": _longest_run(latency)}
    qualified = {kind: refs for kind, refs in (("error_ratio", errors), ("p95_latency", latency))
                 if runs[kind] >= 3}
    reason = None
    if not qualified:
        if not spans:
            reason = "no_qualified_server_spans"
        elif not complete_population:
            reason = "population_completeness_unknown"
        else:
            reason = "no_sustained_anomaly"
    return {
        "admitted": bool(qualified), "basis": list(qualified),
        "reason": reason, "population_complete": complete_population, "exclusion_reasons": exclusion_reasons,
        "consecutive_buckets": runs, "buckets": summary,
        "evidence_ids": sorted({ref for by_bucket in qualified.values() for refs in by_bucket.values() for ref in refs}),
    }


def _rank_dimensions(rows: list[dict]) -> dict:
    statuses = {}
    for kind in ("instability", "centrality", "impact"):
        values = [{"entity": row["entity"], "dimension": row["dimensions"][kind]}
                  for row in rows if row["dimensions"][kind]["value"] is not None]
        statuses[kind] = "unavailable" if not values else "all_equal"
        if len({item["dimension"]["value"] for item in values}) > 1:
            statuses[kind] = "contributing"
            for item in _rank(values, lambda row: row["dimension"]["value"]):
                item["dimension"]["rank"] = item["rank"]
    return statuses


def rank_traces(data: dict, graph: dict) -> dict:
    """Compute STRIX dimensions and retain candidates with independent trace anomalies."""
    spans, _ = span_index(data)
    window = data["window"]
    servers, outgoing = defaultdict(list), defaultdict(list)
    for span in spans.values():
        if span["entity"] is not None and span["kind"] == "SERVER" and span_phase(span, window) == "anomaly":
            servers[entity_key(span["entity"])].append(span)
    for edge in graph["edges"]:
        outgoing[entity_key(edge["caller"])].append(edge)

    centrality, centrality_support, pagerank_status = _centrality(graph)
    dimensions, admission = [], []
    for node in graph["nodes"]:
        entity = node["entity"]
        key = entity_key(entity)
        local = _trace_admission(servers[key], node["anomaly_trace_exclusions"])
        admission.append({"entity": entity, **local})
        components = {
            "instability": _instability(node, servers[key]),
            "centrality": {"value": centrality.get(key), "evidence_ids": sorted(centrality_support.get(key, ()))},
            "impact": _impact(node, outgoing[key]),
        }
        for dimension in components.values():
            dimension["rank"] = None
        dimensions.append({"entity": entity, "dimensions": components})

    dimension_status = _rank_dimensions(dimensions)
    candidates = []
    for row, local in zip(dimensions, admission, strict=True):
        contributing = [d for d in row["dimensions"].values() if d["rank"] is not None]
        row["valid_dimension_count"] = sum(d["value"] is not None for d in row["dimensions"].values())
        row["contributing_dimension_count"] = len(contributing)
        if local["admitted"] and contributing:
            refs = set(local["evidence_ids"])
            refs.update(ref for value in contributing for ref in value["evidence_ids"])
            candidates.append(row | {
                "score": math.fsum(1 / (RRF_K + d["rank"]) for d in contributing),
                "basis": local["basis"], "evidence_ids": sorted(refs),
            })
    return _result("strix_engineering_v1", _rank(candidates, lambda row: row["score"]), {
        "pagerank": pagerank_status, "dimension_status": dimension_status,
        "dimensions": dimensions, "admission": admission,
        "parameters": {"minimum_instability_spans": 100, "minimum_sustained_buckets": 3,
                       "minimum_bucket_requests": 20, "error_ratio_threshold": 0.05,
                       "p95_latency_threshold_ms": 1000, "rrf_k": RRF_K},
    })


def fuse(metric_result: dict, trace_result: dict) -> dict:
    """Fuse each admitted modality's first six services using original tied ranks."""
    fused, truncated_ties = {}, {}
    active = []
    for modality, result in (("metrics", metric_result), ("traces", trace_result)):
        ranking = result["ranking"]
        selected = ranking[:FUSION_LIMIT]
        truncated_ties[modality] = sum(row["rank"] == selected[-1]["rank"] for row in ranking[FUSION_LIMIT:])
        if selected:
            active.append(modality)
        for row in selected:
            key = entity_key(row["entity"])
            candidate = fused.setdefault(key, {"entity": row["entity"], "modality_ranks": {}, "evidence_ids": set()})
            candidate["modality_ranks"][modality] = row["rank"]
            candidate["evidence_ids"].update(row["evidence_ids"])

    candidates = list(fused.values())
    for row in candidates:
        row["score"] = math.fsum(1 / (RRF_K + rank) for rank in row["modality_ranks"].values())
        row["evidence_ids"] = sorted(row["evidence_ids"])
    return _result("deterministic_rrf_v1", _rank(candidates, lambda row: row["score"]),
                   {"modalities": active, "rrf_k": RRF_K, "per_modality_limit": FUSION_LIMIT}, truncated_ties)
