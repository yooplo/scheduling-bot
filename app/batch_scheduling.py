"""Validated, private batch previews and preflight checks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pydantic import BaseModel, Field

from .models import ParsedEvent, ParsedEventDraft
from .smart_scheduling import conflicts_in_intervals


class BatchEventSuggestion(BaseModel):
    events: list[ParsedEventDraft] = Field(max_length=10)
    ambiguous: bool = False


@dataclass
class PendingBatch:
    token: str
    expires_at: float
    events: list[ParsedEvent]


def validate_events(result: BatchEventSuggestion, now: datetime, timezone):
    if result.ambiguous or not result.events:
        raise ValueError("No complete batch found. Give each event's date, start and end time.")
    events = []
    for draft in result.events:
        if (draft.confidence != "high" or draft.missing_fields or
                draft.start is None or draft.end is None or
                draft.start.utcoffset() is None or draft.end.utcoffset() is None or
                draft.end <= draft.start or draft.start < now or
                draft.recurrence or draft.reminders or draft.reminder_minutes or
                draft.end - draft.start > timedelta(days=7)):
            raise ValueError("Batch import needs future, complete one-off events without reminders. Correct the source and try again.")
        start = draft.start.astimezone(timezone)
        end = draft.end.astimezone(timezone)
        if draft.all_day and (start.time() != datetime.min.time() or end.time() != datetime.min.time()):
            raise ValueError("All-day events need local midnight boundaries.")
        event = ParsedEvent.model_validate(draft.model_dump())
        events.append(event)
    events.sort(key=lambda e: e.start)
    if any(a.start < b.end and b.start < a.end for i, a in enumerate(events) for b in events[i+1:]):
        raise ValueError("Batch contains overlapping or duplicate rows. Please correct them first.")
    return events


def preflight_batch(calendar, events, default_calendar=None):
    """Check all targets and live conflicts before the first insert."""
    targets = []
    for event in events:
        if event.start <= datetime.now(event.start.tzinfo):
            raise ValueError(f"{event.title} is no longer in the future.")
        target = default_calendar if (not event.calendar_name and default_calendar is not None) else calendar.resolve_calendar(event.calendar_name)
        if target is None or target.access_role not in {"owner", "writer"}:
            raise ValueError(f"No writable calendar for {event.title}.")
        conflicts = conflicts_in_intervals(
            calendar._list_events_between(event.start, event.end), [(event.start, event.end)])
        if conflicts:
            raise ValueError(f"{event.title} overlaps an existing calendar event. Correct the batch before retrying.")
        targets.append(target)
    return targets
