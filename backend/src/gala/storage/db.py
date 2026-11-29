"""Short explicit SQLite transactions and an OS-backed store lock."""
from contextlib import contextmanager
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import time
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from ..app_config import DISK_RESERVE, PROJECT
from ..snapshot import _safe_path, _write, canonical_bytes
from .models import environments

REVISION = "0002_m3_agent"
NOW_SQL = "SELECT CAST(ROUND((julianday('now') - 2440587.5) * 86400000) AS INTEGER)"


def configure_log(config, role):
    logger = logging.getLogger("gala.runtime")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        path = _safe_path(config.state / "logs" / (role + ".jsonl"))
        path.parent.mkdir(exist_ok=True)
        logger.addHandler(RotatingFileHandler(path, maxBytes=1024**2, backupCount=3, encoding="utf-8"))


def log_event(**fields):
    logging.getLogger("gala.runtime").info(json.dumps({"at_ns": str(time.time_ns()), **fields}))


def sqlite_busy(error):
    code = getattr(error.orig, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xff in (5, 6)


def _publish_config(path, data, digest):
    if not path.exists():
        pending = _safe_path(path.with_name(".pending-" + uuid4().hex))
        try:
            _write(pending, data)
            try:
                os.link(pending, path)
            except FileExistsError:
                pass
        finally:
            pending.unlink(missing_ok=True)
    with _safe_path(path).open("rb") as stream:
        current = stream.read(len(data) + 1)
    if len(current) != len(data) or hashlib.sha256(current).hexdigest() != digest:
        raise RuntimeError("config_unavailable")


def now_ms(conn):
    return conn.exec_driver_sql(NOW_SQL).scalar_one()


@contextmanager
def file_lock(path):
    path = _safe_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in (13, 36):
                    raise
                raise BlockingIOError("execution_slot_busy") from None
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Database:
    def __init__(self, config):
        self.config = config
        target = _safe_path(config.db_path)
        self.engine = create_engine(URL.create("sqlite", database=str(target)), poolclass=NullPool)

        @event.listens_for(self.engine, "connect")
        def configure(raw, _):
            raw.isolation_level = None
            cursor = raw.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA synchronous=FULL")
            finally:
                cursor.close()

    @contextmanager
    def read(self):
        if not _safe_path(self.config.db_path).is_file():
            raise RuntimeError("database_not_initialized")
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            try:
                yield conn
            finally:
                conn.rollback()

    @contextmanager
    def write(self):
        if not _safe_path(self.config.db_path).is_file():
            raise RuntimeError("database_not_initialized")
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def initialize(self):
        config = self.config
        config.state.mkdir(parents=True, exist_ok=True)
        config.store.mkdir(parents=True, exist_ok=True)
        with file_lock(config.state / "store.lock"):
            if shutil.disk_usage(config.root).free < DISK_RESERVE:
                raise RuntimeError("storage_limit")
            alembic = Config(str(PROJECT / "alembic.ini"))
            alembic.set_main_option("script_location", str(PROJECT / "migrations"))
            with self.engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA journal_mode=DELETE")
                conn.commit()
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                alembic.attributes["connection"] = conn
                command.upgrade(alembic, REVISION)
                conn.commit()
            self.record_config()

    def record_config(self):
        config = self.config
        with self.read() as conn:
            self.check(conn)
        target = _safe_path(config.state / "configs" / (config.config_hash + ".json"))
        target.parent.mkdir(parents=True, exist_ok=True)
        data = canonical_bytes(config.m1)
        _publish_config(target, data, config.config_hash)
        if config.profile_digest != "unavailable":
            profile = _safe_path(config.state / "configs" / (config.profile_digest + ".json"))
            with config.alert_rules.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != config.profile_digest:
                raise RuntimeError("config_unavailable")
            _publish_config(profile, raw, config.profile_digest)
        if config.model is not None:
            model = config.model
            profile = _safe_path(config.state / "configs" / (model.digest + ".json"))
            _publish_config(profile, model.encoded, model.digest)
        summary = {"services": config.m1["services"], "mapping_version": config.m1["mapping"]["version"]}
        with self.write() as conn:
            conn.execute(insert(environments).values(
                id=config.environment_id, config_hash=config.config_hash,
                profile_hash=config.profile_digest, enabled=True, summary=summary,
            ).on_conflict_do_update(index_elements=[environments.c.id], set_={
                "config_hash": config.config_hash, "profile_hash": config.profile_digest,
                "enabled": True, "summary": summary,
            }))

    def check(self, conn):
        rows = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
        if rows != [REVISION]:
            raise RuntimeError("incompatible_database_schema")
