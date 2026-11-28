import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, update

from gala.incidents import Conflict, create, retry
from gala.storage import models as m
from gala.storage import repository as r


def accepted(config, db, key='first'):
    return create(config, db, key, {
        'mode': 'online', 'environment_id': 'glide-demo',
        'incident_time_ns': str(time.time_ns() - 120_000_000_000),
    })


def test_schema_and_atomic_idempotency(m2):
    config, db = m2
    body = {'mode': 'online', 'environment_id': config.environment_id}
    with ThreadPoolExecutor(2) as executor:
        one, two = list(executor.map(lambda _: create(config, db, 'repeat', body), range(2)))
    assert one == two
    with pytest.raises(Conflict, match='idempotency_conflict'):
        create(config, db, 'repeat', {**body, 'symptom': 'different'})
    with db.read() as conn:
        assert len(conn.execute(select(m.incidents)).all()) == 1
        assert len(conn.execute(select(m.runs)).all()) == 1
        assert conn.exec_driver_sql('PRAGMA foreign_keys').scalar() == 1


def test_claim_and_expired_owner_cannot_publish(m2):
    config, db = m2
    run_id = accepted(config, db)['run_id']
    with db.write() as conn:
        claimed = r.claim(conn, 'worker-a')
        assert claimed['id'] == run_id
        assert r.claim(conn, 'worker-b') is None
        conn.execute(update(m.runs).where(m.runs.c.id == run_id).values(lease_expires_ms=0))
        assert not r.renew(conn, claimed)
        assert not r.finish(conn, claimed, 'failed', reason='late')
        assert r.recover(conn) == 1
        assert r.one(conn, m.runs, run_id)['state'] == 'interrupted'


def test_cancel_then_retry_preserves_window(m2):
    config, db = m2
    original = accepted(config, db)
    with db.write() as conn:
        assert r.cancel(conn, original['run_id'])['state'] == 'cancelled'
    again = retry(config, db, 'try-again', original['run_id'])
    assert again['run_id'] != original['run_id']
    assert again['window'] == original['window']
    assert retry(config, db, 'try-again', original['run_id']) == again
