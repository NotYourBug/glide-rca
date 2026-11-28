"""Bounded Prometheus reads and admission of native counter/histogram samples."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isfinite

from gala.adapters.http import BoundedHTTP, SourceError
from gala.time_policy import SECOND

from .rules import (
    BUCKETS_MS, ERROR_STATUS, KIND, LOOKBACK_SECONDS, NAMESPACE, SOURCE_NAMESPACE, STATUS_LABEL, STATUSES,
    Observation, digest, error_observation, latency_observation,
)

RESPONSE_BYTES = 10 * 1024 * 1024
SERIES_LIMIT = 5000
TICK_DEADLINE = 20
REQUEST_DEADLINE = 10
METRIC_PREFIX = NAMESPACE.replace(".", "_")
METRICS = {"calls": f"{METRIC_PREFIX}_calls_total",
           "bucket": f"{METRIC_PREFIX}_duration_milliseconds_bucket",
           "count": f"{METRIC_PREFIX}_duration_milliseconds_count"}
BOUNDS = (*map(Decimal, BUCKETS_MS), Decimal("Infinity"))


@dataclass(frozen=True)
class Batch:
    results: dict
    reason: str | None = None


async def fetch(endpoints, profile, tick_ns, *, transport=None, time_budget=TICK_DEADLINE) -> Batch:
    tick = tick_ns // SECOND
    query_range = f"[{LOOKBACK_SECONDS}s]"
    selectors = {}
    for kind, metric in METRICS.items():
        services = sorted({rule.service for rule in profile.rules if kind == "calls" or rule.metric == "latency"})
        # Include absent labels alongside the expected labels so a schema mismatch cannot hide a member.
        scope = (f'service_name=~"{"|".join(services)}",'
                 f'service_namespace=~"({SOURCE_NAMESPACE})?",'
                 'span_kind!~"SPAN_KIND_(UNSPECIFIED|INTERNAL|CLIENT|PRODUCER|CONSUMER)"')
        selectors[kind] = f"{metric}{{{scope}}}{query_range}"
    work = [
        (("overflow", "raw"), f'{{__name__=~"{METRIC_PREFIX}_.*",otel_metric_overflow="true"}}{query_range}'),
        (("writers", "derived"), "group by (collector_instance_id) "
         f"(present_over_time({METRICS['calls']}{query_range}))"),
    ]
    for kind, selector in selectors.items():
        function = "increase" if kind == "calls" else "rate"
        work.extend([((kind, "raw"), selector), ((kind, "derived"), f"{function}({selector})")])

    deadline = asyncio.get_running_loop().time() + min(TICK_DEADLINE, time_budget)
    slots = asyncio.Semaphore(2)
    async with BoundedHTTP(endpoints, deadline=deadline, response_limit=RESPONSE_BYTES,
                           transport=transport) as client:
        # Every alert response consumes the same budget. The M1 split applies to its own windows only.
        client.capacity = {"baseline": RESPONSE_BYTES, "anomaly": 0}

        async def query(expression, mode):
            try:
                async with asyncio.timeout_at(deadline), slots, asyncio.timeout(REQUEST_DEADLINE):
                    reply = await client.request("prometheus", "/api/v1/query", params={
                        "time": str(tick), "query": expression,
                    })
                if reply.get("warnings") or reply.get("infos"):
                    return "source_warning"
                data = reply.get("data")
                result_type = "matrix" if mode == "raw" else "vector"
                if (reply.get("status") != "success" or not isinstance(data, dict)
                        or data.get("resultType") != result_type or type(data.get("result")) is not list):
                    return "source_schema"
                if len(data["result"]) > SERIES_LIMIT:
                    return "series_limit"
                return data["result"]
            except TimeoutError:
                return "deadline"
            except SourceError as error:
                return error.code

        replies = await asyncio.gather(*(query(expression, key[1]) for key, expression in work))

    results = dict(zip((key for key, _ in work), replies, strict=True))
    if "response_budget" in replies:
        return Batch({}, "response_budget")
    if "series_limit" in replies:
        return Batch({}, "series_limit")
    if sum(len(rows) for (_, mode), rows in results.items()
           if mode == "raw" and isinstance(rows, list)) > SERIES_LIMIT:
        return Batch({}, "series_limit")
    overflow = results.pop(("overflow", "raw"))
    if overflow:
        return Batch({}, overflow if isinstance(overflow, str) else "cardinality_overflow")

    inventory = results.pop(("writers", "derived"))
    if isinstance(inventory, str):
        return Batch({}, inventory)
    writers = set()
    for row in inventory:
        labels = row.get("metric") if isinstance(row, dict) else None
        writer = labels.get("collector_instance_id") if isinstance(labels, dict) else None
        if not isinstance(writer, str) or not writer:
            return Batch({}, "writer_missing")
        writers.add(writer)
    for (_, mode), rows in results.items():
        if mode == "raw" and isinstance(rows, list):
            for row in rows:
                labels = row.get("metric") if isinstance(row, dict) else None
                writer = labels.get("collector_instance_id") if isinstance(labels, dict) else None
                if isinstance(writer, str) and writer:
                    writers.add(writer)
    return Batch(results, "mixed_writers" if len(writers) > 1 else None)


class Unavailable(Exception):
    pass


def _finite(value):
    if not isinstance(value, str) or len(value) > 64:
        raise Unavailable("source_schema")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise Unavailable("source_schema") from error
    if not number.is_finite() or not isfinite(float(number)) or number < 0:
        raise Unavailable("nonfinite_value")
    return number


def _series(rows, service, kind, *, raw, tick_ns):
    if isinstance(rows, str):
        raise Unavailable(rows)
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("metric"), dict):
            raise Unavailable("source_schema")
        labels = row["metric"]
        name = labels.get("service_name")
        if not isinstance(name, str) or not name:
            raise Unavailable("source_schema")
        if name != service:
            continue
        if (any(not isinstance(value, str) for value in labels.values())
                or labels.get("service_namespace") != SOURCE_NAMESPACE or labels.get("span_kind") != KIND
                or labels.get(STATUS_LABEL) not in STATUSES or labels.get("span_name")
                or ("le" in labels) != (kind == "bucket")):
            raise Unavailable("source_schema")
        if not labels.get("collector_instance_id"):
            raise Unavailable("writer_missing")
        if raw and labels.get("__name__") != METRICS[kind]:
            raise Unavailable("source_schema")
        key = tuple(sorted((label, value) for label, value in labels.items() if label != "__name__"))
        if key in result:
            raise Unavailable("duplicate_series")
        if raw:
            values = row.get("values")
            if not isinstance(values, list) or not values or row.get("histograms"):
                raise Unavailable("source_schema")
            result[key] = [_sample(sample, tick_ns) for sample in values]
        else:
            at_ns, value = _sample(row.get("value"), tick_ns)
            if at_ns != tick_ns or row.get("histogram"):
                raise Unavailable("source_schema")
            result[key] = value
    return result


def _sample(sample, tick_ns):
    if (not isinstance(sample, list) or len(sample) != 2
            or type(sample[0]) not in (int, Decimal)):
        raise Unavailable("source_schema")
    at_ns = sample[0] * SECOND
    if not tick_ns - LOOKBACK_SECONDS * SECOND < at_ns <= tick_ns or int(at_ns) != at_ns:
        raise Unavailable("sample_timestamp")
    return int(at_ns), _finite(sample[1])


def _admit(raw, previous, tick_ns):
    current = {}
    reason = None
    left = tick_ns - LOOKBACK_SECONDS * SECOND
    for key, values in raw.items():
        times = [at for at, _ in values]
        identifier = digest(key)
        last_at, last_value, reset = previous.get(identifier, (0, "0", 0))
        for index, (at, value) in enumerate(values):
            if index and value < values[index - 1][1]:
                reset = max(reset, at)
            if at == last_at and value != Decimal(last_value):
                reason = reason or "revised_sample"
        if last_at and times[0] > last_at and values[0][1] < Decimal(last_value):
            reset = max(reset, times[0])
        newest, current_value = values[-1]
        if newest >= last_at:
            current[identifier] = [newest, str(current_value), reset]
        else:
            current[identifier] = [last_at, last_value, reset]
        if len(times) < 4 or times[-1] - times[0] < 40 * SECOND:
            reason = reason or "sample_coverage"
        elif any(first >= second for first, second in zip(times, times[1:])):
            reason = reason or "sample_timestamp"
        elif tick_ns - newest > 20 * SECOND or newest <= last_at:
            reason = reason or "stale_sample"
        elif reset > left:
            reason = reason or "counter_reset"
    if previous.keys() - current.keys():
        reason = "series_disappeared"
    return previous | current, reason


def _histogram_p95(raw, derived):
    groups = {}
    for key in raw["bucket"]:
        labels = dict(key)
        boundary = labels.pop("le")
        try:
            bound = Decimal("Infinity") if boundary == "+Inf" else _finite(boundary)
        except Unavailable as error:
            raise Unavailable("invalid_histogram") from error
        group = groups.setdefault(tuple(sorted(labels.items())), {})
        if bound in group:
            raise Unavailable("invalid_histogram")
        group[bound] = key
    if groups.keys() != raw["count"].keys() or groups.keys() != raw["calls"].keys():
        raise Unavailable("histogram_series_mismatch")
    totals = dict.fromkeys(BOUNDS, Decimal(0))
    for base, buckets in groups.items():
        if buckets.keys() != set(BOUNDS):
            raise Unavailable("histogram_boundaries")
        inf = buckets[BOUNDS[-1]]
        count = raw["count"][base]
        if raw["bucket"][inf] != count or derived["bucket"][inf] != derived["count"][base]:
            raise Unavailable("invalid_histogram")
        earlier = []
        previous_rate = Decimal(0)
        count_times = [at for at, _ in count]
        for bound in BOUNDS:
            key = buckets[bound]
            samples = raw["bucket"][key]
            rate = derived["bucket"][key]
            if (count_times != [at for at, _ in samples] or rate < previous_rate
                    or any(left[1] > right[1] for left, right in zip(earlier, samples))):
                raise Unavailable("invalid_histogram")
            earlier = samples
            previous_rate = rate
            totals[bound] += rate
    # Prometheus classic histogram interpolation, after rejecting malformed buckets.
    rank = totals[BOUNDS[-1]] * Decimal("0.95")
    if not rank:
        return None
    low, previous = Decimal(0), Decimal(0)
    for bound in BOUNDS[:-1]:
        cumulative = totals[bound]
        if cumulative >= rank and cumulative > previous:
            return low + (bound - low) * (rank - previous) / (cumulative - previous)
        low, previous = bound, cumulative
    return BOUNDS[-2]


def observe(rule, batch: Batch, tick_ns: int, source: dict):
    if batch.reason:
        return Observation("unavailable", batch.reason), source, False
    state = source
    changed = False
    try:
        kinds = ("calls",) if rule.metric == "error" else ("calls", "bucket", "count")
        raw = {kind: _series(batch.results[(kind, "raw")], rule.service, kind, raw=True, tick_ns=tick_ns)
               for kind in kinds}
        labels = [dict(key) for rows in raw.values() for key in rows]
        if not labels:
            raise Unavailable("series_missing")
        writer = digest(labels[0]["collector_instance_id"])
        replacing = source.get("writer") not in (None, writer)
        epoch = source.get("warming", {}) if replacing else source
        if epoch.get("writer") != writer:
            epoch = {}
        previous = epoch.get("members", {})
        members = {}
        quality = None
        for kind, rows in raw.items():
            members[kind], reason = _admit(rows, previous.get(kind, {}), tick_ns)
            quality = quality or reason or (None if rows else "series_missing")
        count = sum(map(len, members.values()))
        if count > SERIES_LIMIT or epoch.get("member_limit"):
            limited = epoch | {"writer": writer, "member_limit": True}
            state = source | {"warming": limited} if replacing else limited
            raise Unavailable("series_limit")
        next_epoch = {"writer": writer, "members": members}
        if replacing:
            # Keep seen members of the candidate until the old epoch can be retired.
            retainable = count + sum(map(len, source.get("members", {}).values())) <= SERIES_LIMIT
            state = source | {"warming": next_epoch if retainable else {"writer": writer, "member_limit": True}}
        else:
            state = next_epoch
        if quality:
            raise Unavailable("writer_warming" if replacing and quality == "sample_coverage" else quality)
        derived = {kind: _series(batch.results[(kind, "derived")], rule.service, kind, raw=False,
                                 tick_ns=tick_ns) for kind in kinds}
        if any(raw[kind].keys() != derived[kind].keys() for kind in kinds):
            raise Unavailable("series_mismatch")
        calls = derived["calls"]
        requests = sum(calls.values(), Decimal(0))
        if not isfinite(float(requests)):
            raise Unavailable("nonfinite_value")
        if rule.metric == "error":
            errors = [value for key, value in calls.items() if dict(key)[STATUS_LABEL] == ERROR_STATUS]
            observation = error_observation(requests, sum(errors, Decimal(0)) if errors else None)
        else:
            observation = latency_observation(requests, _histogram_p95(raw, derived))
        state = next_epoch
        changed = replacing
    except Unavailable as error:
        observation = Observation("unavailable", str(error))
    return observation, state, changed
