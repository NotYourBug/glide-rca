"""Verify the fixed six RCAEval cases and publish their blind diagnostic inputs."""

import hashlib
import json
import os
import re
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import httpx
import pyarrow as pa

from ..adapters.rcaeval import REVISION, read_case
from ..snapshot import _contained, _safe_path, _write, canonical_bytes, publish_snapshot
from ..time_policy import SECOND, parse_ns, resolve_window

SOURCE = "phamquiluan/RCAEval"
CASE_IDS = {
    "re2ob_checkoutservice_cpu_1", "re2ob_currencyservice_mem_1", "re2ob_emailservice_disk_1",
    "re2ob_productcatalogservice_delay_1", "re2ob_recommendationservice_loss_1", "re2ob_checkoutservice_socket_1",
}
TELEMETRY = {"metrics": "metrics.parquet", "logs": "logs.parquet", "traces": "traces.parquet"}
FILES = {*TELEMETRY.values(), "inject_time.txt"}


def _catalog(path):
    value = json.loads(_safe_path(path).read_bytes())
    if (value.get("schema_version"), value.get("dataset"), value.get("revision")) != (
        "glide.m1-catalog.v1", SOURCE, REVISION,
    ):
        raise ValueError("The catalog must use the fixed M1 RCAEval revision")
    cases = value["cases"]
    if len(cases) != 6 or {item["source_case"] for item in cases} != CASE_IDS:
        raise ValueError("The catalog must include exactly the six fixed M1 cases")
    for case in cases:
        if (case["repeat"] != 1 or set(case["files"]) != FILES
                or not all(isinstance(case[field], str) and case[field] for field in ("root_service", "fault_type"))):
            raise ValueError("Invalid fixed case metadata")
        for file, item in case["files"].items():
            if type(item["bytes"]) is not int or not 0 < item["bytes"] <= 50 * 1024**2:
                raise ValueError("Invalid expected size for a fixed case file")
            if file == "inject_time.txt" and item["bytes"] > 64:
                raise ValueError("Fixed incident-onset file exceeds its size limit")
            for field, width in (("sha256", 64), ("git_blob_sha1", 40)):
                if field in item and not re.fullmatch(rf"[0-9a-f]{{{width}}}", item[field]):
                    raise ValueError("Invalid catalog file hash")
    mapping_path = Path(path).parent / value["mapping"]
    mapping = json.loads(_safe_path(mapping_path).read_bytes())
    if mapping.get("environment_id") != "re2-ob" or mapping.get("telemetry", {}).get("dataset_revision") != REVISION:
        raise ValueError("The catalog must use the fixed RE2-OB identity and timestamp mapping")
    return cases, mapping


def _hash_file(path, expected):
    size = expected["bytes"]
    if path.stat().st_size != size:
        raise ValueError(f"Unexpected size for {path.name}")
    git_sha1 = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
    sha256 = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha256.update(block)
            git_sha1.update(block)
    actual = sha256.hexdigest()
    if "sha256" in expected and actual != expected["sha256"]:
        raise ValueError(f"Upstream SHA-256 mismatch for {path.name}")
    if "git_blob_sha1" in expected and git_sha1.hexdigest() != expected["git_blob_sha1"]:
        raise ValueError(f"Upstream Git blob hash mismatch for {path.name}")
    scheme = "upstream_lfs_sha256" if "sha256" in expected else (
        "upstream_git_blob_sha1" if "git_blob_sha1" in expected else "tofu"
    )
    return {"bytes": size, "sha256": actual, "verification": scheme}


