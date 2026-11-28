import json
import os
import time
from uuid import uuid4

import pytest

from gala import collect
from gala.cli import main
from gala.report import diagnose_snapshot
from gala.snapshot import publish_snapshot
from tests.m1.test_snapshot import sample_data


def test_report_quota_rejects_before_any_temporary_output(tmp_path):
    snapshot = publish_snapshot(sample_data(), tmp_path / "snapshots")
    reference = tmp_path / "reference"
    diagnose_snapshot(snapshot, reference)
    incomplete_budget = sum((reference / name).stat().st_size for name in ("graph.json", "report.json", "report.md"))
    report = tmp_path / "reports" / "limited"
    with pytest.raises(ValueError, match="quota"):
        diagnose_snapshot(snapshot, report, output_quota_bytes=incomplete_budget)
    assert list(tmp_path.glob("reports/**/*")) == []


def test_collect_passes_quota_to_snapshot_publisher(tmp_path, monkeypatch):
    data = sample_data()
    incident = dict(data["incident"], protocol="online")
    monkeypatch.setattr(collect, "_validate_config", lambda config: config)

    async def capture(*_args):
        return dict(data, incident=incident, window=collect.resolve_window(incident))

    monkeypatch.setattr(collect, "_capture", capture)
    with pytest.raises(ValueError, match="quota"):
        collect.collect_snapshot({"environment_id": "test"}, incident, tmp_path, quota_bytes=1)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="requires Windows Job Objects")
def test_m2_supervised_report_has_same_business_bytes_as_old_cli(tmp_path):
    from gala.jobs.executor import execute, job_name

    snapshot = publish_snapshot(sample_data(), tmp_path / "snapshots")
    cli_output = tmp_path / "old"
    assert main(["diagnose", "--snapshot", str(snapshot), "--output", str(cli_output)]) == 0
    output = tmp_path / "new"
    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "operation": "diagnose", "snapshot_path": str(snapshot), "output_path": str(output),
        "quota_bytes": 1_000_000, "result_path": str(tmp_path / "result.json"),
    }), encoding="utf-8")
    result = execute(job, job_name(tmp_path, uuid4().hex, 1), time.monotonic() + 30, lambda: True)
    for name in ("graph.json", "report.json", "report.md"):
        assert (output / name).read_bytes() == (cli_output / name).read_bytes()
    assert result["execution_id"] == json.loads((output / "run.json").read_bytes())["run_id"]
    assert result["status"] == "insufficient_evidence"
