"""Load local M2 settings without persisting secrets."""
import ctypes
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field

from .collect import load_config as load_m1
from .identity import entity_key, resolve_entity
from .snapshot import _safe_path, canonical_bytes


PROJECT = Path(__file__).resolve().parents[3]
QUOTA_BYTES = 5 * 1024**3
DISK_RESERVE = 256 * 1024**2


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    root: str = "../artifacts/m2"
    m1_config: str = "m1.example.json"
    alert_rules: str = "m2.alert-rules.json"
    port: int = Field(default=18080, ge=1024, le=65535)
    development: bool = False
    webhook_token_env: str = Field(default="GLIDE_ALERTMANAGER_TOKEN", pattern=r"^GLIDE_[A-Z0-9_]+$")


@dataclass(frozen=True)
class AppConfig:
    root: Path
    m1: dict
    alert_rules: Path
    profile_digest: str
    config_hash: str
    port: int
    development: bool
    webhook_token: str | None = field(repr=False)
    frontend: Path = PROJECT / "frontend" / "dist"

    @property
    def environment_id(self):
        return self.m1["environment_id"]

    @property
    def store(self):
        return self.root / "store"

    @property
    def state(self):
        return self.root / "state"

    @property
    def db_path(self):
        return self.state / "glide.db"

    def entities(self, at_ns):
        return list({
            entity_key(entity): entity for service in self.m1["services"]
            if (entity := resolve_entity(service, self.environment_id, self.m1["mapping"], at_ns=at_ns))
        }.values())


def _local_root(path):
    root = _safe_path(path)
    if os.name == "nt":
        anchor = root.anchor
        if not re.fullmatch(r"[A-Za-z]:\\", anchor):
            raise ValueError("M2 storage requires a local fixed drive")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        filesystem = ctypes.create_unicode_buffer(32)
        if (kernel.GetDriveTypeW(anchor) != 3 or not kernel.GetVolumeInformationW(
                anchor, None, 0, None, None, None, filesystem, len(filesystem))
                or filesystem.value != "NTFS"):
            raise ValueError("M2 storage requires a local NTFS volume")
        synced = [Path(value).resolve() for key, value in os.environ.items()
                  if key.lower().startswith("onedrive") and value]
        if any(root.is_relative_to(other) for other in synced) or any(
                part.lower().startswith("onedrive") for part in root.parts):
            raise ValueError("M2 storage cannot use a synchronized directory")
    return root


def load(path: Path) -> AppConfig:
    path = _safe_path(path)
    if path.stat().st_size > 65536:
        raise ValueError("M2 configuration exceeds its size limit")
    settings = Settings.model_validate_json(path.read_bytes())
    root = _local_root(path.parent / settings.root)
    for directory in (root / "state", root / "store", root / "state" / "configs", root / "state" / "logs"):
        _safe_path(directory)
    m1 = load_m1(_safe_path(path.parent / settings.m1_config))
    profile = _safe_path(path.parent / settings.alert_rules)
    if profile.exists() and profile.stat().st_size > 65536:
        raise ValueError("Alert profile exceeds its size limit")
    profile_hash = hashlib.sha256(profile.read_bytes()).hexdigest() if profile.exists() else "unavailable"
    config_hash = hashlib.sha256(canonical_bytes(m1)).hexdigest()
    token = os.environ.get(settings.webhook_token_env) or None
    if token and (len(token.encode()) < 32 or not re.fullmatch(r"[!-~]{32,256}", token)):
        raise ValueError("Webhook token must contain 32 to 256 visible ASCII bytes")
    return AppConfig(root, m1, profile, profile_hash, config_hash,
                     settings.port, settings.development, token)
