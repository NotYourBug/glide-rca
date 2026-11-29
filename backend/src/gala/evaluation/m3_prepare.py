"""Verify fixed upstream objects and freeze blind M3 manifests and separate labels."""

from contextlib import ExitStack
from pathlib import Path
import json
import os
import re
import shutil
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import httpx
import pyarrow as pa
from sqlalchemy import select

from ..adapters.rcaeval import REVISION, read_case
from ..app_config import PROJECT
from ..artifacts import _inventory, register, snapshot_path
from ..snapshot import _contained, _digest, _safe_path, _write, canonical_bytes, load_snapshot, publish_snapshot
from ..storage import agent_models as a, models as m, repository as r
from ..storage.db import file_lock
from ..time_policy import SECOND, parse_ns, resolve_window
from . import alert_replay
from .prepare import FILES, SOURCE, TELEMETRY, _acquire, _disjoint, _hash_file

PROTOCOL_PATH = PROJECT / "benchmarks" / "m3-protocol.json"
ALERT_PROFILE_PATH = PROJECT / "configs" / "m3.rcaeval-alert-profile.json"
PROTOCOL_HASH = "3b503f5feeb76534f340988bbcd155b2ff6af009372df0957319ced01619435f"
MAPPING_HASH = "7a58d749129069dc3c3960138fdf343fcace97203f093a15fd77163b3769cb56"
MANIFEST_SCHEMA = "glide.m3.blind-manifest.v1"
LABELS_SCHEMA = "glide.m3.private-labels.v1"
ID_PATTERN = r"[0-9a-f]{32}"
HASH_PATTERN = r"[0-9a-f]{64}"
JSON_LIMIT = 16 * 1024**2
RAW_LIMIT = 50 * 1024**2
SERVICES = ("checkoutservice", "currencyservice", "emailservice", "productcatalogservice", "recommendationservice")
FAULTS = ("cpu", "delay", "disk", "loss", "mem", "socket")
SOURCE_CASES = {f"re2ob_{service}_{fault}_{repeat}": (service, fault, repeat)
                for service in SERVICES for fault in FAULTS for repeat in (2, 3)}
TREE_PATH = f"/api/datasets/{SOURCE}/tree/{REVISION}"


def read_json(path, limit=JSON_LIMIT):
    with _safe_path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("evaluation_json_limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid_evaluation_data")
    return value


def publish_json(path, value, *, repeatable=False):
    path = _safe_path(path)
    raw = canonical_bytes(value)
    if len(raw) > JSON_LIMIT:
        raise ValueError("evaluation_json_limit")
    pending = _safe_path(path.with_name(".pending-" + uuid4().hex))
    try:
        _write(pending, raw)
        try:
            os.link(pending, path)
        except FileExistsError:
            if not repeatable or _digest(read_json(path)) != _digest(value):
                raise
    finally:
        pending.unlink(missing_ok=True)
    return path


def load_protocol(path=PROTOCOL_PATH):
    protocol = read_json(path, 8192)
    if _digest(protocol) != PROTOCOL_HASH:
        raise ValueError("invalid_frozen_m3_protocol")
    return protocol


def _verified_catalog(value, protocol):
    wanted = {f"{case}/{name}" for case in SOURCE_CASES for name in FILES}
    if set(value) != wanted or len(value) != protocol["source_files"]:
        raise ValueError("incomplete_fixed_upstream_catalog")
    for path, entry in value.items():
        telemetry = path.endswith(".parquet")
        checksum = "sha256" if telemetry else "git_blob_sha1"
        width = 64 if telemetry else 40
        if (not isinstance(entry, dict) or set(entry) != {"bytes", checksum} or type(entry["bytes"]) is not int
                or not 0 < entry["bytes"] <= (RAW_LIMIT if telemetry else 64)
                or not re.fullmatch(rf"[0-9a-f]{{{width}}}", str(entry[checksum]))):
            raise ValueError("invalid_fixed_upstream_object")
    if (sum(entry["bytes"] for entry in value.values()) != protocol["source_bytes"]
            or _digest(value) != protocol["catalog_sha256"]):
        raise ValueError("fixed_upstream_catalog_mismatch")
    return value


