"""M3 admission, fenced baseline references, and fixed worker invocation."""
import asyncio
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select, update

from . import artifacts
from .app_config import PROJECT, load_model_profile
from .jobs.child import REPORT_FILES
from .snapshot import _safe_path, canonical_bytes, load_snapshot, publish_snapshot
from .storage import agent_models as a, models as m, repository as r
from .storage.db import Database, now_ms

ROLE_PHASES = {"consolidation": "consolidation", "investigator": "investigation",
               "synthesis": "synthesis", "remediation": "remediation"}
PHASE_RESERVE = {"consolidation": 95, "investigator": 95, "synthesis": 50, "remediation": 5}
ADMISSION_BLOCKS = {"budget_blocked", "model_disabled", "model_key_missing", "model_not_authorized",
                    "model_price_expired", "model_profile_unavailable", "model_profile_mismatch",
                    "model_source_unverified", "model_source_not_authorized", "model_release_changed"}
REPAIRABLE_OUTPUT = {"model_invalid_json", "model_invalid_schema", "model_truncated"}


def _code_hash(files, packages=()):
    base = Path(__file__).parent
    contents = {name: hashlib.sha256((base / name).read_bytes()).hexdigest() for name in files}
    return hashlib.sha256(canonical_bytes({"files": contents, "packages": {
        name: version(name) for name in packages}})).hexdigest()


def baseline_fingerprint():
    return _code_hash(("report.py", "ranking.py", "snapshot.py", "topology.py", "baro_reference.py",
                       "identity.py", "time_policy.py", "models.py"),
                      ("glide-rca", "numpy", "pandas", "scikit-learn", "networkx", "scipy", "pydantic"))


def workflow_fingerprint(config, *, mock=False):
    from .agent import schemas
    from .llm.provider import MODEL_NAME

    return hashlib.sha256(canonical_bytes({
        "baseline": baseline_fingerprint(),
        "workflow": _code_hash(("agent_runtime.py", "agent/evidence.py", "agent/workflow.py",
                                "agent/schemas.py", "agent/report.py", "llm/provider.py", "llm/budget.py",
                                *(f"agent/prompts/{role}.txt" for role in ROLE_PHASES))),
        "prompt": schemas.PROMPT_VERSION,
        "model": "mock" if mock else MODEL_NAME,
    })).hexdigest()


def demo_collection(config_hash):
    from .collect import load_config

    known = load_config(PROJECT / "configs" / "m1.example.json")
    return config_hash == hashlib.sha256(canonical_bytes(known)).hexdigest()


def admit_analysis(conn, config, *, run_id, snapshot, variant="full", batch_id=None, slot_id=None,
                   repetition_id=None, seed=11, mock=False, probe=False):
    from .incidents import Conflict
    from .llm import budget

    if variant not in ("full", "no_graph") or (variant == "no_graph" and not batch_id):
        raise ValueError("invalid_analysis_variant")
    if not mock:
        if snapshot is None and not demo_collection(config.config_hash):
            raise Conflict("model_source_unverified")
        try:
            budget.require_authorized(conn, Database(config), snapshot_id=snapshot["snapshot_id"]
                                      if snapshot else None, source=None if snapshot
                                      else ("demo", config.config_hash), probe=probe)
        except budget.BudgetError as exc:
            raise Conflict(exc.code) from None
    model = config.model
    conn.execute(a.agent_runs.insert().values(
        run_id=run_id, variant=variant, phase="queued", profile_hash="mock" if mock else model.digest,
        batch_id=batch_id, slot_id=slot_id, repetition_id=repetition_id, seed=seed,
        data={"mock": mock, "probe": probe, "workflow_hash": workflow_fingerprint(config, mock=mock)}))


