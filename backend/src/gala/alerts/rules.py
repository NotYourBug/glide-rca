"""Frozen rule profile and UTC tick transitions."""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Literal

from gala.identity import resolve_entity
from gala.time_policy import SECOND

TICK_SECONDS = 30
LAG_SECONDS = 15
LOOKBACK_SECONDS = 60
MIN_REQUESTS = 20
ERROR_THRESHOLD = Decimal("0.05")
LATENCY_THRESHOLD = 1000
NAMESPACE = "glide.alert.span.metrics"
SOURCE_NAMESPACE = "opentelemetry-demo"
KIND = "SPAN_KIND_SERVER"
STATUS_LABEL = "status_code"
ERROR_STATUS = "STATUS_CODE_ERROR"
STATUSES = ("STATUS_CODE_UNSET", "STATUS_CODE_OK", ERROR_STATUS)
BUCKETS_MS = (2, 4, 6, 8, 10, 50, 100, 200, 400, 800, 1000, 1400, 2000, 5000, 10000, 15000)


@dataclass(frozen=True)
class Rule:
    id: str
    service: str
    metric: Literal["error", "latency"]


RULES = (
    Rule("frontend-server-error-rate", "frontend", "error"),
    Rule("checkout-server-error-rate", "checkout", "error"),
    Rule("payment-server-error-rate", "payment", "error"),
    Rule("frontend-server-p95-latency", "frontend", "latency"),
)


@dataclass(frozen=True)
class Profile:
    version: str
    digest: str
    rules: tuple[Rule, ...] = RULES


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("ascii")).hexdigest()


def load_profile(path: Path) -> Profile:
    try:
        content = path.read_bytes()
        raw = json.loads(content)
        version = raw.get("version") if isinstance(raw, dict) else None
        if not isinstance(version, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", version):
            raise ValueError
        fixed = {
            "version": version, "namespace": NAMESPACE, "source_namespace": SOURCE_NAMESPACE,
            "kind": KIND, "status_label": STATUS_LABEL, "statuses": list(STATUSES),
            "error_status": ERROR_STATUS, "duration_unit": "ms", "bucket_boundaries_ms": list(BUCKETS_MS),
            "flush_seconds": 10, "tick_seconds": TICK_SECONDS, "query_lag_seconds": LAG_SECONDS,
            "lookback_seconds": LOOKBACK_SECONDS, "min_requests": MIN_REQUESTS,
            "error_threshold": float(ERROR_THRESHOLD), "latency_threshold_ms": LATENCY_THRESHOLD,
            "rules": [{"id": rule.id, "service": rule.service, "metric": rule.metric} for rule in RULES],
        }
        if canonical(raw) != canonical(fixed):
            raise ValueError
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("Invalid frozen alert rule profile") from error
    return Profile(version, sha256(content).hexdigest())


def mapped_entity(config, rule, at_ns):
    if rule.service not in config.m1["services"]:
        return None
    return resolve_entity(rule.service, config.environment_id, config.m1["mapping"],
                          namespace=SOURCE_NAMESPACE, at_ns=at_ns)


@dataclass(frozen=True)
class Observation:
    status: Literal["hit", "normal", "unavailable", "insufficient_traffic"]
    reason: str | None = None
    request_estimate: float | None = None
    value: float | None = None


def error_observation(requests: Decimal, errors: Decimal | None) -> Observation:
    if errors is None:
        return Observation("unavailable", "error_series_missing", float(requests))
    return _threshold(requests, errors / requests if requests else Decimal(0), ERROR_THRESHOLD)


def latency_observation(requests: Decimal, p95_ms: Decimal | None) -> Observation:
    return _threshold(requests, p95_ms, LATENCY_THRESHOLD)


def _threshold(requests, value, threshold):
    if not isfinite(float(requests)) or (value is not None and not isfinite(float(value))):
        return Observation("unavailable", "nonfinite_value")
    if requests < MIN_REQUESTS:
        return Observation("insufficient_traffic", "insufficient_traffic", float(requests))
    if value is None:
        return Observation("unavailable", "invalid_histogram", float(requests))
    return Observation("hit" if value > threshold else "normal", request_estimate=float(requests),
                       value=float(value))


def advance(previous: dict, tick_ns: int, observation: Observation, *, epoch_changed=False):
    last_tick = previous.get("last_tick_ns", -1)
    if tick_ns <= last_tick:
        return previous, None
    contiguous = tick_ns - last_tick == TICK_SECONDS * SECOND and not epoch_changed
    firing = previous.get("firing", False)
    first_hit = previous.get("first_hit_at_ns") if firing or contiguous else None
    hits = previous.get("hit_count", 0) if contiguous else 0
    normals = previous.get("recovery_count", 0) if contiguous else 0
    event = None
    if observation.status == "hit":
        if not firing:
            first_hit = first_hit if hits else tick_ns
            hits += 1
            if hits == 2:
                event, firing = "firing", True
    elif not firing:
        first_hit = None
    if observation.status == "normal" and firing:
        normals += 1
        if normals == 3:
            event, firing = "resolved", False
    return previous | {
        "last_tick_ns": tick_ns, "firing": firing, "first_hit_at_ns": first_hit,
        "hit_count": hits if observation.status == "hit" and not firing else 0,
        "recovery_count": normals if observation.status == "normal" and firing else 0,
    }, event
