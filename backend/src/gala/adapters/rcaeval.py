"""Read blind RE2-OB observations from fixed-format, already opened Parquet streams."""

import json
import math
import re
import time
import uuid
from collections import Counter, defaultdict, deque
from statistics import median

import pyarrow as pa
import pyarrow.parquet as pq

from ..identity import EntityMapping, entity_key, resolve_entity
from ..models import normalize_hex_id
from ..time_policy import SECOND, parse_ns

REVISION = "afeacb11bcc94dadfd1c8f483ee4377b2b8b614e"
BYTE_LIMITS = {"baseline": 20 * 1024**2, "anomaly": 30 * 1024**2}
COUNT_LIMITS = {"logs": {"baseline": 800, "anomaly": 1200}, "spans": {"baseline": 8000, "anomaly": 12000}}
COLUMN_TYPES = {"cpu": "cpu", "mem": "memory", "error": "error_ratio", "latency-50": "latency",
                "latency-90": "latency", "workload": "throughput", "diskio": "unknown", "socket": "unknown"}
TRACE_TIME_FIELDS = ("startTime", "startTimeMillis", "duration", "statusCode")
TRACE_TEXT_FIELDS = ("traceID", "spanID", "parentSpanID", "serviceName", "operationName")


def _epoch(value, scale):
    if type(value) is not int:
        raise ValueError("RCAEval timestamp must be an exact integer")
    try:
        return parse_ns(value * scale)
    except ValueError as error:
        raise ValueError("RCAEval timestamp outside the range for the fixed source unit") from error


def _string_type(kind):
    return pa.types.is_string(kind) or pa.types.is_large_string(kind)


def _table(handle, integer, strings=(), nullable=()):
    file_id, stream = handle if isinstance(handle, tuple) else (uuid.uuid4().hex, handle)
    if not callable(getattr(stream, "read", None)) or not callable(getattr(stream, "seek", None)):
        raise ValueError("RCAEval adapter requires opened streams")
    if not isinstance(file_id, str) or re.fullmatch(r"[0-9a-f]{32}", file_id) is None:
        raise ValueError("RCAEval adapter requires opaque file IDs")
    table = pq.ParquetFile(stream, thrift_string_size_limit=20 * 1024**2, thrift_container_size_limit=1_000_000)
    fields = dict(zip(table.schema_arrow.names, table.schema_arrow.types, strict=True))
    for name, check in [(name, pa.types.is_int64) for name in integer] + [(name, _string_type) for name in strings]:
        if name not in fields or not (check(fields[name]) or (name in nullable and pa.types.is_null(fields[name]))):
            raise ValueError(f"RCAEval Parquet schema has incompatible {name}")
    if len(fields) != len(table.schema_arrow.names):
        raise ValueError("RCAEval Parquet schema has duplicate names")
    return table, file_id


