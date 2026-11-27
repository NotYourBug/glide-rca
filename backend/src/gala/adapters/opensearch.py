"""OpenSearch v2 log reads and independently verified PIT page cursors."""

import re
from collections import deque

from ..time_policy import format_ns, parse_ns
from . import hexadecimal_id, quality, segments
from .http import SourceError

INDEX_PATTERN = "/otel-logs-v2-*"
PIT_PATH = "/_search/point_in_time"
SEARCH_PATH = "/_search"
PAGE_SIZE = 100
LOG_LIMITS = {"baseline": 800, "anomaly": 1200}


def parse_hit(hit: dict, resolve) -> dict:
    source, index, document = hit["_source"], hit["_index"], hit["_id"]
    if (not isinstance(index, str) or not index.startswith("otel-logs-v2-")
            or not isinstance(document, str) or not document):
        raise ValueError("Invalid log source locator")
    event = parse_ns(source["@timestamp"])
    raw_observed = source.get("observedTimestamp")
    observed = None if raw_observed is None else parse_ns(raw_observed)
    resource = source["resource"]
    service = resource.get("service.name")
    namespace = resource.get("service.namespace")
    if not isinstance(service, str) or (namespace is not None and not isinstance(namespace, str)):
        raise ValueError("Invalid log identity")
    severity = source.get("severity", {})
    if not isinstance(severity, dict):
        raise ValueError("Invalid log severity")
    severity = {key: severity[key] for key in ("number", "text") if key in severity}
    attributes = source.get("attributes", {})
    if not isinstance(attributes, dict):
        raise ValueError("Invalid log attributes")
    body = source["body"]
    if not isinstance(body, str):
        raise ValueError("Expected an SS4O body string")
    trace_id = hexadecimal_id(source.get("traceId"), 32, optional=True)
    span_id = hexadecimal_id(source.get("spanId"), 16, optional=True)
    return {
        "entity": resolve(service, namespace, event), "event_time_ns": event,
        "observed_time_ns": observed,
        "observed_time_source": "exporter_generated" if observed is not None else None,
        "source_resolution_ns": 1,
        "severity": severity, "body": body, "attributes": attributes,
        "trace_id": trace_id, "span_id": span_id,
        "source_locator": {"source": "opensearch", "index": index, "document_id": document},
        "source_payload": {
            "@timestamp": source["@timestamp"], "observedTimestamp": raw_observed,
            "severity": severity, "body": body,
            "resource": {"service.name": service, "service.namespace": namespace},
            "traceId": source.get("traceId"), "spanId": source.get("spanId"),
        },
    }


def page_cursor(hits: list[dict], previous: list | None) -> list | None:
    for hit in hits:
        sort = hit.get("sort")
        if (not isinstance(sort, list) or len(sort) != 2
                or type(sort[0]) not in (int, str) or type(sort[1]) is not int
                or (previous is not None and (type(sort[0]) is not type(previous[0]) or sort <= previous))):
            raise ValueError("OpenSearch page cursor is missing or unstable")
        previous = sort
    return previous


