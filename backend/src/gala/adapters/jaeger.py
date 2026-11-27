"""Jaeger v3 time-sliced searches and whole-trace reads."""

from collections import deque

from ..time_policy import format_ns, parse_ns
from . import SECOND, hexadecimal_id, quality, segments
from .http import SourceError

SEARCH_DEPTH = 100
SLICE_NS = 30 * SECOND
SPAN_LIMITS = {"baseline": 8000, "anomaly": 12000}
KINDS = ("UNKNOWN", "INTERNAL", "SERVER", "CLIENT", "PRODUCER", "CONSUMER")


def search_slices(start: int, end: int):
    for left in range(start, end, SLICE_NS):
        yield left, min(end, left + SLICE_NS)


def _nano(value):
    if isinstance(value, str) and not (value.isascii() and value.isdecimal()):
        raise ValueError("Expected an OTLP decimal UnixNano value")
    return parse_ns(value)


def _attributes(value):
    if not isinstance(value, list):
        raise ValueError("Invalid OTLP attributes")
    attributes = {}
    for item in value:
        key = item["key"]
        tagged = item["value"]
        if not isinstance(key, str) or not isinstance(tagged, dict) or key in attributes:
            raise ValueError("Invalid OTLP attribute")
        for tag in ("stringValue", "intValue", "boolValue", "doubleValue"):
            if tag in tagged:
                raw = tagged[tag]
                attributes[key] = float(raw) if tag == "doubleValue" else raw
                break
    return attributes


def _resources(payload: dict) -> list:
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("resourceSpans"), list):
        raise SourceError("invalid_trace_response")
    return result["resourceSpans"]


def _batches(resources: list):
    for resource in resources:
        attributes = _attributes(resource.get("resource", {}).get("attributes", []))
        service = attributes.get("service.name")
        namespace = attributes.get("service.namespace")
        if (service is not None and not isinstance(service, str)
                or namespace is not None and not isinstance(namespace, str)):
            raise ValueError("Invalid trace identity")
        scopes = resource.get("scopeSpans", [])
        if not isinstance(scopes, list):
            raise ValueError("Invalid OTLP scope spans")
        for scope in scopes:
            spans = scope.get("spans", [])
            if not isinstance(spans, list):
                raise ValueError("Invalid OTLP spans")
            yield service, namespace, spans


def _parse_span(span, service, namespace, resolve):
    trace_id = hexadecimal_id(span["traceId"], 32)
    span_id = hexadecimal_id(span["spanId"], 16)
    parent_id = hexadecimal_id(span.get("parentSpanId"), 16, optional=True)
    start = _nano(span["startTimeUnixNano"])
    end = _nano(span["endTimeUnixNano"])
    if end < start:
        raise ValueError("Negative span duration")
    raw_kind = span.get("kind", 0)
    if type(raw_kind) is not int or not 0 <= raw_kind < len(KINDS):
        raise ValueError("Unrecognized OTLP span kind")
    status = span.get("status")
    if status is not None and not isinstance(status, dict):
        raise ValueError("Unrecognized OTLP status")
    status_code = status.get("code", 0) if status is not None else None
    if status_code is not None and (type(status_code) is not int or status_code not in (0, 1, 2)):
        raise ValueError("Unrecognized OTLP status code")
    links = span.get("links", [])
    if not isinstance(links, list):
        raise ValueError("Invalid OTLP span links")
    return {
        "entity": resolve(service, namespace, start) if service else None,
        "trace_id": trace_id, "span_id": span_id, "parent_span_id": parent_id,
        "kind": KINDS[raw_kind], "name": span.get("name"), "start_time_ns": start, "end_time_ns": end,
        "status_code": status_code, "status_encoding": "otlp", "source_resolution_ns": 1,
        "attributes": _attributes(span.get("attributes", [])),
        "links": [
            {"trace_id": hexadecimal_id(link["traceId"], 32), "span_id": hexadecimal_id(link["spanId"], 16)}
            for link in links
        ],
        "trace_complete": False, "completeness_reason": "unverified_instrumentation",
        "instrumentation_verified": False,
        "population_complete": False, "evidence_only": False,
        "source_locator": {"source": "jaeger", "trace_id": trace_id, "span_id": span_id},
        "source_payload": {
            "traceId": trace_id, "spanId": span_id, "parentSpanId": parent_id,
            "service.name": service, "service.namespace": namespace, "kind": raw_kind, "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end), "status": {"code": status_code},
        },
    }


