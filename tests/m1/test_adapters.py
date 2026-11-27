import asyncio
import gzip
import json
from pathlib import Path

import httpx
import pytest

from gala.adapters.http import BoundedHTTP, SourceError, validate_endpoint
from gala.adapters.jaeger import SEARCH_DEPTH, parse_trace, search_slices
from gala.adapters.opensearch import parse_hit, page_cursor
from gala.adapters.prometheus import metric_templates, parse_metric_points
from gala import collect
from gala.adapters import jaeger
from gala.collect import load_config
from gala.snapshot import load_snapshot
from gala.time_policy import format_ns


def test_public_config_is_loopback():
    config = load_config(Path("configs/m1.example.json"))
    assert config["environment_id"] == config["mapping"]["environment_id"]
    assert "payment" in config["services"]


@pytest.mark.parametrize(
    "url",
    ["http://evil.test:9090", "http://x@127.0.0.1:9090", "http://localhost:9090",
     "http://127.0.0.1:9090#fragment", "http://127.0.0.1:9090/api",
     "http://127.0.0.1:9191", "http://127.0.0.1:9090?", "http://127.0.0.1:9090\\path"],
)
def test_endpoint_is_fixed_loopback(url):
    with pytest.raises(ValueError):
        validate_endpoint("prometheus", url)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.read = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk


def test_http_retries_once_and_disables_redirects():
    async def run():
        calls = []

        def respond(request):
            calls.append(request)
            if request.url.path == "/retry" and len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            if request.url.path == "/redirect":
                return httpx.Response(307, headers={"Location": "http://evil.test/"})
            return httpx.Response(200, json={"data": 1})

        async with BoundedHTTP(transport=httpx.MockTransport(respond)) as client:
            assert await client.request("prometheus", "/retry") == {"data": 1}
            with pytest.raises(SourceError, match="http_307"):
                await client.request("prometheus", "/redirect")
        assert len(calls) == 3
        assert all(call.url.host == "127.0.0.1" for call in calls)

    asyncio.run(run())


def test_http_counts_decompressed_bytes_without_spending_anomaly_share():
    async def run():
        stream = Chunks(gzip.compress(b"x" * 300), b"must not read")
        replies = iter([
            httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream),
            httpx.Response(200, content=b'{"data": 1}'),
        ])
        transport = httpx.MockTransport(lambda _: next(replies))
        async with BoundedHTTP(response_limit=100, transport=transport) as client:
            with pytest.raises(SourceError, match="response_budget"):
                await client.request("prometheus", "/large")
            assert client.used["baseline"] == 40
            assert stream.read == 1
            assert await client.request("prometheus", "/small", segment="anomaly") == {"data": 1}

    asyncio.run(run())


def test_http_honors_shared_deadline_and_concurrency():
    async def run():
        entered = 0
        peak = 0
        event = asyncio.Event()

        async def respond(request):
            nonlocal entered, peak
            entered += 1
            peak = max(peak, entered)
            if peak == 2:
                event.set()
            try:
                await event.wait()
                await asyncio.sleep(0)
                if request.url.path == "/slow":
                    await asyncio.sleep(1)
                return httpx.Response(200, json={"data": 1})
            finally:
                entered -= 1

        loop = asyncio.get_running_loop()
        async with BoundedHTTP(deadline=loop.time() + 0.2, transport=httpx.MockTransport(respond)) as client:
            await asyncio.gather(*(client.request("prometheus", "/ready") for _ in range(4)))
            with pytest.raises(SourceError, match="deadline"):
                await client.request("prometheus", "/slow")
        assert peak == 2

    asyncio.run(run())


def test_source_vectors_require_fresh_underlying_samples_and_service_identity():
    source = [
        {"metric": {"service_name": "payment", "status_code": "OK"}, "values":
         [[100, "99.000000001"], [110, "99.000000001"], [120, "119"], [130, "131"]]},
        {"metric": {"service_name": "payment", "status_code": "ERROR"}, "values":
         [[100, "99"], [110, "99"], [120, "119"], [130, "129"]]},
        {"metric": {"service_name": "cart"}, "values": [[110, "109"]]},
    ]
    series = {"metric": {"service_name": "payment"}, "values":
              [[100, "0.5"], [110, "0.5"], [120, "0.5"], [130, "0.5"], [140, "0.5"]]}
    points, counters = parse_metric_points(series, source, "service_name", set())
    assert [point["timestamp_ns"] for point in points] == [100 * 10**9, 120 * 10**9]
    assert points[0]["source_timestamps"] == [99 * 10**9, 99 * 10**9 + 1]
    assert len(points[0]["source_samples"]) == 2
    assert all(point["request_count"] is None for point in points)
    assert counters["duplicates"] == 1
    assert counters["missing_source"] == 2
    templates = metric_templates(["payment"])
    assert "sum by (service_name, service_namespace)" in templates["error_ratio"].query
    assert "sum by (service_name, service_namespace, le)" in templates["latency_p95_ms"].query
    assert "container_cpu_usage_nanoseconds_total" in templates["cpu_percent"].query


