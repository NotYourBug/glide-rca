"""Publish immutable analysis archives with a verified local reference closure."""

import os
import re
import shutil
import time
import uuid
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from gala.snapshot import _digest, _safe_path, _write, canonical_bytes
from gala.time_policy import parse_ns

from .schemas import FACT_VERSION, SCHEMA_VERSION, SELECTOR_VERSION

MAX_ARCHIVE_BYTES = 2 * 1024**2
MAX_JSON_BYTES = 1024**2
HASH = re.compile(r"[0-9a-f]{64}")


def _references(value):
    if isinstance(value, list):
        for row in value:
            yield from _references(row)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in {"fact_ids", "counter_fact_ids", "conflict_fact_ids"}:
                yield from item
            elif key in {"fact_id", "removed_fact_id"} and item is not None:
                yield item
            else:
                yield from _references(item)


def _fact_index(facts, snapshot_id, digest, bounds):
    index = {}
    aliases = set()
    for row in facts:
        fact_id = row["fact_id"]
        alias = row["alias"]
        values = {key: value for key, value in row.items() if key not in {"fact_id", "alias"}}
        parents = row["parent_ids"]
        if (row["schema_version"] != FACT_VERSION or fact_id in index or alias in aliases
                or not re.fullmatch(r"(?:E[0-9]{5}|G[0-9]{3,5})", alias)
                or not bounds[0] <= parse_ns(row["start_time_ns"]) <= parse_ns(row["end_time_ns"]) <= bounds[1]
                or not parents or parents != sorted(set(parents)) or any(not HASH.fullmatch(ref) for ref in parents)
                or fact_id != _digest([snapshot_id, digest, SELECTOR_VERSION, values])):
            raise ValueError("Invalid analysis fact")
        index[fact_id] = row
        aliases.add(alias)
    if any(ref in index for row in index.values() for ref in row["parent_ids"]):
        raise ValueError("Analysis facts must cite original snapshot evidence")
    return index


def _plain(value):
    cleaned = "".join(char if char.isprintable() else " " for char in str(value))
    return re.sub(r"([\\`*_{}\[\]()<>#+!|])", r"\\\1", cleaned)


def _markdown(report):
    lines = ["# GLIDE RCA agent analysis", "",
             f"Snapshot `{report['snapshot_id']}`", "",
             f"Diagnosis **{report['status']}**, model **{report['model_status']}**.", "", "## Candidates", ""]
    for row in report["ranking"]:
        refs = ", ".join(f"`{fact}`" for fact in row["fact_ids"])
        counter = ", ".join(f"`{fact}`" for fact in row["counter_fact_ids"])
        lines.append(f"- **{_plain(row['entity']['service_name'])}** · {row['status']} · {row['mechanism']} · {refs}")
        if counter:
            lines.append(f"  - Counterevidence {counter}")
    if not report["ranking"]:
        lines.append("No candidate met the evidence requirements.")
    lines.extend(["", "## Investigation", ""])
    for branch in report["branches"]:
        lines.append(f"- {branch['seed']} · {branch['stop_reason']} · {', '.join(branch['visited'])}")
    for edge in report["observed_edges"]:
        lines.append(f"- Observed call {edge['caller']} → {edge['callee']} · `{edge['fact_id']}`")
    for impact in report["impacts"]:
        lines.append(f"- Inferred impact {impact['source']} → {impact['target']} · "
                     f"observed call {impact['observed_caller']} → {impact['observed_callee']}")
    lines.extend(["", "## Operator suggestions", ""])
    for item in report["suggestions"]:
        entity = item["entity"]
        scope = f" · {_plain(entity['service_name'])}" if entity else ""
        lines.append(f"- **{item['category']}**{scope} · {item['action']}")
        lines.append(f"  - {item['precheck']} {item['verification']} {item['impact']}")
    lines.extend(["", "## Stages", ""])
    for stage in report["stages"]:
        reason = f" · {stage['reason']}" if stage["reason"] else ""
        lines.append(f"- {stage['role']} · {stage['status']}{reason}")
    lines.extend(["", *[f"- Evidence gap · {gap}" for gap in report["gaps"]], ""])
    if report.get("archive_truncated"):
        lines.append("The archive was trimmed to fit its size limit.")
    return "\n".join(lines).encode("utf-8")


