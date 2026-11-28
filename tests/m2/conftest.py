import json
from pathlib import Path

import pytest


@pytest.fixture
def m2(tmp_path):
    from gala.app_config import load
    from gala.storage.db import Database

    config_file = tmp_path / 'glide.local.json'
    config_file.write_text(json.dumps({
        'root': str(tmp_path / 'runtime'),
        'm1_config': str(Path('configs/m1.example.json').resolve()),
        'alert_rules': str(Path('configs/m2.alert-rules.json').resolve()),
    }), encoding='utf-8')
    config = load(config_file)
    db = Database(config)
    db.initialize()
    yield config, db
    db.engine.dispose()