def _fetch_tree(client, deadline):
    url = httpx.URL(f"https://huggingface.co{TREE_PATH}?recursive=true")
    result = {}
    for _ in range(12):
        if url.scheme != "https" or url.host != "huggingface.co" or url.path != TREE_PATH:
            raise ValueError("unexpected_upstream_catalog_url")
        with client.stream("GET", url, follow_redirects=False) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                raw.extend(chunk)
                if len(raw) > 4 * 1024**2 or time.monotonic() >= deadline:
                    raise ValueError("upstream_catalog_limit")
            next_page = response.links.get("next", {}).get("url")
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("invalid_upstream_catalog_page")
        for row in rows:
            case, _, name = row["path"].partition("/")
            if case not in SOURCE_CASES or name not in FILES:
                continue
            if row["type"] != "file" or row["path"] in result:
                raise ValueError("duplicate_or_invalid_upstream_object")
            if name == "inject_time.txt":
                expected = {"git_blob_sha1": row["oid"]}
            else:
                lfs = row.get("lfs")
                if not isinstance(lfs, dict) or lfs.get("size") != row["size"]:
                    raise ValueError("upstream_lfs_descriptor_mismatch")
                expected = {"sha256": lfs["oid"]}
            result[row["path"]] = {"bytes": row["size"], **expected}
        if not next_page:
            return result
        url = url.join(next_page)
    raise ValueError("upstream_catalog_page_limit")


def _catalog(client, root, protocol):
    path = _safe_path(root / "catalog.json")
    if path.exists():
        return _verified_catalog(read_json(path), protocol)
    result = _verified_catalog(_fetch_tree(client, time.monotonic() + 90), protocol)
    publish_json(path, result, repeatable=True)
    return result


def disk_room(root, quota, reserve):
    root = _safe_path(root)
    existing = next(path for path in (root, *root.parents) if path.is_dir())
    used = sum(path.stat().st_size for path in _inventory(root)) if root.exists() else 0
    return max(0, min(quota - used, shutil.disk_usage(existing).free - reserve))


def _snapshot_error(error):
    if str(error) == "storage_limit":
        return "storage_limit"
    if isinstance(error, TimeoutError):
        return "snapshot_deadline"
    return "snapshot_io" if isinstance(error, OSError) else "snapshot_contract"


def _telemetry_snapshot(config, db, raw_paths, blind, incident, mapping, profile_hash, preparation_id, protocol):
    from ..llm.budget import register_source

    deadline = time.monotonic() + 240
    sid = incident["incident_id"]
    window = resolve_window(incident)
    policy = {"dataset_revision": REVISION, "mapping_version": mapping["version"],
              "preparation_profile": profile_hash}
    path = _contained(blind, sid)
    with db.read() as conn:
        existing = r.one(conn, a.outbound_sources, sid)
    if not path.exists() or existing is None:
        with ExitStack() as stack:
            handles = {kind: (_digest([sid, kind])[:32], stack.enter_context(file.open("rb")))
                       for kind, file in raw_paths.items()}
            data = read_case(handles, window, mapping, deadline=deadline)
        room = disk_room(config.eval_root, protocol["evaluation_quota_bytes"], protocol["minimum_free_bytes"])
        if room == 0:
            raise RuntimeError("storage_limit")
        source = {"schema_version": "glide.snapshot.v1", "snapshot_id": sid, "incident": incident,
                  "window": window, "entities": [], "policy": policy, **data}
        if path.exists():
            with TemporaryDirectory(prefix=".retry-", dir=blind) as retry:
                rebuilt = publish_snapshot(source, retry, quota_bytes=room, deadline=deadline,
                                           disk_reserve_bytes=protocol["minimum_free_bytes"])
                if load_snapshot(rebuilt)["content_digest"] != load_snapshot(path)["content_digest"]:
                    raise ValueError("blind_snapshot_conflict")
        else:
            blind_used = sum(file.stat().st_size for file in _inventory(blind))
            path = publish_snapshot(source, blind, quota_bytes=blind_used + room, deadline=deadline,
                                    disk_reserve_bytes=protocol["minimum_free_bytes"])
    checked = load_snapshot(path)
    if (any(checked["policy"].get(key) != value for key, value in policy.items())
            or checked["window"] != window or checked["incident"]["incident_id"] != sid
            or existing and (existing["digest"] != checked["content_digest"] or existing["kind"] != "blind_replay"
                             or existing["data"].get("batch_id") != preparation_id)):
        raise ValueError("blind_snapshot_conflict")
    if checked["incident"].get("entry_entity") or checked["incident"].get("symptom"):
        raise ValueError("blind_snapshot_conflict")
    result = register(config, db, path, evaluation=True)
    if result != {"snapshot_id": sid, "content_digest": checked["content_digest"]}:
        raise ValueError("blind_snapshot_conflict")
    with db.write() as conn:
        register_source(conn, sid, result["content_digest"], "blind_replay", profile_hash, batch_id=preparation_id)
    return {**result, "status": "ok"}


