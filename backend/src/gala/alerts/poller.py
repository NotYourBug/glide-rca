"""Independent UTC polling and atomic alert-to-incident transitions."""

import asyncio
import time

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import OperationalError

from gala.incidents import create_online
from gala.storage.db import file_lock
from gala.storage.models import alert_events, alert_states, incidents, runtime_status
from gala.time_policy import SECOND

from .prometheus import TICK_DEADLINE, fetch, observe
from .rules import LAG_SECONDS, TICK_SECONDS, Observation, advance, digest, load_profile, mapped_entity

TICK_NS = TICK_SECONDS * SECOND
LAG_NS = LAG_SECONDS * SECOND
OBSERVATION_HISTORY = 2048


def latest_tick(now_ns):
    return ((now_ns - LAG_NS) // TICK_NS) * TICK_NS


def _upsert(conn, table, key, **fields):
    conn.execute(insert(table).values(key=key, **fields).on_conflict_do_update(
        index_elements=[table.c.key], set_=fields))


def apply_tick(config, db, profile, tick_ns, batch, received_at_ns):
    rules = []
    for rule in profile.rules:
        entity = mapped_entity(config, rule, tick_ns)
        identity = (
            config.environment_id, profile.version, rule.id,
            entity["service_namespace"] if entity else None, entity["service_name"] if entity else rule.service,
        )
        rules.append((rule, entity, digest(identity)))
    state_keys = [state_key for _, _, state_key in rules]
    with db.read() as conn:
        previous_rows = dict(conn.execute(select(alert_states.c.key, alert_states.c.data).where(
            alert_states.c.key.in_(state_keys))).all())

    changes = []
    for rule, entity, state_key in rules:
        previous = previous_rows.get(state_key, {})
        if tick_ns <= previous.get("last_tick_ns", -1):
            continue
        source = previous.get("source_state", {})
        if entity:
            observation, source, changed_epoch = observe(rule, batch, tick_ns, source)
        else:
            observation, changed_epoch = Observation("unavailable", "unmapped_service"), False
        state, transition = advance(previous, tick_ns, observation, epoch_changed=changed_epoch)
        state["source_state"] = source
        changes.append((rule, state_key, entity, previous, state, observation, transition))
    if not changes:
        return

    with db.write() as conn:
        for rule, state_key, entity, previous, state, observation, transition in changes:
            current = conn.execute(select(alert_states.c.data).where(
                alert_states.c.key == state_key)).scalar_one_or_none() or {}
            if current != previous:
                continue
            incident_id = state.get("active_incident_id")
            if transition == "firing":
                created = create_online(
                    conn, config, incident_time_ns=tick_ns, created_at_ns=received_at_ns,
                    symptom=f"固定告警规则触发 {rule.id}", entry_entity=entity, source="poller",
                )
                incident_id = created["incident_id"]
                state["active_incident_id"] = incident_id
            elif transition == "resolved":
                conn.execute(incidents.update().where(incidents.c.id == incident_id).values(
                    alert_state="resolved", resolved_at_ns=tick_ns))
                state["active_incident_id"] = None

            status = observation.status
            if status in {"hit", "normal"}:
                status = "firing" if state["firing"] else "pending" if status == "hit" else "normal"
            data = {
                "environment_id": config.environment_id, "rule_id": rule.id, "rule_version": profile.version,
                "profile_hash": profile.digest, "service_name": rule.service,
                "service_namespace": entity["service_namespace"] if entity else None,
                "metric": rule.metric, "firing": state["firing"],
                "first_hit_at_ns": str(state["first_hit_at_ns"]) if state["first_hit_at_ns"] is not None else None,
                "last_tick_ns": str(tick_ns), "active_incident_id": state.get("active_incident_id"),
                "request_estimate": observation.request_estimate, "value": observation.value,
            }
            _upsert(conn, alert_states, state_key, data=state)
            _upsert(conn, runtime_status, f"rule:{rule.id}", status=status, reason=observation.reason,
                    checked_at_ns=received_at_ns, data=data)
            kind = transition or "observation"
            conn.execute(alert_events.insert().values(
                key=f"poller:{kind}:{state_key}:{tick_ns}", incident_id=incident_id, created_at_ns=received_at_ns,
                data=data | {"source": "poller", "transition": transition, "status": status,
                             "reason": observation.reason, "received_at_ns": str(received_at_ns)},
            ))
        heartbeat = conn.execute(select(runtime_status.c.data).where(
            runtime_status.c.key == "poller")).scalar_one_or_none()
        if (not heartbeat or tick_ns > int(heartbeat["last_tick_ns"])
                or (tick_ns == int(heartbeat["last_tick_ns"]) and heartbeat.get("profile_hash") != profile.digest)):
            unavailable = sum(change[5].status == "unavailable" for change in changes)
            _upsert(conn, runtime_status, "poller", status="degraded" if unavailable else "ok",
                    reason=batch.reason or ("rules_unavailable" if unavailable else None),
                    checked_at_ns=received_at_ns, data={"last_tick_ns": str(tick_ns), "profile_hash": profile.digest})

        observation_keys = select(alert_events.c.key).where(
            alert_events.c.key.like("poller:observation:%")).order_by(
                alert_events.c.created_at_ns.desc(), alert_events.c.key.desc()).offset(OBSERVATION_HISTORY)
        conn.execute(alert_events.delete().where(alert_events.c.key.in_(observation_keys)))


def run(config, db):
    profile = load_profile(config.alert_rules)
    if profile.digest != config.profile_digest:
        raise ValueError("Alert rule profile changed during startup")
    with file_lock(config.state / "alert-poller.lock"):
        with db.read() as conn:
            db.check(conn)
            last = conn.execute(select(runtime_status.c.data).where(
                runtime_status.c.key == "poller")).scalar_one_or_none()
        last_tick = int(last["last_tick_ns"]) if last and last.get("profile_hash") == profile.digest else -1
        while True:
            now = time.time_ns()
            tick = latest_tick(now)
            next_due = tick + TICK_NS + LAG_NS
            if tick <= last_tick:
                time.sleep(min(1, max(0, (next_due - now) / SECOND)))
                continue
            budget = min(TICK_DEADLINE, (next_due - now) / SECOND)
            batch = asyncio.run(fetch(config.m1["endpoints"], profile, tick, time_budget=budget))
            last_tick = tick
            try:
                apply_tick(config, db, profile, tick, batch, max(tick, time.time_ns()))
            except RuntimeError as error:
                if str(error) != "storage_limit":
                    raise
            except OperationalError as error:
                if getattr(error.orig, "sqlite_errorcode", None) not in (5, 6):
                    raise
