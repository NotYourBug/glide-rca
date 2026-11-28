import asyncio
import copy
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from gala.collect import load_config
from gala.time_policy import SECOND

HERE = Path(__file__).parent
CONFIGS = HERE.parents[1] / "configs"
FIXTURES = json.loads((HERE / "fixtures/alerts.json").read_text(encoding="utf-8"))
TICK = 3000


@pytest.fixture
def config():
    return SimpleNamespace(
        environment_id="glide-demo", m1=load_config(CONFIGS / "m1.example.json"),
        alert_rules=CONFIGS / "m2.alert-rules.json",
    )


@pytest.mark.parametrize("example", FIXTURES["observations"])
def test_strict_error_threshold_traffic_and_missing_error(example):
    from gala.alerts.rules import error_observation

    requests = Decimal(example["requests"])
    errors = None if example["errors"] is None else Decimal(example["errors"])
    assert error_observation(requests, errors).status == example["status"]


def test_gap_duplicate_and_restart_preserve_firing_until_three_consecutive_normal_observations():
    from gala.alerts.rules import Observation, advance

    state, event = advance({}, 90 * SECOND, Observation("hit"))
    assert event is None
    assert advance(state, 90 * SECOND, Observation("hit")) == (state, None)
    assert advance(state, 60 * SECOND, Observation("hit")) == (state, None)
    state, event = advance(state, 150 * SECOND, Observation("hit"))
    assert event is None
    state, event = advance(state, 180 * SECOND, Observation("hit"))
    assert event == "firing" and state["first_hit_at_ns"] == 150 * SECOND
    state = json.loads(json.dumps(state))
    state, event = advance(state, 210 * SECOND, Observation("normal"))
    assert event is None
    state, event = advance(state, 240 * SECOND, Observation("insufficient_traffic"))
    assert state["firing"] and event is None
    for second in (270, 300, 330):
        state, event = advance(state, second * SECOND, Observation("normal"))
        if second != 330:
            assert state["firing"] and event is None
    assert event == "resolved" and state["firing"] is False


