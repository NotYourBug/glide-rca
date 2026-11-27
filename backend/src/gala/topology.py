"""Observed synchronous service relationships and qualified RPC latency summaries."""

from collections import defaultdict

import numpy as np

from .identity import entity_key
from .time_policy import segment_bucket

ASYNC_KINDS = {"PRODUCER", "CONSUMER"}
EXCLUSION_REASONS = {
    "conflicting_id": "conflicting_span",
    "bad_rows": "invalid_span_excluded",
    "privacy_excluded": "span_excluded_by_privacy",
    "future_incomplete_spans": "unfinished_span",
}


def evidence_ids(records) -> list[str]:
    return sorted({record["evidence_id"] for record in records if record.get("evidence_id")})


def span_phase(span: dict, window: dict) -> str | None:
    start, end = span["start_time_ns"], span["end_time_ns"]
    if span["evidence_only"] or not span.get("span_complete", True) or end < start:
        return None
    segment = segment_bucket(start, end, window)
    return segment[0] if segment is not None else None


def span_index(data: dict) -> tuple[dict, dict]:
    """Keep unique visible span payloads and quarantine ambiguous identities."""
    window = data["window"]
    groups = defaultdict(list)
    for span in data["spans"]:
        if window["baseline_start_ns"] <= span["start_time_ns"] <= window["as_of_ns"]:
            groups[span["trace_id"], span["span_id"]].append(span)

    spans, conflicts = {}, []
    duplicates = 0
    locator_fields = {"source_locator", "evidence_id"}
    for key, records in sorted(groups.items()):
        payload = {k: v for k, v in records[0].items() if k not in locator_fields}
        if any({k: v for k, v in row.items() if k not in locator_fields} != payload for row in records[1:]):
            entities = {entity_key(row["entity"]): row["entity"] for row in records
                        if row["entity"] is not None and span_phase(row, window) == "anomaly"}
            conflicts.append({"trace_id": key[0], "span_id": key[1], "evidence_ids": evidence_ids(records),
                              "anomaly_entities": [entities[entity] for entity in sorted(entities)]})
        else:
            spans[key] = min(records, key=lambda row: (not row.get("evidence_id"), row.get("evidence_id") or ""))
            duplicates += len(records) - 1
    return spans, {"duplicate_spans": duplicates, "conflicting_spans": conflicts}


def _parents(spans: dict, issues: dict) -> dict:
    parents = {}
    for key, span in spans.items():
        parent = (key[0], span["parent_span_id"])
        if parent in spans:
            parents[key] = parent
        elif parent[1] is not None:
            issues[key[0]].add("missing_parent")

    visited = set()
    for key in spans:
        path = set()
        while key is not None and key not in visited and key not in path:
            path.add(key)
            key = parents.get(key)
        if key in path:
            issues[key[0]].add("span_parent_cycle")
            for child in path:
                parents.pop(child, None)
        visited.update(path)
    return parents


def _cross_service_parents(spans: dict, parents: dict, services: dict) -> dict:
    callers = {}
    for key in spans:
        current, path = key, []
        while current not in callers:
            path.append(current)
            parent = parents.get(current)
            if (parent is None or services[current] is None or services[parent] is None
                    or spans[current]["kind"] in ASYNC_KINDS or spans[parent]["kind"] in ASYNC_KINDS):
                caller = None
                break
            if services[parent] != services[current]:
                caller = parent
                break
            if spans[parent]["kind"] != "INTERNAL":
                caller = None
                break
            current = parent
        else:
            caller = callers[current]
        callers.update(dict.fromkeys(path, caller))
    return callers


def _stats(spans: list[dict]) -> dict:
    result = {"count": len(spans), "mean_ms": None, "p50_ms": None, "p95_ms": None,
              "p99_ms": None, "sum_ms": None, "evidence_ids": evidence_ids(spans)}
    if spans:
        values = np.array([span["end_time_ns"] - span["start_time_ns"] for span in spans], dtype=float) / 1e6
        p50, p95, p99 = np.percentile(values, [50, 95, 99], method="linear")
        result.update(mean_ms=float(values.mean()), p50_ms=float(p50), p95_ms=float(p95),
                      p99_ms=float(p99), sum_ms=float(values.sum()))
    return result


def _phase_stats(spans: list[dict], window: dict) -> dict:
    by_phase = defaultdict(list)
    for span in spans:
        phase = span_phase(span, window)
        if phase:
            by_phase[phase].append(span)
    return {
        "whole": _stats(by_phase["baseline"] + by_phase["anomaly"]),
        "baseline": _stats(by_phase["baseline"]),
        "anomaly": _stats(by_phase["anomaly"]),
    }


def _trace_issues(spans: dict, diagnostics: dict, window: dict) -> dict:
    issues = defaultdict(set)
    for conflict in diagnostics["conflicting_spans"]:
        issues[conflict["trace_id"]].add("conflicting_span")
    for (trace_id, _), span in spans.items():
        if not span["trace_complete"]:
            issues[trace_id].add("trace_detail_not_complete")
        if not span["instrumentation_verified"]:
            issues[trace_id].add("unverified_instrumentation")
        if span["entity"] is None or span["kind"] == "UNKNOWN":
            issues[trace_id].add("unknown_entity_or_kind")
        if not span.get("span_complete", True) or span["end_time_ns"] > window["as_of_ns"]:
            issues[trace_id].add("unfinished_span")
        if span.get("control_span_excluded"):
            issues[trace_id].add("control_span_excluded")
    return issues