def _acquire(client, path, source_case, expected):
    if path.exists():
        return _hash_file(path, expected)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _safe_path(path.parent / f".download-{uuid.uuid4().hex}")
    try:
        url = f"https://huggingface.co/datasets/{SOURCE}/resolve/{REVISION}/{source_case}/{path.name}"
        with client.stream("GET", url) as response, temporary.open("xb") as stream:
            response.raise_for_status()
            size = 0
            deadline = time.monotonic() + 60
            for block in response.iter_bytes(64 * 1024):
                size += len(block)
                if size > expected["bytes"]:
                    raise ValueError(f"Download exceeds fixed size for {path.name}")
                if time.monotonic() >= deadline:
                    raise TimeoutError("RCAEval download exceeded its deadline")
                stream.write(block)
            stream.flush()
            os.fsync(stream.fileno())
        provenance = _hash_file(temporary, expected)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _hash_file(path, expected)
        return provenance
    finally:
        temporary.unlink(missing_ok=True)


def _disjoint(*roots):
    for index, root in enumerate(roots):
        if any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots[index + 1:]):
            raise ValueError("Quarantine, blind snapshots, and private scores need disjoint directories")


def prepare_cases(catalog, quarantine_root, blind_root, score_root) -> dict:
    """Keep the six case IDs and verified source manifests private; publish only blind observations."""
    cases, mapping = _catalog(catalog)
    quarantine, blind, private = map(_safe_path, (quarantine_root, blind_root, score_root))
    _disjoint(quarantine, blind, private)
    source_root = quarantine if quarantine.name == REVISION else quarantine / REVISION
    labels = [{"case_id": uuid.uuid4().hex, "environment_id": "re2-ob",
               "service_namespace": mapping["default_namespace"],
               **{key: case[key] for key in ("source_case", "root_service", "fault_type", "repeat")}} for case in cases]
    labels_path = private / "labels.json"
    _write(_safe_path(labels_path), canonical_bytes({"schema_version": "glide.labels.v1", "cases": labels}))

    results = []
    with httpx.Client(timeout=10, follow_redirects=True, max_redirects=5, trust_env=False) as client:
        for case, label in zip(cases, labels, strict=True):
            case_id = label["case_id"]
            result = {"case_id": case_id, "acquisition_status": "error", "import_status": "not_attempted",
                      "snapshot_path": None, "files": {}}
            results.append(result)
            try:
                paths = {name: _contained(source_root, f"{case['source_case']}/{name}") for name in case["files"]}
                for name in sorted(paths):
                    result["files"][name] = _acquire(client, paths[name], case["source_case"], case["files"][name])
                result["acquisition_status"] = "ok"
            except (OSError, ValueError, httpx.HTTPError) as error:
                result["acquisition_error"] = f"{type(error).__name__}: {error}"
                continue

            deadline = time.monotonic() + 240
            result["import_status"] = "error"
            try:
                timestamp = paths["inject_time.txt"].read_text(encoding="ascii").strip()
                if not re.fullmatch(r"[0-9]+", timestamp):
                    raise ValueError("Expected exact Unix seconds for the known onset")
                incident = {"incident_id": case_id, "environment_id": "re2-ob", "protocol": "known_onset",
                            "incident_time_ns": parse_ns(int(timestamp) * SECOND)}
                window = resolve_window(incident)
                with ExitStack() as stack:
                    handles = {type_: (uuid.uuid4().hex, stack.enter_context(paths[name].open("rb")))
                               for type_, name in TELEMETRY.items()}
                    telemetry = read_case(handles, window, mapping, deadline=deadline)
                data = {"schema_version": "glide.snapshot.v1", "snapshot_id": case_id,
                        "incident": incident, "window": window, "entities": [],
                        "policy": {"dataset_revision": REVISION, "mapping_version": mapping["version"]}, **telemetry}
                if time.monotonic() >= deadline:
                    raise TimeoutError("RCAEval import deadline exceeded before publication")
                result["snapshot_path"] = publish_snapshot(data, blind, deadline=deadline)
                result["import_status"] = "ok"
            except (OSError, ValueError, pa.ArrowException) as error:
                result["import_error"] = f"{type(error).__name__}: {error}"

    _write(_safe_path(private / "preparation.json"), canonical_bytes({
        "revision": REVISION,
        "cases": [{**row, "snapshot_path": str(row["snapshot_path"]) if row["snapshot_path"] else None}
                  for row in results],
    }))
    return {"labels_path": labels_path, "cases": results}