def _allocate(private, profile_hash, mapping):
    path = _safe_path(private / "plan.json")
    if not path.exists():
        cases = [{"case_id": uuid4().hex, "environment_id": "re2-ob", "service_namespace": mapping["default_namespace"],
                  "source_case": case, "root_service": service, "fault_type": fault, "source_repetition": repeat}
                 for case, (service, fault, repeat) in sorted(SOURCE_CASES.items())]
        publish_json(path, {"preparation_id": uuid4().hex, "profile_hash": profile_hash, "cases": cases})
    plan = read_json(path)
    if (plan.get("profile_hash") != profile_hash or not re.fullmatch(ID_PATTERN, str(plan.get("preparation_id")))
            or {case["source_case"] for case in plan["cases"]} != set(SOURCE_CASES)
            or len({case["case_id"] for case in plan["cases"]}) != len(SOURCE_CASES)
            or len(plan["cases"]) != len(SOURCE_CASES)):
        raise ValueError("private_preparation_conflict")
    for item in plan["cases"]:
        if (not re.fullmatch(ID_PATTERN, item["case_id"])
                or (item["root_service"], item["fault_type"], item["source_repetition"]) != SOURCE_CASES[item["source_case"]]):
            raise ValueError("private_preparation_conflict")
    return plan


def _prepare_case(config, db, client, case, cache, blind, catalog, mapping, plan, protocol, download):
    label = case | {"injection_ns": None}
    replay = {"status": "unavailable", "reasons": ["source_unavailable"], "observation_counts": {}, "events": []}
    known = {"status": "source_unavailable"}
    result = {"case_id": case["case_id"], "acquisition_status": "unavailable", "known_onset": known,
              "alert_replay": replay}
    source = case["source_case"]
    raw_paths = {}
    failed = False
    for file in ("inject_time.txt", *sorted(TELEMETRY.values())):
        path = _contained(cache, f"{source}/{file}")
        descriptor = catalog[f"{source}/{file}"]
        try:
            if download and not path.exists():
                if descriptor["bytes"] > disk_room(cache, protocol["source_quota_bytes"], protocol["minimum_free_bytes"]):
                    raise RuntimeError("storage_limit")
                _acquire(client, path, source, descriptor)
            else:
                _hash_file(path, descriptor)
            if file == "inject_time.txt":
                timestamp = path.read_text(encoding="ascii").strip()
                if not re.fullmatch(r"[0-9]{1,10}", timestamp):
                    raise ValueError("invalid_fixed_onset_unit")
                label["injection_ns"] = parse_ns(int(timestamp) * SECOND)
            else:
                raw_paths[next(key for key, name in TELEMETRY.items() if name == file)] = path
        except (OSError, ValueError, RuntimeError, httpx.HTTPError):
            failed = True
    result["acquisition_status"] = "unavailable" if failed else "ok"
    if len(raw_paths) != len(TELEMETRY):
        return result, label
    try:
        result["alert_replay"] = alert_replay.inspect_fixed_case(raw_paths)
    except (OSError, ValueError, pa.ArrowException):
        replay["reasons"] = ["source_schema_invalid"]
    if label["injection_ns"] is not None:
        incident = {"incident_id": case["case_id"], "environment_id": "re2-ob", "protocol": "known_onset",
                    "incident_time_ns": label["injection_ns"]}
        try:
            result["known_onset"] = _telemetry_snapshot(config, db, raw_paths, blind, incident, mapping,
                                                        plan["profile_hash"], plan["preparation_id"], protocol)
        except (OSError, ValueError, RuntimeError, pa.ArrowException) as error:
            known["status"] = "snapshot_failed"
            known["reason"] = _snapshot_error(error)
    for event in result["alert_replay"]["events"]:
        event["status"] = "source_clock_ended"
        if event.pop("window_ready"):
            incident = {"incident_id": event["event_id"], "environment_id": "re2-ob", "protocol": "online",
                        "incident_time_ns": event["firing_tick_ns"],
                        "created_at_ns": event["firing_tick_ns"] + alert_replay.LAG_SECONDS * SECOND}
            try:
                event.update(_telemetry_snapshot(config, db, raw_paths, blind, incident, mapping,
                                                 plan["profile_hash"], plan["preparation_id"], protocol))
            except (OSError, ValueError, RuntimeError, pa.ArrowException):
                event["status"] = "snapshot_failed"
    return result, label


