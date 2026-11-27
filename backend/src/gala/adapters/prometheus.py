"""Frozen Demo metric queries with exact source-sample freshness checks."""

import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from ..identity import entity_key
from ..time_policy import MAX_NS
from . import SECOND, quality, segments
from .http import SourceError

MAX_SERIES = 200
RANGE_PATH = "/api/v1/query_range"


@dataclass(frozen=True)
class Query:
    query: str
    base: str
    identity_label: str
    semantic_type: str
    source_unit: str
    unit: str
    cadence: int
    lookback: int = 0


def metric_templates(services: list[str]) -> dict[str, Query]:
    service_regex = "|".join(services)
    container = f'container_name=~"{service_regex}"'
    server = f'service_name=~"{service_regex}",span_kind="SPAN_KIND_SERVER"'
    cpu = "container_cpu_usage_nanoseconds_total{" + container + "}"
    memory = "container_memory_usage_total_bytes{" + container + "}"
    ratio = "container_cpu_utilization_ratio{" + container + "}"
    calls = "traces_span_metrics_calls_total{" + server + "}"
    error = 'traces_span_metrics_calls_total{' + server + ',status_code="STATUS_CODE_ERROR"}'
    histogram = "traces_span_metrics_duration_milliseconds_bucket{" + server + "}"
    grouping = "service_name, service_namespace"
    request_rate = f"sum by ({grouping}) (rate({calls}[5m]))"
    error_rate = f"sum by ({grouping}) (rate({error}[5m])) / {request_rate}"
    latency = f"histogram_quantile(0.95, sum by ({grouping}, le) (rate({histogram}[5m])))"
    return {
        "cpu_percent": Query(f"rate({cpu}[1m])/1e9*100", cpu, "container_name",
                             "cpu", "ns", "percent", 10, 60),
        "memory_bytes": Query(memory, memory, "container_name", "memory", "bytes", "bytes", 10),
        "error_ratio": Query(error_rate, calls, "service_name", "error_ratio", "requests",
                              "ratio", 60, 300),
        "latency_p95_ms": Query(latency, histogram, "service_name", "latency", "ms", "ms", 60, 300),
        "request_rate": Query(request_rate, calls, "service_name", "throughput", "requests",
                              "unknown", 60, 300),
        "cpu_source_ratio": Query(ratio, ratio, "container_name", "unknown", "1", "unknown", 10),
    }


def _ns(value) -> int:
    try:
        encoded = str(value)
        if len(encoded) > 64:
            raise ValueError("Invalid Prometheus timestamp length")
        decimal = Decimal(encoded)
        if not decimal.is_finite() or not 0 <= decimal <= Decimal(MAX_NS) / SECOND:
            raise ValueError("Invalid Prometheus timestamp")
        if not decimal:
            return 0
        if decimal.adjusted() < -9:
            raise ValueError("Prometheus time exceeds nanosecond precision")
        numerator, denominator = decimal.as_integer_ratio()
        ns, remainder = divmod(numerator * SECOND, denominator)
        if remainder:
            raise ValueError("Prometheus time exceeds nanosecond precision")
    except InvalidOperation as error:
        raise ValueError("Invalid Prometheus timestamp") from error
    return ns


def _seconds(ns: int) -> str:
    seconds, fraction = divmod(ns, SECOND)
    return f"{seconds}.{fraction:09d}"


def _labels(series: dict) -> dict[str, str]:
    labels = series["metric"]
    if not isinstance(labels, dict) or any(not isinstance(value, str) for value in labels.values()):
        raise ValueError("Invalid Prometheus labels")
    return {key: value for key, value in labels.items() if key != "__name__"}


def _value_pairs(series: dict) -> list[tuple[int, object]]:
    values = series["values"]
    if not isinstance(values, list):
        raise ValueError("Invalid Prometheus matrix values")
    return values


