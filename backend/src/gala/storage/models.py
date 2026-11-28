"""Initial M2 SQLite schema. Version later additions through Alembic."""
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, Float, ForeignKey, Index,
    Integer, JSON, MetaData, String, Table,
)

metadata = MetaData()


def key(name="id", kind=String):
    return Column(name, kind, primary_key=True)


def col(name, kind=String, *, nullable=False):
    return Column(name, kind, nullable=nullable)


def link(name, target, *, nullable=False, unique=False):
    return Column(name, String, ForeignKey(target), nullable=nullable, unique=unique)


environments = Table("environments", metadata, key(), col("config_hash"), col("profile_hash"),
                     col("enabled", Boolean), col("summary", JSON))
incidents = Table(
    "incidents", metadata, key(), col("environment_id"), col("source"),
    col("incident_time_ns", BigInteger), col("created_at_ns", BigInteger),
    col("entry_entity", JSON, nullable=True), col("symptom", nullable=True),
    col("alert_state"), col("resolved_at_ns", BigInteger, nullable=True),
)
snapshots = Table(
    "snapshots", metadata, key("snapshot_id"), col("content_digest"), col("relative_path"),
    col("manifest_sha256"), col("incident", JSON), col("window", JSON),
    col("validated_at_ns", BigInteger), col("all_sources_unavailable", Boolean),
    col("quality_degraded", Boolean), col("registered", Boolean),
)
runs = Table(
    "runs", metadata, key(), link("incident_id", "incidents.id"),
    link("parent_run_id", "runs.id", nullable=True), col("trigger"), col("state"),
    col("input_json", JSON), col("window_json", JSON), col("config_hash"),
    link("snapshot_id", "snapshots.snapshot_id", nullable=True),
    col("report_id", nullable=True), col("ready_at_ms", BigInteger),
    col("created_at_ns", BigInteger), col("owner", nullable=True),
    col("token", BigInteger, nullable=True), col("lease_expires_ms", BigInteger, nullable=True),
    col("deadline_ms", BigInteger, nullable=True), col("execution_job_name", nullable=True),
    col("reason", nullable=True), col("elapsed_seconds", Float, nullable=True),
    CheckConstraint("state IN ('queued','collecting','ranking','completed','partial','failed','cancelled','interrupted')"),
)
Index("ix_runs_ready", runs.c.state, runs.c.ready_at_ms, runs.c.created_at_ns, runs.c.id)
Index("ix_runs_incident", runs.c.incident_id, runs.c.created_at_ns)
Index("ix_incidents_created", incidents.c.created_at_ns, incidents.c.id)
reports = Table(
    "reports", metadata, key(), link("run_id", "runs.id", unique=True),
    link("snapshot_id", "snapshots.snapshot_id"), col("relative_path"), col("files", JSON),
    col("execution_id"), col("status"), col("top_candidates", JSON),
)
run_events = Table(
    "run_events", metadata, Column("run_id", String, ForeignKey("runs.id"), primary_key=True),
    key("sequence", Integer), col("created_at_ns", BigInteger), col("stage"), col("event_code"), col("details", JSON),
)
idempotency_keys = Table(
    "idempotency_keys", metadata, key("operation"), key("key"), col("request_hash"), col("response", JSON),
)
worker_state = Table(
    "worker_state", metadata, key("slot", Integer), col("owner", nullable=True),
    col("token", BigInteger), col("lease_expires_ms", BigInteger),
    link("active_run_id", "runs.id", nullable=True), col("heartbeat_ms", BigInteger),
    CheckConstraint("slot = 1"),
)
alert_states = Table("alert_states", metadata, key("key"), col("data", JSON))
alert_events = Table(
    "alert_events", metadata, key("key"), link("incident_id", "incidents.id", nullable=True),
    col("data", JSON), col("created_at_ns", BigInteger),
)
runtime_status = Table(
    "runtime_status", metadata, key("key"), col("status"), col("reason", nullable=True),
    col("checked_at_ns", BigInteger), col("data", JSON),
)