def _fingerprint(raw):
    return {"bytes": len(raw), "sha256": sha256(raw).hexdigest()}


def _encode(report, facts):
    # Parent evidence is stored once, in the separately indexed JSON Lines file.
    files = {"analysis.json": canonical_bytes(report), "analysis.md": _markdown(report),
             "facts.jsonl": b"".join(canonical_bytes(row) + b"\n" for row in facts.values())}
    manifest = {"schema_version": "glide.agent-manifest.v1", "snapshot_id": report["snapshot_id"],
                "content_digest": report["content_digest"], "baseline_hash": report["baseline_hash"],
                "files": {name: _fingerprint(raw) for name, raw in files.items()}}
    files["manifest.json"] = canonical_bytes(manifest)
    return files


def _reduce(report, facts):
    report["archive_truncated"] = True
    needed = set(_references(report))
    if len(needed) < len(facts):
        return {key: row for key, row in facts.items() if key in needed}
    if report.get("investigations"):
        report["investigations"].pop()
    elif len(report["suggestions"]) > 1:
        report["suggestions"].pop()
    elif report["impacts"]:
        report["impacts"].pop()
    else:
        observed = report["observed_edges"]
        if observed:
            observed.pop()
        elif len(report["ranking"]) > 1:
            removed = report["ranking"].pop()["entity"]
            report["suggestions"] = [row for row in report["suggestions"] if row["entity"] != removed]
        else:
            raise ValueError("Analysis evidence closure exceeds the publication quota")
    needed = set(_references(report))
    return {key: row for key, row in facts.items() if key in needed}


def write_analysis(path: Path, value: dict, *, snapshot_id: str, content_digest: str,
                   baseline_hash: str, quota_bytes: int, deadline: float) -> dict:
    """Write a staged archive and return the descriptors for fenced DB registration."""
    def check_deadline():
        if time.monotonic() >= deadline:
            raise TimeoutError("Analysis publication deadline exceeded")

    check_deadline()
    path = _safe_path(path)
    if path.exists():
        raise FileExistsError("Analysis output already exists")
    if (not re.fullmatch(r"[0-9a-f-]{1,64}", snapshot_id) or not HASH.fullmatch(content_digest)
            or not HASH.fullmatch(baseline_hash) or value["snapshot_id"] != snapshot_id
            or value["schema_version"] != SCHEMA_VERSION or type(quota_bytes) is not int or quota_bytes <= 0):
        raise ValueError("Invalid analysis publication metadata")
    report = deepcopy({key: item for key, item in value.items() if key != "facts"})
    report.update(content_digest=content_digest, baseline_hash=baseline_hash)
    bounds = tuple(parse_ns(report["window"][key]) for key in ("baseline_start_ns", "as_of_ns"))
    facts = _fact_index(value["facts"], snapshot_id, content_digest, bounds)
    if not set(_references(report)) <= facts.keys():
        raise ValueError("Analysis references a missing fact")
    limit = min(quota_bytes, MAX_ARCHIVE_BYTES)
    while True:
        check_deadline()
        files = _encode(report, facts)
        size = sum(map(len, files.values()))
        if size <= limit and len(files["analysis.json"]) <= MAX_JSON_BYTES:
            break
        facts = _reduce(report, facts)

    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free < size:
        raise ValueError("Insufficient space for analysis archive")
    pending = path.with_name(".pending-" + uuid.uuid4().hex)
    descriptors = {name: _fingerprint(raw) for name, raw in files.items()}
    lock = path.with_name(f".{path.name}.publish")
    with lock.open("xb"):
        pass
    created = False
    try:
        if path.exists():
            raise FileExistsError("Analysis output already exists")
        pending.mkdir()
        created = True
        for name, raw in files.items():
            check_deadline()
            _write(pending / name, raw)
            if _fingerprint((pending / name).read_bytes()) != descriptors[name]:
                raise ValueError("Analysis archive failed its integrity check")
        check_deadline()
        os.rename(pending, path)
        created = False
    finally:
        if created:
            # This directory is an exclusive sibling created by this invocation.
            shutil.rmtree(pending)
        lock.unlink()
    return {"files": descriptors, "status": report["status"], "model_status": report["model_status"],
            "partial": report["partial"], "top_candidates": report["ranking"][:6]}
