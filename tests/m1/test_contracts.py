import json
import math
from pathlib import Path

import pytest
from pydantic import ValidationError

from gala.identity import entity_key, resolve_entity
from gala.models import validate_data
from gala.normalize import metric_view, normalize_data
from gala.privacy import ALLOWED_ATTRIBUTES, ALLOWED_LABELS, CONTROL_FLAG_KEYS, PRIVACY_VERSION, sanitize_record
from gala.time_policy import format_ns, parse_ns, resolve_window, segment_bucket

SECOND = 1_000_000_000
TAU = 1_700_000_000 * SECOND
ENV = 're2-ob'
ENTITY = {'environment_id': ENV, 'service_namespace': 'default', 'service_name': 'frontend'}
INCIDENT = {
    'incident_id': 'opaque-incident', 'protocol': 'known_onset', 'environment_id': ENV,
    'incident_time_ns': TAU, 'created_at_ns': TAU,
}


def snapshot(**records):
    return {
        'schema_version': 'glide.snapshot.v1', 'snapshot_id': 'opaque-snapshot',
        'incident': INCIDENT, 'window': resolve_window(INCIDENT), 'entities': [ENTITY],
        'metrics': [], 'logs': [], 'spans': [], 'quality': [], 'policy': {}, **records,
    }


def point(t, value, *sources):
    return {'timestamp_ns': t, 'value': value, 'source_timestamps': list(sources)}


def metric(points):
    return {
        'series_id': 'cpu-1', 'entity': ENTITY, 'name': 'frontend_cpu', 'semantic_type': 'cpu',
        'unit': 'percent', 'source_unit': 'percent', 'lookback_ns': SECOND,
        'native_cadence_ns': 10 * SECOND, 'points': points, 'source_locator': {'file_id': 'opaque-file'},
    }


def log(t, body, **extra):
    return {'entity': ENTITY, 'event_time_ns': t, 'body': body, 'source_locator': {'row': 0}, **extra}


def test_ns_and_window_endpoints():
    assert format_ns(parse_ns('2023-11-14T22:13:20.000000123Z')) == '2023-11-14T22:13:20.000000123Z'
    assert parse_ns(str(TAU + 123)) == TAU + 123
    for invalid in (-1, 10**25, '0.001', '2023-11-14T22:13:20.1234567890Z', True):
        with pytest.raises(ValueError):
            parse_ns(invalid)
    incident = {**INCIDENT, 'incident_time_ns': TAU + 1, 'created_at_ns': TAU + 1}
    window = resolve_window(incident, now_ns=TAU + 1000 * SECOND)
    assert window['as_of_ns'] == TAU + 40 * SECOND
    assert window['ready_at_ns'] == TAU + 55 * SECOND
    assert segment_bucket(TAU, TAU, window) is None
    assert segment_bucket(TAU + 10 * SECOND, TAU + 40 * SECOND, window) == ('anomaly', TAU + 10 * SECOND)
    assert segment_bucket(window['as_of_ns'], window['as_of_ns'], window) is None
    online = {**INCIDENT, 'protocol': 'online', 'created_at_ns': TAU + 900 * SECOND}
    assert resolve_window(online)['as_of_ns'] == TAU + 300 * SECOND
    override = {**online, 'as_of_ns': TAU + 1200 * SECOND}
    with pytest.raises(ValueError):
        resolve_window(override, now_ns=TAU + 1214 * SECOND)
    assert resolve_window(override, now_ns=TAU + 1215 * SECOND)['as_of_ns'] == override['as_of_ns']


def test_strict_snapshot_contract_rejects_nonfinite_and_unknown_fields():
    with pytest.raises(ValidationError):
        validate_data(snapshot(metrics=[metric([point(TAU, math.inf, TAU)])]))
    with pytest.raises(ValidationError):
        validate_data(snapshot(metrics=[metric([point(TAU, '1', TAU)])]))
    with pytest.raises(ValidationError):
        validate_data(snapshot(incident={**INCIDENT, 'fault_type': 'cpu'}))
    with pytest.raises(ValidationError):
        validate_data(snapshot(metrics=[metric([point(TAU, 1, TAU)]) | {'lookback_ns': -1}]))
    with pytest.raises(ValidationError):
        validate_data(snapshot(logs=[log(TAU, {'observed': math.nan})]))
    with pytest.raises(ValidationError):
        validate_data(snapshot(logs=[log(TAU, 'late', observed_time_ns=TAU + 31 * SECOND)]))
    with pytest.raises(ValidationError):
        validate_data(snapshot(window=resolve_window(INCIDENT) | {'as_of_ns': TAU + 31 * SECOND}))
    assert type(validate_data(snapshot())['window']['as_of_ns']) is int


