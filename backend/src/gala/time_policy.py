"""M1's UTC windows and exact nanosecond conversion."""

import re
import time
from datetime import datetime, timedelta, timezone

SECOND = 1_000_000_000
BUCKET_NS = 10 * SECOND
MAX_NS = (1 << 63) - 1
WINDOW_POLICY_VERSION = 'glide.window.v1'
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ISO_TIME = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})')


def parse_ns(value: int | str) -> int:
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r'[0-9]{1,19}', value):
        result = int(value)
    elif isinstance(value, str) and (match := ISO_TIME.fullmatch(value)):
        base, fraction, zone = match.groups()
        delta = datetime.fromisoformat(base + zone) - EPOCH
        result = (delta.days * 86400 + delta.seconds) * SECOND + int((fraction or '').ljust(9, '0'))
    else:
        raise ValueError('Expected integer nanoseconds or ISO time with an explicit UTC offset')
    if not 0 <= result <= MAX_NS:
        raise ValueError('Nanoseconds outside the supported Unix epoch range')
    return result


def format_ns(value: int) -> str:
    seconds, nanos = divmod(parse_ns(value), SECOND)
    return f'{(EPOCH + timedelta(seconds=seconds)):%Y-%m-%dT%H:%M:%S}.{nanos:09d}Z'


def resolve_window(incident: dict, now_ns: int | None = None) -> dict:
    from .models import IncidentInput

    request = IncidentInput.model_validate(incident)
    tau = request.incident_time_ns
    created = request.created_at_ns
    minimum = ((tau + BUCKET_NS - 1) // BUCKET_NS) * BUCKET_NS + 30 * SECOND
    if tau < 600 * SECOND or created < tau:
        raise ValueError('Incident time precedes the available baseline or follows creation')
    if request.protocol == 'known_onset':
        if request.as_of_ns is not None or created != tau:
            raise ValueError('known_onset requires simulated creation at incident time and a fixed cutoff')
        as_of = minimum
    elif request.as_of_ns is not None:
        as_of = request.as_of_ns
        now = time.time_ns() if now_ns is None else parse_ns(now_ns)
        if not minimum <= as_of <= min(tau + 1800 * SECOND, now - 15 * SECOND):
            raise ValueError('Historical cutoff is outside the allowed and already visible window')
    else:
        as_of = min(tau + 300 * SECOND, max(created - 15 * SECOND, minimum))
    return {
        'environment_id': request.environment_id,
        'protocol': request.protocol,
        'incident_time_ns': tau,
        'baseline_start_ns': tau - 600 * SECOND,
        'baseline_end_ns': tau - 120 * SECOND,
        'anomaly_start_ns': tau,
        'as_of_ns': parse_ns(as_of),
        'ready_at_ns': parse_ns(max(created, as_of + 15 * SECOND)),
    }


def segment_bucket(start_ns: int, end_ns: int, window: dict) -> tuple[str, int] | None:
    """Return a complete UTC bucket when both event bounds fit its phase."""
    if end_ns < start_ns:
        raise ValueError('Event end precedes start')
    bucket = start_ns // BUCKET_NS * BUCKET_NS
    for phase, left, right in (
        ('baseline', window['baseline_start_ns'], window['baseline_end_ns']),
        ('anomaly', window['anomaly_start_ns'], window['as_of_ns']),
    ):
        if left <= bucket and max(bucket + BUCKET_NS, end_ns) <= right:
            return phase, bucket
    return None
