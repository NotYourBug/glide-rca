"""Exclusive, hash-verified local snapshot publication; never overwrites evidence."""

import copy
import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from pathlib import Path

COLLECTIONS = ("entities", "metrics", "logs", "spans", "evidence")
MAX_RAW_BYTES = 50 * 1024**2


def _wire(value, key=""):
    if isinstance(value, dict):
        return {k: _wire(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire(v, key) for v in value]
    if isinstance(value, int) and not isinstance(value, bool):
        if key.endswith("_ns") or key == "source_timestamps" or abs(value) > 2**53 - 1:
            return str(value)
    return value


def _unwire(value, key=""):
    if isinstance(value, dict):
        return {k: _unwire(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwire(v, key) for v in value]
    if isinstance(value, str) and (key.endswith("_ns") or key == "source_timestamps"):
        try:
            return int(value)
        except ValueError:
            pass
    return value


def canonical_bytes(value):
    return json.dumps(_wire(value), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _evidence_id(snapshot_id, locator, payload_digest):
    return _digest([{"schema_version": "glide.evidence.v1"}, {"snapshot_id": snapshot_id},
                    {"canonical_locator": locator}, {"transform_version": "glide.normalize.v1"},
                    {"payload_digest": payload_digest}])


def _evidence_payload(record):
    return {k: v for k, v in record.items() if k not in ("evidence_id", "source_payload")}


def _safe_path(path):
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        if part.exists() or part.is_symlink():
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                raise ValueError("reparse point or symlink is not a snapshot path")
    return path


def _contained(root, relative):
    if not isinstance(relative, str) or "\\" in relative:
        raise ValueError("invalid snapshot relative path")
    parts = relative.split("/")
    if not parts or any(p in ("", ".", "..") or ":" in p for p in parts):
        raise ValueError("snapshot path escape")
    result = _safe_path(root.joinpath(*parts))
    if not result.is_relative_to(root):
        raise ValueError("snapshot path escape")
    return result


def _write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _attach_evidence(data):
    evidence = []
    sources = []
    sid = data["snapshot_id"]
    for modality in ("metrics", "logs", "spans"):
        source_id = _digest([sid, modality])[:24]
        for row_number, record in enumerate(data[modality], 1):
            projected = record.pop("source_payload", None)
            if modality == "metrics":
                projected = {**(projected or {}), "points": [
                    point.pop("source_payload", None) or copy.deepcopy(_evidence_payload(point))
                    for point in record["points"]]}
            sources.append({"file_id": source_id, "modality": modality,
                            "projection": "source" if projected else "normalized_fallback",
                            "payload": projected or copy.deepcopy(record)})
            items = record["points"] if modality == "metrics" else [record]
            for point_index, point in enumerate(items):
                timestamp = point.get("timestamp_ns", point.get("event_time_ns", point.get("start_time_ns")))
                end = point.get("end_time_ns", timestamp)
                locator = dict(record.get("source_locator", {}))
                locator.update(file_id=source_id, row=row_number, timestamp_ns=timestamp)
                if modality == "metrics":
                    locator["series_id"] = record["series_id"]
                    locator["point_index"] = point_index
                payload = _evidence_payload(point)
                payload_digest = _digest(payload)
                eid = _evidence_id(sid, locator, payload_digest)
                point["evidence_id"] = eid
                evidence.append({"evidence_id": eid, "entity": record.get("entity"),
                                 "start_time_ns": timestamp, "end_time_ns": end,
                                 "source_locator": locator, "payload_digest": payload_digest,
                                 "transform_version": "glide.normalize.v1", "parent_ids": []})
    data["evidence"] = evidence
    return sources


def publish_snapshot(data, root, *, quota_bytes=5 * 1024**3, deadline=None, disk_reserve_bytes=0):
    from gala.normalize import normalize_data

    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("snapshot publication deadline exceeded")

    check_deadline()
    data = copy.deepcopy(data)
    data.setdefault("snapshot_id", uuid.uuid4().hex)
    data = normalize_data(data)
    sid = data["snapshot_id"]
    if not sid or any(c not in "0123456789abcdef-" for c in sid) or len(sid) > 64:
        raise ValueError("invalid snapshot id")
    if len(data["metrics"]) > 200 or len(data["logs"]) > 2000 or len(data["spans"]) > 20000:
        raise ValueError("snapshot record budget exceeded")
    source = _attach_evidence(data)
    root = _safe_path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = _safe_path(root / sid)
    if target.exists():
        raise FileExistsError("snapshot already exists")
    lock = root / ".publish.lock"
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    pending = root / (".pending-" + uuid.uuid4().hex)
    try:
        os.write(fd, str(os.getpid()).encode())
        os.fsync(fd)
        encoded = {f"{name}.jsonl": b"".join(canonical_bytes(row) + b"\n" for row in data[name])
                   for name in COLLECTIONS}
        source_groups = {}
        for src in source:
            source_groups.setdefault(src['file_id'], []).append(canonical_bytes(src) + b"\n")
        for file_id, rows in source_groups.items():
            encoded[f"source/{file_id}.jsonl"] = b"".join(rows)
        raw_size = sum(len(encoded[p]) for p in encoded if p.startswith("source/"))
        if raw_size > MAX_RAW_BYTES:
            raise ValueError("source byte budget exceeded")
        files = [{"path": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                 for name, raw in sorted(encoded.items())]
        manifest = {k: v for k, v in data.items()
                    if k not in (*COLLECTIONS, "source", "content_digest")}
        manifest["files"] = files
        manifest["content_digest"] = _digest(manifest)
        manifest_bytes = canonical_bytes(manifest)
        estimated = sum(map(len, encoded.values())) + len(manifest_bytes)
        current = sum(_safe_path(p).stat().st_size for p in root.rglob("*") if p.is_file())
        if current + estimated > quota_bytes:
            raise ValueError("snapshot quota exceeded")
        if shutil.disk_usage(root).free < estimated + disk_reserve_bytes:
            raise ValueError("insufficient free space")
        pending.mkdir()
        for name, raw in sorted(encoded.items()):
            check_deadline()
            _write(_contained(pending, name), raw)
        _write(pending / "manifest.json", manifest_bytes)
        load_snapshot(pending)
        check_deadline()
        if disk_reserve_bytes and shutil.disk_usage(root).free < disk_reserve_bytes:
            raise ValueError("insufficient free space")
        os.rename(pending, target)
        return target
    finally:
        os.close(fd)
        lock.unlink()


def load_snapshot(path):
    try:
        return _load_snapshot(path)
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ValueError("Malformed snapshot or evidence structure") from None


def _load_snapshot(path):
    from gala.models import validate_data

    path = _safe_path(path)
    mp = _safe_path(path / "manifest.json")
    if mp.stat().st_size > 2 * 1024**2:
        raise ValueError("manifest size exceeded")
    manifest = json.loads(mp.read_bytes())
    expected = manifest.pop("content_digest", None)
    if expected != _digest(manifest):
        raise ValueError("manifest content digest mismatch")
    entries = manifest.pop("files")
    if not isinstance(entries, list) or len(entries) > 25000:
        raise ValueError("invalid file list")
    if sum(item["bytes"] for item in entries) > 3 * MAX_RAW_BYTES:
        raise ValueError("snapshot aggregate size exceeded")
    data = _unwire(manifest)
    data.update({name: [] for name in COLLECTIONS})
    seen = set()
    sources = {}
    for item in entries:
        relative = item["path"]
        if relative in seen:
            raise ValueError("duplicate manifest file")
        seen.add(relative)
        candidate = _contained(path, relative)
        if item["bytes"] < 0 or item["bytes"] > 2 * MAX_RAW_BYTES:
            raise ValueError("file size budget exceeded")
        if candidate.stat().st_size != item["bytes"]:
            raise ValueError("file size mismatch")
        raw = candidate.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError("file hash mismatch")
        rows = [_unwire(json.loads(line)) for line in raw.splitlines()]
        if relative in {name + ".jsonl" for name in COLLECTIONS}:
            data[relative[:-6]] = rows
        elif relative.startswith("source/"):
            file_id = relative.removeprefix("source/").removesuffix(".jsonl")
            if not file_id or "/" in file_id:
                raise ValueError("invalid source file")
            sources[file_id] = rows
        else:
            raise ValueError("unexpected snapshot file")
    if not {name + ".jsonl" for name in COLLECTIONS}.issubset(seen):
        raise ValueError("missing snapshot collection")
    evidence = data.pop("evidence")
    verified = validate_data(data)
    registered = {e["evidence_id"]: e for e in evidence}
    if len(registered) != len(evidence):
        raise ValueError("duplicate evidence id")
    referenced = set()
    for e in evidence:
        if e.get("parent_ids"):
            # M1 only registers source evidence; derived aggregates cite their source IDs in reports.
            raise ValueError("unexpected parent evidence in source registry")
        locator = e["source_locator"]
        rows = sources.get(locator.get("file_id"), [])
        row = locator.get("row")
        if type(row) is not int or not 1 <= row <= len(rows):
            raise ValueError("evidence references an unregistered source row")
        if e["evidence_id"] != _evidence_id(verified["snapshot_id"], locator, e["payload_digest"]):
            raise ValueError("evidence identifier mismatch")
    for modality in ("metrics", "logs", "spans"):
        for record in verified[modality]:
            for point_index, point in enumerate(record["points"] if modality == "metrics" else [record]):
                eid = point.get("evidence_id")
                if eid not in registered:
                    raise ValueError("unresolved evidence reference")
                e = registered[eid]
                locator = e["source_locator"]
                source = sources[locator["file_id"]][locator["row"] - 1]
                timestamp = point.get("timestamp_ns", point.get("event_time_ns", point.get("start_time_ns")))
                if (e["payload_digest"] != _digest(_evidence_payload(point))
                        or e["entity"] != record.get("entity") or e["start_time_ns"] != timestamp
                        or e["end_time_ns"] != point.get("end_time_ns", timestamp)
                        or locator["timestamp_ns"] != timestamp or source["modality"] != modality):
                    raise ValueError("evidence payload or context mismatch")
                if modality == "metrics":
                    if (locator.get("point_index") != point_index or locator.get("series_id") != record["series_id"]
                            or len(source["payload"].get("points", [])) != len(record["points"])):
                        raise ValueError("metric evidence source point mismatch")
                referenced.add(eid)
    if referenced != set(registered):
        raise ValueError("unreferenced evidence registration")
    verified.update(evidence=evidence, content_digest=expected)
    return verified
