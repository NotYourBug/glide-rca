"""Read or copy only verified, registered blind artifacts."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
import hashlib
import json
import os
import re
import shutil
import stat
import time
from uuid import uuid4

from .app_config import DISK_RESERVE, QUOTA_BYTES
from .identity import entity_key
from .snapshot import COLLECTIONS, MAX_RAW_BYTES, _contained, _digest, _safe_path, _write, canonical_bytes

PREVIEW_BYTES = 64 * 1024
EVALUATION_PREFIX = "m3-eval/"
EVALUATION_QUOTA = 20 * 1024**3


def store_root(config, *, evaluation=False):
    return config.eval_root if evaluation else config.store


def artifact_path(config, relative):
    if relative.startswith(EVALUATION_PREFIX):
        return _contained(_safe_path(config.eval_root), relative.removeprefix(EVALUATION_PREFIX))
    return _contained(_safe_path(config.store), relative)


def artifact_relative(config, path, *, evaluation=False):
    relative = path.relative_to(store_root(config, evaluation=evaluation)).as_posix()
    return EVALUATION_PREFIX + relative if evaluation else relative


def _inventory(root, *, deadline=None, progress=None):
    root = _safe_path(root)

    def fail(error):
        raise error

    for current, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        _check_progress(deadline, progress)
        parent = _safe_path(current)
        for names, is_directory in ((dirs, True), (files, False)):
            for name in names:
                _check_progress(deadline, progress)
                path = parent / name
                info = path.lstat()
                valid = stat.S_ISDIR(info.st_mode) if is_directory else stat.S_ISREG(info.st_mode)
                if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("invalid_artifact_file")
                if not is_directory:
                    yield path


def manifest(path, *, expected_sha=None, deadline=None, progress=None):
    _check_progress(deadline, progress)
    path = _safe_path(path)
    descriptor = _safe_path(path / "manifest.json")
    with descriptor.open("rb") as stream:
        raw = stream.read(2 * 1024**2 + 1)
    sha = hashlib.sha256(raw).hexdigest()
    if len(raw) > 2 * 1024**2 or expected_sha and sha != expected_sha:
        raise ValueError("artifact_corrupt")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or len(data["files"]) > 25000:
        raise ValueError("artifact_corrupt")
    expected = {"manifest.json"}
    for entry in data["files"]:
        _check_progress(deadline, progress)
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("artifact_corrupt")
        name = entry["path"]
        if (name in expected or type(entry.get("bytes")) is not int
                or not 0 <= entry["bytes"] <= 2 * MAX_RAW_BYTES
                or not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("sha256")))):
            raise ValueError("artifact_corrupt")
        if not _contained(path, name).is_file():
            raise ValueError("artifact_corrupt")
        expected.add(name)
    if {file.relative_to(path).as_posix() for file in _inventory(path, deadline=deadline, progress=progress)} != expected:
        raise ValueError("artifact_corrupt")
    return data, sha


def snapshot_path(config, row, *, deadline=None, progress=None):
    path = artifact_path(config, row["relative_path"])
    value, _ = manifest(path, expected_sha=row["manifest_sha256"], deadline=deadline, progress=progress)
    if value.get("snapshot_id") != row["snapshot_id"] or value.get("content_digest") != row["content_digest"]:
        raise ValueError("artifact_corrupt")
    return path


def verified_bytes(path, descriptor):
    size = descriptor["bytes"]
    if type(size) is not int or not 0 <= size <= 2 * MAX_RAW_BYTES:
        raise ValueError("artifact_corrupt")
    with _safe_path(path).open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != descriptor["sha256"]:
        raise ValueError("artifact_corrupt")
    return data


def available_bytes(config, *, evaluation=False, deadline=None, progress=None):
    root = store_root(config, evaluation=evaluation)
    quota = EVALUATION_QUOTA if evaluation else QUOTA_BYTES
    used = sum(path.stat().st_size for path in _inventory(root, deadline=deadline, progress=progress))
    return max(0, min(quota - used, shutil.disk_usage(root).free - DISK_RESERVE))


def _check_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("snapshot_registration_deadline")


def _check_progress(deadline, progress):
    _check_time(deadline)
    if progress is not None:
        progress()


def _verify_import(config, source, sha, deadline):
    from .jobs.executor import ExecutionError, execute, job_name

    _check_time(deadline)
    token = uuid4().hex
    root = _safe_path(config.state / "jobs" / "import" / token)
    root.mkdir(parents=True)
    spec = root / "verify.json"
    _write(spec, canonical_bytes({"operation": "verify", "snapshot_path": str(source),
                                  "manifest_sha256": sha, "result_path": str(root / "result.json")}))
    try:
        return execute(spec, job_name(config.store, token, 1), deadline, lambda: True)
    except ExecutionError as exc:
        if exc.code == "artifact_corrupt":
            raise ValueError("artifact_corrupt") from None
        if exc.code == "deadline_exceeded":
            raise TimeoutError("snapshot_registration_deadline") from None
        raise


def register(config, db, source, *, evaluation=False):
    from sqlalchemy import update

    from .storage import models as m, repository as r
    from .storage.db import file_lock

    deadline = time.monotonic() + 60
    source = _safe_path(source)
    store = _safe_path(store_root(config, evaluation=evaluation))
    blind = _safe_path(config.eval_root / "blind")
    prepared = evaluation and source != blind and source.is_relative_to(blind)
    roots = (config.store,) if prepared else (config.store, config.eval_root)
    if (any(source.is_relative_to(root) or root.is_relative_to(source) for root in roots)
            or any(p.startswith(".pending-") for p in source.parts)):
        raise ValueError("invalid_snapshot_source")
    source_meta, source_sha = manifest(source, deadline=deadline)
    with file_lock(config.state / "store.lock"):
        from .jobs.worker import _old_jobs

        _old_jobs(config, db)
        data = _verify_import(config, source, source_sha, deadline)
        sid, digest = data["snapshot_id"], data["content_digest"]
        with db.read() as conn:
            existing = r.one(conn, m.snapshots, sid)
        if existing:
            if existing["content_digest"] != digest or existing["manifest_sha256"] != source_sha:
                raise ValueError("snapshot_id_conflict")
            existing_path = artifact_path(config, existing["relative_path"])
            _verify_import(config, existing_path, source_sha, deadline)
            _check_time(deadline)
            if not existing["registered"]:
                with db.write() as conn:
                    conn.execute(update(m.snapshots).where(m.snapshots.c.snapshot_id == sid).values(registered=True))
            return {"snapshot_id": sid, "content_digest": digest}
        manifest_file = source / "manifest.json"
        manifest_bytes = manifest_file.stat().st_size
        required = manifest_bytes + sum(x["bytes"] for x in source_meta["files"])
        store.mkdir(parents=True, exist_ok=True)
        if required > available_bytes(config, evaluation=evaluation):
            raise RuntimeError("storage_limit")
        imports = _safe_path(store / "imports")
        imports.mkdir(exist_ok=True)
        import_id = uuid4().hex
        pending = imports / (".pending-" + import_id)
        pending.mkdir()
        for item in [*source_meta["files"], {"path": "manifest.json", "bytes": manifest_bytes, "sha256": source_sha}]:
            _check_time(deadline)
            incoming, outgoing = _contained(source, item["path"]), _contained(pending, item["path"])
            outgoing.parent.mkdir(parents=True, exist_ok=True)
            remaining = item["bytes"]
            checksum = hashlib.sha256()
            with incoming.open("rb") as original, outgoing.open("xb") as replica:
                while remaining:
                    _check_time(deadline)
                    chunk = original.read(min(remaining, 256 * 1024))
                    if not chunk:
                        raise ValueError("artifact_corrupt")
                    checksum.update(chunk)
                    replica.write(chunk)
                    remaining -= len(chunk)
                if original.read(1) or checksum.hexdigest() != item["sha256"]:
                    raise ValueError("artifact_corrupt")
                replica.flush()
                os.fsync(replica.fileno())
        data = _verify_import(config, pending, source_sha, deadline)
        _check_time(deadline)
        if shutil.disk_usage(store).free < DISK_RESERVE:
            raise RuntimeError("storage_limit")
        final = imports / import_id
        os.rename(pending, final)
        status = {key: data[key] for key in ("all_sources_unavailable", "quality_degraded")}
        row = {"snapshot_id": sid, "content_digest": digest, "manifest_sha256": source_sha,
               "relative_path": artifact_relative(config, final, evaluation=evaluation),
               "incident": data["incident"], "window": data["window"], "validated_at_ns": time.time_ns(),
               "registered": True, **status}
        with db.write() as conn:
            _check_time(deadline)
            conn.execute(m.snapshots.insert().values(**row))
        return {"snapshot_id": sid, "content_digest": digest}


def quality_flags(data):
    quality = data["quality"]
    statuses = {"metrics": [], "logs": [], "spans": []}
    for row in quality:
        if row["source"] != "normalization":
            aliases = {"metric": "metrics", "log": "logs", "span": "spans", "traces": "spans"}
            modality = aliases.get(row["modality"], row["modality"])
            if modality in statuses:
                statuses[modality].append(row["status"])
    records = data["logs"] or data["spans"] or any(row["points"] for row in data["metrics"])
    return {
        "all_sources_unavailable": not records and all(
            group and all(value in ("error", "unsupported") for value in group) for group in statuses.values()),
        "quality_degraded": any(q["status"] in ("partial", "error") for q in quality),
    }


def read_report(config, row, name):
    if name not in ("report.json", "graph.json", "report.md", "run.json"):
        raise ValueError("invalid_artifact")
    base = artifact_path(config, row["relative_path"])
    return verified_bytes(_contained(base, name), row["files"][name])


ANALYSIS_FILES = ("analysis.json", "analysis.md", "facts.jsonl", "manifest.json")
ANALYSIS_LIMIT = 2 * 1024**2


def read_analysis(config, row, name="analysis.json"):
    if name not in ANALYSIS_FILES or set(row["files"]) != set(ANALYSIS_FILES):
        raise ValueError("invalid_analysis_file")
    if (sum(item["bytes"] for item in row["files"].values()) > ANALYSIS_LIMIT
            or row["files"]["analysis.json"]["bytes"] > 1024**2):
        raise ValueError("artifact_corrupt")
    return verified_bytes(_contained(artifact_path(config, row["relative_path"]), name), row["files"][name])


def validate_analysis(config, row, snapshot, *, run_id, baseline_hash, deadline):
    from .agent.report import _fact_index, _references
    from .time_policy import parse_ns

    payload = {name: read_analysis(config, row, name) for name in ANALYSIS_FILES}
    report, index = (json.loads(payload[name]) for name in ("analysis.json", "manifest.json"))
    expected = {"snapshot_id": snapshot["snapshot_id"], "content_digest": snapshot["content_digest"],
                "baseline_hash": baseline_hash}
    if (index != {"schema_version": "glide.agent-manifest.v1", **expected,
                  "files": {name: row["files"][name] for name in ANALYSIS_FILES if name != "manifest.json"}}
            or report["schema_version"] != "glide.agent-report.v1" or report["run_id"] != run_id
            or any(report[key] != value for key, value in expected.items())
            or any(report[key] != row[key] for key in ("status", "model_status"))
            or report["ranking"][:6] != row["top_candidates"]
            or canonical_bytes(report["window"]) != canonical_bytes(snapshot["window"])):
        raise ValueError("artifact_corrupt")
    bounds = tuple(parse_ns(report["window"][key]) for key in ("baseline_start_ns", "as_of_ns"))
    facts = _fact_index((json.loads(line) for line in payload["facts.jsonl"].splitlines()),
                        expected["snapshot_id"], expected["content_digest"], bounds)
    if not set(_references(report)) <= facts.keys():
        raise ValueError("artifact_corrupt")
    remaining = {parent for fact in facts.values() for parent in fact["parent_ids"]}
    if remaining:
        path = snapshot_path(config, snapshot)
        meta, _ = manifest(path, expected_sha=snapshot["manifest_sha256"], deadline=deadline)
        item = next(entry for entry in meta["files"] if entry["path"] == "evidence.jsonl")

        def collect(_, raw):
            _check_time(deadline)
            if remaining:
                remaining.discard(json.loads(raw)["evidence_id"])

        _rows(path, item, collect)
        if remaining:
            raise ValueError("artifact_corrupt")
    _check_time(deadline)
    return report


def encode_cursor(value):
    return urlsafe_b64encode(canonical_json(value)).decode("ascii").rstrip("=")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def decode_cursor(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,2048}", value):
        raise ValueError("invalid_cursor")
    try:
        parsed = json.loads(urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid_cursor") from None
    if not isinstance(parsed, list):
        raise ValueError("invalid_cursor")
    return parsed


def _rows(path, item, visit):
    checksum = hashlib.sha256()
    remaining = item["bytes"]
    with _contained(path, item["path"]).open("rb") as stream:
        for number in range(1, 1 + item["bytes"]):
            line = stream.readline(remaining + 1)
            if not line:
                break
            remaining -= len(line)
            if remaining < 0:
                raise ValueError("artifact_corrupt")
            checksum.update(line)
            visit(number, line)
        if remaining or stream.read(1) or checksum.hexdigest() != item["sha256"]:
            raise ValueError("artifact_corrupt")


def _row(path, item, index):
    selected = None

    def visit(n, raw):
        nonlocal selected
        if n == index:
            selected = json.loads(raw)

    _rows(path, item, visit)
    if selected is None:
        raise ValueError("artifact_corrupt")
    return selected


def _evidence_files(config, snapshot):
    path = artifact_path(config, snapshot["relative_path"])
    meta, _ = manifest(path, expected_sha=snapshot["manifest_sha256"])
    if meta.get("content_digest") != snapshot["content_digest"] or meta.get("snapshot_id") != snapshot["snapshot_id"]:
        raise ValueError("artifact_corrupt")
    files = {item["path"]: item for item in meta["files"]}
    kind = {_digest([snapshot["snapshot_id"], key])[:24]: key for key in COLLECTIONS if key in (
        "metrics", "logs", "spans")}
    return path, files, kind


def list_evidence(config, snapshot, *, entity=None, modality=None, cursor=None, limit=50):
    path, files, kinds = _evidence_files(config, snapshot)
    filters = [snapshot["snapshot_id"], entity, modality]
    start = 0
    if cursor is not None:
        value = decode_cursor(cursor)
        if len(value) != 4 or value[:3] != filters or type(value[3]) is not int or value[3] < 0:
            raise ValueError("invalid_cursor")
        start = value[3]
    found = []

    def visit(n, line):
        if n <= start or len(found) > limit:
            return
        item = json.loads(line)
        kind = kinds[item["source_locator"]["file_id"]]
        kind = "traces" if kind == "spans" else kind
        if modality and kind != modality:
            return
        if entity and (not item["entity"] or entity_key(item["entity"]) != entity):
            return
        found.append((n, item | {"modality": kind}))

    _rows(path, files["evidence.jsonl"], visit)
    return {"items": [row for _, row in found[:limit]],
            "next_cursor": encode_cursor([*filters, found[limit - 1][0]]) if len(found) > limit else None}


def get_evidence(config, snapshot, evidence_id):
    path, files, kinds = _evidence_files(config, snapshot)
    selected = None

    def visit(_, line):
        nonlocal selected
        if selected is None:
            row = json.loads(line)
            if row["evidence_id"] == evidence_id:
                selected = row

    _rows(path, files["evidence.jsonl"], visit)
    if selected is None:
        return None
    loc = selected["source_locator"]
    kind = kinds[loc["file_id"]]
    raw = _row(path, files["source/" + loc["file_id"] + ".jsonl"], loc["row"])
    normalized = _row(path, files[kind + ".jsonl"], loc["row"])
    source = raw["payload"]
    if kind == "metrics":
        index = loc["point_index"]
        source = {**source, "points": [source["points"][index]]}
        normalized = {**normalized, "points": [normalized["points"][index]]}
        if normalized["points"][0]["evidence_id"] != evidence_id:
            raise ValueError("artifact_corrupt")
    elif normalized["evidence_id"] != evidence_id:
        raise ValueError("artifact_corrupt")
    response = {"evidence": selected, "modality": "traces" if kind == "spans" else kind,
                "normalized": normalized, "source": source, "truncated": False}
    if len(canonical_json(response)) > PREVIEW_BYTES:
        # JSON string rendering keeps excerpts inert and independently bounded.
        for field in ("source", "normalized"):
            response[field] = canonical_json(response[field])[:8000].decode("utf-8", "ignore")
        response["truncated"] = True
        if len(canonical_json(response)) > PREVIEW_BYTES:
            return {"evidence": {"evidence_id": evidence_id, "start_time_ns": selected["start_time_ns"]},
                    "modality": response["modality"], "source": None, "normalized": None, "truncated": True}
    return response
