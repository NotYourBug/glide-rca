"""Replay the M2 rule state machine from source time, before labels exist in scope."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import json

import pyarrow.parquet as pq

from ..adapters.rcaeval import REVISION
from ..alerts.rules import (ERROR_THRESHOLD, LAG_SECONDS, LATENCY_THRESHOLD, LOOKBACK_SECONDS, MIN_REQUESTS,
                            RULES, TICK_SECONDS, Observation, advance)
from ..identity import entity_key
from ..snapshot import _digest, _safe_path
from ..time_policy import SECOND, parse_ns, resolve_window

SERVICE_MAP = {"frontend": "frontend", "checkout": "checkoutservice", "payment": "paymentservice"}
SOURCE_CONTRACT = {
    "metric_clock": "unix_seconds", "span_clock": "unix_microseconds", "server_identity": "unverified",
    "request_count_unit": "unverified", "error_status_population": "unverified",
    "counter_reset_semantics": "unverified", "p95_ms": "unverified",
}
REPLAY_RULES = tuple((rule, entity_key({"environment_id": "re2-ob", "service_namespace": "default",
                                       "service_name": SERVICE_MAP[rule.service]})) for rule in RULES)
MAX_TICKS = 24 * 60 * 60 // TICK_SECONDS


def load_profile(path: Path) -> str:
    with _safe_path(path).open("rb") as stream:
        raw = stream.read(8193)
    expected = {
        "schema_version": "glide.m3.rcaeval-alert-profile.v1", "dataset_revision": REVISION,
        "environment_id": "re2-ob", "namespace": "default", "services": SERVICE_MAP,
        "tick_seconds": TICK_SECONDS, "lookback_seconds": LOOKBACK_SECONDS, "query_lag_seconds": LAG_SECONDS,
        "min_requests": MIN_REQUESTS, "error_threshold": float(ERROR_THRESHOLD),
        "latency_threshold_ms": LATENCY_THRESHOLD, "consecutive_hit_ticks": 2,
        "consecutive_recovery_ticks": 3, "source_contract": SOURCE_CONTRACT,
    }
    if len(raw) > 8192 or json.loads(raw) != expected:
        raise ValueError("invalid_frozen_re2_alert_profile")
    return sha256(raw).hexdigest()


def event_order(event):
    return (parse_ns(event["firing_tick_ns"]), event["rule_id"], event["entity_key"], event["event_id"])


def replay_ticks(case_id, start_ns, stop_ns, observe_at):
    """Read a verified SLI adapter at consecutive UTC ticks using each tick's available source prefix.

    observe_at(rule, left_ns, tick_ns) returns (Observation, epoch_changed).
    """
    start_ns, stop_ns = parse_ns(start_ns), parse_ns(stop_ns)
    step = TICK_SECONDS * SECOND
    start_tick = (start_ns + step - 1) // step * step
    if stop_ns < start_ns or (stop_ns - start_tick) // step >= MAX_TICKS:
        raise ValueError("replay_source_time_range")
    counts, events, states, active = Counter(), [], {}, {}
    for tick in range(start_tick, stop_ns + 1, step):
        for rule, entity in REPLAY_RULES:
            left = tick - LOOKBACK_SECONDS * SECOND
            if left < start_ns:
                observation, changed = Observation("unavailable", "sample_coverage"), False
            else:
                observation, changed = observe_at(rule, left, tick)
            counts[observation.status] += 1
            states[rule.id], transition = advance(states.get(rule.id, {}), tick, observation, epoch_changed=changed)
            if transition == "firing":
                event_id = _digest(["m3-alert-replay-v1", case_id, str(tick), rule.id, entity])[:32]
                incident = {"incident_id": event_id, "environment_id": "re2-ob", "protocol": "online",
                            "incident_time_ns": tick, "created_at_ns": tick + LAG_SECONDS * SECOND}
                try:
                    window = resolve_window(incident)
                except ValueError:
                    window = None
                event = {"event_id": event_id, "rule_id": rule.id, "entity_key": entity,
                         "firing_tick_ns": tick, "first_hit_ns": states[rule.id]["first_hit_at_ns"],
                         "recovered_ns": None, "window_ready": window is not None and
                         window["ready_at_ns"] <= stop_ns + LAG_SECONDS * SECOND}
                active[rule.id] = event
                events.append(event)
            elif transition == "resolved":
                active.pop(rule.id)["recovered_ns"] = tick
    return {"status": "available" if any(counts[key] for key in ("hit", "normal", "insufficient_traffic")) else "unavailable",
            "observation_counts": dict(counts), "events": sorted(events, key=event_order)}


def inspect_fixed_case(paths):
    """Audit whether the immutable RE2 format can supply verified M2 observations."""
    schema = {}
    for key in ("metrics", "traces"):
        with paths[key].open("rb") as stream:
            fields = pq.ParquetFile(stream, thrift_string_size_limit=20 * 1024**2,
                                    thrift_container_size_limit=1_000_000).schema_arrow.names
        schema[key] = set(fields)
    reasons = ["server_identity_unverified", "request_count_unit_unverified", "error_status_population_unverified",
               "counter_reset_semantics_unverified", "p95_unverified"]
    if "time" not in schema["metrics"] or not {"startTime", "startTimeMillis"} <= schema["traces"]:
        reasons.append("source_clock_columns_missing")
    return {"status": "unavailable", "reasons": reasons, "observation_counts": {}, "events": []}
