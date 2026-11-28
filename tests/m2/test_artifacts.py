from pathlib import Path
import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from gala.artifacts import manifest, register, verified_bytes
from gala.snapshot import canonical_bytes
from gala.storage.models import snapshots


def test_read_hash_matches_bytes_served(tmp_path):
    path = tmp_path / "report.json"
    path.write_bytes(b"abc")
    descriptor = {"bytes": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
    assert verified_bytes(path, descriptor) == b"abc"
    path.write_bytes(b"abd")
    with pytest.raises(ValueError):
        verified_bytes(path, descriptor)


def test_manifest_rejects_extra_files(tmp_path):
    home = tmp_path / "a"
    home.mkdir()
    metadata = {"files": []}
    (home / "manifest.json").write_bytes(canonical_bytes(metadata))
    assert manifest(home)[0] == metadata
    (home / "labels.json").write_text("private")
    with pytest.raises(ValueError):
        manifest(home)


def test_register_keeps_original_and_rejects_added_files(m2, tmp_path):
    config, db = m2
    from tests.m1.test_snapshot import sample_data
    from gala.snapshot import publish_snapshot

    path = publish_snapshot(sample_data(), tmp_path / "source")
    frozen = (path / "manifest.json").read_bytes()
    first = register(config, db, path)
    assert register(config, db, path) == first
    assert (path / "manifest.json").read_bytes() == frozen
    with db.read() as conn:
        assert conn.execute(select(snapshots.c.registered)).scalar_one()
    (path / "unlisted.json").write_text("{}")
    with pytest.raises(ValueError):
        register(config, db, Path(path))


@pytest.mark.parametrize("boundary", ["temporary", "renamed", "uncommitted", "indexed"])
def test_only_committed_reports_are_visible_after_restart(m2, tmp_path, boundary):
    from fastapi.testclient import TestClient
    from gala.api.app import create_app
    from gala.incidents import create
    from gala.report import diagnose_snapshot
    from gala.snapshot import publish_snapshot
    from gala.storage import models as m, repository as r
    from gala.storage.db import Database
    from tests.m1.test_snapshot import sample_data

    config, db = m2
    raw = publish_snapshot(sample_data(), tmp_path / "input")
    item = register(config, db, raw)
    run = create(config, db, "replay", {"mode": "snapshot", "snapshot_id": item["snapshot_id"]})["run_id"]
    with db.write() as conn:
        claimed = r.claim(conn, "worker")
        assert r.start_stage(conn, claimed, "test-only-job", 60)
    root = config.store / "attempts" / run / str(claimed["token"])
    if boundary == "temporary":
        pending = root / ".pending-orphan"
        pending.mkdir(parents=True)
        (pending / "report.json").write_bytes(b"{")
    else:
        output = root / "report"
        diagnose_snapshot(raw, output)
        files = {file.name: {"bytes": file.stat().st_size, "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
                 for file in output.iterdir()}
        report = {"id": uuid4().hex, "run_id": run, "snapshot_id": item["snapshot_id"],
                  "files": files, "execution_id": uuid4().hex, "relative_path": output.relative_to(config.store).as_posix(),
                  "status": "insufficient_evidence", "top_candidates": []}
        if boundary == "uncommitted":
            with pytest.raises(RuntimeError, match="abort transaction"):
                with db.write() as conn:
                    assert r.finish(conn, claimed, "completed", report=report)
                    raise RuntimeError("abort transaction")
        if boundary == "indexed":
            with db.write() as conn:
                assert r.finish(conn, claimed, "completed", report=report)
    with TestClient(create_app(config, Database(config)), base_url="http://127.0.0.1:18080") as api:
        got = api.get(f"/api/v1/runs/{run}/report")
        if boundary == "indexed":
            assert got.status_code == 200 and got.content == (output / "report.json").read_bytes()
        else:
            assert got.status_code == 409 and got.json()["code"] == "not_ready"
            with db.read() as conn:
                assert conn.execute(select(m.reports)).first() is None
