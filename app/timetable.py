"""Finite, explicit weekly timetable imports; validate every occurrence before writing."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from pydantic import BaseModel, Field

from .models import ParsedEvent
from .smart_scheduling import conflicts_in_intervals


class TimetableRow(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    first_date: date
    last_date: date
    start_time: str
    end_time: str
    calendar_name: str | None = Field(default=None, max_length=300)
    location: str | None = Field(default=None, max_length=300)


class TimetableSuggestion(BaseModel):
    rows: list[TimetableRow] = Field(max_length=10)
    ambiguous: bool = False


def parse_text(text):
    if not text or len(text)>8000:
        raise ValueError("Empty or oversized timetable")
    rows = []
    for segment in text.split(";"):
        parts = [part.strip() for part in segment.split("|")]
        if len(parts) not in {3,4}:
            raise ValueError("Use Title | YYYY-MM-DD HH:MM-HH:MM | last date | optional calendar")
        match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})-(\d{2}:\d{2})", parts[1])
        if not match:
            raise ValueError("Use an exact first date and 24-hour time range")
        rows.append(TimetableRow(title=parts[0],first_date=match[1],start_time=match[2],end_time=match[3],last_date=parts[2],calendar_name=parts[3] if len(parts)==4 else None))
    return TimetableSuggestion(rows=rows)


def caption_bounds(caption):
    match = re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})\s+(?:to|through)\s+(\d{4}-\d{2}-\d{2})(?!\d)",caption,re.I)
    if not match:
        raise ValueError("Caption must include explicit date range")
    first,last=map(date.fromisoformat,match.groups())
    if last<first or last-first>timedelta(weeks=26):
        raise ValueError("Invalid date range")
    return first,last


def validate(result, now, timezone, bounds=None):
    if result.ambiguous or not result.rows:
        raise ValueError("Exact weekly dates and times required")
    events = []
    for row in result.rows:
        if bounds and not bounds[0] <= row.first_date <= row.last_date <= bounds[1]:
            raise ValueError("Model-derived dates are outside explicit caption range")
        if not re.fullmatch(r"\d{2}:\d{2}",row.start_time) or not re.fullmatch(r"\d{2}:\d{2}",row.end_time):
            raise ValueError("Exact 24-hour times required")
        start = datetime.combine(row.first_date,time.fromisoformat(row.start_time),tzinfo=timezone)
        end = datetime.combine(row.first_date,time.fromisoformat(row.end_time),tzinfo=timezone)
        if row.last_date < row.first_date or start <= now or end <= start or row.last_date - row.first_date > timedelta(weeks=26):
            raise ValueError("Only future, non-overnight weekly series of at most 26 weeks supported")
        count = (row.last_date-row.first_date).days//7 + 1
        if count > 26:
            raise ValueError("At most 26 occurrences per row")
        events.append(ParsedEvent(title=row.title,start=start,end=end,confidence="high",calendar_name=row.calendar_name,
                                  location=row.location,recurrence=f"RRULE:FREQ=WEEKLY;COUNT={count}"))
    check_internal(events)
    return sorted(events,key=lambda e:e.start)


def intervals(event):
    if not event.recurrence:
        return [(event.start,event.end)]
    match = re.fullmatch(r"RRULE:FREQ=WEEKLY;COUNT=(\d+)",event.recurrence)
    if not match or not 1 <= int(match[1]) <= 26:
        raise ValueError("Only finite weekly timetables supported")
    return [(event.start+timedelta(weeks=i), event.end+timedelta(weeks=i)) for i in range(int(match[1]))]


def check_internal(events):
    entries = sorted((start,end,event.title) for event in events for start,end in intervals(event))
    if any(a[1]>b[0] for a,b in zip(entries,entries[1:])):
        raise ValueError("Timetable has overlapping or duplicate occurrences")
    return entries


def preview(event):
    expanded = intervals(event)
    return f" · weekly x{len(expanded)}, last {expanded[-1][0]:%d %b %Y}" if event.recurrence else ""


def preflight(calendar, events, targets):
    entries = check_internal(events)
    if not entries or min(start for start,_,_ in entries) <= datetime.now(entries[0][0].tzinfo):
        raise ValueError("Timetable start is no longer in the future")
    # One calendar-list pass across full finite series; check every occurrence, not only first eight weeks.
    existing = calendar._list_events_between(entries[0][0],max(end for _,end,_ in entries))
    for event in events:
        if conflicts_in_intervals(existing,intervals(event)):
            raise ValueError(f"{event.title} overlaps an existing calendar event.")
    return targets
