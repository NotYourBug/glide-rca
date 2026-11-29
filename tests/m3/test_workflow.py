import json
import time
from copy import deepcopy
from hashlib import sha256

import pytest

from gala.agent.report import write_analysis
from gala.agent.workflow import analyze
from .test_evidence import SECOND, TAU, snapshot, span


def canned(role, payload, schema, repair=False):
    if role == "consolidation":
        return {"candidates": [{"entity": row["entity"], "mechanism": "unknown", "score": 0.5,
                                "fact_ids": row["fact_ids"]}
                               for row in payload["candidates"]]}
    if role == "investigator":
        return {"entity": payload["entity"], "mechanism": "unknown", "score": 0.5,
                "support_ids": [fact["id"] for fact in payload["facts"] if fact["kind"] in {
                    "metric_anomaly", "server_anomaly", "observed_server_error"}]}
    if role == "synthesis":
        return {"candidates": [{"entity": row["entity"], "mechanism": "unknown", "score": 0.5,
                                "fact_ids": row["fact_ids"]}
                               for row in reversed(payload["candidates"])]}
    return {"suggestions": []}


def test_health_does_not_start_model():
    def unexpected(*args):
        pytest.fail("empty seeds must not invoke a role")

    report = analyze(*snapshot(anomalous=False), unexpected)
    assert report["status"] == "insufficient_evidence"
    assert report["model_status"] == "no_candidates"
    assert report["ranking"] == []


def test_four_roles_only_see_aliases_and_one_hop_changes_ranking():
    original = snapshot()
    old_inputs = deepcopy(original)
    calls = []

    def invoke(role, payload, schema, repair=False):
        calls.append(role)
        serialized = json.dumps(payload)
        for secret in ("first-private", "second-private", "third-private", "opaque-fixture", "private-series-id",
                       "private-instance", "PRIVATE-RAW-LOG", "private-symptom", str(TAU), "trace_id",
                       "source_locator", "b" * 64):
            assert secret not in serialized
        return canned(role, payload, schema, repair)

    full = analyze(*original, invoke)
    assert calls == ["consolidation", "investigator", "investigator", "synthesis", "remediation"]
    assert [row["entity"]["service_name"] for row in full["ranking"]] == ["second-private", "first-private"]
    assert full["ranking"][0]["status"] == "provisional"
    assert full["ranking"][0]["admission"] == "observed_server_error"
    assert full["model_status"] == "success"
    assert original == old_inputs
    calls.clear()
    ablated = analyze(*original, invoke, variant="no_graph")
    assert calls == ["consolidation", "synthesis", "remediation"]
    assert [row["entity"]["service_name"] for row in ablated["ranking"]] == ["first-private"]


def test_bad_reference_gets_one_fixed_repair_then_baseline_fallback():
    calls = []

    def foreign(role, payload, schema, repair=False):
        if role == "synthesis":
            calls.append(repair)
            return {"candidates": [{"entity": "S999", "mechanism": "unknown", "score": 0.5,
                                    "fact_ids": ["E99999"]}]}
        return canned(role, payload, schema, repair)

    report = analyze(*snapshot(), foreign)
    assert calls == [False, True]
    assert report["model_status"] == "baseline_fallback"
    assert report["ranking"][0]["entity"]["service_name"] == "first-private"
    assert "E99999" not in json.dumps(report)


def test_archive_is_hashed_exclusive_and_rejects_dangling_refs(tmp_path):
    data, baseline, graph = snapshot()
    value = analyze(data, baseline, graph, canned)
    target = tmp_path / "analysis"
    kwargs = {"snapshot_id": data["snapshot_id"], "content_digest": data["content_digest"],
              "baseline_hash": "d" * 64, "quota_bytes": 2 * 1024**2, "deadline": time.monotonic() + 5}
    metadata = write_analysis(target, value, **kwargs)
    assert set(metadata["files"]) == {"analysis.json", "analysis.md", "facts.jsonl", "manifest.json"}
    for name, descriptor in metadata["files"].items():
        raw = (target / name).read_bytes()
        assert descriptor == {"bytes": len(raw), "sha256": sha256(raw).hexdigest()}
    with pytest.raises(FileExistsError):
        write_analysis(target, value, **kwargs)
    broken = deepcopy(value)
    broken["ranking"][0]["fact_ids"] = ["e" * 64]
    with pytest.raises(ValueError):
        write_analysis(tmp_path / "broken", broken, **kwargs)
    assert list(tmp_path.iterdir()) == [target]


def test_supported_early_stop_requires_cited_independent_anomalies():
    observations = [span("first-private", 1 + bucket * 20 + sample, 1, (bucket * 10 + 1) * SECOND)
                    for bucket in range(3) for sample in range(20)]

    def high_score(role, payload, schema, repair=False):
        output = canned(role, payload, schema, repair)
        if role == "investigator":
            output["score"] = 0.7
        return output

    full = analyze(*snapshot(spans=observations), high_score)
    assert full["status"] == "supported"
    assert full["branches"][0]["stop_reason"] == "supported_early_stop"
    missing_independent = analyze(*snapshot(spans=observations, unit="unknown"), high_score)
    assert missing_independent["status"] == "provisional"
    assert missing_independent["branches"][0]["stop_reason"] == "no_observed_edge"


def test_measured_low_resource_refutes_threshold_and_removes_only_local_claim(tmp_path):
    def high_threshold(role, payload, schema, repair=False):
        if role == "investigator":
            facts = {item["kind"]: item["id"] for item in payload["facts"]}
            return {"entity": payload["entity"], "mechanism": "cpu_saturation", "score": 0.9,
                    "support_ids": [facts["metric_anomaly"]], "counter_fact_ids": [facts["resource_measurement"]],
                    "threshold": {"fact_id": facts["metric_anomaly"], "value": 40}}
        return canned(role, payload, schema, repair)

    data, baseline, graph = snapshot(spans=[])
    report = analyze(data, baseline, graph, high_threshold)
    assert report["model_status"] == "success"
    assert report["status"] == "insufficient_evidence"
    assert report["ranking"] == []
    counter = report["investigations"][0]
    assert counter["contradicted"]
    assert counter["counter_fact_ids"] and counter["removed_fact_id"]
    write_analysis(tmp_path / "analysis", report, snapshot_id=data["snapshot_id"],
                   content_digest=data["content_digest"], baseline_hash="c" * 64,
                   quota_bytes=2 * 1024**2, deadline=time.monotonic() + 5)


def test_hard_supplier_error_preserves_baseline_without_more_dispatch():
    calls = []

    def unauthorized(role, payload, schema, repair=False):
        calls.append(role)
        raise RuntimeError("provider_unauthorized")

    report = analyze(*snapshot(), unauthorized)
    assert calls == ["consolidation"]
    assert report["partial"] and report["model_status"] == "baseline_fallback"
    assert report["ranking"][0]["entity"]["service_name"] == "first-private"
