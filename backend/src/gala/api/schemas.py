"""Strict JSON request types for the workbench."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..models import EntityRef
from ..time_policy import parse_ns

Id = Annotated[str, Field(pattern=r"^[a-f0-9-]{1,64}$")]
RunId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
EvidenceId = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Time = Annotated[str, Field(min_length=1, max_length=64)]
DiagnosisMode = Literal["baseline", "agent"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Online(Input):
    mode: Literal["online"]
    diagnosis_mode: DiagnosisMode | None = None
    environment_id: str = Field(min_length=1, max_length=128)
    incident_time_ns: Time | None = None
    as_of_ns: Time | None = None
    symptom: str | None = Field(default=None, max_length=2000)
    entry_entity: EntityRef | None = None

    @field_validator("incident_time_ns", "as_of_ns")
    @classmethod
    def exact_ns(cls, value):
        return str(parse_ns(value)) if value is not None else None


class Replay(Input):
    mode: Literal["snapshot"]
    snapshot_id: Id
    diagnosis_mode: DiagnosisMode | None = None


class Retry(Input):
    diagnosis_mode: DiagnosisMode | None = None


class Refresh(Retry):
    as_of_ns: Time | None = None

    @field_validator("as_of_ns")
    @classmethod
    def exact_ns(cls, value):
        return str(parse_ns(value)) if value is not None else None


Create = Annotated[Online | Replay, Field(discriminator="mode")]


class Feedback(Input):
    status: Literal["correct", "incorrect", "insufficient"]
    note: str | None = Field(default=None, max_length=500)
