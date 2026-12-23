"""Bounded catch-up policy shared by scheduler callbacks and cron reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

DIRECT_WINDOW = timedelta(minutes=5)
RECOVERY_HORIZON = timedelta(hours=24)
SWEEP_BUCKET_SECONDS = 2 * 60 * 60
MAX_JOBS_PER_SWEEP = 3


@dataclass(frozen=True)
class RecoveryCandidate:
    job_id: int
    owner: int
    due_at: datetime
    recurrence: str | None = None


def occurrence_due(anchor: datetime, now: datetime, recurrence: str | None) -> datetime:
    """Most recent occurrence at or before now; never backdate before the anchor."""
    if recurrence != "weekly" or now < anchor:
        return anchor
    due = anchor + timedelta(weeks=(now - anchor).days // 7)
    if due > now:
        due -= timedelta(weeks=1)
    return due


def in_catchup_window(due_at: datetime, now: datetime) -> bool:
    age = now.astimezone(timezone.utc) - due_at.astimezone(timezone.utc)
    return DIRECT_WINDOW < age <= RECOVERY_HORIZON


def event_expired(reminder, now: datetime) -> bool:
    age = now.astimezone(timezone.utc) - reminder.due_at.astimezone(timezone.utc)
    if age > RECOVERY_HORIZON:
        return True
    return bool(age > DIRECT_WINDOW and not reminder.standalone and reminder.event_end is not None
                and reminder.event_end <= now)