def verified_baseline(config, db, claimed, snapshot, deadline):
    """Reuse only an immutable baseline with matching recorded execution inputs."""
    fingerprint = baseline_fingerprint()
    with db.read() as conn:
        rows = conn.execute(select(m.reports, m.run_events.c.details).join(
            m.runs, m.runs.c.report_id == m.reports.c.id).join(
            m.run_events, m.run_events.c.run_id == m.runs.c.id).where(
            m.reports.c.snapshot_id == snapshot["snapshot_id"],
            m.runs.c.config_hash == claimed["config_hash"],
            m.run_events.c.event_code == "baseline_indexed"
        ).order_by(m.runs.c.created_at_ns, m.reports.c.id).limit(360)).mappings().all()
    for row in rows:
        if time.monotonic() >= deadline:
            raise TimeoutError("deadline_exceeded")
        if (row["details"].get("fingerprint") != fingerprint
                or row["details"].get("manifest_sha256") != snapshot["manifest_sha256"]):
            continue
        if set(row["files"]) != set(REPORT_FILES):
            raise ValueError("artifact_corrupt")
        for name in REPORT_FILES:
            if time.monotonic() >= deadline:
                raise TimeoutError("deadline_exceeded")
            raw = artifacts.read_report(config, row, name)
            if name == "report.json":
                report = json.loads(raw)
                if (report["content_digest"] != snapshot["content_digest"]
                        or report["snapshot_id"] != snapshot["snapshot_id"]
                        or canonical_bytes(report["window"]) != canonical_bytes(snapshot["window"])):
                    raise ValueError("artifact_corrupt")
        return {col.name: row[col.name] for col in m.reports.columns} | {
            "id": uuid4().hex, "run_id": claimed["id"]}
    return None


def index_baseline(conn, claimed, snapshot, report, *, reused, require_deadline=True):
    if not r.fence(conn, claimed, deadline=require_deadline):
        return False
    conn.execute(m.reports.insert().values(**report))
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(report_id=report["id"]))
    conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == claimed["id"]).values(
        baseline_hash=report["files"]["report.json"]["sha256"], phase="baseline_ready"))
    record_baseline(conn, claimed, snapshot, reused)
    return True


def record_baseline(conn, claimed, snapshot, reused):
    r.event(conn, claimed["id"], "ranking", "baseline_indexed", fingerprint=baseline_fingerprint(),
            manifest_sha256=snapshot["manifest_sha256"], reused=reused)


def finish(conn, claimed, state, model_status, *, reason=None, elapsed=None, report=None, metrics=None):
    if state not in r.TERMINAL or not r.fence(conn, claimed, deadline=report is not None):
        return False
    if report is not None:
        conn.execute(a.agent_reports.insert().values(run_id=claimed["id"], **report))
    conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == claimed["id"]).values(
        phase="terminal", model_status=model_status))
    conn.execute(update(m.runs).where(m.runs.c.id == claimed["id"]).values(
        state=state, reason=reason, elapsed_seconds=elapsed))
    r.event(conn, claimed["id"], state, reason or "analysis_indexed", **(metrics or {}))
    return True


def _mock(role, payload, schema):
    """Use fixed response fields and actual aliases from the allowed input; no transport."""
    if role == "investigator":
        from .agent.evidence import LOCAL_ANOMALIES

        allowed = LOCAL_ANOMALIES | {"observed_server_error"}
        facts = [item["id"] for item in payload["facts"] if item["kind"] in allowed]
        answer = {"entity": payload["entity"], "mechanism": "unknown", "score": 0.5, "support_ids": facts[:12]}
    elif role == "remediation":
        answer = {"suggestions": [{"entity": row["entity"], "category": "mitigate", "action": "collect_evidence",
                                   "fact_ids": row["fact_ids"][:1]} for row in payload["candidates"][:3]
                                  if row["fact_ids"]]}
    else:
        answer = {"candidates": [{"entity": row["entity"], "mechanism": "unknown", "score": 0.5,
                                  "fact_ids": row["fact_ids"]} for row in payload["candidates"] if row["fact_ids"]]}
    return schema.model_validate(answer)