def prepare_m3(config, db, cache_root, blind_root, labels_root, *, download=False,
               protocol_path=PROTOCOL_PATH, alert_profile_path=ALERT_PROFILE_PATH):
    """Freeze 60 RE2 observations; raw acquisition requires explicit download mode."""
    protocol = load_protocol(protocol_path)
    mapping = read_json(_safe_path(Path(protocol_path)).parent / protocol["mapping"], 65536)
    if _digest(mapping) != MAPPING_HASH:
        raise ValueError("invalid_frozen_re2_identity_mapping")
    profile_hash = _digest([PROTOCOL_HASH, MAPPING_HASH, alert_replay.load_profile(alert_profile_path)])
    cache = _safe_path(Path(cache_root) / REVISION / "m3-eval")
    blind, private, eval_root = map(_safe_path, (blind_root, labels_root, config.eval_root))
    _disjoint(cache, blind, private)
    _disjoint(cache, eval_root, _safe_path(config.root))
    _disjoint(private, _safe_path(config.root))
    if not blind.is_relative_to(_safe_path(eval_root / "blind")):
        raise ValueError("blind_root_must_be_in_evaluation_root")
    for path in (cache, blind, private):
        path.mkdir(parents=True, exist_ok=True)
    with file_lock(eval_root / ".prepare.lock"), file_lock(cache / ".prepare.lock"):
        output = _safe_path(private / "preparation.json")
        plan = _allocate(private, profile_hash, mapping)
        if not output.exists():
            if disk_room(cache, protocol["source_quota_bytes"], protocol["minimum_free_bytes"]) == 0:
                raise RuntimeError("source_storage_limit")
            with httpx.Client(timeout=10, follow_redirects=True, max_redirects=5, trust_env=False) as client:
                catalog = _catalog(client, cache, protocol)
                rows = [_prepare_case(config, db, client, case, cache, blind, catalog, mapping, plan, protocol, download)
                        for case in plan["cases"]]
            cases, labels = zip(*rows, strict=True)
            manifest = {"schema_version": MANIFEST_SCHEMA, "suite": "re2-ob", "preparation_id": plan["preparation_id"],
                        "protocol_hash": PROTOCOL_HASH, "profile_hash": profile_hash,
                        "cases": sorted(cases, key=lambda item: item["case_id"])}
            private_labels = {"schema_version": LABELS_SCHEMA, "suite": "re2-ob", "manifest_hash": _digest(manifest),
                              "cases": list(labels)}
            publish_json(output, {"manifest": manifest, "labels": private_labels})
        values = read_json(output)
        if (values["manifest"]["profile_hash"] != profile_hash
                or values["manifest"]["preparation_id"] != plan["preparation_id"]
                or _digest(values["manifest"]) != values["labels"]["manifest_hash"]):
            raise ValueError("private_preparation_conflict")
        manifest_path = publish_json(blind / "manifest.json", values["manifest"], repeatable=True)
        publish_json(private / "labels.json", values["labels"], repeatable=True)
    cases = values["manifest"]["cases"]
    return {"manifest": manifest_path, "profile_hash": profile_hash, "cases": len(cases),
            "known_onset_eligible": sum(case["known_onset"]["status"] == "ok" for case in cases),
            "alert_replay_available": sum(case["alert_replay"]["status"] == "available" for case in cases),
            "alert_replay_firings": sum(len(case["alert_replay"]["events"]) for case in cases)}