def test_conflicting_repeated_source_vector_is_unavailable():
    labels = {"container_name": "ad", "host_name": "docker-desktop"}
    series = {"metric": labels, "values": [[100, "7"]]}
    underlying = [{"metric": labels, "values": [[100, value]]} for value in ("99", "98")]
    points, counters = parse_metric_points(series, underlying, "container_name", set())
    assert not points
    assert counters["bad_rows"] == counters["missing_source"] == 1


def test_red_source_vectors_keep_same_named_namespaces_separate():
    labels = {"service_name": "ad", "service_namespace": "demo"}
    series = {"metric": labels, "values": [[100, "7"]]}
    sources = [
        {"metric": {**labels, "status_code": "OK"}, "values": [[100, "99"]]},
        {"metric": {**labels, "service_namespace": "other"}, "values": [[100, "97"]]},
    ]
    points, _ = parse_metric_points(series, sources, "service_name", set())
    assert points[0]["source_timestamps"] == [99 * 10**9]


def test_log_parser_keeps_distinct_event_and_exporter_observation_times():
    hit = {
        "_id": "doc", "_index": "otel-logs-v2-example",
        "_source": {
            "@timestamp": "2026-11-27T00:00:00.000000007Z",
            "observedTimestamp": "2026-11-27T00:00:00.000000009Z",
            "resource": {"service.name": "checkout"},
            "severity": {"number": 17, "text": "ERROR"},
            "body": '{"message":"request failed"}',
        },
    }
    record = parse_hit(hit, lambda service, namespace, at_ns: {"service_name": service})
    assert record["observed_time_ns"] - record["event_time_ns"] == 2
    assert record["entity"]["service_name"] == "checkout"
    assert record["severity"] == {"number": 17, "text": "ERROR"}
    assert isinstance(record["body"], str)
    assert page_cursor([{"sort": [1, 7]}, {"sort": [1, 9]}], None) == [1, 9]
    with pytest.raises(ValueError, match="cursor"):
        page_cursor([{"sort": [1, 7]}, {"sort": [1, 7]}], None)


def test_jaeger_window_and_trace_integrity_are_explicit():
    second = 10**9
    assert list(search_slices(0, 31 * second)) == [(0, 30 * second), (30 * second, 31 * second)]
    assert SEARCH_DEPTH == 100
    span = {
        "traceId": "a", "spanId": "b", "parentSpanId": "c", "kind": 2,
        "startTimeUnixNano": str(7 * second), "endTimeUnixNano": str(8 * second),
        "status": {"code": 2},
    }
    payload = {"result": {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "ad"}}]},
        "scopeSpans": [{"spans": [span, span]}],
    }]}}
    records, counters = parse_trace(payload, lambda service, namespace, at_ns: {"service_name": service})
    assert len(records) == counters["duplicates"] == 1
    record = records[0]
    assert record["trace_id"] == "a".zfill(32)
    assert record["kind"] == "SERVER" and record["status_code"] == 2
    assert record["trace_complete"] is False
    assert record["population_complete"] is False
    assert json.dumps(record)


