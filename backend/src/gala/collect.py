"""Collect the frozen M1 Demo signals and publish a blind snapshot."""

import asyncio
import json
import re
import time
from pathlib import Path
from uuid import uuid4

from .adapters import jaeger, opensearch, prometheus
from .adapters.http import DEFAULT_ENDPOINTS, IO_TIMEOUT, MAX_RESPONSE_BYTES, BoundedHTTP, validate_endpoint
from .identity import EntityMapping, resolve_entity
from .models import IncidentInput
from .normalize import normalize_data
from .snapshot import publish_snapshot
from .time_policy import SECOND, resolve_window

CAPTURE_SECONDS = 240
PUBLICATION_RESERVE_SECONDS = 15
_SERVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _validate_config(config: dict) -> dict:
    if not isinstance(config, dict) or set(config) != {"environment_id", "endpoints", "services", "mapping"}:
        raise ValueError("Configuration must specify environment_id, endpoints, services and mapping")
    services = config["services"]
    if (not isinstance(services, list) or not services or any(
            not isinstance(service, str) or not _SERVICE.fullmatch(service) for service in services)
            or len(set(services)) != len(services) or len(services) > 200):
        raise ValueError("Services must be a nonempty list of unique Demo service names")
    endpoints = config["endpoints"]
    if not isinstance(endpoints, dict) or set(endpoints) != set(DEFAULT_ENDPOINTS):
        raise ValueError("Configuration must name the three fixed telemetry endpoints")
    mapping = EntityMapping.model_validate(config["mapping"])
    if mapping.environment_id != config["environment_id"]:
        raise ValueError("Collection and mapping environments must match")
    mapped_names = {entry.source_name for entry in mapping.entries if entry.source_kind == "service"}
    if not set(services) <= mapped_names:
        raise ValueError("All selected services must be present in the explicit mapping")
    return {
        "environment_id": mapping.environment_id, "services": sorted(services),
        "mapping": mapping.model_dump(),
        "endpoints": {name: validate_endpoint(name, url) for name, url in endpoints.items()},
    }


def load_config(path: Path) -> dict:
    path = Path(path)
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("mapping"), str):
        raise ValueError("Configuration requires a relative mapping file")
    mapping_path = Path(config["mapping"])
    if mapping_path.is_absolute() or mapping_path.drive or ".." in mapping_path.parts:
        raise ValueError("Mapping must be a relative file within the configuration directory")
    resolved = (path.parent / mapping_path).resolve()
    if not resolved.is_relative_to(path.parent.resolve()):
        raise ValueError("Mapping resolves outside the configuration directory")
    config["mapping"] = json.loads(resolved.read_text(encoding="utf-8"))
    return _validate_config(config)


async def _capture(config: dict, incident: dict, window: dict, deadline: float) -> dict:
    table = EntityMapping.model_validate(config["mapping"])

    def resolve(service, namespace, at_ns, *, source_kind="service"):
        return resolve_entity(service, incident["environment_id"], table, namespace=namespace,
                              at_ns=at_ns, source_kind=source_kind)

    services = config["services"]
    network_deadline = deadline - PUBLICATION_RESERVE_SECONDS
    async with asyncio.timeout_at(deadline), BoundedHTTP(config["endpoints"], deadline=network_deadline) as client:
        metric_capabilities, metrics, logs, traces = await asyncio.gather(
            prometheus.probe_capabilities(client),
            prometheus.fetch_metrics(client, services, window, resolve),
            opensearch.fetch_logs(client, services, window, resolve),
            jaeger.fetch_traces(client, services, window, resolve),
        )
    entities = [
        entity for service in services
        if (entity := resolve(service, None, incident["incident_time_ns"])) is not None
    ]
    quality = metrics["quality"] + logs["quality"] + traces["quality"]
    return {
        "schema_version": "glide.snapshot.v1", "snapshot_id": str(uuid4()),
        "incident": incident, "window": window, "entities": entities,
        "metrics": metrics["metrics"], "logs": logs["logs"], "spans": traces["spans"],
        "quality": quality,
        "policy": {
            "mapping_version": table.version, "window_version": incident["window_policy_version"],
            "services": services,
            "source_capabilities": [metric_capabilities, *logs["source"], *traces["source"]],
            "limits": {
                "capture_seconds": CAPTURE_SECONDS, "diagnosis_seconds": 60, "concurrency": 2,
                "publication_reserve_seconds": PUBLICATION_RESERVE_SECONDS,
                "io_seconds": IO_TIMEOUT, "retries": 1, "metrics": prometheus.MAX_SERIES,
                "spans_by_segment": jaeger.SPAN_LIMITS, "logs_by_segment": opensearch.LOG_LIMITS,
                "response_bytes": MAX_RESPONSE_BYTES, "response_bytes_by_segment": client.capacity,
            },
            "response_bytes_used": client.used,
            "network_deadline_reached": any(row.get("error") == "deadline" for row in quality),
        },
    }


def collect_snapshot(config: dict, incident: dict, data_root: Path, *, quota_bytes=5 * 1024**3,
                     disk_reserve_bytes=0) -> Path:
    config = _validate_config(config)
    request = IncidentInput.model_validate(incident).model_dump()
    if request["protocol"] != "online" or request["environment_id"] != config["environment_id"]:
        raise ValueError("Collection requires an online incident in the configured environment")
    window = resolve_window(request)
    while (wait_ns := window["ready_at_ns"] - time.time_ns()) > 0:
        time.sleep(min(60, wait_ns / SECOND))
    deadline = time.monotonic() + CAPTURE_SECONDS
    data = asyncio.run(_capture(config, request, window, deadline))
    data = normalize_data(data)
    if time.monotonic() >= deadline:
        raise TimeoutError("Collection reached its deadline before snapshot publication")
    return publish_snapshot(data, Path(data_root), quota_bytes=quota_bytes, deadline=deadline,
                            disk_reserve_bytes=disk_reserve_bytes)
