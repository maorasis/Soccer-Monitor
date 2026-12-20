"""Daily trading window in Israel time, copied from football_monitor/config_manager.py (same input format,
same half-open window, overnight windows supported). No saved window means trading at any hour."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Asia/Jerusalem')


def normalize(value):
    value = value.strip()
    if len(value) == 4 and value[1] == ':':
        value = '0' + value
    if len(value) != 5 or value[2] != ':' or not (value[:2] + value[3:]).isdigit():
        raise ValueError('Use HH:MM')
    hour, minute = map(int, value.split(':'))
    if hour > 23 or minute > 59:
        raise ValueError('Invalid time')
    return value


def parse(text):
    """('13:00', '23:30') from '13:00-23:30'; ValueError for anything else, or when both times are equal."""
    import re
    parts = re.split(r'\s*[-–—]\s*', (text or '').strip())
    if len(parts) != 2:
        raise ValueError('Use HH:MM-HH:MM')
    start, end = normalize(parts[0]), normalize(parts[1])
    if start == end:
        raise ValueError('Start and end must differ')
    return start, end


def is_open(window, now: datetime) -> bool:
    if not window:
        return True
    start, end = window
    current = now.astimezone(ZONE).strftime('%H:%M')
    if start < end:
        return start <= current < end
    return current >= start or current < end


def next_open(window, now: datetime):
    candidate = now.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(3 * 24 * 60):
        if is_open(window, candidate):
            return candidate.astimezone(ZONE)
        candidate += timedelta(minutes=1)
    return None
