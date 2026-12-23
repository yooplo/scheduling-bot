"""Small pure scheduling helpers; no external operations."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

HORIZON_DAYS = 56


def occurrence_intervals(event, rule=None, local_timezone=None):
    rule = rule or event.recurrence
    if not rule:
        return [(event.start, event.end)]
    if not isinstance(rule, str) or not re.fullmatch(r"RRULE:[A-Z0-9=;,+-]+", rule):
        raise ValueError("Unsupported recurrence rule.")
    # Avoid large expansion; supported daily through yearly (no subdaily rules).
    if (not re.search(r"(?:^|[:;])FREQ=(?:DAILY|WEEKLY|MONTHLY|YEARLY)(?:;|$)", rule)
            or re.search(r"(?:[:;])BY(?:HOUR|MINUTE|SECOND)=", rule)):
        raise ValueError("Unsupported recurrence frequency.")
    start = event.start.astimezone(local_timezone) if local_timezone else event.start
    duration = event.end.astimezone(start.tzinfo) - start
    horizon = start + timedelta(days=HORIZON_DAYS)
    recurrence = rrulestr(rule, dtstart=start)
    starts = [start]
    for occurrence in recurrence.xafter(start, count=100, inc=True):
        if occurrence >= horizon:
            break
        if occurrence not in starts:
            starts.append(occurrence)
    if len(starts) >= 100:
        raise ValueError("Too many recurrence occurrences to check.")
    return [(candidate, candidate + duration) for candidate in starts]


def conflicts_in_intervals(events, intervals, existing=None, series=False):
    conflicts = []
    for event in events:
        if not event.blocks_time:
            continue
        if existing and event.calendar_id == existing.calendar_id and (
                event.event_id == existing.event_id or
                series and existing.recurring_event_id and
                (event.event_id == existing.recurring_event_id or
                 event.recurring_event_id == existing.recurring_event_id)):
            continue
        if any(event.start < end and (event.end or event.start) > start for start, end in intervals):
            conflicts.append(event)
    return conflicts


def parse_preference(value):
    if not value:
        return None
    match = re.fullmatch(r"(\d{2}:\d{2})-(\d{2}:\d{2})", value.strip())
    if not match:
        raise ValueError("Hours must be HH:MM-HH:MM.")
    start, end = map(time.fromisoformat, match.groups())
    if start >= end:
        raise ValueError("Hours must end after they start.")
    return start, end


def candidate_slots(start, horizon, duration, occupied, preferred=None, work=None):
    occupied = [event for event in occupied if event.blocks_time]
    if preferred or work:
        day = start.date()
        while day <= horizon.date():
            opening = datetime.combine(day, preferred[0] if preferred else time.min, tzinfo=start.tzinfo)
            closing = (datetime.combine(day, preferred[1], tzinfo=start.tzinfo) if preferred else
                       datetime.combine(day + timedelta(days=1), time.min, tzinfo=start.tzinfo))
            busy = [(event.start, event.end or event.start) for event in occupied]
            if work and day.weekday() < 5:
                busy.append(tuple(datetime.combine(day, hour, tzinfo=start.tzinfo) for hour in work))
            yield from _gaps(max(start, opening), min(horizon, closing), duration, busy)
            day += timedelta(days=1)
    else:
        yield from _gaps(start, horizon, duration, [(e.start, e.end or e.start) for e in occupied])


def _gaps(start, end, duration, busy):
    candidate = start
    while candidate + duration <= end:
        overlaps = [last for first, last in busy if first < candidate + duration and last > candidate]
        if overlaps:
            candidate = max(overlaps)
            continue
        yield candidate
        candidate += duration