def _anomaly_exclusions(data: dict, diagnostics: dict) -> dict:
    exclusions = defaultdict(set)
    for conflict in diagnostics["conflicting_spans"]:
        for entity in conflict["anomaly_entities"]:
            exclusions[entity_key(entity)].add("conflicting_span")
    for quality in data["quality"]:
        if (quality["source"] != "normalization" or quality["modality"] != "spans"
                or quality.get("segment") != "anomaly" or not quality.get("entity")):
            continue
        reasons = {reason for field, reason in EXCLUSION_REASONS.items()
                   if type(quality.get(field)) is int and quality[field] > 0}
        exclusions[entity_key(quality["entity"])].update(reasons)
    return exclusions


def build_graph(data: dict) -> dict:
    """Record observed graph edges separately from their qualified timing samples."""
    window = data["window"]
    spans, diagnostics = span_index(data)
    entities = {entity_key(entity): entity for entity in data["entities"]}
    services, by_service = {}, defaultdict(list)
    for key, span in spans.items():
        entity = span["entity"]
        service = entity_key(entity) if entity is not None else None
        services[key] = service
        if service is not None:
            entities[service] = entity
            by_service[service].append(span)

    issues = _trace_issues(spans, diagnostics, window)
    parents = _parents(spans, issues)
    cross_parents = _cross_service_parents(spans, parents, services)
    observed = defaultdict(list)
    paired_clients = set()
    for key, parent in cross_parents.items():
        if parent is None:
            continue
        server = spans[key] if spans[key]["kind"] == "SERVER" else None
        if server is not None and spans[parent]["kind"] == "CLIENT":
            paired_clients.add(parent)
        observed[services[parent], services[key]].append(("parent_child", spans[key], spans[parent], server))

    for key, span in spans.items():
        if span["kind"] != "CLIENT" or key in paired_clients:
            continue
        issues[key[0]].add("unpaired_client")
        peer = span.get("peer_entity")
        if services[key] is not None and span.get("peer_verified") and peer is not None:
            peer_key = entity_key(peer)
            if peer_key != services[key]:
                entities[peer_key] = peer
                observed[services[key], peer_key].append(("client_peer", span, None, None))

    edges, incoming, outgoing = [], defaultdict(list), defaultdict(list)
    for (caller, callee), relations in sorted(observed.items()):
        records = [record for _, child, parent, _ in relations for record in (child, parent) if record is not None]
        centrality_records = [record for _, child, parent, _ in relations
                             if not child["evidence_only"] and (parent is None or not parent["evidence_only"])
                             for record in (child, parent) if record is not None]
        server_samples = [server for _, _, parent, server in relations
                          if server is not None and not parent["evidence_only"]]
        client_samples = [child for relation, child, _, _ in relations if relation == "client_peer"]
        edges.append({
            "caller": entities[caller], "callee": entities[callee],
            "observed_relation": sorted({relation for relation, _, _, _ in relations}),
            "relation_count": len(relations),
            "stats": _phase_stats(server_samples, window), "timing_basis": "server",
            "client_stats": _phase_stats(client_samples, window),
            "evidence_ids": evidence_ids(records),
            "used_for_centrality": bool(centrality_records),
            "centrality_evidence_ids": evidence_ids(centrality_records),
        })
        incoming[callee].append(entities[caller])
        outgoing[caller].append(entities[callee])

    exclusions = _anomaly_exclusions(data, diagnostics)
    nodes = []
    for key, entity in sorted(entities.items()):
        records = by_service[key]
        servers = [span for span in records if span["kind"] == "SERVER"]
        anomalous = [span for span in records if span_phase(span, window) == "anomaly"]
        reasons = {reason for span in anomalous for reason in issues[span["trace_id"]]}
        reasons.update(exclusions[key])
        stats = _phase_stats(servers, window)
        complete = bool(stats["anomaly"]["count"]) and not reasons
        nodes.append({
            "entity": entity, "stats": stats, "incoming": incoming[key], "outgoing": outgoing[key],
            "trace_completeness": "complete" if complete else "unknown",
            "completeness_reasons": sorted(reasons),
            "anomaly_trace_exclusions": sorted(exclusions[key]),
            "observed_leaf": (not outgoing[key]) if complete else None,
            "evidence_ids": evidence_ids(records),
            "used_for_centrality": any(not span["evidence_only"] for span in records),
        })

    diagnostics.update({"trace_quality": [{"trace_id": trace, "reasons": sorted(reasons)}
                                          for trace, reasons in sorted(issues.items()) if reasons],
                        "edge_count": len(edges)})
    return {"method": "observed_service_graph_v1", "nodes": nodes, "edges": edges, "diagnostics": diagnostics}
