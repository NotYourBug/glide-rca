"""Build the blind observation set and the shared, freshness-aware metric view."""

import json
from collections import Counter, defaultdict
from statistics import mean

from pydantic import ValidationError

from .identity import entity_key
from .models import LogRecord, MetricPoint, MetricSeries, SpanRecord, Window, validate_data
from .privacy import PRIVACY_VERSION, sanitize_record, sensitive_metadata_key, sensitive_text
from .time_policy import segment_bucket

CLIPPED_COUNTERS = frozenset({
    'bad_rows', 'privacy_excluded', 'future', 'future_incomplete_spans', 'outside_window',
    'source_after_evaluation', 'conflicting_id',
})


def _source_vector(point: dict) -> dict[str, int]:
    samples = point.get('source_samples')
    if samples is None:
        times = point.get('source_timestamps', [])
        return {'native': times[0]} if len(times) == 1 else {}
    result = {
        json.dumps(sample['labels'], sort_keys=True, separators=(',', ':')): sample['timestamp_ns']
        for sample in samples
    }
    return result if len(result) == len(samples) else {}


def _fresh_points(points: list[dict]):
    previous = {}
    seen = set()
    for point in sorted(points, key=lambda row: row['timestamp_ns']):
        vector = _source_vector(point)
        if not vector:
            yield point, None, 'freshness_unknown'
            continue
        if max(vector.values()) > point['timestamp_ns']:
            yield point, None, 'source_after_evaluation'
            continue
        key = tuple(sorted(vector.items()))
        previous_latest = max(previous.values(), default=-1)
        if (key in seen or not any(value > previous.get(label, previous_latest) for label, value in vector.items())
                or any(value < previous[label] for label, value in vector.items() if label in previous)):
            yield point, None, 'duplicate'
            continue
        seen.add(key)
        previous.update(vector)
        yield point, max(vector.values()), None


