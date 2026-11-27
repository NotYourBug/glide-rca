"""Read-only telemetry adapters for the frozen M1 sources."""

from collections.abc import Iterator

from ..models import normalize_hex_id

SECOND = 10**9
MODALITIES = {"prometheus": "metrics", "opensearch": "logs", "jaeger": "traces"}


def segments(window: dict) -> Iterator[tuple[str, int, int]]:
    yield "baseline", window["baseline_start_ns"], window["baseline_end_ns"]
    yield "anomaly", window["anomaly_start_ns"], window["as_of_ns"] + 1


def quality(source: str, segment: str, entity: dict | None, **facts) -> dict:
    return {
        "source": source,
        "modality": MODALITIES[source],
        "segment": segment,
        "entity": entity,
        "status": "empty",
        "completeness": "unknown",
        "visibility": "event_and_observed_time" if source == "opensearch" else "event_time_only",
        "total": None,
        "returned": 0,
        "accepted": 0,
        **facts,
    }


def hexadecimal_id(value, digits: int, *, optional: bool = False) -> str | None:
    if optional and (value is None or value == ""):
        return None
    return normalize_hex_id(value, digits)
