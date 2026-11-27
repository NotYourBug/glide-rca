"""Project blind telemetry through the M1 allowlist before persistence."""

import re

PRIVACY_VERSION = 'glide.m1.privacy.v1'
CONTROL_SERVICES = frozenset({'flagd', 'flagd-ui'})
CONTROL_FLAG_KEYS = frozenset({
    'adFailure', 'adHighCpu', 'adManualGc', 'aiRunawayAgent', 'aiSlowResponse', 'cartFailure',
    'emailMemoryLeak', 'emitRawPii', 'failedReadinessProbe', 'imageSlowLoad', 'intlShippingSlowdown',
    'kafkaQueueProblems', 'loadGeneratorFloodHomepage', 'paymentFailure', 'paymentUnreachable',
    'productCatalogFailure', 'productCatalogLockContention', 'recommendationCacheFailure',
})
ALLOWED_ATTRIBUTES = frozenset({
    'error.type', 'exception.type', 'grpc.status_code', 'http.method', 'http.request.method',
    'http.response.status_code', 'http.status_code', 'log.iostream', 'net.peer.name', 'peer.service',
    'rpc.grpc.status_code', 'rpc.method', 'rpc.service', 'rpc.system', 'server.address',
})
ALLOWED_LABELS = frozenset({
    '__name__', 'container', 'container_name', 'container_label_com_docker_compose_service',
    'host_name', 'http_response_status_code', 'http_status_code', 'instance', 'job', 'le', 'namespace', 'name',
    'otel_scope_name', 'rpc_grpc_status_code', 'rpc_method', 'rpc_service', 'rpc_system',
    'service', 'service_name', 'service_namespace', 'span_kind', 'span_name', 'status_code',
})
CONTROL_TEXT = re.compile(
    r'(?<![\w-])(?:feature[._ -]flag(?:[._ -]evaluation)?|openfeature|'
    r'fault[._ -]injection|inject[._ -]time|flagd(?:-ui)?|'
    r'experiment[._-](?:id|name|label|case|path)|fault[._-]?(?:type|params|parameters)|'
    r'ground[._-]truth|root[._-]cause|'
    + '|'.join(sorted(CONTROL_FLAG_KEYS)) + r')(?![\w-])', re.IGNORECASE,
)
PRIVATE_TEXT = re.compile(
    r'(?i)(?:re2ob_[\w-]+_\d+\b|(?:^|[\s"\'])\b[A-Z]:[\\/]|'
    r'/(?:Users|home|quarantine|labels|artifacts)/|(?:password|passwd|access[_-]?token|'
    r'api[_-]?key|client[_-]?secret|private[_-]?key|authorization|cookie)\s*["\']?\s*[:=]|'
    r'\bBearer\s+[-\w.]+|-----BEGIN [A-Z ]*PRIVATE KEY-----|https?://[^/\s]+:[^/\s]+@)',
)