DEMO_SELECTION_SCHEMA = "glide.m3.demo-selection.v1"
DEMO_FAULTS = {"payment_internal": "payment", "ad_cpu": "ad", "checkout_unreachable": "checkout"}


def _demo_selection(selection, environment):
    if (set(selection) != {"schema_version", "environment_id", "started_at_ns", "ended_at_ns", "windows"}
            or selection["schema_version"] != DEMO_SELECTION_SCHEMA or selection["environment_id"] != environment
            or not isinstance(selection["windows"], list) or len(selection["windows"]) != 14):
        raise ValueError("invalid_demo_evaluation_selection")
    start, stop = parse_ns(selection["started_at_ns"]), parse_ns(selection["ended_at_ns"])
    if not start < stop:
        raise ValueError("invalid_demo_coverage_window")
    counts = {kind: 0 for kind in (*DEMO_FAULTS, "healthy")}
    executed_faults, runs = [], set()
    for window in selection["windows"]:
        if set(window) != {"fault_type", "run_id", "injection_ns", "warmup_start_ns", "restored_ns"}:
            raise ValueError("invalid_demo_window")
        fault = window["fault_type"]
        if fault not in counts:
            raise ValueError("invalid_demo_window")
        counts[fault] += 1
        run_id = window["run_id"]
        if run_id is not None:
            if not re.fullmatch(ID_PATTERN, str(run_id)) or run_id in runs:
                raise ValueError("invalid_demo_window_run")
            runs.add(run_id)
        times = [window[key] for key in ("warmup_start_ns", "injection_ns", "restored_ns")]
        if fault == "healthy" or all(value is None for value in times) and run_id is None:
            if any(value is not None for value in times):
                raise ValueError("invalid_demo_health_window")
            continue
        warmup, injection, restored = map(parse_ns, times)
        if (not start <= warmup <= injection - 600 * SECOND or not injection < restored <= stop
                or restored - injection > 300 * SECOND):
            raise ValueError("invalid_demo_fault_window")
        executed_faults.append((warmup, restored))
    if counts != dict.fromkeys(DEMO_FAULTS, 3) | {"healthy": 5}:
        raise ValueError("incomplete_demo_main_matrix")
    executed_faults.sort()
    if any(left[1] > right[0] for left, right in zip(executed_faults, executed_faults[1:])):
        raise ValueError("overlapping_demo_fault_windows")
    return start, stop


def _demo_firings(conn, environment, start, stop):
    events = conn.execute(select(m.alert_events).where(m.alert_events.c.incident_id.is_not(None),
                          m.alert_events.c.data["transition"].as_string() == "firing",
                          m.alert_events.c.data["environment_id"].as_string() == environment)).mappings()
    result = []
    for event in events:
        data = event["data"]
        tick = parse_ns(data.get("last_tick_ns") or data["starts_at_ns"])
        if start <= tick <= stop:
            incident = r.one(conn, m.incidents, event["incident_id"])
            result.append((tick, data["rule_id"], event["key"], data.get("service_name"), incident))
    return sorted(result, key=lambda row: row[:3])


