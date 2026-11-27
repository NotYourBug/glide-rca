"""Source identities resolve only through the active environment's explicit map."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from .time_policy import MAX_NS, parse_ns


class MappingEntry(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    source_name: str = Field(min_length=1)
    service_name: str = Field(min_length=1)
    source_kind: Literal['service', 'container', 'pod'] = 'service'
    source_namespace: str | None = None
    service_namespace: str | None = None
    valid_from_ns: int | None = Field(default=None, ge=0, le=MAX_NS)
    valid_to_ns: int | None = Field(default=None, ge=0, le=MAX_NS)
    basis: str | None = None

    @field_validator('valid_from_ns', 'valid_to_ns', mode='before')
    @classmethod
    def read_bounds(cls, value):
        return None if value is None else parse_ns(value)

    @model_validator(mode='after')
    def ordered_range(self):
        if self.valid_from_ns is not None and self.valid_to_ns is not None:
            if self.valid_from_ns >= self.valid_to_ns:
                raise ValueError('Mapping interval must have a positive length')
        return self


class EntityMapping(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    version: str = Field(min_length=1)
    environment_id: str = Field(min_length=1)
    default_namespace: str = Field(default='default', min_length=1)
    entries: list[MappingEntry]
    telemetry: dict[str, JsonValue] = Field(default_factory=dict)


def entity_key(entity: dict) -> str:
    return json.dumps(
        [entity['environment_id'], entity['service_namespace'], entity['service_name']],
        ensure_ascii=False, separators=(',', ':'),
    )


def resolve_entity(
    source_name: str, environment_id: str, mapping: dict | EntityMapping, *,
    namespace: str | None = None, at_ns: int | None = None, source_kind: str = 'service',
) -> dict | None:
    table = EntityMapping.model_validate(mapping)
    if table.environment_id != environment_id:
        return None
    if at_ns is not None:
        at_ns = parse_ns(at_ns)
    source_namespace = namespace or table.default_namespace
    matches = []
    for entry in table.entries:
        if (entry.source_name, entry.source_kind, entry.source_namespace or table.default_namespace) != (
            source_name, source_kind, source_namespace,
        ):
            continue
        if entry.valid_from_ns is not None and (at_ns is None or at_ns < entry.valid_from_ns):
            continue
        if entry.valid_to_ns is not None and (at_ns is None or at_ns >= entry.valid_to_ns):
            continue
        matches.append(entry)
    if len(matches) != 1:
        return None
    entry = matches[0]
    return {
        'environment_id': environment_id,
        'service_namespace': entry.service_namespace or table.default_namespace,
        'service_name': entry.service_name,
        'namespace_source': 'source' if namespace else 'environment_default',
        'mapping_version': table.version,
        'mapping_basis': entry.basis or 'explicit',
        'source_name': source_name,
        'source_kind': source_kind,
    }