def test_identity_is_exact_scoped_and_rejects_ambiguous_mappings():
    mapping = {
        'version': 'test.v1', 'environment_id': ENV, 'default_namespace': 'default',
        'entries': [{'source_name': 'frontendservice', 'service_name': 'frontend'}],
    }
    assert entity_key(resolve_entity('frontendservice', ENV, mapping)) == entity_key(ENTITY)
    assert resolve_entity('frontendservice', 'glide-demo', mapping) is None
    assert resolve_entity('FrontendService', ENV, mapping) is None
    assert resolve_entity('frontendservice', ENV, mapping, source_kind='container') is None
    assert resolve_entity('frontendservice', ENV, mapping, namespace='other') is None
    mapping['entries'][0]['valid_from_ns'] = str(TAU)
    mapping['entries'][0]['valid_to_ns'] = str(TAU + SECOND)
    assert resolve_entity('frontendservice', ENV, mapping, at_ns=TAU - 1) is None
    assert resolve_entity('frontendservice', ENV, mapping, at_ns=TAU) is not None
    assert resolve_entity('frontendservice', ENV, mapping, at_ns=TAU + SECOND) is None
    mapping['entries'].append({'source_name': 'frontendservice', 'service_name': 'other'})
    assert resolve_entity('frontendservice', ENV, mapping, at_ns=TAU) is None


def test_published_privacy_config_matches_the_runtime_projection():
    config = Path(__file__).resolve().parents[2] / 'configs' / 'm1.privacy.json'
    policy = json.loads(config.read_text(encoding='utf-8'))
    assert policy['version'] == PRIVACY_VERSION
    assert set(policy['allowed_attributes']) == ALLOWED_ATTRIBUTES
    assert set(policy['allowed_labels']) == ALLOWED_LABELS
    assert set(policy['control_flag_keys']) == CONTROL_FLAG_KEYS


def test_future_and_control_are_excluded_without_erasing_business_symptoms():
    assert sanitize_record(log(TAU, 'checkout retry failed', attributes={'Authorization': 'Bearer x'}), 'log')[
        'attributes'
    ] == {}
    assert sanitize_record(log(TAU, 'flagd updated an experiment'), 'log') is None
    assert sanitize_record(log(TAU, 'feature flag changed'), 'log') is None
    normalized = normalize_data(snapshot(logs=[
        log(TAU, 'request timed out'), log(TAU, 'flagd updated a flag'),
        log(TAU, 'not yet visible', observed_time_ns=TAU + 31 * SECOND),
        log(TAU + 31 * SECOND, 'not happened yet'),
    ]))
    assert [row['body'] for row in normalized['logs']] == ['request timed out']
    assert sum(row.get('future', 0) for row in normalized['quality']) == 2
    assert sum(row.get('privacy_excluded', 0) for row in normalized['quality']) == 1
    assert normalize_data(normalized) == normalized


def test_metric_view_deduplicates_labeled_vectors_and_counts_native_slots():
    window = resolve_window(INCIDENT)
    baseline = window['baseline_start_ns']
    rows = [point(baseline + k * 10 * SECOND, 1, baseline + k * 10 * SECOND) for k in range(40)]
    rows += [point(TAU, 7, TAU), point(TAU + 10 * SECOND, 8, TAU),
             point(TAU + 11 * SECOND, 7, TAU + 10 * SECOND), point(TAU + 20 * SECOND, 9, TAU + 31 * SECOND),
             point(TAU + 21 * SECOND, 7, TAU + 19 * SECOND), point(TAU + 30 * SECOND, 8, TAU + 30 * SECOND)]
    data = normalize_data(snapshot(metrics=[metric(rows)]))
    view = metric_view(data['metrics'][0], data['window'])
    assert view['baseline_observations'] == 40
    assert view['expected_slots'] == 48
    assert view['covered_slots'] == 40
    assert view['coverage'] == 40 / 48
    assert list(view['anomaly']) == [TAU, TAU + 10 * SECOND, TAU + 20 * SECOND]
    assert [bucket['value'] for bucket in view['anomaly'].values()] == [7, 7, 7]
    assert data['metrics'][0]['points'][-1]['timestamp_ns'] == window['as_of_ns']
    assert sum(row.get('future', 0) for row in data['quality']) == 1


def test_only_an_advancing_complete_source_vector_is_fresh():
    def labeled(t, first, second):
        row = point(t, 10, first, second)
        row['source_samples'] = [
            {'labels': {'instance': 'a'}, 'timestamp_ns': first},
            {'labels': {'instance': 'b'}, 'timestamp_ns': second},
        ]
        return row

    rows = [labeled(TAU, TAU - 1, TAU - 2), labeled(TAU + 10 * SECOND, TAU - 2, TAU - 1),
            labeled(TAU + 20 * SECOND, TAU - 1, TAU + 10 * SECOND)]
    rows[2]['source_samples'].reverse()
    assert list(metric_view(metric(rows), resolve_window(INCIDENT))['anomaly']) == [TAU, TAU + 20 * SECOND]


