"""Validated Alertmanager v4 episode ingestion."""

import json
import re
import time
from dataclasses import dataclass

from sqlalchemy import select

from gala.incidents import create_online
from gala.storage.models import alert_events, incidents
from gala.time_policy import ISO_TIME, SECOND, parse_ns

from .rules import digest, load_profile, mapped_entity

MAX_ALERTS = 100
MAX_BODY_BYTES = 1024 * 1024
STATUSES = ("firing", "resolved")
ZERO_TIME = "0001-01-01T00:00:00Z"
GROUP_TEXT = ("groupKey", "status", "receiver", "externalURL")
GROUP_MAPS = ("groupLabels", "commonLabels", "commonAnnotations")
GROUP_REQUIRED = {*GROUP_TEXT, *GROUP_MAPS, "version", "alerts", "truncatedAlerts"}
ALERT_TEXT = ("status", "startsAt", "endsAt", "generatorURL", "fingerprint")
ALERT_REQUIRED = {*ALERT_TEXT, "labels", "annotations"}


@dataclass(frozen=True)
class Episode:
    key: str
    status: str
    rule_id: str
    fingerprint: str
    starts_at: str
    starts_ns: int
    ends_ns: int | None
    entity: dict


def _strings(value):
    return type(value) is dict and all(type(key) is str and type(item) is str for key, item in value.items())


def _time(value):
    try:
        if not ISO_TIME.fullmatch(value):
            raise ValueError
        return parse_ns(value)
    except ValueError:
        raise ValueError("Alertmanager requires a valid time with an explicit timezone") from None


def project(config, payload, received_at_ns):
    if (type(payload) is not dict or not GROUP_REQUIRED <= payload.keys()
            or payload.keys() - GROUP_REQUIRED - {"notification_reason"} or payload["version"] != "4"
            or any(type(payload[key]) is not str for key in GROUP_TEXT)
            or type(payload.get("notification_reason", "")) is not str
            or any(not _strings(payload[key]) for key in GROUP_MAPS)
            or payload["status"] not in STATUSES
            or type(payload["truncatedAlerts"]) is not int or payload["truncatedAlerts"] != 0
            or type(payload["alerts"]) is not list or not 1 <= len(payload["alerts"]) <= MAX_ALERTS):
        raise ValueError("Invalid Alertmanager v4 batch")
    try:
        if len(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                "utf-8")) > MAX_BODY_BYTES:
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid Alertmanager v4 body") from None

    profile = load_profile(config.alert_rules)
    if getattr(config, "profile_digest", profile.digest) != profile.digest:
        raise ValueError("Alert rule profile changed during startup")
    rules = {rule.id: rule for rule in profile.rules}
    episodes = []
    identities = {}
    for alert in payload["alerts"]:
        if (type(alert) is not dict or alert.keys() != ALERT_REQUIRED
                or any(type(alert[key]) is not str for key in ALERT_TEXT)
                or not _strings(alert["labels"]) or not _strings(alert["annotations"])
                or alert["status"] not in STATUSES or not re.fullmatch(r"[0-9a-fA-F]{16}", alert["fingerprint"])):
            raise ValueError("Invalid Alertmanager alert")
        started = _time(alert["startsAt"])
        ended = None if alert["endsAt"] == ZERO_TIME else _time(alert["endsAt"])
        status = alert["status"]
        if (started < 600 * SECOND or started > received_at_ns
                or (ended is not None and ended < started)
                or (status == "resolved" and (ended is None or ended > received_at_ns))):
            raise ValueError("Alertmanager episode time is outside the accepted range")
        labels = alert["labels"]
        rule = rules.get(labels.get("alertname"))
        entity = mapped_entity(config, rule, started) if rule else None
        if (entity is None or labels.get("environment_id") != config.environment_id
                or labels.get("service_name") != entity["service_name"]
                or labels.get("service_namespace") != entity["service_namespace"]):
            raise ValueError("Alertmanager rule or environment mapping rejected")
        fingerprint = alert["fingerprint"].lower()
        key = f"webhook:{digest((config.environment_id, fingerprint, started))}"
        if identities.setdefault(key, rule.id) != rule.id:
            raise ValueError("Conflicting Alertmanager episode mapping")
        episodes.append(Episode(key, status, rule.id, fingerprint, alert["startsAt"], started, ended, entity))
    return episodes


def ingest(config, db, payload, *, received_at_ns=None):
    now = time.time_ns() if received_at_ns is None else received_at_ns
    episodes = project(config, payload, now)
    accepted, deduplicated = 0, 0
    with db.write() as conn:
        for episode in episodes:
            firing = episode.key + ":firing"
            resolved = episode.key + ":resolved"
            prior = {row.key: row for row in conn.execute(select(alert_events).where(
                alert_events.c.key.in_([firing, resolved])))}
            if any(row.data["rule_id"] != episode.rule_id for row in prior.values()):
                raise ValueError("Conflicting Alertmanager episode mapping")
            if resolved in prior or (episode.status == "firing" and firing in prior):
                deduplicated += 1
                continue
            if episode.status == "firing":
                created = create_online(
                    conn, config, incident_time_ns=episode.starts_ns, created_at_ns=now,
                    symptom=f"Alertmanager 告警 {episode.rule_id}", entry_entity=episode.entity, source="webhook",
                )
                incident_id = created["incident_id"]
            else:
                incident_id = prior[firing].incident_id if firing in prior else None
                if incident_id:
                    conn.execute(incidents.update().where(incidents.c.id == incident_id).values(
                        alert_state="resolved", resolved_at_ns=episode.ends_ns))
            conn.execute(alert_events.insert().values(
                key=firing if episode.status == "firing" else resolved, incident_id=incident_id,
                created_at_ns=now, data={
                    "source": "webhook", "transition": episode.status, "rule_id": episode.rule_id,
                    "environment_id": config.environment_id, "fingerprint": episode.fingerprint,
                    "service_name": episode.entity["service_name"], "service_namespace": episode.entity["service_namespace"],
                    "starts_at": episode.starts_at, "starts_at_ns": str(episode.starts_ns),
                    "resolved_at_ns": str(episode.ends_ns) if episode.status == "resolved" else None,
                    "received_at_ns": str(now),
                },
            ))
            accepted += 1
    return {"accepted": accepted, "deduplicated": deduplicated}