def execute_analysis(job):
    from .agent.report import write_analysis
    from .agent.workflow import analyze
    from .jobs.child import _snapshot_meta
    from .llm import budget, provider

    run = job["run"]
    agent = job["agent"]
    metadata = _snapshot_meta(job["snapshot_path"], job["manifest_sha256"])
    data = load_snapshot(job["snapshot_path"])
    if any(data[key] != metadata[key] for key in ("snapshot_id", "content_digest")):
        raise ValueError("artifact_corrupt")
    baseline_path = job["baseline_path"]
    baseline = json.loads(artifacts.verified_bytes(baseline_path / "report.json", job["baseline_files"]["report.json"]))
    graph = json.loads(artifacts.verified_bytes(baseline_path / "graph.json", job["baseline_files"]["graph.json"]))
    if (baseline["snapshot_id"] != metadata["snapshot_id"] or baseline["content_digest"] != metadata["content_digest"]
            or agent["baseline_hash"] != job["baseline_files"]["report.json"]["sha256"]):
        raise ValueError("artifact_corrupt")
    profile = load_model_profile(job["profile_path"]) if "profile_path" in job else None
    db = Database(SimpleNamespace(db_path=job["db_path"], model=profile))
    if (not agent["data"]["mock"] and (profile is None or profile.digest != agent["profile_hash"])):
        raise ValueError("config_unavailable")
    deadline = job["deadline"]
    if agent["data"]["workflow_hash"] != workflow_fingerprint(None, mock=agent["data"]["mock"]):
        raise ValueError("config_unavailable")
    with db.read() as conn:
        current = r.one(conn, m.runs, run["id"])
        indexed = r.one(conn, m.reports, current["report_id"]) if current and current["report_id"] else None
        if (not indexed or indexed["files"] != job["baseline_files"]
                or indexed["snapshot_id"] != metadata["snapshot_id"]):
            raise ValueError("artifact_corrupt")
    binding = budget.Binding(run["id"], run["owner"], run["token"], job["job_name"], deadline,
                             snapshot_id=metadata["snapshot_id"], snapshot_digest=metadata["content_digest"],
                             baseline_hash=agent["baseline_hash"])
    last_permit = {}

    def enter_phase(phase):
        with db.write() as conn:
            if not r.fence(conn, run, deadline=True):
                raise RuntimeError("execution_revoked")
            table = a.agent_runs
            row = r.one(conn, table, run["id"])
            if row["phase"] != phase:
                conn.execute(update(table).where(table.c.run_id == run["id"]).values(phase=phase))
                r.event(conn, run["id"], "ranking", phase)

    def invoke(role, payload, schema, repair=False):
        phase = ROLE_PHASES[role]
        phase_deadline = deadline - PHASE_RESERVE[role]
        if time.monotonic() + 5 > phase_deadline:
            raise RuntimeError("deadline_exceeded")
        enter_phase(phase)
        if agent["data"]["mock"]:
            return _mock(role, payload, schema)
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not provider.valid_key(key):
            raise RuntimeError("model_key_missing")
        prompt = (Path(__file__).parent / "agent" / "prompts" / (role + ".txt")).read_text(encoding="utf-8")
        if repair:
            prompt += "\nReturn a corrected JSON object using only the supplied entity and fact IDs."
        request = provider.Request(phase, prompt, payload)
        request_key = str(payload.get("entity", role))
        logical_key = (phase, request_key)
        if repair and logical_key in last_permit:
            last_permit[logical_key].reject_output()
        while True:
            try:
                permit = budget.reserve(db, binding, phase, request.input_estimate, request.max_output,
                                        request_key=request_key, request_hash=request.digest, profile=profile)
                result = asyncio.run(provider.generate_json(request, schema, permit, key=key))
                last_permit[logical_key] = permit
                return result.value
            except budget.BudgetError as exc:
                raise RuntimeError(exc.code) from None
            except provider.ProviderError as exc:
                if exc.code in REPAIRABLE_OUTPUT:
                    raise ValueError("invalid_output") from None
                wait = exc.retry_after or 0
                if repair or not exc.retryable or time.monotonic() + wait + 5 > phase_deadline:
                    raise RuntimeError(exc.code) from None
                repair = True
                if wait:
                    time.sleep(wait)

    if agent["data"].get("probe"):
        enter_phase("consolidation")
        request = provider.probe_request()
        key = os.environ.get("DEEPSEEK_API_KEY")
        try:
            if not provider.valid_key(key):
                raise RuntimeError("model_key_missing")
            permit = budget.reserve(db, binding, request.phase, request.input_estimate, request.max_output,
                                    request_key=budget.PROBE_REQUEST_KEY, request_hash=request.digest, profile=profile)
            asyncio.run(provider.generate_json(request, provider.ProbeResponse, permit, key=key))
        except (budget.BudgetError, provider.ProviderError, RuntimeError) as exc:
            with db.write() as conn:
                if r.fence(conn, run, deadline=True):
                    r.event(conn, run["id"], "ranking", getattr(exc, "code", "model_key_missing"))
            raise ValueError("probe_failed") from None
    result = analyze(data, baseline, graph, invoke, variant=agent["variant"], seed=agent["seed"])
    with db.write() as conn:
        if not r.fence(conn, run, deadline=True):
            raise RuntimeError("execution_revoked")
        usage = usage_summary(conn, run["id"])
        block = next((stage["reason"] for stage in result["stages"] if stage["reason"] in ADMISSION_BLOCKS), None)
        state_data = agent["data"]
        if block and not usage["attempts"]:
            state_data = state_data | {"block_reason": block}
        conn.execute(update(a.agent_runs).where(a.agent_runs.c.run_id == run["id"]).values(
            phase="publishing", data=state_data))
        r.event(conn, run["id"], "ranking", "publishing")
        result["versions"]["workflow_hash"] = agent["data"]["workflow_hash"]
        result.update(run_id=run["id"], parent_run_id=run["parent_run_id"], model_profile=agent["profile_hash"],
                      repetition_id=agent["repetition_id"], batch_id=agent["batch_id"],
                      mock=agent["data"]["mock"],
                      usage=usage)
    outcome = write_analysis(job["output_path"], result, snapshot_id=metadata["snapshot_id"],
                             content_digest=metadata["content_digest"], baseline_hash=agent["baseline_hash"],
                             quota_bytes=job["quota_bytes"], deadline=deadline)
    return {"relative_path": ".", **{key: metadata[key] for key in (
        "snapshot_id", "content_digest", "manifest_sha256", "quality_degraded")}, **outcome}


