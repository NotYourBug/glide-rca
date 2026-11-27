import json

import pytest

from gala.cli import main
from gala.report import diagnose_snapshot
from gala.snapshot import publish_snapshot
from test_snapshot import sample_data


def test_empty_health_report_repeats_and_rejects_output_overwrite(tmp_path):
    path = publish_snapshot(sample_data(), tmp_path / "snapshots")
    results = []
    for n in range(3):
        output = tmp_path / str(n)
        diagnose_snapshot(path, output)
        result = json.loads((output / "report.json").read_bytes())
        assert result["status"] == "insufficient_evidence"
        assert result["methods"]["deterministic_rrf_v1"]["ranking"] == []
        assert (output / "graph.json").exists()
        assert (output / "report.md").exists()
        runtime = json.loads((output / 'run.json').read_bytes())
        assert runtime['peak_process_bytes'] > 0
        assert 'process' in runtime['memory_scope']
        results.append(result)
    assert results[0] == results[1] == results[2]
    with pytest.raises(FileExistsError):
        diagnose_snapshot(path, tmp_path / "0")
    assert main(["verify", "--snapshot", str(path)]) == 0
    assert main(["diagnose", "--snapshot", str(path), "--output", str(tmp_path / "0")]) == 2


def test_cli_invalid_arguments_have_stable_exit_status():
    assert main(["verify", "--snapshot", "missing-snapshot"]) == 2


def test_collect_partial_exit_and_validation_errors_do_not_echo_secrets(tmp_path, monkeypatch, capsys):
    from gala import collect
    from gala.models import IncidentInput
    data = sample_data()
    data["quality"] = [{"source": "fixture", "modality": "logs", "status": "partial",
                        "completeness": "unknown"}]
    snapshot = publish_snapshot(data, tmp_path / "snapshots")
    incident = tmp_path / "incident.json"
    incident.write_text("{}")
    monkeypatch.setattr(collect, "load_config", lambda p: {})
    monkeypatch.setattr(collect, "collect_snapshot", lambda *a: snapshot)
    args = ["collect", "--config", "unused.json", "--incident", str(incident), "--data-root", "unused"]
    assert main(args) == 1

    def fail(*args):
        return IncidentInput.model_validate({"symptom": "Authorization: Bearer SENTINEL_CANARY"})
    monkeypatch.setattr(collect, "collect_snapshot", fail)
    assert main(args) == 2
    assert "SENTINEL_CANARY" not in capsys.readouterr().out


def test_score_cli_publishes_new_directory(tmp_path, monkeypatch):
    from gala.evaluation import score
    def fake_score(reports, labels, path):
        path.write_text('{"denominator":6}')
        return path
    monkeypatch.setattr(score, "score_reports", fake_score)
    out = tmp_path / "scores"
    args = ["score", "--reports", "unused", "--labels", "unused", "--output", str(out)]
    assert main(args) == 0
    assert json.loads((out / "scores.json").read_bytes())["denominator"] == 6
    assert main(args) == 2