def _initial_run(conn, incident_id):
    row = conn.execute(select(m.runs).where(m.runs.c.incident_id == incident_id, m.runs.c.trigger == "initial")
                       .order_by(m.runs.c.created_at_ns, m.runs.c.id).limit(1)).mappings().first()
    return dict(row) if row else None


def _demo_snapshot(config, conn, run):
    if not run or run["state"] not in {"completed", "partial"} or not run["snapshot_id"]:
        return {"status": "source_unavailable"}
    snap = r.one(conn, m.snapshots, run["snapshot_id"])
    receipt = r.one(conn, a.outbound_sources, run["snapshot_id"])
    if not snap or not receipt or receipt["kind"] != "demo" or receipt["profile_hash"] != config.config_hash:
        return {"status": "snapshot_failed", "reason": "source_unverified"}
    try:
        data = load_snapshot(snapshot_path(config, snap))
        if data["content_digest"] != receipt["digest"] or data["incident"]["environment_id"] != config.environment_id:
            raise ValueError("demo_snapshot_conflict")
    except (OSError, ValueError):
        return {"status": "snapshot_failed", "reason": "snapshot_integrity"}
    return {"status": "ok", "snapshot_id": snap["snapshot_id"], "content_digest": snap["content_digest"]}


def _demo_main(config, conn, window, firings, start, stop):
    kind = window["fault_type"]
    injection = parse_ns(window["injection_ns"]) if window["injection_ns"] is not None else None
    service = DEMO_FAULTS.get(kind)
    matches = [event for event in firings if service == event[3] and injection is not None
               and injection <= event[0] <= injection + 300 * SECOND]
    run = r.one(conn, m.runs, window["run_id"]) if window["run_id"] else None
    if kind in {"payment_internal", "checkout_unreachable"} and matches:
        incident = matches[0][4]
        run = _initial_run(conn, incident["id"])
        if kind == "payment_internal" and (incident["alert_state"] != "resolved"
                                           or not matches[0][0] < (incident["resolved_at_ns"] or 0) <= stop):
            return {"status": "snapshot_failed", "reason": "real_alert_recovery_missing"}, None, None
    elif kind == "payment_internal":
        return {"status": "source_unavailable", "reason": "real_alert_missing"}, None, None
    elif run:
        incident = r.one(conn, m.incidents, run["incident_id"])
        if incident["source"] != "manual" or run["trigger"] != "initial":
            return {"status": "snapshot_failed", "reason": "manual_window_required"}, None, None
    if not run:
        return {"status": "source_unavailable"}, None, None
    window = run["window_json"]
    begin = parse_ns(window["baseline_start_ns"])
    cutoff = parse_ns(window["as_of_ns"])
    tau = parse_ns(window["incident_time_ns"])
    if begin < start or cutoff > stop or (injection is not None and not injection <= tau <= injection + 300 * SECOND):
        return {"status": "snapshot_failed", "reason": "planned_window_mismatch"}, None, None
    return _demo_snapshot(config, conn, run), (begin, cutoff), run["incident_id"]