def usage_summary(conn, run_id):
    table = a.llm_call_attempts
    rows = conn.execute(select(table).where(table.c.run_id == run_id).limit(18)).mappings().all()
    return {
        "attempts": len(rows), "charged_microusd": sum(row["charged_microusd"] for row in rows),
        "unknown_microusd": sum(row["charged_microusd"] for row in rows if row["input_used"] is None),
        "input_tokens": sum(row["input_used"] or 0 for row in rows),
        "cached_input_tokens": sum(row["cached_input_used"] or 0 for row in rows),
        "output_tokens": sum(row["output_used"] or 0 for row in rows),
        "overshoot": any(row["overshoot"] for row in rows),
    }


def claimed_deadline(conn, identity):
    table = a.agent_runs
    row = r.one(conn, table, identity)
    if row:
        conn.execute(update(table).where(table.c.run_id == identity).values(deadline_ms=now_ms(conn) + 300000))
    return row


def enqueue_probe(config, db, key):
    """Use the same supervisor and ledger with a deterministic, empty synthetic snapshot."""
    from .incidents import _new_run, _remember, find_receipt
    from .llm import budget
    from .time_policy import SECOND, resolve_window

    work = _safe_path(config.state / "probe-inputs")
    snapshot_id = hashlib.sha256(b"glide-m3-fixed-synthetic-probe-v1").hexdigest()[:32]
    at = 1_700_000_000 * SECOND
    incident = {"incident_id": snapshot_id, "environment_id": "glide-synthetic-probe",
                "protocol": "known_onset", "incident_time_ns": at, "created_at_ns": at}
    with db.read() as conn:
        budget.require_authorized(conn, db, source=("synthetic_probe", budget.PROBE_SOURCE_HASH), probe=True)
    if not (work / snapshot_id).is_dir():
        try:
            publish_snapshot({"schema_version": "glide.snapshot.v1", "snapshot_id": snapshot_id,
                              "incident": incident, "window": resolve_window(incident, at),
                              "entities": [], "metrics": [], "logs": [], "spans": [], "quality": [],
                              "policy": {}}, work, quota_bytes=1024**2)
        except FileExistsError:
            pass
    synthetic = load_snapshot(work / snapshot_id)
    if synthetic["incident"]["environment_id"] != incident["environment_id"] or any(
            synthetic[kind] for kind in artifacts.COLLECTIONS):
        raise ValueError("invalid_synthetic_probe_snapshot")
    artifacts.register(config, db, work / snapshot_id)
    with db.write() as conn:
        digest, original = find_receipt(conn, "synthetic_probe", key, {})
        if original:
            return original
        row = r.one(conn, m.snapshots, snapshot_id)
        budget.register_source(conn, snapshot_id, row["content_digest"], "synthetic_probe", budget.PROBE_SOURCE_HASH)
        identity = uuid4().hex
        conn.execute(m.incidents.insert().values(id=identity, environment_id=incident["environment_id"],
                     source="probe", incident_time_ns=at, created_at_ns=time.time_ns(), alert_state="not_applicable"))
        accepted = _new_run(conn, identity, row["incident"], row["window"], config.config_hash,
                            snapshot=snapshot_id, trigger="model_probe")
        admit_analysis(conn, config, run_id=accepted["run_id"], snapshot=row, probe=True)
        return _remember(conn, "synthetic_probe", key, digest, accepted)