class _Read:
    def __init__(self, window, mapping, deadline):
        self.window = window
        self.mapping = mapping
        self.deadline = deadline
        self.bytes = Counter()
        self.exhausted = set()
        self.quality = {}
        self.identities = {}
        self.time_varying_identities = any(entry.valid_from_ns is not None or entry.valid_to_ns is not None
                                           for entry in mapping.entries)

    def phase(self, time_ns):
        if not self.window["baseline_start_ns"] <= time_ns <= self.window["as_of_ns"]:
            return None
        return "anomaly" if time_ns >= self.window["anomaly_start_ns"] else "baseline"

    def rows(self, table, columns):
        index = 0
        for batch in table.iter_batches(batch_size=1024, columns=columns, use_threads=False):
            if time.monotonic() >= self.deadline:
                raise TimeoutError("RCAEval read deadline exceeded")
            if batch.nbytes > sum(BYTE_LIMITS.values()):
                raise ValueError("Decoded RCAEval batch exceeds the source byte budget")
            for row in batch.to_pylist():
                yield index, row
                index += 1

    def entity(self, source_name, timestamp, kind="service"):
        if not isinstance(source_name, str) or not source_name:
            return None
        key = (source_name, kind, timestamp if self.time_varying_identities else None)
        if key not in self.identities:
            self.identities[key] = resolve_entity(source_name, self.mapping.environment_id, self.mapping,
                                                  at_ns=timestamp, source_kind=kind)
        return self.identities[key]

    def counters(self, modality, phase, entity):
        key = (modality, phase, entity_key(entity) if entity else "")
        if key not in self.quality:
            self.quality[key] = (entity, Counter())
        return self.quality[key][1]

    def consume(self, phase, payload, counts):
        if phase in self.exhausted:
            counts["byte_truncated"] += 1
            return False
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if self.bytes[phase] + size > BYTE_LIMITS[phase]:
            self.exhausted.add(phase)
            counts["byte_truncated"] += 1
            return False
        self.bytes[phase] += size
        return True

    def summaries(self):
        populated = {key[:2] for key in self.quality}
        for modality in ("metrics", "logs", "spans"):
            for phase in BYTE_LIMITS:
                if (modality, phase) not in populated:
                    self.counters(modality, phase, None)
        output = []
        for (modality, phase, _), (entity, counts) in sorted(self.quality.items()):
            truncated = any(counts[field] for field in ("byte_truncated", "quota_skipped", "trace_skipped"))
            partial = truncated or bool(counts["bad_rows"] or counts["bad_status"])
            output.append({"source": "rcaeval", "modality": modality, "segment": phase, "entity": entity,
                           "status": "partial" if partial else "ok" if counts["accepted"] else "empty",
                           "completeness": "truncated" if truncated else "unknown", "total": None,
                           "visibility": "event_time_only", **counts})
        return output


def _read_metrics(table, file_id, state, columns, metadata):
    if any(not (pa.types.is_floating(table.schema_arrow.field(name).type)
                or pa.types.is_integer(table.schema_arrow.field(name).type)) for name in columns):
        raise ValueError("RCAEval metric schema contains a nonnumeric metric column")
    entities = {col: state.entity(col.rpartition("_")[0], state.window["anomaly_start_ns"]) for col in columns}
    columns.sort(key=lambda col: (entity_key(entities[col]) if entities[col] else "\uffff", col))
    for col in columns[200:]:
        state.counters("metrics", "baseline", entities[col])["quota_skipped"] += 1
    columns = columns[:200]
    state.consume("baseline", {"columns": columns}, state.counters("metrics", "baseline", None))
    results = defaultdict(list)
    times = []
    last = None
    for _, row in state.rows(table, ["time", *columns]):
        if row["time"] is None:
            state.counters("metrics", "unknown", None)["bad_rows"] += 1
            continue
        timestamp = _epoch(row["time"], SECOND)
        if timestamp > state.window["as_of_ns"]:
            continue
        if last is not None and timestamp <= last:
            raise ValueError("RCAEval metric timestamp is not strictly increasing")
        last = timestamp
        phase = state.phase(timestamp)
        if phase is None:
            continue
        if timestamp < state.window["baseline_end_ns"]:
            times.append(timestamp)
        counts = state.counters("metrics", phase, None)
        counts["returned"] += 1
        if not state.consume(phase, row, counts):
            continue
        counts["accepted"] += 1
        for col in columns:
            value = row[col]
            if type(value) not in (int, float) or not math.isfinite(value):
                counts["missing_or_nonfinite_points"] += 1
                continue
            results[col].append({"timestamp_ns": timestamp, "value": float(value), "source_timestamps": [timestamp],
                                 "request_count": None, "source_payload": {"time": row["time"], "value": value}})

    deltas = [right - left for left, right in zip(times, times[1:], strict=False)]
    cadence = int(median(deltas)) if deltas else None
    evidence = {"cadence_median_ns": cadence, "cadence_min_ns": min(deltas, default=None),
                "cadence_max_ns": max(deltas, default=None), "cadence_verified": bool(deltas)}
    series = []
    for no, col in enumerate(columns):
        series.append({"series_id": f"{file_id}-{no}", "entity": entities[col], "name": col,
                       "semantic_type": metadata.get(col.rpartition("_")[2], "unknown"),
                       "source_unit": "unknown", "unit": "unknown", "native_cadence_ns": cadence,
                       "lookback_ns": 0, "points": results[col], "quality": evidence,
                       "source_locator": {"source": "rcaeval", "file_id": file_id, "query_id": str(no)},
                       "source_payload": {"column": col}})
    return series


