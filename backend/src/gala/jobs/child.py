"""Fixed collection, baseline, verification, and narrowly bound agent Jobs."""

import errno
import hashlib
import json
import os
import sys
from pathlib import Path

from . import windows_job

JOB_LIMIT = 2 * 1024**2
RESULT_LIMIT = 64 * 1024
REPORT_FILES = ("graph.json", "report.json", "report.md", "run.json")
EXIT_CODES = {
    10: "execution_failed", 11: "storage_limit", 12: "resource_limit", 13: "deadline_exceeded",
    14: "artifact_corrupt", 15: "execution_unavailable",
}


class _InvalidArtifact(ValueError):
    pass


def await_start() -> bool:
    return windows_job.await_start(sys.stdin.fileno())


def read_json(path: Path, limit: int) -> dict:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Execution metadata size exceeded")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Execution metadata must be an object")
    return data


def read_job(path: Path) -> dict:
    from ..snapshot import _safe_path

    data = read_json(_safe_path(path), JOB_LIMIT)
    operation = data.get("operation")
    if operation not in ("collect", "diagnose", "verify", "agent"):
        raise ValueError("Unknown fixed stage operation")
    paths = ["result_path"]
    if operation != "verify":
        paths.append("output_path")
        quota = data.get("quota_bytes")
        if type(quota) is not int or not 0 <= quota <= (2 * 1024**2 if operation == "agent" else 5 * 1024**3):
            raise ValueError("Invalid stage output quota")
    if operation != "collect":
        paths.append("snapshot_path")
    elif not all(isinstance(data.get(key), dict) for key in ("config", "incident")):
        raise ValueError("Invalid collection request")
    if operation == "agent":
        paths.extend(("baseline_path", "db_path"))
        if "profile_path" in data:
            paths.append("profile_path")
        if not isinstance(data.get("deadline"), (int, float)) or not all(
                isinstance(data.get(name), dict) for name in ("run", "agent", "baseline_files")):
            raise ValueError("Invalid analysis request")
    for name in paths:
        raw = data[name]
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            raise ValueError("Stage paths must be absolute")
        data[name] = _safe_path(raw)
    if data["result_path"] == _safe_path(path) or data["result_path"].exists():
        raise ValueError("Stage result path must be unused")
    return data


def _manifest(path, expected=None):
    from ..artifacts import manifest

    try:
        return manifest(path, expected_sha=expected)
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise _InvalidArtifact("Invalid snapshot manifest or file layout") from error


def _snapshot_meta(path, expected=None):
    from ..artifacts import quality_flags
    from ..snapshot import load_snapshot

    manifest, digest = _manifest(path, expected)
    try:
        data = load_snapshot(path)
        _manifest(path, digest)
    except (OSError, ValueError) as error:
        raise _InvalidArtifact("Invalid snapshot contents") from error
    if data["snapshot_id"] != manifest["snapshot_id"] or data["content_digest"] != manifest["content_digest"]:
        raise _InvalidArtifact("Snapshot changed during validation")
    return {**{key: data[key] for key in ("snapshot_id", "content_digest", "incident", "window")},
            "manifest_sha256": digest, **quality_flags(data)}


def _diagnose(job):
    from ..report import diagnose_snapshot
    from ..snapshot import _safe_path

    snap = job["snapshot_path"]
    manifest, digest = _manifest(snap, job.get("manifest_sha256"))
    output = job["output_path"]
    try:
        diagnose_snapshot(snap, output, output_quota_bytes=job["quota_bytes"])
    except ValueError as error:
        if str(error) in {"report quota exceeded", "insufficient free space"}:
            raise
        raise _InvalidArtifact("Invalid snapshot or report references") from error
    _manifest(snap, digest)
    if {path.name for path in output.iterdir()} != set(REPORT_FILES):
        raise _InvalidArtifact("Unexpected report file layout")
    files = {}
    report = runtime = None
    try:
        for filename in REPORT_FILES:
            with _safe_path(output / filename).open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                if filename in {"report.json", "run.json"}:
                    limit = RESULT_LIMIT if filename == "run.json" else job["quota_bytes"]
                    raw = stream.read(min(size, limit) + 1)
                    if len(raw) != size or size > limit:
                        raise ValueError("Invalid report length")
                    file_hash = hashlib.sha256(raw).hexdigest()
                    if filename == "report.json":
                        report = json.loads(raw)
                    else:
                        runtime = json.loads(raw)
                    del raw
                else:
                    file_hash = hashlib.file_digest(stream, "sha256").hexdigest()
                files[filename] = {"sha256": file_hash, "bytes": size}
        if (report["schema_version"] != "glide.report.v1" or
                report["status"] not in {"provisional", "insufficient_evidence"} or
                any(report[key] != manifest[key] for key in ("snapshot_id", "content_digest"))):
            raise ValueError("Report does not match the verified snapshot")
        candidates = report["methods"]["deterministic_rrf_v1"]["ranking"][:5]
        return {"relative_path": ".", "snapshot_id": report["snapshot_id"],
                "content_digest": report["content_digest"], "manifest_sha256": digest,
                "status": report["status"], "files": files, "execution_id": runtime["run_id"],
                "quality_degraded": any(row["status"] in {"partial", "error"} for row in report["quality"]),
                "top_candidates": [item["entity"]["service_name"] for item in candidates]}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise _InvalidArtifact("Invalid generated report") from error


def _run(job):
    operation = job["operation"]
    if operation == "diagnose":
        return _diagnose(job)
    if operation == "verify":
        return {"relative_path": ".", **_snapshot_meta(job["snapshot_path"], job.get("manifest_sha256"))}
    if operation == "agent":
        from ..agent_runtime import execute_analysis

        return execute_analysis(job)
    from ..collect import collect_snapshot

    if job["quota_bytes"] < len(str(os.getpid())):
        raise ValueError("snapshot quota exceeded")
    from ..app_config import DISK_RESERVE

    path = collect_snapshot(job["config"], job["incident"], job["output_path"], quota_bytes=job["quota_bytes"],
                            disk_reserve_bytes=DISK_RESERVE)
    return {"relative_path": path.relative_to(job["output_path"]).as_posix(), **_snapshot_meta(path)}


def main(path: Path) -> int:
    if not await_start():
        return 15
    try:
        from ..snapshot import _write

        job = read_job(path)
        result = {"operation": job["operation"], **_run(job)}
        raw = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) > RESULT_LIMIT:
            return 10
        _write(job["result_path"], raw)
        return 0
    except TimeoutError:
        return 13
    except MemoryError:
        return 12
    except _InvalidArtifact:
        return 14
    except OSError as error:
        if error.errno in {errno.ENOSPC, errno.EDQUOT}:
            return 11
        if error.errno == errno.ENOMEM or getattr(error, "winerror", None) == 1455:
            return 12
        return 10
    except ValueError as error:
        if str(error) in {"report quota exceeded", "snapshot quota exceeded", "insufficient free space"}:
            return 11
        return 10


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
