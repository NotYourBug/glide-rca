"""Additive M3 schema, independent of the original runtime revision."""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Index, Integer, JSON, MetaData, Table, UniqueConstraint

from .models import col, key, runs, snapshots

metadata = MetaData()

agent_runs = Table(
    "agent_runs", metadata, Column("run_id", ForeignKey(runs.c.id), primary_key=True),
    col("variant"), col("profile_hash"), col("phase"), col("model_status", nullable=True),
    col("batch_id", nullable=True), col("slot_id", nullable=True), col("repetition_id", Integer, nullable=True),
    col("seed", BigInteger), col("deadline_ms", BigInteger, nullable=True), col("baseline_hash", nullable=True),
    col("config_path", nullable=True), col("data", JSON),
)
agent_reports = Table(
    "agent_reports", metadata, Column("run_id", ForeignKey(agent_runs.c.run_id), primary_key=True),
    col("relative_path"), col("files", JSON), col("status"), col("model_status"), col("top_candidates", JSON),
)
evaluation_batches = Table("evaluation_batches", metadata, key(), col("data", JSON))
evaluation_items = Table(
    "evaluation_items", metadata, key(),
    Column("batch_id", ForeignKey(evaluation_batches.c.id), nullable=False),
    col("case_id"), col("protocol"), col("variant"), col("repetition_id", Integer),
    Column("run_id", ForeignKey(runs.c.id), nullable=True), col("status"), col("data", JSON),
    UniqueConstraint("batch_id", "case_id", "protocol", "variant", "repetition_id"),
)
feedback = Table(
    "feedback", metadata, Column("run_id", ForeignKey(agent_runs.c.run_id), primary_key=True),
    key("replay_key"), col("data", JSON),
)
outbound_sources = Table(
    "outbound_sources", metadata, Column("snapshot_id", ForeignKey(snapshots.c.snapshot_id), primary_key=True),
    col("digest"), col("kind"), col("profile_hash"), col("data", JSON),
)
model_authorizations = Table(
    "model_authorizations", metadata, key("id", Integer), col("profile_hash"), col("db_identity"),
    col("enabled", Boolean), col("changed_at_ms", BigInteger), col("data", JSON),
)
llm_call_attempts = Table(
    "llm_call_attempts", metadata, key(), Column("run_id", ForeignKey(agent_runs.c.run_id), nullable=False),
    col("owner"), col("token", BigInteger), col("job_name"), col("phase"), col("request_key"),
    col("ordinal", Integer), col("request_day"), col("batch_id", nullable=True), col("experiment_id"),
    col("profile_hash"), col("price", JSON), col("status"), col("reserved_at_ms", BigInteger),
    col("deadline_ms", BigInteger), col("started_at_ms", BigInteger, nullable=True),
    col("settled_at_ms", BigInteger, nullable=True), col("retry_after_ms", BigInteger, nullable=True),
    col("input_reserved", Integer), col("output_reserved", Integer), col("reserved_microusd", BigInteger),
    col("input_used", Integer, nullable=True), col("output_used", Integer, nullable=True),
    col("cached_input_used", Integer, nullable=True), col("charged_microusd", BigInteger),
    col("overshoot", Boolean), col("error_code", nullable=True), col("elapsed_ms", Integer, nullable=True),
    col("data", JSON), UniqueConstraint("run_id", "phase", "request_key", "ordinal"),
)
Index("ix_llm_attempts_run", llm_call_attempts.c.run_id)
Index("ix_llm_attempts_day", llm_call_attempts.c.request_day)
Index("ix_llm_attempts_batch", llm_call_attempts.c.batch_id)
Index("ix_llm_attempts_experiment", llm_call_attempts.c.experiment_id)