async def probe_capabilities(client) -> dict:
    facts = {"source": "opensearch", "index_family": "otel-logs-v2-*",
             "observation_semantics": "exporter_generated"}
    try:
        response = await client.request("opensearch", "/")
        version = response.get("version")
        number = version.get("number") if isinstance(version, dict) else None
        if isinstance(number, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", number):
            facts["version"] = number
    except SourceError as error:
        facts["probe_error"] = error.code
    return facts


async def list_entities(client, services: list[str], resolve) -> list[dict]:
    return [entity for service in services if (entity := resolve(service, None, None)) is not None]


def _body(service, start, end, as_of, size, pit, cursor):
    body = {
        "size": size, "track_total_hits": True,
        "sort": [{"@timestamp": {"order": "asc"}}],
        "_source": [
            "@timestamp", "observedTimestamp", "body", "severity", "resource",
            "attributes", "traceId", "spanId",
        ],
        "query": {"bool": {"filter": [
            {"term": {"resource.service.name.keyword": service}},
            {"range": {"@timestamp": {"gte": format_ns(start), "lte": format_ns(end - 1)}}},
            {"bool": {"should": [
                {"range": {"observedTimestamp": {"lte": format_ns(as_of)}}},
                {"bool": {"must_not": [{"exists": {"field": "observedTimestamp"}}]}},
            ], "minimum_should_match": 1}},
        ]}},
    }
    if pit:
        body["pit"] = {"id": pit, "keep_alive": "1m"}
        body["sort"].append({"_shard_doc": {"order": "asc"}})
    if cursor is not None:
        body["search_after"] = cursor
    return body


def _hits(response):
    hits = response.get("hits")
    shards = response.get("_shards")
    if (not isinstance(hits, dict) or not isinstance(hits.get("hits"), list)
            or not isinstance(shards, dict) or type(shards.get("failed")) is not int
            or type(response.get("timed_out")) is not bool):
        raise SourceError("invalid_search")
    total = hits.get("total")
    exact_total = None
    if isinstance(total, dict) and total.get("relation") == "eq":
        count = total.get("value")
        if type(count) is int and count >= len(hits["hits"]):
            exact_total = count
    valid = not response["timed_out"] and not shards["failed"] and not response.get("terminated_early")
    return hits["hits"], exact_total, valid


async def fetch_logs(client, services: list[str], window: dict, resolve) -> dict:
    records = []
    qualities = []
    capabilities = await probe_capabilities(client)
    keys = set()
    for segment, start, end in segments(window):
        limit = LOG_LIMITS[segment]
        pit = None
        pit_ids = set()
        try:
            created = await client.request(
                "opensearch", INDEX_PATTERN + PIT_PATH, method="POST", segment=segment,
                params={"keep_alive": "1m", "allow_partial_pit_creation": "false"},
            )
            shards = created.get("_shards")
            pit_id = created.get("pit_id")
            if isinstance(pit_id, str) and pit_id and len(pit_id) <= 16384:
                pit_ids.add(pit_id)
            if pit_ids and isinstance(shards, dict) and shards.get("failed") == 0:
                pit = pit_id
            else:
                raise SourceError("invalid_pit")
        except SourceError as error:
            capabilities[f"{segment}_pit_error"] = error.code
        rows = {
            service: quality("opensearch", segment, resolve(service, None, start),
                             bad_rows=0, duplicates=0, out_of_window=0, future=0, pages=0)
            for service in services
        }
        queue = deque((name, None, pit) for name in services)
        try:
            while queue:
                service, cursor, active_pit = queue.popleft()
                row = rows[service]
                if not limit:
                    row.update(status="partial", completeness="truncated", error="log_budget")
                    continue
                try:
                    response = await client.request(
                        "opensearch", SEARCH_PATH if active_pit else INDEX_PATTERN + SEARCH_PATH,
                        method="POST", segment=segment,
                        body=_body(service, start, end, window["as_of_ns"], min(PAGE_SIZE, limit),
                                   active_pit, cursor),
                    )
                    hits, exact_total, valid = _hits(response)
                except SourceError as error:
                    if active_pit and cursor is None and error.status in (400, 404, 410):
                        row["pit_error"] = error.code
                        queue.appendleft((service, None, None))
                    else:
                        row.update(status="partial" if row["pages"] or error.code == "response_budget" else "error",
                                   error=error.code)
                        if error.code == "response_budget":
                            row["completeness"] = "truncated"
                    continue
                renewed = response.get("pit_id")
                if active_pit and isinstance(renewed, str) and renewed and len(renewed) <= 16384:
                    active_pit = renewed
                    pit_ids.add(renewed)
                if row["pages"] and row["total"] != exact_total:
                    valid = False
                row["pages"] += 1
                row["returned"] += len(hits)
                row["total"] = exact_total
                try:
                    next_cursor = page_cursor(hits, cursor) if active_pit else None
                except (AttributeError, ValueError):
                    next_cursor = None
                    row["pit_error"] = "unstable_cursor"
                for hit in hits:
                    try:
                        record = parse_hit(hit, resolve)
                    except (TypeError, AttributeError, KeyError, ValueError):
                        row["bad_rows"] += 1
                        continue
                    event = record["event_time_ns"]
                    observed = record["observed_time_ns"]
                    if event > window["as_of_ns"] or observed is not None and observed > window["as_of_ns"]:
                        row["future"] += 1
                        continue
                    if not start <= event < end or record["source_payload"]["resource"]["service.name"] != service:
                        row["out_of_window"] += 1
                        continue
                    locator = record["source_locator"]
                    key = locator["index"], locator["document_id"]
                    if key in keys:
                        row["duplicates"] += 1
                        continue
                    if not limit:
                        row.update(status="partial", completeness="truncated", error="log_budget")
                        break
                    if observed is None:
                        row["visibility"] = "event_time_only"
                        row["missing_observation_time"] = row.get("missing_observation_time", 0) + 1
                    keys.add(key)
                    records.append(record)
                    limit -= 1
                    row["accepted"] += 1
                if not valid:
                    row.update(status="partial", error="incomplete_search")
                elif not active_pit or (hits and next_cursor is None):
                    row.update(status="partial", pagination="bounded_single_page")
                elif active_pit and exact_total is not None and row["returned"] == exact_total:
                    capabilities[f"{segment}_pit_verified"] = bool(hits) or capabilities.get(
                        f"{segment}_pit_verified", False,
                    )
                    if any(row[key] for key in ("bad_rows", "duplicates", "out_of_window", "future")):
                        row["status"] = "partial"
                    elif row["completeness"] != "truncated":
                        row.update(status="ok" if row["accepted"] else "empty", completeness="complete")
                elif not hits:
                    row.update(status="partial", error="unknown_total")
                else:
                    row.update(status="partial", pagination="pit_search_after")
                    queue.append((service, next_cursor, active_pit))
        finally:
            if pit_ids:
                try:
                    await client.request("opensearch", PIT_PATH, method="DELETE", segment=segment,
                                         body={"pit_id": sorted(pit_ids)})
                except SourceError as error:
                    capabilities[f"{segment}_pit_close_error"] = error.code
        qualities.extend(rows.values())
    records.sort(key=lambda record: (
        record["event_time_ns"], record["source_locator"]["index"],
        record["source_locator"]["document_id"],
    ))
    return {"logs": records, "quality": qualities, "source": [capabilities]}
