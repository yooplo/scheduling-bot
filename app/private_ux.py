"""Private dashboard, schedule management, and expiring undo controls."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import user_state
from .models import CalendarEvent, ScheduledReminder
from .smart_scheduling import conflicts_in_intervals

TTL = 300


async def menu(owner, telegram):
    buttons = [[{"text":text, "callback_data":f"ux:menu:{key}"} for text,key in row] for row in (
        (("📅 Today","today"),("🗓 Week","week")),
        (("➕ Add event","add"),("🔔 Reminders","reminders")),
        (("✅ Tasks","tasks"),("⚙ Settings","settings")),
        (("Manage events","list"),("❓ Help","help")),
    )]
    await telegram.send_message(owner, "SchedulingBot\nChoose an action or type what you need.", {"inline_keyboard":buttons})


def snapshot(event):
    return (event.calendar_id,event.event_id,event.title,event.start,event.end,event.location,event.all_day,event.recurring_event_id)


async def listing_markup(owner, events, offset=0, token=None):
    """Store only displayed choices. A newer listing invalidates older controls."""
    if token is None:
        token = uuid4().hex
        await user_state.write(owner, "listing", "current", {"token":token}, ttl=TTL)
        await user_state.write(owner, "listing", token, [e.model_dump(mode="json", exclude={"reminders","reminder_sent","reminder_minutes"}) for e in events[:90]], ttl=TTL)
    buttons = []
    for i,event in enumerate(events[offset:min(offset+10,90)],offset):
        if event.calendar_id and event.event_id:
            buttons.append([{"text":f"Edit {i+1}", "callback_data":f"ux:event:{token}:{i}:edit"},
                            {"text":f"Delete {i+1}", "callback_data":f"ux:event:{token}:{i}:delete"}])
    # Show controls for all listed events, up to cap; user may query a narrower day.
    return {"inline_keyboard": buttons}, token


async def select_event(owner, token, index, calendar):
    current = await user_state.read(owner, "listing", "current")
    if not current or current["token"] != token:
        return None
    records = await user_state.consume(owner, "listing", token)
    if not records or not 0 <= index < len(records):
        return None
    before = CalendarEvent.model_validate(records[index])
    current = await asyncio.to_thread(calendar.read_writable_event, before)
    if current is None or snapshot(current) != snapshot(before) or (before.etag and before.etag != current.etag):
        return None
    listing = await user_state.read(owner, "listing", "current")
    return current if listing and listing["token"] == token else None


async def register_undo(owner, value):
    token = uuid4().hex
    await user_state.write(owner, "undo", token, value, ttl=TTL)
    return {"text":"Undo", "callback_data":f"ux:undo:{token}"}


async def undo_edit(owner, calendar, telegram, data):
    old = CalendarEvent.model_validate(data["old"])
    updated = CalendarEvent.model_validate(data["updated"])
    if old.recurring_event_id or updated.recurring_event_id or not updated.etag or old.end is None:
        raise ValueError("Undo is not supported for this event.")
    current = await asyncio.to_thread(calendar.read_writable_event, updated)
    if current is None or current.etag != updated.etag:
        raise ValueError("The event has changed since that edit. Undo would overwrite newer changes.")
    if old.blocks_time and (old.start,old.end) != (updated.start,updated.end):
        events = await asyncio.to_thread(calendar._list_events_between,old.start,old.end)
        if conflicts_in_intervals(events,[(old.start,old.end)],updated):
            raise ValueError("The original time is now occupied. Reschedule manually.")
    await asyncio.to_thread(calendar.restore_edit, current, old)
    await telegram.send_message(owner, f"↩️ Restored the previous event details: {old.title}")


async def undo_reminder(owner, calendar, cron, telegram, data):
    removed = ScheduledReminder.model_validate(data["reminder"])
    if removed.due_at <= datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ValueError("Too close to or past the original reminder time. Set a new reminder instead.")
    if removed.event_id.startswith("cron:"):
        if not cron or not removed.reminder.message:
            raise ValueError("Independent reminders unavailable.")
        existing = await cron.list_reminders(owner)
        if any(r.reminder.message and removed.reminder.message.startswith(r.reminder.message) and r.due_at == removed.due_at and r.recurrence == removed.recurrence for r in existing):
            raise ValueError("An equivalent reminder already exists; no duplicate was scheduled.")
        await cron.create_reminder(owner, removed.reminder.message, removed.due_at, recurrence=removed.recurrence)
    elif removed.standalone:
        raise ValueError("Legacy standalone reminders cannot be restored. Set a new reminder.")
    else:
        await asyncio.to_thread(calendar.restore_removed_reminder, removed)
    await telegram.send_message(owner, f"↩️ Reminder restored: {removed.reminder.message or removed.event_title or 'Reminder'}")


async def undo(owner, token, calendar, cron, telegram):
    data = await user_state.consume(owner, "undo", token)
    if not data:
        await telegram.send_message(owner, "This Undo expired or was already used.")
        return
    try:
        if data.get("kind") == "edit":
            await undo_edit(owner, calendar, telegram, data)
        elif data.get("kind") == "reminder":
            await undo_reminder(owner, calendar, cron, telegram, data)
        else:
            raise ValueError("Unsupported Undo.")
    except ValueError as exc:
        await telegram.send_message(owner, f"Undo not applied: {exc}")
    except Exception:
        await telegram.send_message(owner, "Undo could not be confirmed. Check Calendar/reminders before retrying.")