def _source_index(source: list[dict], label: str) -> tuple[dict, int]:
    index = defaultdict(dict)
    bad = 0
    for item in source:
        try:
            labels = _labels(item)
            key = tuple(sorted(labels.items()))
            if not labels.get(label):
                raise ValueError("Missing temporal source series label")
            if key in index[labels[label]]:
                index[labels[label]][key] = {}
                bad += 1
                continue
            values = {}
            for pair in _value_pairs(item):
                try:
                    eval_ns, source_ns = map(_ns, pair)
                    if eval_ns in values or source_ns > eval_ns:
                        values[eval_ns] = None
                        bad += 1
                    else:
                        values[eval_ns] = source_ns
                except (TypeError, ValueError):
                    bad += 1
            index[labels[label]][key] = values
        except (TypeError, KeyError, ValueError):
            bad += 1
    return index, bad


def parse_metric_points(series: dict, source, label: str, seen: set) -> tuple[list[dict], dict]:
    labels = _labels(series)
    group = labels.get(label)
    if not group:
        raise ValueError("Missing metric identity label")
    if isinstance(source, list):
        source, bad = _source_index(source, label)
    else:
        bad = 0
    members = source.get(group, {})
    if label == "container_name":
        members = {key: points for key, points in members.items() if dict(key) == labels}
    else:
        namespace = labels.get("service_namespace")
        members = {
            key: points for key, points in members.items() if dict(key).get("service_namespace") == namespace
        }
    results = []
    counts = Counter(duplicates=0, bad_rows=bad, missing_source=0)
    previous = {}
    for vector in seen:
        for key, ns in vector:
            previous[key] = max(previous.get(key, -1), ns)
    ordered = defaultdict(list)
    for pair in _value_pairs(series):
        try:
            evaluation, raw_value = pair
            ordered[_ns(evaluation)].append(raw_value)
        except (TypeError, ValueError):
            counts["bad_rows"] += 1
    for evaluation, values in sorted(ordered.items()):
        try:
            if len(values) != 1 or isinstance(values[0], bool):
                raise ValueError("Ambiguous metric sample")
            value = float(values[0])
            if not math.isfinite(value):
                raise ValueError("Nonfinite metric value")
        except (TypeError, ValueError, OverflowError):
            counts["bad_rows"] += len(values)
            continue
        vector = tuple(sorted((key, times.get(evaluation)) for key, times in members.items()))
        if not vector or any(ns is None for _, ns in vector):
            counts["missing_source"] += 1
            continue
        if vector in seen or not any(ns > previous.get(key, -1) for key, ns in vector):
            counts["duplicates"] += 1
            continue
        if any(ns < previous.get(key, ns) for key, ns in vector):
            counts["missing_source"] += 1
            continue
        seen.add(vector)
        previous.update(vector)
        source_samples = [{"labels": dict(key), "timestamp_ns": ns} for key, ns in vector]
        results.append({
            "timestamp_ns": evaluation, "value": value,
            "source_timestamps": sorted({ns for _, ns in vector}),
            "source_samples": source_samples, "request_count": None,
            "source_payload": {
                "metric": labels, "value": [_seconds(evaluation), values[0]],
                "source_samples": source_samples,
            },
        })
    return results, dict(counts)


async def probe_capabilities(client) -> dict:
    facts = {"source": "prometheus", "query_range": True, "source_timestamps": True,
             "container_cadence_seconds": 10, "red_cadence_seconds": 60}
    try:
        response = await client.request("prometheus", "/api/v1/status/buildinfo")
        data = response.get("data")
        if response.get("status") == "success" and isinstance(data, dict):
            version = data.get("version")
            if isinstance(version, str) and len(version) <= 80:
                facts["version"] = version
    except SourceError as error:
        facts["probe_error"] = error.code
    return facts


