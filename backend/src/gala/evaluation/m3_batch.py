"""Persist the frozen blind matrix and queue work through the existing M2 worker."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import re
import time
from uuid import uuid4

from sqlalchemy import select, update

from .. import artifacts
from ..agent_runtime import admit_analysis, workflow_fingerprint
from ..agent.report import _references
from ..incidents import Conflict, _new_run
from ..llm import budget
from ..snapshot import _digest, _safe_path
from ..storage import agent_models as a, models as m, repository as r
from ..storage.db import file_lock, now_ms
from ..time_policy import SECOND, parse_ns
from .alert_replay import REPLAY_RULES, event_order
from .m3_prepare import (HASH_PATTERN, ID_PATTERN, MANIFEST_SCHEMA, PROTOCOL_HASH, PROTOCOL_PATH,
                         disk_room, load_protocol, publish_json, read_json)
from .score import METHODS

SEALED_SCHEMA = "glide.m3.sealed-results.v1"
DEMO_SNAPSHOT_ID = rf"(?:{ID_PATTERN}|[0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}})"
SLOT_STATUSES = ("planned", "blocked_unattempted", "queued", "running", "source_unavailable", "legal_empty",
                 "executed_agent", "executed_fallback", "executed_baseline", "executed_failed")
BASELINE_ESTIMATE_BYTES = 4 * 1024**2
ATTEMPTS = a.llm_call_attempts
SNAPSHOT_REASONS = {"storage_limit", "snapshot_deadline", "snapshot_io", "snapshot_contract", "source_unverified",
                    "snapshot_integrity", "real_alert_recovery_missing", "real_alert_missing", "manual_window_required",
                    "planned_window_mismatch"}
SLI_STATUSES = {"hit", "normal", "unavailable", "insufficient_traffic"}
REPLAY_LIMITS = {"source_unavailable", "server_identity_unverified", "request_count_unit_unverified",
                 "error_status_population_unverified", "counter_reset_semantics_unverified", "p95_unverified",
                 "source_clock_columns_missing", "source_schema_invalid"}


def _match(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _snapshot_descriptor(row, fields, *, snapshot_pattern=ID_PATTERN):
    if not isinstance(row, dict):
        raise ValueError("invalid_blind_snapshot_descriptor")
    valid = row.get("status") == "ok"
    permitted = fields | {"status", "reason"} | ({"snapshot_id", "content_digest"} if valid else set())
    if (set(row) - permitted or row.get("status") not in
            ("ok", "source_unavailable", "snapshot_failed", "source_clock_ended")
            or ("reason" in row and (not isinstance(row["reason"], str) or row["reason"] not in SNAPSHOT_REASONS))):
        raise ValueError("invalid_blind_snapshot_descriptor")
    if valid and (not _match(snapshot_pattern, row.get("snapshot_id"))
                  or not _match(HASH_PATTERN, row.get("content_digest"))):
        raise ValueError("invalid_blind_snapshot_descriptor")


def validate_manifest(manifest, protocol):
    if (set(manifest) != {"schema_version", "suite", "preparation_id", "protocol_hash", "profile_hash", "cases"}
            or manifest.get("schema_version") != MANIFEST_SCHEMA or manifest.get("protocol_hash") != PROTOCOL_HASH
            or not _match(ID_PATTERN, manifest.get("preparation_id"))
            or not _match(HASH_PATTERN, manifest.get("profile_hash")) or not isinstance(manifest.get("cases"), list)):
        raise ValueError("invalid_blind_manifest")
    suite, cases = manifest["suite"], manifest["cases"]
    minimum = protocol["source_cases"] if suite == "re2-ob" else protocol["demo_main_windows"]
    if suite == "re2-ob" and len(cases) != minimum or suite == "demo" and len(cases) < minimum:
        raise ValueError("incomplete_blind_manifest")
    if suite not in ("re2-ob", "demo") or len(cases) > 10_000:
        raise ValueError("invalid_blind_manifest")
    ids, events = set(), set()
    for case in cases:
        if not isinstance(case, dict) or not _match(ID_PATTERN, case.get("case_id")) or case["case_id"] in ids:
            raise ValueError("duplicate_or_invalid_blind_case")
        ids.add(case["case_id"])
        if suite == "re2-ob":
            if (set(case) != {"case_id", "acquisition_status", "known_onset", "alert_replay"}
                    or case["acquisition_status"] not in ("ok", "unavailable")):
                raise ValueError("invalid_blind_case")
            _snapshot_descriptor(case["known_onset"], set())
            replay = case["alert_replay"]
            if (not isinstance(replay, dict) or set(replay) - {"status", "reasons", "observation_counts", "events"}
                    or replay.get("status") not in ("available", "unavailable") or not isinstance(replay.get("events"), list)
                    or not isinstance(replay.get("observation_counts"), dict)
                    or set(replay["observation_counts"]) - SLI_STATUSES
                    or not all(type(count) is int and 0 <= count <= 12_000 for count in replay["observation_counts"].values())
                    or not isinstance(replay.get("reasons", []), list)
                    or not all(isinstance(reason, str) and reason in REPLAY_LIMITS for reason in replay.get("reasons", []))
                    or (replay["status"] == "unavailable" and replay["events"])):
                raise ValueError("invalid_alert_replay_case")
            for event in replay["events"]:
                fields = {"event_id", "rule_id", "entity_key", "firing_tick_ns", "first_hit_ns", "recovered_ns"}
                _snapshot_descriptor(event, fields)
                if (not fields <= event.keys() or not _match(ID_PATTERN, event.get("event_id")) or event["event_id"] in events
                        or (event.get("rule_id"), event.get("entity_key")) not in
                        tuple((rule.id, entity) for rule, entity in REPLAY_RULES)):
                    raise ValueError("invalid_alert_replay_firing")
                tick, _, _, eid = event_order(event)
                expected = _digest(["m3-alert-replay-v1", case["case_id"], str(tick), event["rule_id"],
                                    event["entity_key"]])[:32]
                if (eid != expected or tick % (30 * SECOND) or parse_ns(event["first_hit_ns"]) != tick - 30 * SECOND
                        or event["recovered_ns"] is not None and parse_ns(event["recovered_ns"]) <= tick
                        or event.get("status") == "ok" and event.get("snapshot_id") != eid):
                    raise ValueError("invalid_alert_replay_firing")
                events.add(eid)
            if case["known_onset"].get("status") == "ok" and case["known_onset"]["snapshot_id"] != case["case_id"]:
                raise ValueError("blind_case_snapshot_mismatch")
        else:
            if (set(case) != {"case_id", "window_kind", "observation"}
                    or case["window_kind"] not in ("main", "natural_alert")):
                raise ValueError("invalid_blind_demo_case")
            _snapshot_descriptor(case["observation"], set(), snapshot_pattern=DEMO_SNAPSHOT_ID)
    if suite == "demo" and sum(case["window_kind"] == "main" for case in cases) != minimum:
        raise ValueError("incomplete_blind_manifest")
    return manifest


def matrix(manifest, protocol, batch_id):
    rows = []

    def observation(case, observation_protocol, snapshot, event_id=None):
        context = {"snapshot_id": snapshot.get("snapshot_id"), "content_digest": snapshot.get("content_digest"),
                   "availability": snapshot["status"], "event_id": event_id,
                   "firing_tick_ns": snapshot.get("firing_tick_ns")}
        variants = ("baseline",) if observation_protocol == "demo_natural_alert" else (
            "baseline", *protocol["paired_model_variants"])
        for variant in variants:
            repetitions = [{"repetition_id": 0, "seed": None}] if variant == "baseline" else protocol["model_repetitions"]
            for repetition in repetitions:
                case_id = case["case_id"]
                protocol_key = (observation_protocol + ":" + event_id) if event_id else observation_protocol
                slot_key = [batch_id, case_id, protocol_key, variant, repetition["repetition_id"]]
                rows.append({"id": _digest(slot_key)[:32], "batch_id": batch_id, "case_id": case_id,
                             "protocol": protocol_key, "variant": variant, "repetition_id": repetition["repetition_id"],
                             "status": "planned" if snapshot["status"] == "ok" else "source_unavailable",
                             "data": context | {"seed": repetition["seed"], "observation_protocol": observation_protocol}})

    for case in sorted(manifest["cases"], key=lambda row: row["case_id"]):
        if manifest["suite"] == "re2-ob":
            observation(case, "known_onset", case["known_onset"])
            for event in sorted(case["alert_replay"]["events"], key=event_order):
                observation(case, "alert_replay", event, event["event_id"])
        else:
            observation(case, "demo" if case["window_kind"] == "main" else "demo_natural_alert", case["observation"])
    return rows


def _preflight(manifest, rows, protocol):
    models = [row for row in rows if row["variant"] != "baseline"]
    available = sum(row["data"]["availability"] == "ok" for row in models)
    baselines = sum(row["variant"] == "baseline" and row["data"]["availability"] == "ok" for row in rows)
    reasons = Counter(reason for case in manifest["cases"]
                      for reason in case.get("alert_replay", {}).get("reasons", []))
    return {"cases": len(manifest["cases"]), "alert_replay_coverage_reasons": dict(reasons), "alert_replay_available": sum(
                case["alert_replay"]["status"] == "available" for case in manifest["cases"] if "alert_replay" in case),
            "alert_replay_firings": sum(len(case["alert_replay"]["events"]) for case in manifest["cases"]
                                        if "alert_replay" in case),
            "baseline_slots": len(rows) - len(models), "eligible_baseline_slots": baselines,
            "model_slots": len(models), "eligible_model_slots": available,
            "planned_model_request_upper": len(models) * protocol["max_requests_per_model_slot"],
            "planned_model_reserve_microusd": len(models) * protocol["reserve_usd_micros_per_model_slot"],
            "eligible_model_reserve_microusd": available * protocol["reserve_usd_micros_per_model_slot"],
            "estimated_artifact_bytes": available * artifacts.ANALYSIS_LIMIT + baselines * BASELINE_ESTIMATE_BYTES}


def _source(conn, manifest, slot):
    snapshot = r.one(conn, m.snapshots, slot["data"]["snapshot_id"])
    receipt = r.one(conn, a.outbound_sources, slot["data"]["snapshot_id"])
    if (not snapshot or not receipt or snapshot["content_digest"] != slot["data"]["content_digest"]
            or receipt["digest"] != snapshot["content_digest"]):
        return None
    if manifest["suite"] == "re2-ob":
        incident = snapshot["incident"]
        if (not snapshot["registered"] or receipt["kind"] != "blind_replay"
                or receipt["profile_hash"] != manifest["profile_hash"]
                or receipt["data"].get("batch_id") != manifest["preparation_id"] or incident.get("entry_entity")
                or incident.get("symptom") or incident["incident_id"] != snapshot["snapshot_id"]
                or incident["protocol"] != ("online" if slot["data"]["event_id"] else "known_onset")):
            return None
        if slot["data"]["event_id"]:
            tick = parse_ns(slot["data"]["firing_tick_ns"])
            if parse_ns(incident["incident_time_ns"]) != tick or parse_ns(incident["created_at_ns"]) != tick + 15 * SECOND:
                return None
    elif receipt["kind"] != "demo" or receipt["profile_hash"] != manifest["profile_hash"]:
        return None
    return snapshot


def _attempts(conn, batch_id):
    groups = defaultdict(list)
    rows = conn.execute(select(ATTEMPTS).where(ATTEMPTS.c.batch_id == batch_id).order_by(ATTEMPTS.c.reserved_at_ms,
                                                                                       ATTEMPTS.c.id)).mappings()
    for row in rows:
        groups[row["run_id"]].append(dict(row))
    return groups


def _usage(attempts):
    summary = {"attempts": len(attempts), "verified": sum(row["status"] == "verified" for row in attempts),
               "unknown": sum(row["status"] in {"sending", "unknown"} for row in attempts),
               "charged_microusd": sum(row["charged_microusd"] for row in attempts),
               "input_tokens": sum(row["input_used"] or 0 for row in attempts),
               "output_tokens": sum(row["output_used"] or 0 for row in attempts)}
    prices = defaultdict(Counter)
    for row in attempts:
        price = prices[_digest(row["price"])]
        price["attempts"] += 1
        price["charged_microusd"] += row["charged_microusd"]
    summary["prices"] = dict(prices)
    return summary


def _release(attempts):
    return sorted({row["data"]["response_model"] for rows in attempts.values() for row in rows
                   if row["data"].get("response_model")})


def _fingerprints(attempts):
    return sorted({row["data"]["fingerprint"] for rows in attempts.values() for row in rows
                   if row["data"].get("fingerprint")})


def _release_changed(batch, releases):
    expected = batch["expected_release"]
    return len(releases) > 1 or (expected is not None and bool(releases) and releases != [expected])


def _slots(conn, batch_id, attempts):
    items, runs, agents = a.evaluation_items, m.runs, a.agent_runs
    rows = conn.execute(select(items, runs.c.state.label("run_state"), runs.c.elapsed_seconds, runs.c.report_id,
                               agents.c.model_status, agents.c.data.label("agent_data"))
                        .select_from(items.outerjoin(runs, items.c.run_id == runs.c.id)
                                     .outerjoin(agents, items.c.run_id == agents.c.run_id))
                        .where(items.c.batch_id == batch_id).order_by(items.c.id)).mappings()
    result = []
    for row in rows:
        slot = {column.name: row[column.name] for column in items.c}
        # A resumed slot retains previous physical run IDs for audit.
        run = ({"id": slot["run_id"], "state": row["run_state"], "elapsed_seconds": row["elapsed_seconds"],
                "report_id": row["report_id"]} if row["run_state"] else None)
        agent = row["agent_data"]
        model_status = row["model_status"]
        usage = _usage(attempts.get(slot["run_id"], []))
        status = slot["status"]
        block_reason = agent.get("block_reason") if agent else None
        if run:
            if run["state"] == "queued":
                status = "queued"
            elif run["state"] in r.EXECUTING:
                status = "running"
            elif agent and (model_status == "budget_blocked" or block_reason) and not usage["attempts"]:
                status = "blocked_unattempted"
            elif agent and model_status == "no_candidates":
                status = "legal_empty"
            elif agent and model_status == "success":
                status = "executed_agent"
            elif agent and run["report_id"] and model_status in {"baseline_fallback", "budget_blocked"}:
                status = "executed_fallback"
            elif run["report_id"] and slot["variant"] == "baseline":
                status = "executed_baseline"
            else:
                status = "executed_failed"
        result.append(slot | {"status": status, "model_status": model_status, "usage": usage,
                              "run": run, "block_reason": block_reason})
    return result


def _enqueue(conn, config, db, batch, slots, protocol, room, max_slots):
    manifest = batch["manifest"]
    batch_id = slots[0]["batch_id"]
    mocked = batch["mock"]
    profile = config.model
    available = 0
    blocked = "model_disabled"
    if mocked:
        available = len(slots)
    elif profile:
        try:
            budget.require_authorized(conn, db)
            day = datetime.fromtimestamp(now_ms(conn) / 1000, timezone.utc).date().isoformat()
            scopes = budget._scoped_costs(conn, profile, day, batch_id)
            left = min(getattr(profile.budget, key + "_microusd") - spent for key, spent in scopes.items())
            available = max(0, left // protocol["reserve_usd_micros_per_model_slot"] - sum(
                slot["status"] in {"queued", "running"} and slot["variant"] != "baseline" for slot in slots))
            blocked = "model_budget_preflight"
        except budget.BudgetError as error:
            blocked = error.code
    admitted = 0
    for slot in sorted(slots, key=lambda row: (row["variant"] != "baseline", row["case_id"], row["protocol"],
                                              row["repetition_id"], row["variant"])):
        if slot["status"] not in {"planned", "blocked_unattempted"} or slot["usage"]["attempts"]:
            continue
        agent = slot["variant"] != "baseline"
        needed = artifacts.ANALYSIS_LIMIT if agent else BASELINE_ESTIMATE_BYTES
        snapshot = _source(conn, manifest, slot)
        reason = "source_unverified" if snapshot is None else "storage_limit" if room < needed else (
            blocked if agent and available < 1 else None)
        data = slot["data"]
        if reason is None and (max_slots is None or admitted < max_slots):
            try:
                with conn.begin_nested():
                    origin = snapshot["incident"] | {"entry_entity": None, "symptom": None}
                    incident_id = uuid4().hex
                    conn.execute(m.incidents.insert().values(id=incident_id, environment_id=origin["environment_id"],
                                 source="replay", incident_time_ns=parse_ns(origin["incident_time_ns"]),
                                 created_at_ns=time.time_ns(), alert_state="not_applicable"))
                    run = _new_run(conn, incident_id, origin, snapshot["window"], config.config_hash,
                                   trigger="evaluation", snapshot=snapshot["snapshot_id"])
                    if agent:
                        admit_analysis(conn, config, run_id=run["run_id"], snapshot=snapshot, variant=slot["variant"],
                                       batch_id=batch_id, slot_id=slot["id"], repetition_id=slot["repetition_id"],
                                       seed=data["seed"], mock=mocked)
                    prior = [*data.get("prior_runs", []), slot["run_id"]] if slot["run_id"] else []
                    slot_data = data | {"prior_runs": prior, "reason": None,
                                        "source_partial": snapshot["quality_degraded"]}
                    conn.execute(update(a.evaluation_items).where(a.evaluation_items.c.id == slot["id"])
                                 .values(run_id=run["run_id"], status="queued", data=slot_data))
                admitted += 1
                room -= needed
                available -= int(agent)
            except Conflict as error:
                reason = str(error)
        if reason:
            conn.execute(update(a.evaluation_items).where(a.evaluation_items.c.id == slot["id"])
                         .values(status="blocked_unattempted", data=data | {"reason": reason}))
    return admitted


def evaluate_m3(config, db, manifest, *, batch_id=None, enqueue=False, mock=False, max_slots=None,
                protocol_path=PROTOCOL_PATH, release=None):
    """Preflight at zero model cost. Explicit enqueue admits planned or unpermitted blocked slots."""
    path = _safe_path(manifest)
    protocol = load_protocol(protocol_path)
    manifest = validate_manifest(read_json(path), protocol)
    path_root = _safe_path(config.eval_root / "blind")
    if not path.is_relative_to(path_root):
        raise ValueError("manifest_must_be_in_blind_root")
    manifest_hash = _digest(manifest)
    workflow_hash = workflow_fingerprint(config, mock=mock)
    if release is not None and (mock or not _match(r"[A-Za-z0-9._:-]{1,128}", release)):
        raise ValueError("invalid_model_release")
    if max_slots is not None and (type(max_slots) is not int or not 1 <= max_slots <= 10_000):
        raise ValueError("invalid_slot_limit")
    chosen = _digest([manifest_hash, workflow_hash, release])[:32]
    if batch_id is not None and batch_id != chosen:
        raise ValueError("frozen_batch_profile_or_manifest_changed")
    rows = matrix(manifest, protocol, chosen)
    preflight = _preflight(manifest, rows, protocol)
    room = disk_room(config.eval_root, protocol["evaluation_quota_bytes"], protocol["minimum_free_bytes"])
    with db.write() as conn:
        db.check(conn)
        existing = r.one(conn, a.evaluation_batches, chosen)
        if existing:
            data = existing["data"]
            if data["manifest_hash"] != manifest_hash or data["workflow_hash"] != workflow_hash:
                raise ValueError("frozen_batch_profile_or_manifest_changed")
        else:
            data = {"manifest": manifest, "manifest_hash": manifest_hash, "workflow_hash": workflow_hash,
                    "mock": mock, "expected_release": release, "preflight": preflight, "created_at_ns": time.time_ns()}
            conn.execute(a.evaluation_batches.insert().values(id=chosen, data=data))
            conn.execute(a.evaluation_items.insert(), rows)
        attempts = _attempts(conn, chosen)
        releases = _release(attempts)
        if enqueue and (data.get("sealed_digest") or data.get("sealing") or _release_changed(data, releases)):
            raise ValueError("sealed_or_model_release_changed")
        admitted = (_enqueue(conn, config, db, data, _slots(conn, chosen, attempts), protocol, room, max_slots)
                    if enqueue else 0)
        summary = _summary(data, chosen, _slots(conn, chosen, attempts), releases)
    return summary | {"queued_now": admitted, "available_artifact_bytes": room,
                      "estimated_artifact_space_sufficient": room >= preflight["estimated_artifact_bytes"],
                      "model_admission": budget.status(db, batch_id=chosen)}


def _summary(batch, batch_id, rows, releases):
    counts = dict.fromkeys(SLOT_STATUSES, 0)
    counts.update(Counter(row["status"] for row in rows))
    status = "sealed" if batch.get("sealed_digest") else "version_changed" if _release_changed(batch, releases) else (
        "active" if counts["queued"] or counts["running"] else "incomplete" if any(counts[key] for key in
        ("planned", "blocked_unattempted", "source_unavailable", "executed_failed", "executed_fallback")) else "complete")
    model_rows = [row for row in rows if row["variant"] != "baseline"]
    cost = sum(row["usage"]["charged_microusd"] for row in model_rows)
    return {"batch_id": batch_id, "suite": batch["manifest"]["suite"], "status": status, "counts": counts,
            "preflight": batch["preflight"], "manifest_hash": batch["manifest_hash"], "workflow_hash": batch["workflow_hash"],
            "mock": batch["mock"], "response_models": releases, "charged_microusd": cost}


def _page(rows, cursor, page_size, id_column):
    if not 1 <= page_size <= 100 or cursor is not None and not _match(ID_PATTERN, cursor):
        raise ValueError("invalid_evaluation_cursor")
    available = [row for row in rows if cursor is None or row[id_column] > cursor]
    page = available[:page_size]
    return page, page[-1][id_column] if len(available) > page_size else None


def public_batches(conn, *, cursor=None, page_size=20):
    records = conn.execute(select(a.evaluation_batches).order_by(a.evaluation_batches.c.id)).mappings().all()
    rows, next_cursor = _page(records, cursor, page_size, "id")
    batches = []
    for row in rows:
        attempts = _attempts(conn, row["id"])
        batches.append(_summary(row["data"], row["id"], _slots(conn, row["id"], attempts), _release(attempts)))
    return {"batches": batches, "next_cursor": next_cursor}


def _public_slot(row):
    fields = {key: row[key] for key in ("case_id", "variant", "repetition_id", "status", "run_id", "usage", "model_status")}
    return fields | {"slot_id": row["id"], "protocol": row["data"]["observation_protocol"],
                     "event_id": row["data"]["event_id"], "reason": row["data"].get("reason") or row["block_reason"],
                     "source_partial": row["data"].get("source_partial"),
                     "elapsed_seconds": row["run"]["elapsed_seconds"] if row["run"] else None}


def public_batch(conn, batch_id, *, cursor=None, page_size=20):
    record = r.one(conn, a.evaluation_batches, batch_id)
    if record is None:
        raise ValueError("evaluation_batch_not_found")
    attempts = _attempts(conn, batch_id)
    rows = _slots(conn, batch_id, attempts)
    page, next_cursor = _page(rows, cursor, page_size, "id")
    return _summary(record["data"], batch_id, rows, _release(attempts)) | {
        "items": [_public_slot(row) for row in page], "next_cursor": next_cursor}


def batch_summary(config, db, batch_id):
    with db.read() as conn:
        return public_batch(conn, batch_id)


def _safe_entity(entity):
    return {key: entity[key] for key in ("environment_id", "service_namespace", "service_name")}


def _compact_ranking(ranking):
    return [{"entity": _safe_entity(row["entity"]),
             **({"mechanism": row["mechanism"]} if "mechanism" in row else {})} for row in ranking]


def _baseline_refs(value):
    if isinstance(value, list):
        for item in value:
            yield from _baseline_refs(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("evidence_ids"):
                yield from item
            else:
                yield from _baseline_refs(item)


def _evidence_ids(config, snapshot, cache):
    snapshot_id = snapshot["snapshot_id"]
    if cache.get("snapshot_id") != snapshot_id:
        path = artifacts.snapshot_path(config, snapshot)
        meta, _ = artifacts.manifest(path, expected_sha=snapshot["manifest_sha256"])
        descriptor = next(item for item in meta["files"] if item["path"] == "evidence.jsonl")
        raw = artifacts.verified_bytes(path / "evidence.jsonl", descriptor)
        ids = {json.loads(line)["evidence_id"] for line in raw.splitlines()}
        cache.update(snapshot_id=snapshot_id, ids=ids)
    return cache["ids"]


def _checked_reports(config, row, baseline, analysis, snapshot_row, evidence_cache):
    value = {}
    snapshot = (row["data"]["snapshot_id"], row["data"]["content_digest"])
    if baseline:
        report = json.loads(artifacts.read_report(config, baseline, "report.json"))
        if (report.get("snapshot_id"), report.get("content_digest")) != snapshot or report.get("schema_version") != "glide.report.v1":
            raise ValueError("evaluation_artifact_mismatch")
        ids = _evidence_ids(config, snapshot_row, evidence_cache)
        methods = {}
        names = METHODS if row["variant"] == "baseline" else ("deterministic_rrf_v1",)
        for method in names:
            if method not in report["methods"]:
                continue
            result = report["methods"][method]
            refs = list(_baseline_refs(result))
            methods[method] = {"status": result["status"], "ranking": _compact_ranking(result["ranking"]),
                               "references": len(refs), "verified_references": sum(ref in ids for ref in refs)}
        value["baseline"] = methods
    if analysis:
        report = json.loads(artifacts.read_analysis(config, analysis))
        if ((report.get("snapshot_id"), report.get("content_digest")) != snapshot
                or report.get("run_id") != row["run_id"] or report.get("variant") != row["variant"]
                or report.get("model_status") != row["model_status"]):
            raise ValueError("evaluation_artifact_mismatch")
        raw = artifacts.read_analysis(config, analysis, "facts.jsonl")
        facts = {fact["fact_id"]: fact for fact in map(json.loads, raw.splitlines())}
        ids = _evidence_ids(config, snapshot_row, evidence_cache)
        references = list(_references(report))
        seeds = [_safe_entity(report["entities"][alias]) for alias in report["seeds"]]
        value["analysis"] = {"status": report["status"], "model_status": report["model_status"],
                             "ranking": _compact_ranking(report["ranking"]), "initial_ranking": seeds,
                             "stages": [{key: stage[key] for key in ("role", "status", "reason", "elapsed_ms") if key in stage}
                                        for stage in report["stages"]],
                             "references": len(references), "resolved_references": sum(ref in facts for ref in references),
                             "verified_references": sum(ref in facts and all(parent in ids for parent in facts[ref]["parent_ids"])
                                                        for ref in references)}
    return value


def _seal_index(db, batch_id):
    with db.write() as conn:
        record = r.one(conn, a.evaluation_batches, batch_id)
        if record is None:
            raise ValueError("evaluation_batch_not_found")
        batch = record["data"]
        attempts = _attempts(conn, batch_id)
        rows = _slots(conn, batch_id, attempts)
        if any(row["status"] in {"queued", "running"} for row in rows):
            raise ValueError("evaluation_batch_active")
        indexes = []
        for row in sorted(rows, key=lambda row: (row["data"]["snapshot_id"] or "", row["id"])):
            run = row["run"]
            snapshot = baseline = analysis = None
            if run and run["state"] in r.TERMINAL:
                snapshot = r.one(conn, m.snapshots, row["data"]["snapshot_id"])
                if run["report_id"]:
                    baseline = r.one(conn, m.reports, run["report_id"])
                if row["variant"] != "baseline":
                    analysis = r.one(conn, a.agent_reports, run["id"])
            indexes.append((row, baseline, analysis, snapshot))
        conn.execute(update(a.evaluation_batches).where(a.evaluation_batches.c.id == batch_id)
                     .values(data=batch | {"sealing": True}))
    return batch, indexes, _release(attempts), _fingerprints(attempts)


def seal_batch(config, db, batch_id, output):
    """Publish one immutable blind scoring envelope after workers stop changing all its slots."""
    output = _safe_path(output)
    if not _match(ID_PATTERN, batch_id) or not output.is_relative_to(_safe_path(config.eval_root / "batches")):
        raise ValueError("sealed_results_must_be_in_evaluation_batches_root")
    protocol = load_protocol()
    with file_lock(config.eval_root / "batches" / (".seal-" + batch_id + ".lock")):
        with db.read() as conn:
            existing = r.one(conn, a.evaluation_batches, batch_id)
        if existing and existing["data"].get("sealed_digest") and output.exists():
            if _digest(read_json(output)) != existing["data"]["sealed_digest"]:
                raise ValueError("sealed_results_conflict")
            return output
        batch, indexes, releases, fingerprints = _seal_index(db, batch_id)
        items, cache = [], {}
        for row, baseline, analysis, snapshot in indexes:
            item = _public_slot(row) | {"snapshot_id": row["data"]["snapshot_id"],
                                       "content_digest": row["data"]["content_digest"]}
            try:
                reports = _checked_reports(config, row, baseline, analysis, snapshot, cache)
                if row["variant"] != "baseline" and row["status"] != "executed_fallback":
                    reports.pop("baseline", None)
                item.update(reports)
            except (ValueError, OSError, KeyError):
                item.update(status="executed_failed", reason="evaluation_artifact_corrupt")
            items.append(item)
        published = {"schema_version": SEALED_SCHEMA, "batch_id": batch_id, "manifest": batch["manifest"],
                     "manifest_hash": batch["manifest_hash"], "workflow_hash": batch["workflow_hash"],
                     "mock": batch["mock"], "preflight": batch["preflight"], "response_models": releases,
                     "model_release_changed": _release_changed(batch, releases), "model_fingerprints": fingerprints,
                     "items": items}
        digest = _digest(published)
        if batch.get("sealed_digest") not in (None, digest):
            raise ValueError("sealed_results_conflict")
        if not output.exists() and len(json.dumps(published).encode()) > disk_room(
                config.eval_root, protocol["evaluation_quota_bytes"], protocol["minimum_free_bytes"]):
            raise RuntimeError("storage_limit")
        publish_json(output, published, repeatable=True)
        with db.write() as conn:
            conn.execute(update(a.evaluation_batches).where(a.evaluation_batches.c.id == batch_id)
                         .values(data=batch | {"sealing": False, "sealed_digest": digest}))
    return output