def test_jaeger_never_splits_a_trace_to_fill_remaining_budget(monkeypatch):
    second = 10**9
    span = {
        "traceId": "a", "spanId": "b", "kind": 2,
        "startTimeUnixNano": str(7 * second), "endTimeUnixNano": str(8 * second),
    }
    trace = {"result": {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "ad"}}]},
        "scopeSpans": [{"spans": [span, {**span, "spanId": "c", "parentSpanId": "b"}]}],
    }]}}

    class Client:
        def remaining(self, segment):
            return 500

        async def request(self, source, path, **options):
            if path == "/services":
                return {"services": ["ad"]}
            if options["segment"] == "baseline":
                return trace
            return {"error": {"httpCode": 404, "message": "No traces found"}}

    monkeypatch.setattr(jaeger, "SPAN_LIMITS", {"baseline": 1, "anomaly": 1})
    window = {"baseline_start_ns": 0, "baseline_end_ns": 10 * second,
              "anomaly_start_ns": 20 * second, "as_of_ns": 30 * second}
    state = asyncio.run(jaeger.fetch_traces(Client(), ["ad"], window, lambda *args: None))
    assert state["spans"] == []
    baseline = state["quality"][0]
    assert baseline["details_read"] == baseline["skipped"] == 1
    assert baseline["completeness"] == "truncated"
    anomaly = state["quality"][1]
    assert anomaly["status"] == "empty" and anomaly["search_slices"] == 1
    assert anomaly["completeness"] == "unknown"


def test_jaeger_retains_already_returned_error_as_evidence_when_detail_budget_ends():
    second = 10**9
    tau = 20 * second
    payload = {"result": {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "ad"}}]},
        "scopeSpans": [{"spans": [{
            "traceId": "a", "spanId": "b", "kind": 2, "status": {"code": 2},
            "startTimeUnixNano": str(tau), "endTimeUnixNano": str(tau + second),
        }]}],
    }]}}

    class Client:
        anomaly_bytes = 500

        def remaining(self, segment):
            return self.anomaly_bytes if segment == "anomaly" else 500

        async def request(self, source, path, **options):
            if path == "/services":
                return {"services": ["ad"]}
            assert path == "/traces"
            if options["segment"] == "anomaly":
                self.anomaly_bytes = 0
                return payload
            return {"error": {"httpCode": 404, "message": "No traces found"}}

    window = {"baseline_start_ns": 0, "baseline_end_ns": 10 * second,
              "anomaly_start_ns": tau, "as_of_ns": tau + 10 * second}
    state = asyncio.run(jaeger.fetch_traces(Client(), ["ad"], window, lambda *args: None))
    assert len(state["spans"]) == 1
    record = state["spans"][0]
    assert record["evidence_only"] and not record["population_complete"]
    assert record["source_locator"]["query_id"] == "trace_search_preview"
    assert state["quality"][1]["details_read"] == 0
    assert state["quality"][1]["evidence_only_accepted"] == 1


