"""Validation at the M1 incident and normalized snapshot boundaries."""

import math
import re
import uuid
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from .privacy import sensitive_locator, sensitive_text
from .time_policy import MAX_NS, WINDOW_POLICY_VERSION, parse_ns, resolve_window

Ns = Annotated[int, Field(ge=0, le=MAX_NS)]
PositiveNs = Annotated[int, Field(gt=0, le=MAX_NS)]
Nonempty = Annotated[str, Field(min_length=1)]
Count = Annotated[int, Field(ge=0)]
Protocol = Literal['online', 'known_onset']
LOCATOR_FIELDS = frozenset({
    'source', 'file_id', 'row', 'query_id', 'labels', 'timestamp_ns', 'index', 'document_id',
    'trace_id', 'span_id',
})


def _finite_json(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('Nonfinite numbers cannot enter an M1 snapshot')
    if isinstance(value, dict):
        for item in value.values():
            _finite_json(item)
    if isinstance(value, list):
        for item in value:
            _finite_json(item)
    return value


FiniteJson = Annotated[JsonValue, AfterValidator(_finite_json)]


def _blind_identifier(value: str) -> str:
    if sensitive_text(value):
        raise ValueError('Identifier contains private or control information')
    return value


BlindIdentifier = Annotated[str, Field(min_length=1), AfterValidator(_blind_identifier)]


def normalize_hex_id(value: str, width: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf'[0-9a-fA-F]{{1,{width}}}', value) or not int(value, 16):
        raise ValueError('Invalid hexadecimal telemetry identifier')
    return value.lower().zfill(width)


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)


class EntityRef(Contract):
    environment_id: BlindIdentifier
    service_namespace: BlindIdentifier
    service_name: BlindIdentifier
    namespace_source: Literal['source', 'environment_default'] | None = None
    mapping_version: str | None = None
    mapping_basis: str | None = None
    source_name: BlindIdentifier | None = None
    source_kind: Literal['service', 'container', 'pod'] | None = None
    instance_id: BlindIdentifier | None = None


class IncidentInput(Contract):
    incident_id: BlindIdentifier
    environment_id: BlindIdentifier
    protocol: Protocol
    incident_time_ns: Ns
    created_at_ns: Ns | None = None
    as_of_ns: Ns | None = None
    symptom: str | None = None
    entry_entity: EntityRef | None = None
    window_policy_version: Literal['glide.window.v1'] = WINDOW_POLICY_VERSION

    @field_validator('incident_time_ns', 'created_at_ns', 'as_of_ns', mode='before')
    @classmethod
    def read_time(cls, value):
        return None if value is None else parse_ns(value)

    @model_validator(mode='after')
    def complete_incident(self):
        if self.created_at_ns is None:
            if self.protocol != 'known_onset':
                raise ValueError('Online incidents require creation time')
            self.created_at_ns = self.incident_time_ns
        if self.entry_entity and self.entry_entity.environment_id != self.environment_id:
            raise ValueError('Entry entity must belong to the incident environment')
        if self.symptom and sensitive_text(self.symptom):
            raise ValueError('Incident symptom contains private or control information')
        return self


class Window(Contract):
    environment_id: Nonempty
    protocol: Protocol
    incident_time_ns: Ns
    baseline_start_ns: Ns
    baseline_end_ns: Ns
    anomaly_start_ns: Ns
    as_of_ns: Ns
    ready_at_ns: Ns

    @model_validator(mode='after')
    def ordered_window(self):
        if not (self.baseline_start_ns < self.baseline_end_ns <= self.anomaly_start_ns
                == self.incident_time_ns < self.as_of_ns <= self.ready_at_ns):
            raise ValueError('Incident window bounds are inconsistent')
        return self


class SourceSample(Contract):
    labels: dict[str, str]
    timestamp_ns: Ns


class LocatedRecord(Contract):
    source_locator: dict[str, FiniteJson]
    source_payload: dict[str, FiniteJson] | None = None

    @field_validator('source_locator')
    @classmethod
    def locator_matches_contract(cls, value):
        if not value or value.keys() - LOCATOR_FIELDS or sensitive_locator(value):
            raise ValueError('Source locator must use declared opaque identifiers')
        if 'timestamp_ns' in value:
            time = value['timestamp_ns']
            if type(time) is not int or not 0 <= time <= MAX_NS:
                raise ValueError('Source locator timestamps must be nonnegative integer nanoseconds')
        if 'row' in value and (type(value['row']) is not int or value['row'] < 0):
            raise ValueError('Source row must be a nonnegative integer')
        return value


class MetricPoint(Contract):
    timestamp_ns: Ns
    value: float
    source_timestamps: list[Ns] = Field(default_factory=list)
    source_samples: list[SourceSample] | None = None
    request_count: Count | None = None
    evidence_id: str | None = None
    source_payload: dict[str, FiniteJson] | None = None

    @model_validator(mode='after')
    def matching_labeled_timestamps(self):
        if self.source_samples is None:
            return self
        sample_times = {sample.timestamp_ns for sample in self.source_samples}
        if sample_times != set(self.source_timestamps):
            raise ValueError('Source timestamps disagree with the labeled source vector')
        return self


class MetricSeries(LocatedRecord):
    series_id: Nonempty
    entity: EntityRef | None
    name: Nonempty
    semantic_type: Literal['cpu', 'memory', 'error_ratio', 'latency', 'throughput', 'unknown']
    unit: Literal['percent', 'bytes', 'ratio', 'ms', 'unknown']
    source_unit: Nonempty
    native_cadence_ns: PositiveNs | None
    lookback_ns: Ns
    points: list[MetricPoint]
    labels: dict[str, str] = Field(default_factory=dict)
    source_query: str | None = None
    conversion_version: str = 'glide.metric-conversion.v1'
    quality: dict[str, FiniteJson] | None = None


