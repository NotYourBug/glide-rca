"""Load local runtime settings without persisting secrets."""
import ctypes
from dataclasses import dataclass, field
from datetime import date
import hashlib
import os
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .collect import load_config as load_m1
from .identity import entity_key, resolve_entity
from .snapshot import _safe_path, canonical_bytes


PROJECT = Path(__file__).resolve().parents[3]
QUOTA_BYTES = 5 * 1024**3
DISK_RESERVE = 256 * 1024**2
EVALUATION_QUOTA_BYTES = 20 * 1024**3
MODEL_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL_NAME = "deepseek-flash"


class PriceProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    starts_on: date
    expires_on: date
    uncached_input_microusd_per_million: int = Field(gt=0, le=10**9)
    cached_input_microusd_per_million: int = Field(ge=0, le=10**9)
    output_microusd_per_million: int = Field(gt=0, le=10**9)

    @model_validator(mode="after")
    def validate_interval(self):
        if self.expires_on <= self.starts_on:
            raise ValueError("Invalid price validity interval")
        if self.cached_input_microusd_per_million > self.uncached_input_microusd_per_million:
            raise ValueError("Cached input price exceeds uncached input price")
        return self


class BudgetLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    day_microusd: int = Field(ge=0, le=10**12)
    batch_microusd: int = Field(ge=0, le=10**12)
    total_microusd: int = Field(ge=0, le=10**12)


class SourceApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["demo", "blind_replay"]
    profile_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal["glide.model-profile.v1"] = "glide.model-profile.v1"
    model: Literal["deepseek-flash"] = MODEL_NAME
    enabled: bool = False
    allow_synthetic_probe: bool = False
    experiment_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    sources: tuple[SourceApproval, ...] = Field(max_length=32)
    price: PriceProfile
    budget: BudgetLimits

    @model_validator(mode="after")
    def validate_approval(self):
        if len({(source.kind, source.profile_hash) for source in self.sources}) != len(self.sources):
            raise ValueError("Duplicate model source approval")
        if self.enabled and (not (self.sources or self.allow_synthetic_probe)
                             or min(self.budget.model_dump().values()) == 0):
            raise ValueError("Enabled model profile requires explicit sources and budget limits")
        return self

    @property
    def encoded(self):
        return canonical_bytes(self.model_dump(mode="json"))

    @property
    def digest(self):
        return hashlib.sha256(self.encoded).hexdigest()

    def valid_on(self, day: date):
        return self.price.starts_on <= day < self.price.expires_on


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    root: str = "../artifacts/m2"
    m1_config: str = "m1.example.json"
    alert_rules: str = "m2.alert-rules.json"
    port: int = Field(default=18080, ge=1024, le=65535)
    development: bool = False
    webhook_token_env: str = Field(default="GLIDE_ALERTMANAGER_TOKEN", pattern=r"^GLIDE_[A-Z0-9_]+$")
    model_profile: str | None = None
    eval_root: str | None = None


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
    model: ModelProfile | None = None
    model_profile: Path | None = None
    eval_root: Path = PROJECT / "artifacts" / "m3-eval"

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
    model_path = _local_root(path.parent / settings.model_profile) if settings.model_profile else None
    model = load_model_profile(model_path) if model_path else None
    eval_root = (_local_root(path.parent / settings.eval_root) if settings.eval_root is not None else
                 root.parent / ("m3-evaluation" if root.name == "m3-eval" else "m3-eval"))
    if (settings.eval_root is not None or model is not None) and (
            eval_root.is_relative_to(root) or root.is_relative_to(eval_root)):
        raise ValueError("Evaluation and application storage require distinct roots")
    return AppConfig(root, m1, profile, profile_hash, config_hash,
                     settings.port, settings.development, token, model=model, model_profile=model_path,
                     eval_root=eval_root)


def load_model_profile(path: Path) -> ModelProfile:
    with _safe_path(path).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Model profile exceeds its size limit")
    try:
        return ModelProfile.model_validate_json(raw)
    except ValueError:
        raise ValueError("Invalid model profile") from None