async def _query(client, expression, segment, start, end, step):
    interval = step * SECOND
    first = ((start + interval - 1) // interval) * interval
    last = ((end - 1) // interval) * interval
    if first > last:
        return [], 0
    response = await client.request("prometheus", RANGE_PATH, segment=segment, params={
        "query": expression, "start": _seconds(first), "end": _seconds(last), "step": step,
    })
    data = response.get("data")
    if (response.get("status") != "success" or not isinstance(data, dict)
            or data.get("resultType") != "matrix" or not isinstance(data.get("result"), list)):
        raise SourceError("invalid_matrix")
    warnings = response.get("warnings")
    return data["result"], len(warnings) if isinstance(warnings, list) else 0


async def list_entities(client, services: list[str], resolve) -> list[dict]:
    return [entity for service in services if (entity := resolve(service, None, None)) is not None]


async def fetch_metrics(client, services: list[str], window: dict, resolve) -> dict:
    output = []
    qualities = []
    for query_id, template in metric_templates(services).items():
        seen = defaultdict(set)
        records = {}
        source_kind = "container" if template.identity_label == "container_name" else "service"
        for segment, start, end in segments(window):
            rows = {
                name: quality("prometheus", segment, resolve(name, None, start), query_id=query_id)
                for name in services
            }
            try:
                matrix, warnings = await _query(client, template.query, segment, start, end, template.cadence)
                timestamps, time_warnings = await _query(
                    client, f"timestamp({template.base})", segment, start, end, template.cadence,
                )
                source, bad_source = _source_index(timestamps, template.identity_label)
            except SourceError as error:
                for row in rows.values():
                    row.update(status="partial" if error.code == "response_budget" else "error",
                               completeness="truncated" if error.code == "response_budget" else "unknown",
                               error=error.code)
                qualities.extend(rows.values())
                continue
            for row in rows.values():
                row.update(warning_count=warnings + time_warnings, bad_source_rows=bad_source)
            unassigned_rows = 0
            parsed = []
            for series in matrix:
                try:
                    labels = _labels(series)
                    label = labels[template.identity_label]
                    if label not in rows:
                        raise ValueError("Series identity is outside the allowlist")
                    key = tuple(sorted(labels.items()))
                    entity = resolve(label, labels.get("service_namespace"), start, source_kind=source_kind)
                    parsed.append((entity_key(entity) if entity else "", key, series, labels, label))
                except (TypeError, KeyError, ValueError):
                    unassigned_rows += 1
            series_counts = Counter(item[1] for item in parsed)
            for _, key, series, labels, label in sorted(parsed, key=lambda item: (item[0], item[1])):
                row = rows[label]
                try:
                    row["returned"] += len(_value_pairs(series))
                    if series_counts[key] != 1:
                        raise ValueError("Ambiguous duplicate series")
                    points, counters = parse_metric_points(series, source, template.identity_label, seen[key])
                except (KeyError, TypeError, ValueError):
                    row["bad_rows"] = row.get("bad_rows", 0) + 1
                    row["status"] = "partial"
                    continue
                for field, value in counters.items():
                    row[field] = row.get(field, 0) + value
                valid = [point for point in points if start <= point["timestamp_ns"] < end]
                row["out_of_window"] = row.get("out_of_window", 0) + len(points) - len(valid)
                for point in valid:
                    entity = resolve(label, labels.get("service_namespace"), point["timestamp_ns"],
                                     source_kind=source_kind)
                    record_key = key, entity_key(entity) if entity else None
                    if record_key not in records:
                        if len(output) + len(records) >= MAX_SERIES:
                            row.update(status="partial", completeness="truncated", error="series_budget")
                            continue
                        digest = hashlib.sha256(json.dumps([query_id, record_key]).encode()).hexdigest()
                        records[record_key] = {
                            "series_id": digest, "entity": entity, "name": query_id,
                            "semantic_type": template.semantic_type, "unit": template.unit,
                            "source_unit": template.source_unit, "source_query": query_id, "labels": labels,
                            "conversion_version": "glide.prometheus.v1",
                            "native_cadence_ns": template.cadence * SECOND,
                            "lookback_ns": template.lookback * SECOND, "points": [],
                            "source_locator": {"source": "prometheus", "query_id": query_id, "labels": labels},
                        }
                    records[record_key]["points"].append(point)
                    row["accepted"] += 1
            for row in rows.values():
                if any(row.get(field) for field in (
                    "bad_rows", "bad_source_rows", "missing_source", "warning_count", "out_of_window",
                )):
                    row["status"] = "partial"
                elif row["status"] != "partial" and row["accepted"]:
                    row["status"] = "ok"
            if unassigned_rows:
                qualities.append(quality("prometheus", segment, None, query_id=query_id,
                                         status="partial", bad_rows=unassigned_rows))
            qualities.extend(rows.values())
        output.extend(records.values())
    return {"metrics": output, "quality": qualities, "source": []}