def test_excluded_control_spans_break_completeness_without_reattaching_children():
    root_id, control_id, child_id = ('f' * 16, 'c' * 16, 'b' * 16)

    def span(span_id, parent_span_id, **overrides):
        return {
            'entity': ENTITY, 'trace_id': 'a' * 32, 'span_id': span_id, 'parent_span_id': parent_span_id,
            'name': 'read cache', 'kind': 'SERVER', 'start_time_ns': TAU, 'end_time_ns': TAU + 2,
            'source_resolution_ns': 1, 'status_encoding': 'otlp', 'trace_complete': True,
            'population_complete': True, 'instrumentation_verified': True, 'source_locator': {'row': 0},
            **overrides,
        }

    result = normalize_data(snapshot(spans=[
        span(root_id, None),
        span(control_id, root_id, entity=None, source_payload={'service.name': 'flagd'}),
        span(child_id, control_id),
        span('d' * 16, root_id, end_time_ns=TAU + 31 * SECOND),
    ]))
    root, child = result['spans']
    assert [root['span_id'], child['span_id']] == [root_id, child_id]
    assert child['parent_span_id'] == control_id
    assert not root['trace_complete'] and not child['population_complete']
    assert root['control_span_excluded']
    assert sum(row.get('future_incomplete_spans', 0) for row in result['quality']) == 1
    assert normalize_data(result) == result


@pytest.mark.parametrize('future_fields', [{'name': 'adHighCpu'}, {'kind': 'INVALID'}])
def test_future_spans_cannot_change_visible_trace_completeness(future_fields):
    root = {
        'entity': ENTITY, 'trace_id': 'a' * 32, 'span_id': 'f' * 16, 'kind': 'SERVER',
        'start_time_ns': TAU, 'end_time_ns': TAU + 1, 'status_encoding': 'otlp', 'source_resolution_ns': 1,
        'trace_complete': True, 'population_complete': True, 'instrumentation_verified': True,
        'source_locator': {'row': 0},
    }
    future = root | {
        'span_id': 'c' * 16, 'parent_span_id': root['span_id'], 'start_time_ns': TAU + 31 * SECOND,
        'end_time_ns': TAU + 32 * SECOND, **future_fields,
    }
    original = normalize_data(snapshot(spans=[root]))
    extended = normalize_data(snapshot(spans=[root, future]))
    assert extended['spans'] == original['spans']
    assert sum(row.get('future', 0) for row in extended['quality']) == 1
    assert sum(row.get('privacy_excluded', 0) + row.get('bad_rows', 0) for row in extended['quality']) == 0


@pytest.mark.parametrize('bad_identifier', ['RE2OB_X_cpu_1', 'adHighCpu'])
def test_blind_contract_rejects_sensitive_identifiers(bad_identifier):
    with pytest.raises(ValidationError):
        validate_data(snapshot(incident={**INCIDENT, 'incident_id': bad_identifier}))
    with pytest.raises(ValidationError):
        validate_data(snapshot(entities=[{**ENTITY, 'service_namespace': bad_identifier}]))
    row = log(TAU, 'business error') | {'source_locator': {'file_id': bad_identifier, 'row': 0}}
    with pytest.raises(ValidationError):
        validate_data(snapshot(logs=[row]))
    assert normalize_data(snapshot(logs=[row]))['logs'] == []


def test_normalization_removes_nested_credential_metadata():
    policy = {
        'token': 'synthetic-secret', 'secret': 'synthetic-secret',
        'options': [{'PASSWORD': 'synthetic-secret', 'ToKeN': 'synthetic-secret', 'enabled': True}],
    }
    quality = {
        'source': 'fixture', 'modality': 'logs', 'status': 'ok', 'completeness': 'unknown',
        'details': {'secret': 'synthetic-secret', 'count': 1},
    }
    series = metric([]) | {'quality': {'cadence_verified': {'token': 'synthetic-secret'}}}
    normalized = normalize_data(snapshot(policy=policy, quality=[quality], metrics=[series]))
    assert normalized['policy'] == {'options': [{'enabled': True}], 'privacy_version': PRIVACY_VERSION}
    assert normalized['quality'][0]['details'] == {'count': 1}
    assert normalized['metrics'][0]['quality'] == {}
    assert 'synthetic-secret' not in json.dumps(normalized)


def test_quality_disagreement_and_unknown_freshness_do_not_claim_coverage():
    first = point(TAU, 10, TAU) | {'request_count': 20}
    second = point(TAU + 1, 12, TAU + 1) | {'request_count': 21}
    normal = point(TAU - 130 * SECOND, 2)
    view = metric_view(metric([first, second, normal]), resolve_window(INCIDENT))
    assert view['anomaly'][TAU]['value'] == 11
    assert view['anomaly'][TAU]['request_count'] is None
    assert view['baseline_observations'] == 0
    assert view['coverage'] is None


def test_measured_demo_namespace_resolves_explicit_identity():
    from pathlib import Path
    table = json.loads(Path('configs/m1.demo-mapping.json').read_bytes())
    resolved = resolve_entity('payment', 'glide-demo', table, namespace='opentelemetry-demo')
    assert resolved is not None
    assert resolved['service_namespace'] == 'default'
    assert resolved['namespace_source'] == 'source'
    assert resolve_entity('payment', 'glide-demo', table, namespace='unregistered') is None
    projected = sanitize_record({'entity': resolved, 'source_payload': {'service.name': 'payment',
                                'service.namespace': 'opentelemetry-demo'}}, 'span')
    assert projected['source_payload']['service.namespace'] == 'opentelemetry-demo'