def _round_robin(rows, sort_key):
    queues = deque(deque(sorted(items, key=sort_key)) for _, items in sorted(rows.items()))
    while queues:
        queue = queues.popleft()
        yield queue.popleft()
        if queue:
            queues.append(queue)


def _read_logs(table, file_id, state):
    grouped = defaultdict(list)
    for i, row in state.rows(table, ["timestamp", "container_name", "message"]):
        if row["timestamp"] is None:
            state.counters("logs", "unknown", None)["bad_rows"] += 1
            continue
        when = _epoch(row["timestamp"], SECOND)
        phase = state.phase(when)
        if phase is None:
            continue
        entity = state.entity(row["container_name"], when, "container")
        counts = state.counters("logs", phase, entity)
        counts["returned"] += 1
        if not state.consume(phase, row, counts):
            continue
        if not isinstance(row["message"], str):
            counts["bad_rows"] += 1
            continue
        grouped[(phase, entity_key(entity) if entity else "")].append({
            "entity": entity, "event_time_ns": when, "observed_time_ns": None, "body": row["message"],
            "source_resolution_ns": SECOND, "source_locator": {"source": "rcaeval", "file_id": file_id, "row": i},
            "source_payload": row,
        })
    retained, totals = [], Counter()
    for row in _round_robin(grouped, lambda row: (row["event_time_ns"], row["source_locator"]["row"])):
        phase = state.phase(row["event_time_ns"])
        counts = state.counters("logs", phase, row["entity"])
        if totals[phase] >= COUNT_LIMITS["logs"][phase]:
            counts["quota_skipped"] += 1
            continue
        totals[phase] += 1
        counts["accepted"] += 1
        retained.append(row)
    return retained


def _span(row, i, timestamp, entity, file_id, raw_status):
    if _epoch(row["startTimeMillis"], 1_000_000) != timestamp // 1_000_000 * 1_000_000:
        raise ValueError("Trace timestamp disagrees with startTimeMillis")
    duration = _epoch(row["duration"], 1000)
    trace_id = normalize_hex_id(row["traceID"], 32)
    span_id = normalize_hex_id(row["spanID"], 16)
    parent_raw = row["parentSpanID"]
    parent = normalize_hex_id(parent_raw, 16) if parent_raw not in (None, "") else None
    return {"entity": entity, "trace_id": trace_id, "span_id": span_id, "parent_span_id": parent,
            "kind": "UNKNOWN", "name": row["operationName"], "start_time_ns": timestamp,
            "end_time_ns": parse_ns(timestamp + duration), "duration_ns": duration, "status_code": raw_status,
            "status_encoding": "grpc", "source_resolution_ns": 1000, "trace_complete": False,
            "instrumentation_verified": False, "population_complete": False,
            "completeness_reason": "fixed_source_has_no_span_kind_or_trace_population_guarantee",
            "source_locator": {"source": "rcaeval", "file_id": file_id, "row": i,
                               "trace_id": trace_id, "span_id": span_id}, "source_payload": row}