def parse_trace(payload: dict, resolve, *, only_trace=None) -> tuple[list[dict], dict]:
    records = {}
    counters = {"returned": 0, "duplicates": 0, "conflicts": 0, "bad_rows": 0, "orphan_spans": 0}
    conflicts = set()
    try:
        for service, namespace, spans in _batches(_resources(payload)):
            for span in spans:
                try:
                    if only_trace is not None and hexadecimal_id(span["traceId"], 32) != only_trace:
                        continue
                    counters["returned"] += 1
                    record = _parse_span(span, service, namespace, resolve)
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                    counters["bad_rows"] += 1
                    continue
                key = record["trace_id"], record["span_id"]
                if key in conflicts:
                    counters["conflicts"] += 1
                elif key not in records:
                    records[key] = record
                elif records[key] == record:
                    counters["duplicates"] += 1
                else:
                    del records[key]
                    conflicts.add(key)
                    counters["conflicts"] += 1
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SourceError("invalid_trace_structure") from error
    for record in records.values():
        parent = record["parent_span_id"]
        if parent and (record["trace_id"], parent) not in records:
            counters["orphan_spans"] += 1
    return sorted(records.values(), key=lambda record: (
        record["start_time_ns"], record["trace_id"], record["span_id"],
    )), counters


def _discovered(payload, service, start, end):
    error = payload.get("error")
    if (isinstance(error, dict) and error.get("httpCode") == 404
            and error.get("message") == "No traces found" and "result" not in payload):
        return [], 0, {}, 0
    found = set()
    candidates = {}
    previews = {}
    bad_rows = 0
    try:
        for name, _, spans in _batches(_resources(payload)):
            for span in spans:
                try:
                    trace = hexadecimal_id(span["traceId"], 32)
                    timestamp = _nano(span["startTimeUnixNano"])
                    finish = _nano(span["endTimeUnixNano"])
                    if finish < timestamp:
                        raise ValueError("Negative search span duration")
                except (KeyError, TypeError, ValueError):
                    bad_rows += 1
                    continue
                found.add(trace)
                if name == service and start <= timestamp < end:
                    candidates[trace] = min(timestamp, candidates.get(trace, timestamp))
                    status = span.get("status")
                    code = status.get("code", 0) if isinstance(status, dict) else None
                    choices = [(1, (timestamp - finish, timestamp, trace))]
                    if code == 2:
                        choices.append((0, (timestamp, trace)))
                    elif code == 1:
                        choices.append((2, (timestamp, trace)))
                    for priority, key in choices:
                        if priority not in previews or key < previews[priority]:
                            previews[priority] = key
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SourceError("invalid_search_structure") from error
    return sorted(candidates, key=lambda trace: (candidates[trace], trace)), len(found), previews, bad_rows


async def probe_capabilities(client) -> dict:
    facts = {
        "source": "jaeger", "api": "v3", "version_expected": "2.19.0",
        "search_depth": SEARCH_DEPTH, "search_slice_seconds": 30,
        "stable_cursor": False, "instrumentation_verified": False, "raw_trace_query": True,
    }
    try:
        response = await client.request("jaeger", "/services")
        services = response.get("services")
        if not isinstance(services, list) or any(not isinstance(name, str) for name in services):
            raise SourceError("invalid_services")
        facts["available_service_count"] = len(set(services))
    except SourceError as error:
        facts["probe_error"] = error.code
    return facts


async def list_entities(client, services: list[str], resolve) -> list[dict]:
    response = await client.request("jaeger", "/services")
    listed = response.get("services")
    if not isinstance(listed, list) or any(not isinstance(name, str) for name in listed):
        raise SourceError("invalid_services")
    return [entity for service in sorted(set(listed).intersection(services))
            if (entity := resolve(service, None, None)) is not None]


def _reserve_trace(spans, limits, anomaly_start):
    normal = sum(span["start_time_ns"] < anomaly_start for span in spans)
    anomaly = len(spans) - normal
    if normal > limits["baseline"] or anomaly > limits["anomaly"]:
        return False
    limits["baseline"] -= normal
    limits["anomaly"] -= anomaly
    return True


