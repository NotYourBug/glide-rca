import json
from pathlib import Path

import pytest

from gala.app_config import load
from gala.artifacts import register
from gala.incidents import create
from gala.snapshot import publish_snapshot
from gala.storage.db import Database
from tests.m1.test_snapshot import sample_data


@pytest.fixture
def runtime(tmp_path):
    settings = tmp_path / "glide.local.json"
    settings.write_text(json.dumps({
        "root": str(tmp_path / "runtime"),
        "eval_root": str(tmp_path / "evaluation"),
        "m1_config": str(Path("configs/m1.example.json").resolve()),
        "alert_rules": str(Path("configs/m2.alert-rules.json").resolve()),
    }), encoding="utf-8")
    config = load(settings)
    db = Database(config)
    db.initialize()
    yield config, db
    db.engine.dispose()


@pytest.fixture
def baseline_run(runtime, tmp_path):
    config, db = runtime
    item = register(config, db, publish_snapshot(sample_data(), tmp_path / "offline"))
    return create(config, db, "registered", {"mode": "snapshot", "snapshot_id": item["snapshot_id"]})