class LogRecord(LocatedRecord):
    entity: EntityRef | None
    event_time_ns: Ns
    observed_time_ns: Ns | None = None
    observed_time_source: str | None = None
    source_resolution_ns: PositiveNs | None = None
    body: FiniteJson
    severity: str | dict[str, FiniteJson] | None = None
    attributes: dict[str, FiniteJson] = Field(default_factory=dict)
    trace_id: str | None = None
    span_id: str | None = None
    evidence_id: str | None = None

    @field_validator('trace_id', 'span_id')
    @classmethod
    def valid_ids(cls, value, info):
        if value is None:
            return None
        width = 32 if info.field_name == 'trace_id' else 16
        if len(value) != width:
            raise ValueError('Normalized identifier has the wrong length')
        return normalize_hex_id(value, width)


class SpanRecord(LocatedRecord):
    entity: EntityRef | None
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    kind: Literal['UNKNOWN', 'INTERNAL', 'SERVER', 'CLIENT', 'PRODUCER', 'CONSUMER']
    name: str | None = None
    start_time_ns: Ns
    end_time_ns: Ns
    duration_ns: Ns | None = None
    status_code: Count | None = None
    status_encoding: Literal['otlp', 'grpc', 'unknown']
    source_resolution_ns: PositiveNs
    attributes: dict[str, FiniteJson] = Field(default_factory=dict)
    links: list[dict[str, FiniteJson]] = Field(default_factory=list)
    trace_complete: bool = False
    span_complete: bool = True
    completeness_reason: str | None = None
    control_span_excluded: bool = False
    instrumentation_verified: bool = False
    population_complete: bool = False
    evidence_only: bool = False
    peer_entity: EntityRef | None = None
    peer_verified: bool = False
    evidence_id: str | None = None

    @field_validator('trace_id', 'span_id', 'parent_span_id')
    @classmethod
    def valid_ids(cls, value, info):
        return LogRecord.valid_ids(value, info)

    @model_validator(mode='after')
    def span_bounds_and_status(self):
        duration = self.end_time_ns - self.start_time_ns
        if duration < 0 or (self.duration_ns is not None and self.duration_ns != duration):
            raise ValueError('Span duration disagrees with its start and end times')
        if not self.span_complete and self.duration_ns is not None:
            raise ValueError('Incomplete span cannot claim a complete duration')
        if self.span_complete and self.duration_ns is None:
            self.duration_ns = duration
        if self.status_code is not None:
            valid_max = {'otlp': 2, 'grpc': 16, 'unknown': -1}
            if self.status_code > valid_max[self.status_encoding]:
                raise ValueError('Span status code is invalid in its encoding')
        return self


class SourceResult(Contract):
    model_config = ConfigDict(extra='allow')

    __pydantic_extra__: dict[str, FiniteJson] = Field(init=False)
    source: Nonempty
    modality: Literal['metrics', 'logs', 'spans', 'metric', 'log', 'span', 'traces']
    segment: str | None = None
    entity: EntityRef | None = None
    status: Literal['ok', 'empty', 'unsupported', 'partial', 'error']
    completeness: Literal['complete', 'truncated', 'unknown']
    visibility: Literal['event_time_only', 'event_and_observed_time'] | None = None
    total: Count | None = None


class SnapshotModel(Contract):
    schema_version: Literal['glide.snapshot.v1']
    snapshot_id: Nonempty = Field(default_factory=lambda: str(uuid.uuid4()))
    incident: IncidentInput
    window: Window
    entities: list[EntityRef]
    metrics: list[MetricSeries] = Field(max_length=200)
    logs: list[LogRecord] = Field(max_length=2000)
    spans: list[SpanRecord] = Field(max_length=20000)
    quality: list[SourceResult]
    policy: dict[str, FiniteJson]

    @model_validator(mode='after')
    def consistent_environment(self):
        expected = self.incident.environment_id
        if self.window.model_dump() != resolve_window(self.incident.model_dump(), now_ns=self.window.ready_at_ns):
            raise ValueError('Snapshot window disagrees with the incident window policy')
        entities = self.entities + [record.entity for record in [*self.metrics, *self.logs, *self.spans]]
        entities += [record.peer_entity for record in self.spans]
        if any(entity is not None and entity.environment_id != expected for entity in entities):
            raise ValueError('Snapshot entity belongs to another environment')
        start, cutoff = self.window.baseline_start_ns, self.window.as_of_ns
        for series in self.metrics:
            for point in series.points:
                if not start <= point.timestamp_ns <= cutoff or any(
                    timestamp > point.timestamp_ns for timestamp in point.source_timestamps
                ):
                    raise ValueError('Snapshot metric point falls outside its visible time range')
        for log in self.logs:
            if not start <= log.event_time_ns <= cutoff or (
                log.observed_time_ns is not None and log.observed_time_ns > cutoff
            ):
                raise ValueError('Snapshot log falls outside its visible time range')
        if any(not start <= span.start_time_ns <= span.end_time_ns <= cutoff for span in self.spans):
            raise ValueError('Snapshot span falls outside its visible time range')
        return self


def validate_data(data: dict) -> dict:
    return SnapshotModel.model_validate(data).model_dump()