def _read_traces(table, file_id, state):
    groups = defaultdict(list)
    rejected = set()
    for i, row in state.rows(table, list(TRACE_TIME_FIELDS + TRACE_TEXT_FIELDS)):
        if row["startTime"] is None:
            state.counters("spans", "unknown", None)["bad_rows"] += 1
            continue
        timestamp = _epoch(row["startTime"], 1000)
        phase = state.phase(timestamp)
        if phase is None:
            continue
        entity = state.entity(row["serviceName"], timestamp)
        counts = state.counters("spans", phase, entity)
        counts["returned"] += 1
        try:
            trace_id = normalize_hex_id(row["traceID"], 32)
        except ValueError:
            counts["bad_rows"] += 1
            continue
        if not state.consume(phase, row, counts):
            rejected.add(trace_id)
            continue
        status = row["statusCode"]
        if status is not None and (type(status) is not int or not 0 <= status <= 16):
            counts["bad_status"] += 1
            status = None
        try:
            record = _span(row, i, timestamp, entity, file_id, status)
        except ValueError:
            counts["bad_rows"] += 1
            rejected.add(trace_id)
            continue
        if record["end_time_ns"] > state.window["as_of_ns"]:
            counts["future_incomplete_spans"] += 1
            continue
        groups[trace_id].append(record)

    by_service = defaultdict(list)
    for group in groups.values():
        first = min(group, key=lambda row: (row["start_time_ns"], row["span_id"]))
        entity = first["entity"]
        by_service[(state.phase(first["start_time_ns"]), entity_key(entity) if entity else "")].append((first, group))
    retained, totals = [], Counter()
    for first, group in _round_robin(by_service, lambda item: (item[0]["start_time_ns"], item[0]["trace_id"])):
        sizes = Counter(state.phase(row["start_time_ns"]) for row in group)
        fits = all(totals[phase] + count <= COUNT_LIMITS["spans"][phase] for phase, count in sizes.items())
        if first["trace_id"] in rejected or not fits:
            for row in group:
                state.counters("spans", state.phase(row["start_time_ns"]), row["entity"])["trace_skipped"] += 1
            continue
        totals.update(sizes)
        for row in group:
            state.counters("spans", state.phase(row["start_time_ns"]), row["entity"])["accepted"] += 1
        retained.extend(group)
    return retained


def read_case(handles: dict, window: dict, mapping: dict, *, deadline: float | None = None) -> dict:
    """Read only fixed-format telemetry, with opaque file/row identifiers and independent phase budgets."""
    if set(handles) != {"metrics", "logs", "traces"}:
        raise ValueError("RCAEval requires all three telemetry streams")
    metrics, metric_id = _table(handles["metrics"], ("time",))
    logs, log_id = _table(handles["logs"], ("timestamp",), ("container_name", "message"))
    traces, trace_id = _table(handles["traces"], TRACE_TIME_FIELDS, TRACE_TEXT_FIELDS,
                              nullable=("parentSpanID", "statusCode"))
    columns = [column for column in metrics.schema_arrow.names if column != "time"]
    if not columns or any("_" not in column for column in columns):
        raise ValueError("RCAEval metric schema requires service/metric columns")
    options = dict(mapping)
    telemetry = options.pop("telemetry", None)
    if telemetry is not None and any(telemetry.get(key) != value for key, value in {
        "dataset_revision": REVISION, "metric_timestamp_unit": "s", "log_timestamp_unit": "s",
        "log_source_resolution_ns": str(SECOND), "trace_timestamp_unit": "us", "trace_duration_unit": "us",
        "trace_start_time_check_unit": "ms", "metric_columns": COLUMN_TYPES,
    }.items()):
        raise ValueError("RCAEval mapping disagrees with the fixed source schema")
    state = _Read(window, EntityMapping.model_validate(options),
                  time.monotonic() + 240 if deadline is None else deadline)
    metric_rows = _read_metrics(metrics, metric_id, state, columns, COLUMN_TYPES)
    logs_rows = _read_logs(logs, log_id, state)
    traces_rows = _read_traces(traces, trace_id, state)
    return {"metrics": metric_rows, "logs": logs_rows, "spans": traces_rows, "quality": state.summaries()}
