"""Fence each physical request and retain conservative charges across restarts."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import re
import time
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert

from ..snapshot import _safe_path
from ..storage import agent_models as m, models as core, repository as r
from ..storage.db import now_ms
from .provider import HARD_ERRORS, MAX_INPUT, MAX_OUTPUT, PHASE_OFFSETS, RETRYABLE_ERRORS, Usage, _identifier, probe_request

MAX_ATTEMPTS = 18
MAX_CONCURRENCY = 3
MAX_CASE_INPUT = 80_000
MAX_CASE_OUTPUT = 18_000
MANDATORY = ("consolidation", "synthesis", "remediation")
ACTIVE = ("reserved", "sending")
HASH = re.compile(r"[0-9a-f]{64}")
ATTEMPTS = m.llm_call_attempts
PROBE_REQUEST_KEY = "synthetic_probe"
PROBE_SOURCE_HASH = probe_request().digest


class BudgetError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Binding:
    run_id: str
    owner: str
    token: int
    job_name: str
    deadline_monotonic: float
    snapshot_id: str
    snapshot_digest: str
    baseline_hash: str


def _day(now):
    return datetime.fromtimestamp(now / 1000, timezone.utc).date()


def _db_identity(db):
    path = _safe_path(db.config.db_path)
    info = path.stat()
    return hashlib.sha256(f"{path}\n{info.st_dev}\n{info.st_ino}".encode()).hexdigest()


def _profile(db, profile):
    return profile if profile is not None else getattr(db.config, "model", None)


def _published(db, profile):
    path = _safe_path(db.config.db_path.parent / "configs" / (profile.digest + ".json"))
    try:
        with path.open("rb") as stream:
            return stream.read(65537) == profile.encoded
    except OSError:
        return False


def set_authorization(db, enabled: bool):
    """Explicit operator consent for this exact profile on this authority database."""
    if type(enabled) is not bool:
        raise BudgetError("invalid_model_authorization")
    profile = _profile(db, None)
    with db.write() as conn:
        db.check(conn)
        now = now_ms(conn)
        if enabled:
            if profile is None or not profile.enabled:
                raise BudgetError("model_disabled")
            if not profile.valid_on(_day(now)):
                raise BudgetError("model_price_expired")
            if not _published(db, profile):
                raise BudgetError("model_profile_unavailable")
        values = dict(id=1, enabled=enabled, profile_hash=profile.digest if profile else "unavailable",
                      db_identity=_db_identity(db), changed_at_ms=now, data={"authorization_id": uuid4().hex})
        conn.execute(insert(m.model_authorizations).values(**values).on_conflict_do_update(
            index_elements=[m.model_authorizations.c.id], set_=values))


def _authorization(conn, db, profile, now):
    if profile is None or not profile.enabled:
        raise BudgetError("model_disabled")
    if not profile.valid_on(_day(now)):
        raise BudgetError("model_price_expired")
    row = r.one(conn, m.model_authorizations, 1)
    if (not row or not row["enabled"] or row["profile_hash"] != profile.digest
            or row["db_identity"] != _db_identity(db)):
        raise BudgetError("model_not_authorized")
    return row["data"]["authorization_id"]


def _source(conn, snapshot_id, snapshot_digest=None):
    snapshot = r.one(conn, core.snapshots, snapshot_id)
    receipt = r.one(conn, m.outbound_sources, snapshot_id)
    if (not snapshot or not receipt or snapshot["all_sources_unavailable"]
            or snapshot["content_digest"] != receipt["digest"]
            or snapshot_digest is not None and snapshot["content_digest"] != snapshot_digest):
        raise BudgetError("model_source_unverified")
    return receipt["kind"], receipt["profile_hash"]


def _require_source(profile, source, *, probe=False):
    allowed = (profile.allow_synthetic_probe and source == ("synthetic_probe", PROBE_SOURCE_HASH)) if probe else (
        source in {(entry.kind, entry.profile_hash) for entry in profile.sources})
    if not allowed:
        raise BudgetError("model_source_not_authorized")


def _release_changed(conn, batch_id, expected):
    model = ATTEMPTS.c.data["response_model"].as_string()
    observed = conn.execute(select(model).where(ATTEMPTS.c.batch_id == batch_id, model.is_not(None))
                            .distinct().limit(2)).scalars().all()
    return len(observed) > 1 or bool(expected and observed and expected != observed[0])


def require_authorized(conn, db, *, profile=None, snapshot_id=None, source=None, probe=False):
    """Validate the payment gate, optionally admitting one known snapshot or controlled source."""
    profile = _profile(db, profile)
    _authorization(conn, db, profile, now_ms(conn))
    if snapshot_id is not None:
        source = _source(conn, snapshot_id)
    if source is not None or probe:
        _require_source(profile, source, probe=probe)


def register_source(conn, snapshot_id, digest, kind, profile_hash, *, batch_id=None):
    """Register a verified receipt from the controlled collection or preparation path."""
    snapshot = r.one(conn, core.snapshots, snapshot_id)
    if (not snapshot or snapshot["content_digest"] != digest or not isinstance(digest, str)
            or not HASH.fullmatch(digest) or kind not in {"demo", "blind_replay", "synthetic_probe"}
            or not isinstance(profile_hash, str) or not HASH.fullmatch(profile_hash)
            or kind == "synthetic_probe" and (profile_hash != PROBE_SOURCE_HASH or batch_id is not None)
            or batch_id is not None and not _identifier(batch_id)):
        raise BudgetError("model_source_unverified")
    receipt = r.one(conn, m.outbound_sources, snapshot_id)
    if receipt is None:
        conn.execute(m.outbound_sources.insert().values(snapshot_id=snapshot_id, digest=digest, kind=kind,
                     profile_hash=profile_hash, data={"created_at_ms": now_ms(conn), "batch_id": batch_id}))
    elif (receipt["digest"], receipt["kind"], receipt["profile_hash"]) != (digest, kind, profile_hash):
        raise BudgetError("model_source_conflict")


def _active(conn, db, binding, phase, profile, now):
    claimed = dict(id=binding.run_id, state="ranking", owner=binding.owner, token=binding.token)
    if not r.fence(conn, claimed, now, deadline=True):
        raise BudgetError("model_execution_revoked")
    run = r.one(conn, core.runs, binding.run_id)
    agent = r.one(conn, m.agent_runs, binding.run_id)
    if (not agent or agent["phase"] != phase or run["execution_job_name"] != binding.job_name
            or not binding.job_name or not run["report_id"] or not agent["baseline_hash"]):
        raise BudgetError("model_execution_revoked")
    report = r.one(conn, core.reports, run["report_id"])
    if (run["snapshot_id"] != binding.snapshot_id or agent["baseline_hash"] != binding.baseline_hash
            or not report or report["run_id"] != binding.run_id or report["snapshot_id"] != binding.snapshot_id
            or report["files"].get("report.json", {}).get("sha256") != binding.baseline_hash):
        raise BudgetError("model_execution_revoked")
    if not isinstance(binding.snapshot_digest, str) or not HASH.fullmatch(binding.snapshot_digest):
        raise BudgetError("model_source_unverified")
    if not agent["deadline_ms"] or not math.isfinite(binding.deadline_monotonic):
        raise BudgetError("model_deadline")
    offset = PHASE_OFFSETS[phase]
    available_ms = min(run["deadline_ms"] - now, agent["deadline_ms"] - offset * 1000 - now,
                       int((binding.deadline_monotonic - offset - time.monotonic()) * 1000))
    if available_ms < 5000:
        raise BudgetError("model_deadline")
    approval = _authorization(conn, db, profile, now)
    if agent["profile_hash"] != profile.digest:
        raise BudgetError("model_profile_mismatch")
    _require_source(profile, _source(conn, binding.snapshot_id, binding.snapshot_digest),
                    probe=agent["data"].get("probe") is True)
    if agent["batch_id"] is not None:
        batch = r.one(conn, m.evaluation_batches, agent["batch_id"])
        if not batch or batch["data"].get("sealed_digest"):
            raise BudgetError("model_batch_unavailable")
        if _release_changed(conn, agent["batch_id"], batch["data"].get("expected_release")):
            raise BudgetError("model_release_changed")
    return agent, min(45000, available_ms), approval


def _cost(price, input_tokens, cached, output_tokens):
    cached = cached or 0
    numerator = ((input_tokens - cached) * price["uncached_input_microusd_per_million"]
                 + cached * price["cached_input_microusd_per_million"]
                 + output_tokens * price["output_microusd_per_million"])
    return (numerator + 999_999) // 1_000_000


def _scoped_costs(conn, profile, day, batch_id):
    experiment = ATTEMPTS.c.experiment_id == profile.experiment_id
    batch = ATTEMPTS.c.batch_id == batch_id
    if batch_id is None:
        batch = batch & experiment
    return {name: conn.execute(select(func.coalesce(func.sum(ATTEMPTS.c.charged_microusd), 0)).where(scope))
            .scalar_one() for name, scope in (("day", ATTEMPTS.c.request_day == day), ("batch", batch),
                                             ("total", experiment))}


def _limits(conn, rows, profile, phase, request_key, input_estimate, max_output, now):
    if any(row["error_code"] in HARD_ERRORS for row in rows):
        raise BudgetError("model_provider_blocked")
    if conn.execute(select(ATTEMPTS.c.id).where(ATTEMPTS.c.experiment_id == profile.experiment_id,
                                               ATTEMPTS.c.overshoot).limit(1)).first():
        raise BudgetError("model_budget_overshoot")
    if conn.execute(select(func.count()).select_from(ATTEMPTS).where(ATTEMPTS.c.status.in_(ACTIVE),
                     ATTEMPTS.c.deadline_ms > now)).scalar_one() >= MAX_CONCURRENCY:
        raise BudgetError("model_concurrency_limit")
    attempts = [row for row in rows if row["phase"] == phase and row["request_key"] == request_key]
    if attempts and (len(attempts) >= 2 or attempts[0]["error_code"] not in RETRYABLE_ERRORS
                     or (attempts[0]["retry_after_ms"] or 0) > now):
        raise BudgetError("model_retry_limit")
    stages = tuple(PHASE_OFFSETS)
    remaining_roles = 0 if request_key == PROBE_REQUEST_KEY else sum(
        role in stages[stages.index(phase) + 1:] and not any(row["phase"] == role for row in rows)
        for role in MANDATORY)
    for scope, limit, reservation, protected in (
        ("input", MAX_CASE_INPUT, input_estimate, remaining_roles * MAX_INPUT),
        ("output", MAX_CASE_OUTPUT, max_output, remaining_roles * MAX_OUTPUT),
    ):
        consumed = sum(row[f"{scope}_reserved"] if row[f"{scope}_used"] is None else row[f"{scope}_used"]
                       for row in rows)
        if consumed + reservation + protected > limit:
            raise BudgetError("model_run_token_limit")
    if len(rows) + 1 + remaining_roles > MAX_ATTEMPTS:
        raise BudgetError("model_run_attempt_limit")
    return 1 + len(attempts), remaining_roles


def reserve(db, binding, phase, input_estimate, max_output, *, request_key, profile=None, request_hash=None):
    """Commit a distinct, conservatively priced attempt before any transmission."""
    if (phase not in PHASE_OFFSETS or type(input_estimate) is not int or not 1 <= input_estimate <= MAX_INPUT
            or type(max_output) is not int or not 1 <= max_output <= MAX_OUTPUT or not _identifier(request_key)
            or request_hash is not None and (not isinstance(request_hash, str) or not HASH.fullmatch(request_hash))):
        raise BudgetError("model_invalid_reservation")
    profile = _profile(db, profile)
    with db.write() as conn:
        now = now_ms(conn)
        agent, available_ms, approval = _active(conn, db, binding, phase, profile, now)
        conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.status.in_(ACTIVE), ATTEMPTS.c.deadline_ms <= now)
                     .values(status="unknown"))
        rows = conn.execute(select(ATTEMPTS).where(ATTEMPTS.c.run_id == binding.run_id)).mappings().all()
        if agent["data"].get("probe") is True:
            probe = probe_request()
            if rows or agent["batch_id"] is not None or (phase, input_estimate, max_output, request_key, request_hash) != (
                    probe.phase, probe.input_estimate, probe.max_output, PROBE_REQUEST_KEY, probe.digest):
                raise BudgetError("invalid_model_probe")
        elif request_key == PROBE_REQUEST_KEY:
            raise BudgetError("invalid_model_probe")
        ordinal, remaining_roles = _limits(conn, rows, profile, phase, request_key, input_estimate, max_output, now)
        day = _day(now).isoformat()
        pressure = _scoped_costs(conn, profile, day, agent["batch_id"])
        price = profile.price.model_dump(mode="json")
        cost = _cost(price, input_estimate, 0, max_output)
        protected = remaining_roles * _cost(price, MAX_INPUT, 0, MAX_OUTPUT)
        for scope, spent in pressure.items():
            if spent + cost + protected > getattr(profile.budget, scope + "_microusd"):
                raise BudgetError(f"model_{scope}_budget_limit")
        attempt_id = uuid4().hex
        conn.execute(ATTEMPTS.insert().values(
            id=attempt_id, run_id=binding.run_id, owner=binding.owner, token=binding.token, job_name=binding.job_name,
            phase=phase, request_key=request_key, ordinal=ordinal, request_day=day, batch_id=agent["batch_id"],
            experiment_id=profile.experiment_id, profile_hash=profile.digest, price=price, status="reserved",
            reserved_at_ms=now, deadline_ms=now + available_ms, input_reserved=input_estimate,
            output_reserved=max_output, reserved_microusd=cost, charged_microusd=cost, overshoot=False,
            data={"authorization_id": approval, "request_hash": request_hash}))
    return Permit(db, binding, profile, attempt_id)


@dataclass(frozen=True, repr=False)
class Permit:
    db: object
    binding: Binding
    profile: object
    id: str

    def _attempt(self, conn):
        row = r.one(conn, ATTEMPTS, self.id)
        if (not row or (row["run_id"], row["owner"], row["token"], row["job_name"], row["profile_hash"])
                != (self.binding.run_id, self.binding.owner, self.binding.token, self.binding.job_name,
                    self.profile.digest)):
            raise BudgetError("model_permit_invalid")
        return row

    def begin(self, phase, input_estimate, max_output, *, request_hash=None):
        """Consume once, after rechecking consent and lease immediately before dispatch."""
        with self.db.write() as conn:
            now = now_ms(conn)
            row = self._attempt(conn)
            if (row["status"] != "reserved" or (row["phase"], row["input_reserved"], row["output_reserved"])
                    != (phase, input_estimate, max_output) or row["data"]["request_hash"] != request_hash):
                raise BudgetError("model_permit_invalid")
            agent, available_ms, approval = _active(conn, self.db, self.binding, phase, self.profile, now)
            if approval != row["data"]["authorization_id"]:
                raise BudgetError("model_not_authorized")
            if conn.execute(select(ATTEMPTS.c.id).where(ATTEMPTS.c.experiment_id == self.profile.experiment_id,
                                                       ATTEMPTS.c.overshoot).limit(1)).first():
                raise BudgetError("model_budget_overshoot")
            if conn.execute(select(ATTEMPTS.c.id).where(ATTEMPTS.c.run_id == self.binding.run_id,
                                                       ATTEMPTS.c.error_code.in_(HARD_ERRORS)).limit(1)).first():
                raise BudgetError("model_provider_blocked")
            now = now_ms(conn)
            monotonic = time.monotonic()
            available_ms = min(available_ms, row["deadline_ms"] - now,
                               agent["deadline_ms"] - PHASE_OFFSETS[phase] * 1000 - now,
                               int((self.binding.deadline_monotonic - PHASE_OFFSETS[phase] - monotonic) * 1000))
            if available_ms < 5000:
                raise BudgetError("model_deadline")
            claimed = dict(id=self.binding.run_id, state="ranking", owner=self.binding.owner, token=self.binding.token)
            if not r.fence(conn, claimed, now, deadline=True):
                raise BudgetError("model_execution_revoked")
            deadline = monotonic + available_ms / 1000
            conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.id == self.id).values(
                status="sending", started_at_ms=now))
        return deadline

    def settle(self, usage, error_code, elapsed_ms, *, retry_after=0, metadata=None):
        with self.db.write() as conn:
            row = self._attempt(conn)
            if row["started_at_ms"] is None or row["settled_at_ms"] is not None:
                return
            now = now_ms(conn)
            valid_usage = isinstance(usage, Usage) and all(type(value) is int and 0 <= value <= 100_000_000
                for value in (usage.input_tokens, usage.output_tokens)) and usage.input_tokens > 0 and (
                usage.cached_input_tokens is None or type(usage.cached_input_tokens) is int
                and 0 <= usage.cached_input_tokens <= usage.input_tokens)
            values = dict(status="unknown", settled_at_ms=now,
                          error_code=_identifier(error_code), elapsed_ms=max(0, min(elapsed_ms, 2**31 - 1)),
                          retry_after_ms=now + math.ceil(1000 * min(max(retry_after, 0), 86400)),
                          data=row["data"] | {key: identifier for key, value in (metadata or {}).items()
                                               if key in {"request_id", "fingerprint", "request_model",
                                                          "response_model", "prompt_hash", "schema_hash"}
                                               and (identifier := _identifier(value)) is not None})
            if valid_usage:
                cost = _cost(row["price"], usage.input_tokens, usage.cached_input_tokens, usage.output_tokens)
                values.update(status="verified", input_used=usage.input_tokens, output_used=usage.output_tokens,
                              cached_input_used=usage.cached_input_tokens, charged_microusd=cost,
                              overshoot=(usage.input_tokens > row["input_reserved"] or cost > row["reserved_microusd"]
                                         or usage.output_tokens > row["output_reserved"]))
            conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.id == self.id).values(**values))
            if row["batch_id"] is not None and values["data"].get("response_model"):
                batch = r.one(conn, m.evaluation_batches, row["batch_id"])
                if batch and _release_changed(conn, row["batch_id"], batch["data"].get("expected_release")):
                    conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.id == self.id).values(
                        error_code="model_release_changed"))
                    return "model_release_changed"

    def reject_output(self):
        """Allow the one repair when programmatic evidence validation rejected the role output."""
        with self.db.write() as conn:
            row = self._attempt(conn)
            if row["status"] == "verified" and row["error_code"] is None:
                conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.id == self.id).values(
                    error_code="model_invalid_schema"))


def recover_attempts(conn, run_id):
    """Set unknown after the named Job is confirmed stopped, retaining the full reservation."""
    return conn.execute(update(ATTEMPTS).where(ATTEMPTS.c.run_id == run_id, ATTEMPTS.c.status.in_(ACTIVE))
                        .values(status="unknown")).rowcount


def run_summary(conn, run_id):
    rows = conn.execute(select(ATTEMPTS).where(ATTEMPTS.c.run_id == run_id)).mappings().all()
    return {"attempts": len(rows), "verified": sum(row["status"] == "verified" for row in rows),
            "unknown": sum(row["status"] != "verified" for row in rows),
            "input_tokens": sum(row["input_used"] or 0 for row in rows),
            "output_tokens": sum(row["output_used"] or 0 for row in rows),
            "charged_microusd": sum(row["charged_microusd"] for row in rows),
            "overshoot": any(row["overshoot"] for row in rows)}


def status(db, *, batch_id=None):
    profile = _profile(db, None)
    with db.read() as conn:
        now = now_ms(conn)
        try:
            _authorization(conn, db, profile, now)
            code = "authorized"
        except BudgetError as error:
            code = error.code
        budgets = {}
        if profile:
            used = _scoped_costs(conn, profile, _day(now).isoformat(), batch_id)
            for scope, amount in used.items():
                limit = getattr(profile.budget, scope + "_microusd")
                budgets[scope] = {"limit_microusd": limit, "charged_microusd": amount}
        probe = conn.execute(select(ATTEMPTS).where(ATTEMPTS.c.request_key == PROBE_REQUEST_KEY)
                             .order_by(ATTEMPTS.c.reserved_at_ms.desc(), ATTEMPTS.c.id.desc())
                             .limit(1)).mappings().first()
        last_probe = None
        if probe:
            last_probe = {key: probe[key] for key in ("status", "error_code", "profile_hash", "charged_microusd",
                                                     "input_used", "output_used", "cached_input_used")}
            last_probe["checked_at_ns"] = str((probe["settled_at_ms"] or probe["reserved_at_ms"]) * 1_000_000)
            last_probe.update({key: probe["data"][key] for key in ("response_model", "fingerprint", "request_id")
                               if key in probe["data"]})
        authorized = code == "authorized"
        return {"enabled": bool(profile and profile.enabled), "authorized": authorized, "status": code,
                "model": profile.model if profile else None, "profile_hash": profile.digest if profile else None,
                "source_kinds": sorted({source.kind for source in profile.sources}) if authorized else [],
                "allow_synthetic_probe": bool(authorized and profile.allow_synthetic_probe),
                "budget": budgets, "last_probe": last_probe}