async def fetch_traces(client, services: list[str], window: dict, resolve) -> dict:
    capabilities = await probe_capabilities(client)
    records = []
    seen = set()
    accepted = set()
    previews = {}
    limits = SPAN_LIMITS.copy()
    bounds = {segment: (start, end) for segment, start, end in segments(window)}
    queue = deque((segment, service) for service in services for segment in bounds)
    searches = {job: deque(search_slices(*bounds[job[0]])) for job in queue}
    pending = {job: deque() for job in queue}
    rows = {
        job: quality("jaeger", job[0], resolve(job[1], None, bounds[job[0]][0]),
                     selection="service_round_robin_time_then_trace_id",
                     population_complete=False, search_coverage="unknown",
                     planned_slices=len(searches[job]), search_slices=0,
                     discovered=0, details_read=0, skipped=0)
        for job in queue
    }
    while queue:
        job = queue.popleft()
        segment, service = job
        row = rows[job]
        if not limits[segment] or not client.remaining(segment):
            row["skipped"] += sum(trace not in seen for trace in pending[job])
            row.update(status="partial", completeness="truncated",
                       error="trace_budget" if not limits[segment] else "response_budget")
            continue
        if pending[job]:
            trace = pending[job].popleft()
            if trace in seen:
                row["already_seen_traces"] = row.get("already_seen_traces", 0) + 1
            else:
                seen.add(trace)
                try:
                    payload = await client.request("jaeger", f"/traces/{trace}", segment=segment,
                                                   params={"rawTraces": "true"})
                    spans, counts = parse_trace(payload, resolve)
                    if not spans or any(span["trace_id"] != trace for span in spans):
                        raise SourceError("detail_trace_mismatch")
                    row["details_read"] += 1
                    for key, value in counts.items():
                        row[key] = row.get(key, 0) + value
                    if not _reserve_trace(spans, limits, window["anomaly_start_ns"]):
                        row["skipped"] += 1
                        row.update(status="partial", completeness="truncated", error="trace_budget")
                    else:
                        accepted.add(trace)
                        records.extend(spans)
                        row["accepted"] += len(spans)
                        row["status"] = "partial"
                except SourceError as error:
                    row["skipped"] += 1
                    row["detail_failures"] = row.get("detail_failures", 0) + 1
                    row.update(status="partial", error=error.code)
        elif searches[job]:
            left, right = searches[job].popleft()
            try:
                payload = await client.request("jaeger", "/traces", segment=segment, allow_status=(404,),
                                               params={
                    "query.serviceName": service, "query.startTimeMin": format_ns(left),
                    "query.startTimeMax": format_ns(right), "query.searchDepth": SEARCH_DEPTH,
                    "query.rawTraces": "true",
                })
                trace_ids, found, choices, bad_rows = _discovered(payload, service, left, right)
                row["search_slices"] += 1
                row["discovered"] += found
                pending[job].extend(trace_ids)
                for priority, score in choices.items():
                    key = job, priority
                    if key not in previews or score < previews[key][0]:
                        previews[key] = score, payload
                if found >= SEARCH_DEPTH:
                    row.update(status="partial", completeness="truncated")
                if bad_rows:
                    row["status"] = "partial"
                    row["bad_search_rows"] = row.get("bad_search_rows", 0) + bad_rows
            except SourceError as error:
                row["search_failures"] = row.get("search_failures", 0) + 1
                row.update(status="partial" if row["search_slices"] else "error", error=error.code)
        if (pending[job] or searches[job]) and row.get("error") != "deadline":
            queue.append(job)
    for (job, _), (score, payload) in sorted(previews.items(), key=lambda item: (
        item[0][1], item[0][0], item[1][0],
    )):
        trace = score[-1]
        if trace in accepted:
            continue
        spans, counts = parse_trace(payload, resolve, only_trace=trace)
        if (not spans or counts["bad_rows"] or counts["conflicts"]
                or not _reserve_trace(spans, limits, window["anomaly_start_ns"])):
            continue
        accepted.add(trace)
        for span in spans:
            span.update(evidence_only=True, completeness_reason="search_preview_only")
            span["source_locator"]["query_id"] = "trace_search_preview"
        records.extend(spans)
        row = rows[job]
        row["evidence_only_accepted"] = row.get("evidence_only_accepted", 0) + len(spans)
    records.sort(key=lambda record: (record["start_time_ns"], record["trace_id"], record["span_id"]))
    return {"spans": records, "quality": list(rows.values()), "source": [capabilities]}