def _calls(status="STATUS_CODE_ERROR", *, tick=TICK, writer="writer-a", ns="opentelemetry-demo",
           values=None, service="payment"):
    if values is None:
        values = range(tick // 5, tick // 5 + 12, 2)
    labels = {"service_name": service, "service_namespace": ns, "span_kind": "SPAN_KIND_SERVER",
              "status_code": status, "collector_instance_id": writer, "instance": "a"}
    return {"metric": labels, "values": [[tick - 50 + index * 10, str(value)]
                                         for index, value in enumerate(values)]}


def _mock_source(calls, *, overflow=(), buckets=(), counts=(), reverse_vector=False, stale_writer=False,
                 warnings=False):
    def query(request):
        expression = request.url.params["query"]
        tick = int(request.url.params["time"])
        assert request.url.path == "/api/v1/query"
        if expression.startswith("group by"):
            result = [{"metric": {"collector_instance_id": writer}, "value": [tick, "1"]}
                      for writer in {row["metric"]["collector_instance_id"] for row in calls} if writer]
            if stale_writer:
                result.append({"metric": {"collector_instance_id": "unconfigured-service"}, "value": [tick, "1"]})
            return httpx.Response(200, json={"status": "success", "data": {
                "resultType": "vector", "result": result,
            }})
        if "otel_metric_overflow" in expression:
            assert "service_name" not in expression and "span_kind" not in expression
            rows = overflow
        else:
            assert "service_namespace" in expression and "[60s]" in expression
            if "_bucket{" in expression:
                rows = buckets
            elif "_count{" in expression:
                rows = counts
            else:
                rows = calls
        ranged = expression.endswith("[60s]")
        result = []
        for row in rows:
            if ranged:
                result.append({"metric": row["metric"] | {"__name__": expression.split("{")[0]},
                               "values": row["values"]})
            elif not reverse_vector:
                estimate = row.get("estimate", "20" if row["metric"]["status_code"] == "STATUS_CODE_UNSET" else "2")
                result.append({"metric": row["metric"], "value": [tick, estimate]})
        response = {"status": "success", "data": {
            "resultType": "matrix" if ranged else "vector", "result": result,
        }}
        if warnings and expression.startswith("increase"):
            response["warnings"] = ["arbitrary source detail"]
        return httpx.Response(200, json=response)

    return httpx.MockTransport(query)


def _payment(config, calls, *, state=None, tick=TICK, overflow=(), reverse_vector=False,
             stale_writer=False, warnings=False):
    from gala.alerts.prometheus import fetch, observe
    from gala.alerts.rules import load_profile

    profile = load_profile(config.alert_rules)
    batch = asyncio.run(fetch(config.m1["endpoints"], profile, tick * SECOND,
                              transport=_mock_source(calls, overflow=overflow, reverse_vector=reverse_vector,
                                                     stale_writer=stale_writer, warnings=warnings)))
    rule = next(rule for rule in profile.rules if rule.service == "payment")
    return observe(rule, batch, tick * SECOND, state or {})


def test_absent_error_is_unavailable_with_a_good_total(config):
    obs, state, _ = _payment(config, [_calls("STATUS_CODE_UNSET")])
    assert (obs.status, obs.reason) == ("unavailable", "error_series_missing")
    assert len(state["members"]["calls"]) == 1


@pytest.mark.parametrize(("calls", "reason"), [
    ([_calls(values=(10, 11, 15))], "sample_coverage"),
    ([_calls(values=(100, 102, 5, 6, 7, 8))], "counter_reset"),
    ([_calls(ns="")], "source_schema"),
    ([_calls(writer="")], "writer_missing"),
    ([_calls(), _calls("STATUS_CODE_UNSET", writer="writer-b")], "mixed_writers"),
])
def test_ambiguous_observations_are_unavailable(config, calls, reason):
    obs, _, _ = _payment(config, calls)
    assert (obs.status, obs.reason) == ("unavailable", reason)


def test_overflow_without_service_or_kind_disables_the_stream(config):
    overflow = [{"metric": {"otel_metric_overflow": "true"}, "values": [[TICK - 1, "4"]]}]
    obs, _, _ = _payment(config, [_calls()], overflow=overflow)
    assert (obs.status, obs.reason) == ("unavailable", "cardinality_overflow")


def test_raw_and_increase_members_must_match(config):
    obs, _, _ = _payment(config, [_calls()], reverse_vector=True)
    assert (obs.status, obs.reason) == ("unavailable", "series_mismatch")


def test_writer_for_unconfigured_service_disables_the_stream(config):
    obs, _, _ = _payment(config, [_calls()], stale_writer=True)
    assert (obs.status, obs.reason) == ("unavailable", "mixed_writers")


def test_source_warning_is_unavailable_with_no_upstream_text(config):
    obs, _, _ = _payment(config, [_calls()], warnings=True)
    assert (obs.status, obs.reason) == ("unavailable", "source_warning")


@pytest.mark.parametrize(("padding", "reason"), [(1024 * 1024, None), (1536 * 1024, "response_budget")])
def test_polling_responses_share_one_decoded_budget(config, padding, reason):
    from gala.alerts.prometheus import fetch
    from gala.alerts.rules import load_profile

    def response(request):
        mode = "matrix" if request.url.params["query"].endswith("[60s]") else "vector"
        return httpx.Response(200, json={"status": "success",
                                       "data": {"resultType": mode, "result": []}, "padding": "!" * padding})

    batch = asyncio.run(fetch(config.m1["endpoints"], load_profile(config.alert_rules), TICK * SECOND,
                              transport=httpx.MockTransport(response)))
    assert batch.reason == reason


def test_raw_series_limit_applies_across_all_queries(config):
    from gala.alerts.prometheus import fetch
    from gala.alerts.rules import load_profile

    batch = asyncio.run(fetch(config.m1["endpoints"], load_profile(config.alert_rules), TICK * SECOND,
                              transport=_mock_source([_calls()] * 5001)))
    assert batch.reason == "series_limit"


def test_completed_error_rule_survives_a_deadline_in_latency_queries(config):
    from gala.alerts.prometheus import fetch, observe
    from gala.alerts.rules import load_profile

    profile = load_profile(config.alert_rules)
    fast = _mock_source([_calls(), _calls("STATUS_CODE_UNSET")])

    async def responses(request):
        query = request.url.params["query"]
        if "_bucket{" in query or "_count{" in query:
            await asyncio.sleep(5)
        return fast.handler(request)

    batch = asyncio.run(fetch(config.m1["endpoints"], profile, TICK * SECOND, time_budget=0.5,
                              transport=httpx.MockTransport(responses)))
    payment = next(rule for rule in profile.rules if rule.service == "payment")
    latency = next(rule for rule in profile.rules if rule.metric == "latency")
    assert observe(payment, batch, TICK * SECOND, {})[0].status == "hit"
    assert observe(latency, batch, TICK * SECOND, {})[0].reason == "deadline"


def test_repeated_native_source_points_do_not_count_as_new_observations(config):
    calls = [_calls(), _calls("STATUS_CODE_UNSET")]
    _, state, _ = _payment(config, calls)
    calls = [row | {"values": row["values"][1:]} for row in calls]
    obs, _, _ = _payment(config, calls, state=state, tick=TICK + 10)
    assert (obs.status, obs.reason) == ("unavailable", "stale_sample")


@pytest.mark.parametrize(("case", "status", "reason"), [
    ("equal", "normal", None),
    ("above", "hit", None),
    ("missing_bucket", "unavailable", "histogram_boundaries"),
    ("bad_count", "unavailable", "invalid_histogram"),
    ("nonmonotonic", "unavailable", "invalid_histogram"),
])
def test_histogram_requires_matching_complete_monotone_series(config, case, status, reason):
    from gala.alerts.prometheus import fetch, observe
    from gala.alerts.rules import load_profile

    profile = load_profile(config.alert_rules)
    call = _calls("STATUS_CODE_UNSET", service="frontend") | {"estimate": "20"}
    bounds = (2, 4, 6, 8, 10, 50, 100, 200, 400, 800, 1000, 1400, 2000, 5000, 10000, 15000, "+Inf")
    rates = [0, 0, 0, 0, 0, 10, 10, 50, 50, 80, 94 if case == "above" else 95,
             98, 100, 100, 100, 100, 100]
    if case == "missing_bucket":
        bounds, rates = bounds[1:], rates[1:]
    elif case == "nonmonotonic":
        rates[10] = 79
    buckets = [dict(metric=call["metric"] | {"le": str(bound)}, estimate=str(rate),
                    values=[[ts, str(rate + index)] for index, (ts, _) in enumerate(call["values"])])
               for bound, rate in zip(bounds, rates, strict=True)]
    count = dict(metric=call["metric"], estimate="100", values=buckets[-1]["values"])
    if case == "bad_count":
        count["estimate"] = "99"
    batch = asyncio.run(fetch(config.m1["endpoints"], profile, TICK * SECOND,
                              transport=_mock_source([call], buckets=buckets, counts=[count])))
    rule = next(rule for rule in profile.rules if rule.metric == "latency")
    obs, _, _ = observe(rule, batch, TICK * SECOND, {})
    assert (obs.status, obs.reason) == (status, reason)
    if case == "equal":
        assert obs.value == 1000
    if case == "above":
        assert obs.value == 1100


def test_seen_members_are_persistent_and_single_new_writer_resets_epoch(config):
    obs, state, _ = _payment(config, [_calls(), _calls("STATUS_CODE_UNSET")])
    assert obs.status == "hit"
    next_tick = TICK + 30
    obs, state, changed = _payment(config, [_calls(tick=next_tick)], state=state, tick=next_tick)
    assert (obs.reason, changed) == ("series_disappeared", False)
    next_tick += 30
    obs, state, changed = _payment(config, [
        _calls(tick=next_tick, writer="writer-b", values=(20,)),
    ], state=state, tick=next_tick)
    assert (obs.reason, changed) == ("writer_warming", False)
    next_tick += 30
    obs, state, changed = _payment(config, [
        _calls(tick=next_tick, writer="writer-b"),
        _calls("STATUS_CODE_UNSET", tick=next_tick, writer="writer-b"),
    ], state=state, tick=next_tick)
    assert obs.status == "hit" and changed
    assert len(state["members"]["calls"]) == 2


def test_seen_members_of_a_warming_writer_cannot_disappear_on_activation(config):
    _, state, _ = _payment(config, [_calls(), _calls("STATUS_CODE_UNSET")])
    next_tick = TICK + 30
    obs, state, changed = _payment(config, [
        _calls(tick=next_tick, writer="writer-b", values=(100,)),
        _calls("STATUS_CODE_UNSET", tick=next_tick, writer="writer-b"),
    ], state=state, tick=next_tick)
    assert (obs.reason, changed) == ("writer_warming", False)
    next_tick += 30
    obs, _, changed = _payment(config, [
        _calls("STATUS_CODE_UNSET", tick=next_tick, writer="writer-b"),
    ], state=json.loads(json.dumps(state)), tick=next_tick)
    assert (obs.reason, changed) == ("series_disappeared", False)


def test_historical_ticks_are_skipped_instead_of_replayed():
    from gala.alerts.poller import latest_tick

    assert latest_tick(315 * SECOND - 1) == 270 * SECOND
    assert latest_tick(315 * SECOND) == 300 * SECOND


def test_webhook_validates_entire_batch_and_uses_each_alerts_state(config):
    from gala.alerts.webhook import project

    payload = copy.deepcopy(FIXTURES["webhook"])
    now = 1_800_000_000 * SECOND
    episode, = project(config, payload, now)
    assert episode.status == "firing" and episode.entity["service_name"] == "payment"
    assert episode.starts_at == "2026-11-28T00:00:00+08:00"
    invalid = copy.deepcopy(payload["alerts"][0])
    invalid["labels"]["environment_id"] = "another-environment"
    payload["alerts"].append(invalid)
    with pytest.raises(ValueError, match="mapping"):
        project(config, payload, now)


@pytest.fixture
def database(tmp_path, config):
    from gala.app_config import AppConfig
    from gala.storage.db import Database
    from hashlib import sha256
    from gala.snapshot import canonical_bytes

    app = AppConfig(
        root=tmp_path, m1=config.m1, alert_rules=config.alert_rules,
        profile_digest=sha256(config.alert_rules.read_bytes()).hexdigest(),
        config_hash=sha256(canonical_bytes(config.m1)).hexdigest(),
        port=18080, development=False, webhook_token=None,
    )
    db = Database(app)
    db.initialize()
    return app, db


def test_polling_persists_one_firing_incident_and_resolves_only_its_alert(database):
    from sqlalchemy import select
    from gala.alerts.poller import apply_tick
    from gala.alerts.prometheus import fetch
    from gala.alerts.rules import load_profile
    from gala.storage.models import alert_events, incidents, runs

    config, db = database
    profile = load_profile(config.alert_rules)
    for tick, error_delta in [(3000, "2"), (3030, "2"), (3030, "2"),
                              (3060, "0"), (3090, "0"), (3120, "0")]:
        error = _calls(tick=tick) | {"estimate": error_delta}
        total = _calls("STATUS_CODE_UNSET", tick=tick)
        batch = asyncio.run(fetch(config.m1["endpoints"], profile, tick * SECOND,
                                  transport=_mock_source([error, total])))
        apply_tick(config, db, profile, tick * SECOND, batch, (tick + 15) * SECOND)
    with db.read() as conn:
        incident, = conn.execute(select(incidents)).mappings().all()
        run, = conn.execute(select(runs)).mappings().all()
        events = conn.execute(select(alert_events.c.data).where(
            alert_events.c.incident_id == incident["id"])).scalars().all()
    assert incident["incident_time_ns"] == 3030 * SECOND
    assert incident["alert_state"] == "resolved" and incident["resolved_at_ns"] == 3120 * SECOND
    assert run["incident_id"] == incident["id"] and run["state"] == "queued"
    critical = [event for event in events if event["transition"]]
    assert [event["transition"] for event in critical] == ["firing", "resolved"]
    assert critical[0]["first_hit_at_ns"] == str(3000 * SECOND)


def test_webhook_early_resolution_and_old_episode_do_not_create_or_close_new_incident(database):
    from sqlalchemy import select
    from gala.alerts.webhook import ingest
    from gala.storage.models import alert_events, incidents, runs

    config, db = database
    payload = copy.deepcopy(FIXTURES["webhook"])
    alert = payload["alerts"][0]

    def send(status, start, end="0001-01-01T00:00:00Z"):
        alert.update(status=status, startsAt=start, endsAt=end)
        return ingest(config, db, payload, received_at_ns=1_800_000_000 * SECOND)

    old = "2026-11-28T00:00:00+08:00"
    new = "2026-11-28T01:00:00+08:00"
    assert send("resolved", old, "2026-11-28T00:20:00+08:00")["accepted"] == 1
    assert send("firing", old)["deduplicated"] == 1
    assert send("firing", new)["accepted"] == 1
    assert send("firing", new)["deduplicated"] == 1
    assert send("resolved", old, "2026-11-28T00:20:00+08:00")["deduplicated"] == 1
    bad = copy.deepcopy(alert)
    bad["fingerprint"] = "invalid"
    payload["alerts"].append(bad)
    with pytest.raises(ValueError):
        send("resolved", new, "2026-11-28T01:20:00+08:00")
    with db.read() as conn:
        incident, = conn.execute(select(incidents)).mappings().all()
        run, = conn.execute(select(runs)).mappings().all()
        records = conn.execute(select(alert_events.c.data)).scalars().all()
    assert incident["alert_state"] == "firing" and run["incident_id"] == incident["id"]
    assert len(records) == 2
    assert all("ignored" not in json.dumps(record) for record in records)