ENTITY_FIELDS = frozenset({
    'environment_id', 'service_namespace', 'service_name', 'namespace_source', 'mapping_version',
    'mapping_basis', 'source_name', 'source_kind', 'instance_id',
})
ENTITY_ID_FIELDS = ('environment_id', 'service_namespace', 'service_name', 'source_name')
METRIC_QUALITY_FIELDS = frozenset({'cadence_min_ns', 'cadence_max_ns', 'cadence_median_ns', 'cadence_verified'})
METRIC_FIELDS = frozenset({
    'series_id', 'entity', 'name', 'semantic_type', 'unit', 'source_unit', 'native_cadence_ns',
    'lookback_ns', 'points', 'labels', 'source_query', 'conversion_version', 'quality', 'source_locator',
    'source_payload',
})
POINT_FIELDS = frozenset({
    'timestamp_ns', 'value', 'source_timestamps', 'source_samples', 'request_count', 'evidence_id',
    'source_payload',
})
LOG_FIELDS = frozenset({
    'entity', 'event_time_ns', 'observed_time_ns', 'observed_time_source', 'severity', 'body', 'attributes',
    'trace_id', 'span_id', 'source_locator', 'source_payload', 'evidence_id', 'source_resolution_ns',
})
SPAN_FIELDS = frozenset({
    'entity', 'trace_id', 'span_id', 'parent_span_id', 'kind', 'name', 'start_time_ns', 'end_time_ns',
    'duration_ns', 'status_code', 'status_encoding', 'source_resolution_ns', 'attributes', 'links',
    'trace_complete', 'span_complete', 'completeness_reason', 'control_span_excluded', 'instrumentation_verified',
    'population_complete', 'evidence_only', 'peer_entity', 'peer_verified', 'source_locator', 'source_payload',
    'evidence_id',
})
RECORD_FIELDS = {'metric': METRIC_FIELDS, 'log': LOG_FIELDS, 'span': SPAN_FIELDS}
SOURCE_FIELDS = {
    'metric': frozenset({'name', 'metric', 'labels', 'value', 'timestamp_ns', 'source_samples', 'column', 'time'}),
    'log': frozenset({
        '@timestamp', 'observedTimestamp', 'resource', 'severity', 'body', 'traceId', 'spanId', 'timestamp',
        'container_name', 'message', 'timestamp_ns', 'attributes',
    }),
    'span': frozenset({
        'traceId', 'spanId', 'parentSpanId', 'kind', 'startTimeUnixNano', 'endTimeUnixNano', 'status',
        'service.name', 'service.namespace', 'traceID', 'spanID', 'parentSpanID', 'serviceName', 'operationName', 'startTime',
        'startTimeMillis', 'duration', 'statusCode', 'name', 'attributes',
    }),
}


def sensitive_text(value: str) -> bool:
    return bool(CONTROL_TEXT.search(value) or PRIVATE_TEXT.search(value))


def sensitive_metadata_key(key: str) -> bool:
    return isinstance(key, str) and (key.casefold() in {'token', 'secret'} or sensitive_text(f'{key}='))


