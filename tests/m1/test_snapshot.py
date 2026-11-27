import copy
import json
import hashlib
import os
import subprocess

import pytest

from gala.snapshot import canonical_bytes, load_snapshot, publish_snapshot


def sample_data():
    t = 1_700_000_000_000_000_000
    entity = {"environment_id": "test", "service_namespace": "default", "service_name": "worker"}
    return {
        "schema_version": "glide.snapshot.v1",
        "snapshot_id": "1234567890abcdef1234567890abcdef",
        "incident": {"incident_id": "test-incident", "environment_id": "test", "protocol": "known_onset",
                     "incident_time_ns": t, "created_at_ns": t},
        "window": {"environment_id": "test", "protocol": "known_onset", "incident_time_ns": t,
                   "baseline_start_ns": t - 600_000_000_000, "baseline_end_ns": t - 120_000_000_000,
                   "anomaly_start_ns": t, "as_of_ns": t + 30_000_000_000, "ready_at_ns": t + 45_000_000_000},
        "entities": [entity], "metrics": [], "logs": [{"entity": entity, "event_time_ns": t,
        "observed_time_ns": None, "body": "business request failed", "severity": {"text": "ERROR", "number": 17},
        "attributes": {}, "trace_id": None, "span_id": None, "source_locator": {"file_id": "blind-1", "row": 1}}],
        "spans": [], "quality": [], "policy": {},
    }


def test_snapshot_roundtrip_evidence_and_immutability(tmp_path):
    original = sample_data()
    out = publish_snapshot(original, tmp_path)
    data = load_snapshot(out)
    assert data["logs"][0]["event_time_ns"] == original["logs"][0]["event_time_ns"]
    assert data["logs"][0]["evidence_id"] in {e["evidence_id"] for e in data["evidence"]}
    assert len(data["content_digest"]) == 64
    with pytest.raises((ValueError, FileExistsError)):
        publish_snapshot(original, tmp_path)
    assert load_snapshot(out)["content_digest"] == data["content_digest"]
    assert original == sample_data()


def test_hash_corruption_and_manifest_path_escape_are_rejected(tmp_path):
    out = publish_snapshot(sample_data(), tmp_path)
    log = out / "logs.jsonl"
    log.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hash|size|digest"):
        load_snapshot(out)
    other = tmp_path / "other"
    data = copy.deepcopy(sample_data())
    data["snapshot_id"] = "abcdef1234567890abcdef1234567890"
    out = publish_snapshot(data, other)
    manifest = json.loads((out / "manifest.json").read_text())
    manifest["files"][0]["path"] = "../outside.jsonl"
    (out / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        load_snapshot(out)


def test_quota_and_lock_prevent_publish_without_deleting(tmp_path):
    with pytest.raises(ValueError, match="quota"):
        publish_snapshot(sample_data(), tmp_path, quota_bytes=1)
    assert not list(tmp_path.glob("*/manifest.json"))
    (tmp_path / ".publish.lock").write_text("other-process")
    with pytest.raises((ValueError, FileExistsError)):
        publish_snapshot(sample_data(), tmp_path)
    assert (tmp_path / ".publish.lock").read_text() == "other-process"


def test_wire_precision_and_canonical_rejects_nonfinite():
    raw = canonical_bytes({"event_time_ns": 1700000000000000001, "count": 2})
    assert json.loads(raw)["event_time_ns"] == "1700000000000000001"
    with pytest.raises(ValueError):
        canonical_bytes({"value": float("nan")})


def test_symlink_snapshot_is_rejected(tmp_path):
    out = publish_snapshot(sample_data(), tmp_path / "data")
    link = tmp_path / "link"
    try:
        link.symlink_to(out, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable without Windows developer privilege")
    with pytest.raises(ValueError):
        load_snapshot(link)


def test_expired_deadline_does_not_publish(tmp_path):
    with pytest.raises(TimeoutError):
        publish_snapshot(sample_data(), tmp_path, deadline=0)
    assert not list(tmp_path.glob("*/manifest.json"))


@pytest.mark.parametrize('mutation', ['parent', 'missing_field'])
def test_rehashed_manifest_cannot_register_forged_evidence(tmp_path, mutation):
    out = publish_snapshot(sample_data(), tmp_path)
    path = out / "evidence.jsonl"
    evidence = json.loads(path.read_bytes())
    if mutation == 'parent':
        evidence["parent_ids"] = ["nonexistent-parent"]
    else:
        evidence.pop('payload_digest')
    raw = canonical_bytes(evidence) + b"\n"
    path.write_bytes(raw)
    manifest = json.loads((out / "manifest.json").read_bytes())
    for entry in manifest["files"]:
        if entry["path"] == path.name:
            entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    manifest.pop("content_digest")
    manifest["content_digest"] = hashlib.sha256(canonical_bytes(manifest)).hexdigest()
    (out / "manifest.json").write_bytes(canonical_bytes(manifest))
    with pytest.raises(ValueError, match="evidence|parent"):
        load_snapshot(out)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction protection")
def test_windows_junction_is_rejected(tmp_path):
    out = publish_snapshot(sample_data(), tmp_path / "data")
    link = tmp_path / "junction"
    def quote(p):
        return "'" + str(p).replace("'", "''") + "'"
    command = f"New-Item -ItemType Junction -Path {quote(link)} -Target {quote(out)} | Out-Null"
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                   check=True, capture_output=True)
    try:
        with pytest.raises(ValueError, match="reparse"):
            load_snapshot(link)
    finally:
        assert link.resolve().is_relative_to(tmp_path.resolve())
        link.rmdir()
    assert (out / "manifest.json").exists()