def metric_view(series: dict, window: dict) -> dict:
    """Aggregate full 10s buckets and count actual UTC-aligned native slots."""
    buckets = {'baseline': defaultdict(list), 'anomaly': defaultdict(list)}
    cadence = series.get('native_cadence_ns')
    baseline_left, baseline_right = window['baseline_start_ns'], window['baseline_end_ns']
    expected_slots = None
    if cadence:
        first_slot = (baseline_left + cadence - 1) // cadence
        end_slot = baseline_right // cadence
        expected_slots = max(0, end_slot - first_slot)
    covered = set()
    observations = 0
    for point, source_time, reason in _fresh_points(series['points']):
        timestamp = point['timestamp_ns']
        if reason or not baseline_left <= timestamp <= window['as_of_ns']:
            continue
        if timestamp < baseline_right:
            observations += 1
            if cadence and first_slot <= source_time // cadence < end_slot:
                covered.add(source_time // cadence)
        assignment = segment_bucket(timestamp, timestamp, window)
        if assignment is None:
            continue
        phase, bucket = assignment
        buckets[phase][bucket].append(point)
    view = {
        'baseline_observations': observations, 'expected_slots': expected_slots,
        'covered_slots': len(covered) if expected_slots is not None else None,
        'coverage': len(covered) / expected_slots if expected_slots and observations else None,
    }
    for phase, groups in buckets.items():
        view[phase] = {}
        for bucket, points in groups.items():
            requests = {point['request_count'] for point in points if point.get('request_count') is not None}
            view[phase][bucket] = {
                'value': mean(point['value'] for point in points),
                'request_count': next(iter(requests)) if len(requests) == 1 else None,
                'evidence_ids': sorted({point['evidence_id'] for point in points if point.get('evidence_id')}),
            }
    return view


def _segment(timestamp, window):
    if type(timestamp) is not int:
        return None
    if timestamp >= window['anomaly_start_ns']:
        return 'anomaly'
    if timestamp < window['baseline_end_ns']:
        return 'baseline'
    return 'guard'


def _safe_metadata(value):
    if isinstance(value, str):
        return None if sensitive_text(value) else value
    if isinstance(value, dict):
        return {key: _safe_metadata(item) for key, item in value.items() if not sensitive_metadata_key(key)}
    if isinstance(value, list):
        return [_safe_metadata(item) for item in value]
    return value


def normalize_data(data: dict) -> dict:
    """Clip and project each record before publishing, keeping explicit quality counters."""
    window = Window.model_validate(data['window']).model_dump()
    cutoff = window['as_of_ns']
    counts = defaultdict(Counter)
    labels = {}
    result = {**data, 'window': window, 'metrics': [], 'logs': [], 'spans': []}
    result['quality'] = []
    history = []
    trace_removed = set()
    control_removed = set()
    seen_spans = {}
    rejected_spans = set()

    def count(modality, record, time, reason, n=1):
        entity = record.get('entity') if isinstance(record, dict) else None
        projected = sanitize_record({'entity': entity}, 'log')
        entity = projected.get('entity') if projected else None
        try:
            key = modality, entity_key(entity) if entity else None, _segment(time, window)
        except (TypeError, KeyError):
            key = modality, None, _segment(time, window)
            entity = None
        if key not in labels:
            labels[key] = entity
        counts[key][reason] += n

    for modality, timestamp_key, model in (
        ('metrics', None, MetricSeries), ('logs', 'event_time_ns', LogRecord),
        ('spans', 'start_time_ns', SpanRecord),
    ):
        for row in data[modality]:
            trace_id = row.get('trace_id') if modality == 'spans' and isinstance(row, dict) else None
            if not isinstance(trace_id, str):
                trace_id = None
            elif trace_id:
                trace_id = trace_id.lower()
            timestamp = row.get(timestamp_key) if isinstance(row, dict) and timestamp_key else None
            if not isinstance(row, dict):
                count(modality, {}, None, 'bad_rows')
                continue
            if timestamp_key:
                count(modality, row, timestamp, 'returned')
                observed = row.get('observed_time_ns') if modality == 'logs' else None
                if any(type(value) is int and value > cutoff for value in (timestamp, observed)):
                    count(modality, row, timestamp, 'future')
                    continue
            try:
                projected = sanitize_record(row, modality)
            except (KeyError, TypeError, AttributeError):
                projected = None
                count(modality, row, timestamp, 'bad_rows')
                if trace_id:
                    trace_removed.add(trace_id)
                continue
            if projected is None:
                count(modality, row, timestamp, 'privacy_excluded')
                if trace_id:
                    trace_removed.add(trace_id)
                    control_removed.add(trace_id)
                continue
            if modality == 'metrics':
                points = projected.get('points')
                if not isinstance(points, list):
                    count(modality, row, None, 'bad_rows')
                    continue
                projected['points'] = []
                for raw_point in points:
                    time = raw_point.get('timestamp_ns') if isinstance(raw_point, dict) else None
                    count(modality, row, time, 'returned')
                    try:
                        point = MetricPoint.model_validate(raw_point).model_dump()
                    except ValidationError:
                        count(modality, row, time, 'bad_rows')
                        continue
                    if time > cutoff or any(t > cutoff for t in point['source_timestamps']):
                        count(modality, row, time, 'future')
                    elif time < window['baseline_start_ns']:
                        count(modality, row, time, 'outside_window')
                    elif any(t > time for t in point['source_timestamps']):
                        count(modality, row, time, 'source_after_evaluation')
                    else:
                        projected['points'].append(point)
                        count(modality, row, time, 'accepted')
                        if projected.get('entity') is None:
                            count(modality, row, time, 'unresolved')
                for point, _, reason in _fresh_points(projected['points']):
                    count(modality, row, point['timestamp_ns'], reason or 'fresh_observations')
            try:
                record = model.model_validate(projected).model_dump()
            except ValidationError:
                count(modality, row, timestamp, 'bad_rows')
                if trace_id:
                    trace_removed.add(trace_id)
                continue
            if timestamp_key:
                end = record.get('end_time_ns')
                if end is not None and end > cutoff:
                    count(modality, row, timestamp, 'future')
                    count(modality, row, timestamp, 'future_incomplete_spans')
                    trace_removed.add(record['trace_id'])
                    continue
                if timestamp < window['baseline_start_ns']:
                    count(modality, row, timestamp, 'outside_window')
                    continue
            if modality == 'spans':
                key = record['trace_id'], record['span_id']
                payload = {name: value for name, value in record.items() if name not in {
                    'source_locator', 'source_payload', 'evidence_id',
                }}
                if key in seen_spans:
                    previous_payload, previous_record = seen_spans[key]
                    if payload != previous_payload or key in rejected_spans:
                        if key not in rejected_spans:
                            previous_start = previous_record['start_time_ns']
                            count(modality, previous_record, previous_start, 'accepted', n=-1)
                            count(modality, previous_record, previous_start, 'conflicting_id')
                        rejected_spans.add(key)
                        trace_removed.add(record['trace_id'])
                        count(modality, row, timestamp, 'conflicting_id')
                    else:
                        count(modality, row, timestamp, 'duplicate')
                    continue
                seen_spans[key] = payload, record
            result[modality].append(record)
            count(modality, row, timestamp, 'accepted')
            if record['entity'] is None:
                count(modality, row, timestamp, 'unresolved')

    result['spans'] = [row for row in result['spans'] if (row['trace_id'], row['span_id']) not in rejected_spans]
    for span in result['spans']:
        if span['trace_id'] in trace_removed:
            span['trace_complete'] = False
            span['population_complete'] = False
        if span['trace_id'] in control_removed:
            span['control_span_excluded'] = True
    entities = {}
    for entity in data['entities'] + [row['entity'] for kind in ('metrics', 'logs', 'spans') for row in result[kind]]:
        projected = sanitize_record({'entity': entity}, 'log')
        if projected and projected['entity']:
            entity = projected['entity']
            entities.setdefault(entity_key(entity), entity)
    result['entities'] = [entities[key] for key in sorted(entities)]
    for quality in _safe_metadata(data['quality']):
        if isinstance(quality, dict) and quality.get('source') == 'normalization':
            history.append(quality)
        else:
            result['quality'].append(quality)
    for quality in history:
        entity = quality.get('entity')
        key = quality.get('modality'), entity_key(entity) if entity else None, quality.get('segment')
        labels.setdefault(key, entity)
        retained = CLIPPED_COUNTERS | ({'duplicate'} if key[0] == 'spans' else set())
        for name in retained:
            value = quality.get(name)
            if type(value) is int and value > 0:
                counts[key][name] += value
        returned = quality.get('returned', 0)
        accepted = quality.get('accepted', 0)
        if type(returned) is int and type(accepted) is int and returned > accepted:
            counts[key]['returned'] += returned - accepted
    for key in sorted(counts, key=lambda key: tuple(item or '' for item in key)):
        values = counts[key]
        modality, _, segment = key
        result['quality'].append({
            'source': 'normalization', 'modality': modality, 'entity': labels[key], 'segment': segment,
            'status': 'partial' if values['bad_rows'] or values['conflicting_id'] else 'ok',
            'completeness': 'unknown', 'total': None, 'returned': 0, 'accepted': 0, **values,
        })
    result['policy'] = {**_safe_metadata(data['policy']), 'privacy_version': PRIVACY_VERSION}
    return validate_data(result)