@pytest.mark.parametrize("pit_available", [True, False])
@pytest.mark.parametrize("source_namespace", ["opentelemetry-demo", "unmapped-namespace"])
def test_collect_publishes_blind_sources_and_unknown_jaeger_population(
    tmp_path, monkeypatch, pit_available, source_namespace,
):
    second = 10**9
    tau = 1_700_000_040 * second
    cutoff = tau + 40 * second
    config = load_config(Path("configs/m1.example.json"))
    config["services"] = ["ad"]
    anomaly_body = []
    log_reads = []
    closed = []
    details = []
    span = {
        "name": "GET service", "traceId": "abc", "spanId": "def", "kind": 2,
        "startTimeUnixNano": str(tau), "endTimeUnixNano": str(tau + second),
        "status": {"code": 2},
    }

    def result(spans):
        return {"result": {"resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "ad"}},
                {"key": "service.namespace", "value": {"stringValue": source_namespace}},
            ]},
            "scopeSpans": [{"spans": spans}],
        }]}}

    def hit(document, serial, observed):
        return {
            "_source": {"@timestamp": format_ns(tau), "observedTimestamp": format_ns(observed),
                        "body": "request error", "resource": {
                            "service.name": "ad", "service.namespace": source_namespace,
                        }},
            "_index": "otel-logs-v2-test", "_id": document, "sort": [tau, serial],
        }

    def respond(request):
        path, params = request.url.path, request.url.params
        if path == "/api/v1/status/buildinfo":
            return httpx.Response(200, json={"status": "success", "data": {"version": "3.10.0"}})
        if path == "/api/v1/query_range":
            start = int(params["start"].partition(".")[0])
            end = int(params["end"].partition(".")[0])
            assert params["end"] == f"{end}.000000000"
            assert (end - start) % int(params["step"]) == 0
            if "container_cpu_usage_nanoseconds_total" in params["query"]:
                value = str(start - 1) if params["query"].startswith("timestamp(") else "1.5"
                records = [{"metric": {"container_name": "ad", "host_name": "docker-desktop"},
                            "values": [[start, value]]}]
            else:
                records = []
            return httpx.Response(200, json={"status": "success",
                                  "data": {"resultType": "matrix", "result": records}})
        if request.url.port == 9200:
            if path == "/":
                return httpx.Response(200, json={"version": {"number": "3.7.0"}})
            if request.method == "DELETE":
                closed.append(json.loads(request.content))
                return httpx.Response(200, json={"pits": [{"successful": True}]})
            if path.endswith("point_in_time"):
                if not pit_available:
                    return httpx.Response(404, json={"message": "PIT unavailable"})
                return httpx.Response(200, json={"pit_id": "mock-pit", "_shards": {"failed": 0}})
            assert path == ("/_search" if pit_available else "/otel-logs-v2-*/_search")
            body = json.loads(request.content)
            log_reads.append(body)
            is_anomaly = body["query"]["bool"]["filter"][1]["range"]["@timestamp"]["gte"] == format_ns(tau)
            hits = []
            if is_anomaly:
                anomaly_body.append(body)
                hits = [hit("future", 2, cutoff + 1)] if body.get("search_after") else [hit("retained", 1, tau)]
            return httpx.Response(200, json={"timed_out": False, "_shards": {"failed": 0},
                                  "hits": {"hits": hits, "total": {"relation": "eq", "value": 2 if is_anomaly else 0}}})
        assert request.url.port == 8080
        if path.endswith("/services"):
            return httpx.Response(200, json={"services": ["ad"]})
        if path.endswith("/traces"):
            assert params["query.searchDepth"] == "100"
            assert params["query.rawTraces"] == "true"
            if params["query.startTimeMin"] == format_ns(tau):
                return httpx.Response(200, json=result([span]))
            return httpx.Response(404, json={"error": {"httpCode": 404, "message": "No traces found"}})
        assert params["rawTraces"] == "true"
        details.append(path)
        return httpx.Response(200, json=result([span]))

    class MockHTTP(BoundedHTTP):
        def __init__(self, endpoints, *, deadline):
            super().__init__(endpoints, deadline=deadline, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(collect, "BoundedHTTP", MockHTTP)
    incident = {"incident_id": "test-incident", "environment_id": "glide-demo", "protocol": "online",
                "incident_time_ns": tau, "created_at_ns": cutoff + 15 * second, "as_of_ns": cutoff}
    path = collect.collect_snapshot(config, incident, tmp_path)
    stored = load_snapshot(path)
    assert len(stored["metrics"]) == 1
    assert len(stored["metrics"][0]["points"]) == 2
    assert stored["metrics"][0]["points"][0]["source_samples"][0]["labels"]["host_name"] == "docker-desktop"
    assert len(stored["logs"]) == 1 and stored["logs"][0]["source_locator"]["document_id"] == "retained"
    assert len(stored["spans"]) == 1 and not stored["spans"][0]["population_complete"]
    log_entity = stored["logs"][0]["entity"]
    span_entity = stored["spans"][0]["entity"]
    if source_namespace == "opentelemetry-demo":
        assert log_entity is not None and log_entity == span_entity
        assert log_entity["service_name"] == "ad"
        assert log_entity["namespace_source"] == "source"
        assert log_entity["service_namespace"] == stored["metrics"][0]["entity"]["service_namespace"]
    else:
        assert log_entity is None and span_entity is None
        assert stored["metrics"][0]["entity"] is not None
    projected = {
        row["modality"]: row["payload"]
        for source in (path / "source").glob("*.jsonl")
        for line in source.read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line))
    }
    assert projected["logs"]["resource"]["service.namespace"] == source_namespace
    assert projected["spans"]["service.namespace"] == source_namespace
    assert all("error" not in row for row in stored["quality"] if row["source"] == "jaeger")
    assert len(details) == 1
    if pit_available:
        assert len(log_reads) == 3 and len(closed) == 2
        assert anomaly_body[1]["search_after"] == [tau, 1]
        assert any(
            row.get("future") == 1 for row in stored["quality"] if row["source"] == "opensearch"
        )
    else:
        assert len(log_reads) == 2 and not closed
        assert len(anomaly_body) == 1
        assert all(
            row["status"] == "partial" and row["completeness"] == "unknown"
            for row in stored["quality"] if row["source"] == "opensearch"
        )
    assert all("_id" not in sort_item for body in log_reads for sort_item in body["sort"])