def prepare_demo_m3(config, db, selection_path, blind_root, labels_root):
    """Freeze the fixed 14 Demo main windows and retain every observed natural alert."""
    selection_path, blind, private = map(_safe_path, (selection_path, blind_root, labels_root))
    eval_root = _safe_path(config.eval_root)
    _disjoint(blind, private)
    _disjoint(selection_path, blind)
    _disjoint(private, _safe_path(config.root))
    if not blind.is_relative_to(_safe_path(eval_root / "blind")):
        raise ValueError("blind_root_must_be_in_evaluation_root")
    selection = read_json(selection_path, 64 * 1024)
    protocol = load_protocol()
    start, stop = _demo_selection(selection, config.environment_id)
    fingerprint = _digest(selection)
    with file_lock(eval_root / ".prepare.lock"):
        output = _safe_path(private / "preparation.json")
        if not output.exists():
            with db.read() as conn:
                firings = _demo_firings(conn, config.environment_id, start, stop)
                cases, labels, used_healthy, selected_incidents = [], [], [], {}
                fault_times = [(parse_ns(item["injection_ns"]), parse_ns(item["restored_ns"]))
                               for item in selection["windows"] if item["injection_ns"] is not None]
                for item in selection["windows"]:
                    case_id, kind = uuid4().hex, item["fault_type"]
                    snapshot, bounds, incident_id = _demo_main(config, conn, item, firings, start, stop)
                    if kind == "healthy" and bounds:
                        if any(bounds[0] <= end and begin <= bounds[1] for begin, end in [*used_healthy, *fault_times]):
                            raise ValueError("overlapping_demo_healthy_window")
                        used_healthy.append(bounds)
                    if incident_id:
                        if incident_id in selected_incidents:
                            raise ValueError("duplicate_demo_main_window")
                        selected_incidents[incident_id] = case_id
                    cases.append({"case_id": case_id, "window_kind": "main", "observation": snapshot})
                    labels.append({"case_id": case_id, "environment_id": config.environment_id,
                                   "service_namespace": config.m1["mapping"]["default_namespace"],
                                   "root_service": DEMO_FAULTS.get(kind), "fault_type": kind,
                                   "injection_ns": item["injection_ns"],
                                   "coverage_start_ns": bounds[0] if kind == "healthy" and bounds else None,
                                   "coverage_end_ns": bounds[1] if kind == "healthy" and bounds else None})
                for tick, rule, event, service, incident in firings:
                    case_id = uuid4().hex
                    run = _initial_run(conn, incident["id"])
                    snapshot = _demo_snapshot(config, conn, run)
                    cases.append({"case_id": case_id, "window_kind": "natural_alert", "observation": snapshot})
                    labels.append({"case_id": case_id, "environment_id": config.environment_id,
                                   "natural_alert_key": event, "firing_tick_ns": tick,
                                   "rule_id": rule, "service_name": service,
                                   "main_case_id": selected_incidents.get(incident["id"])})
            manifest = {"schema_version": MANIFEST_SCHEMA, "suite": "demo", "preparation_id": uuid4().hex,
                        "protocol_hash": PROTOCOL_HASH, "profile_hash": config.config_hash,
                        "cases": sorted(cases, key=lambda item: item["case_id"])}
            if len(cases) > 10_000 or disk_room(eval_root, protocol["evaluation_quota_bytes"],
                                              protocol["minimum_free_bytes"]) < len(canonical_bytes(manifest)):
                raise RuntimeError("storage_limit")
            private_labels = {"schema_version": LABELS_SCHEMA, "suite": "demo", "manifest_hash": _digest(manifest),
                              "cases": labels}
            publish_json(output, {"selection_hash": fingerprint, "manifest": manifest, "labels": private_labels})
        values = read_json(output)
        if (values["selection_hash"] != fingerprint or values["manifest"]["profile_hash"] != config.config_hash
                or _digest(values["manifest"]) != values["labels"]["manifest_hash"]):
            raise ValueError("private_preparation_conflict")
        manifest_path = publish_json(blind / "manifest.json", values["manifest"], repeatable=True)
        publish_json(private / "labels.json", values["labels"], repeatable=True)
    cases = values["manifest"]["cases"]
    return {"manifest": manifest_path, "profile_hash": config.config_hash, "cases": len(cases),
            "demo_main_eligible": sum(row["window_kind"] == "main" and row["observation"]["status"] == "ok" for row in cases),
            "demo_natural_firings": sum(row["window_kind"] == "natural_alert" for row in cases)}