def _sensitive(value) -> bool:
    if isinstance(value, str):
        return sensitive_text(value)
    if isinstance(value, dict):
        return any(sensitive_metadata_key(key) or _sensitive(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_sensitive(item) for item in value)
    return False


def _project(value: dict, fields: frozenset) -> dict:
    return {key: item for key, item in value.items() if key in fields and not _sensitive(item)}


def _labels(value: dict) -> dict:
    return ({key: item for key, item in _project(value, ALLOWED_LABELS).items() if isinstance(item, str)}
            if isinstance(value, dict) else {})


def _attributes(value):
    if not isinstance(value, dict):
        return {}
    return {
        key: item for key, item in _project(value, ALLOWED_ATTRIBUTES).items()
        if isinstance(item, (str, int, float, bool))
    }


def _source_samples(value: list) -> list:
    # Source-vector identity must survive projection. If a label is removed, the vector is unavailable.
    return [
        {'labels': sample['labels'].copy(), 'timestamp_ns': sample['timestamp_ns']}
        for sample in value
        if isinstance(sample, dict) and isinstance(sample.get('labels'), dict)
        and _labels(sample['labels']) == sample['labels'] and 'timestamp_ns' in sample
    ]


def _locator(value):
    from .models import LOCATOR_FIELDS

    if not isinstance(value, dict):
        return value
    result = _project(value, LOCATOR_FIELDS - {'labels'})
    if 'labels' in value:
        result['labels'] = _labels(value['labels'])
    return result


def sensitive_locator(value: dict) -> bool:
    from .models import LOCATOR_FIELDS

    return any(_sensitive(value[key]) for key in (LOCATOR_FIELDS - {'labels'}) & value.keys())


def _source_payload(value, modality):
    if not isinstance(value, dict):
        return None
    nested = {'resource', 'severity', 'status', 'labels', 'metric', 'attributes', 'source_samples'}
    result = _project(value, SOURCE_FIELDS[modality] - nested)
    for key in SOURCE_FIELDS[modality] & nested & value.keys():
        item = value[key]
        if key in {'labels', 'metric'}:
            result[key] = _labels(item)
        elif key == 'attributes':
            result[key] = _attributes(item)
        elif key == 'source_samples' and isinstance(item, list):
            samples = _source_samples(item)
            if len(samples) == len(item):
                result[key] = samples
        elif isinstance(item, dict):
            allowed = {'resource': ENTITY_FIELDS | {'service.name', 'service.namespace'},
                       'severity': frozenset({'text', 'number'}), 'status': frozenset({'code'})}
            if key in allowed:
                result[key] = _project(item, allowed[key])
    return result or None


def sanitize_record(record: dict, modality: str) -> dict | None:
    """Return an allowlisted projection or exclude a control or suspected private record."""
    modality = {'metrics': 'metric', 'logs': 'log', 'spans': 'span', 'traces': 'span'}.get(modality, modality)
    fields = RECORD_FIELDS[modality]
    entity = record.get('entity')
    name = record.get('name')
    source = record.get('source_payload')
    if isinstance(source, dict):
        resource = source.get('resource')
        source_identity = [source.get(key) for key in ('service.name', 'service.namespace', 'serviceName',
                                                      'container_name')]
        if isinstance(resource, dict):
            source_identity.extend(resource.get(key) for key in ('service.name', 'service.namespace'))
        if any(_sensitive(identity) for identity in source_identity):
            return None
    if isinstance(entity, dict) and any(_sensitive(entity.get(key)) for key in ENTITY_ID_FIELDS):
        return None
    locator = record.get('source_locator')
    if isinstance(locator, dict) and sensitive_locator(locator):
        return None
    if _sensitive(name) or _sensitive(record.get('body')):
        return None
    attrs = record.get('attributes')
    if modality == 'log' and isinstance(attrs, dict) and any(CONTROL_TEXT.search(key) for key in attrs):
        return None
    special = {'entity', 'peer_entity', 'points', 'attributes', 'links', 'labels', 'severity',
               'source_locator', 'source_payload', 'quality'}
    result = _project(record, fields - special)
    for key in ('entity', 'peer_entity'):
        if key in record and key in fields:
            item = record[key]
            if key == 'peer_entity' and isinstance(item, dict) and any(
                _sensitive(item.get(field)) for field in ENTITY_ID_FIELDS
            ):
                result.update(peer_entity=None, peer_verified=False)
                continue
            result[key] = _project(item, ENTITY_FIELDS) if isinstance(item, dict) else item
    if 'source_locator' in record:
        result['source_locator'] = _locator(record['source_locator'])
    if 'source_payload' in record:
        result['source_payload'] = _source_payload(record['source_payload'], modality)
    if modality == 'metric':
        if 'labels' in record:
            result['labels'] = _labels(record['labels'])
        if 'quality' in record and isinstance(record['quality'], dict):
            result['quality'] = _project(record['quality'], METRIC_QUALITY_FIELDS)
    else:
        result['attributes'] = _attributes(attrs)
    if modality == 'log' and 'severity' in record:
        severity = record['severity']
        result['severity'] = (_project(severity, frozenset({'text', 'number'})) if isinstance(severity, dict)
                              else None if _sensitive(severity) else severity)
    if modality == 'span' and isinstance(record.get('links'), list):
        link_fields = frozenset({'trace_id', 'span_id', 'traceId', 'spanId'})
        result['links'] = [_project(link, link_fields) for link in record['links'] if isinstance(link, dict)]
    if modality == 'metric' and 'points' in record:
        result['points'] = []
        for point in record['points']:
            if not isinstance(point, dict):
                result['points'].append(point)
                continue
            projected = _project(point, POINT_FIELDS - {'source_samples', 'source_payload'})
            if isinstance(point.get('source_samples'), list):
                samples = _source_samples(point['source_samples'])
                if len(samples) == len(point['source_samples']):
                    projected['source_samples'] = samples
                else:
                    projected['source_timestamps'] = []
            if 'source_payload' in point:
                projected['source_payload'] = _source_payload(point['source_payload'], modality)
            result['points'].append(projected)
    return result
