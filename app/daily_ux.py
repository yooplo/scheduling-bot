"""Read-only day dashboard and private single-use reminder actions."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import date, datetime, timedelta

from . import user_state
from uuid import uuid4

# Short-lived controls deliberately disappear on service restart.
dashboard_actions: dict[str, tuple[int, object, float]] = {}
reminder_actions: dict[str, tuple[int, str, float]] = {}


def _add_action(store, chat_id, value, ttl):
    now = time.monotonic()
    for key, item in list(store.items()):
        if item[2] <= now:
            store.pop(key, None)
    if len(store) >= 10000:
        store.pop(next(iter(store)))
    key = uuid4().hex
    store[key] = (chat_id, value, now + ttl)
    return key


def reminder_buttons(chat_id, message):
    key = _add_action(reminder_actions, chat_id, message, 86400)
    return {"inline_keyboard": [
        [{"text": f"Snooze {n} min", "callback_data": f"rux:{key}:{n}"} for n in (5, 15, 60)],
        [{"text": "Done", "callback_data": f"rux:{key}:done"}],
    ]}


async def durable_reminder_buttons(chat_id, message):
    markup = reminder_buttons(chat_id, message)
    if not user_state.enabled():
        return markup
    key = markup["inline_keyboard"][1][0]["callback_data"].split(":")[1]
    try:
        await user_state.write(chat_id, "reminder_action", key, message, ttl=86400)
    except Exception:
        reminder_actions.pop(key, None)
        return None  # Do not block delivery of the reminder itself.
    reminder_actions.pop(key, None)
    return markup


async def reminder_callback(chat_id, callback_id, data, telegram, settings, cron):
    parts = data.split(":")
    valid = len(parts) == 3 and parts[2] in {"5", "15", "60", "done"}
    if not valid:
        await telegram.answer_callback_query(callback_id, "This reminder action has expired.")
        return
    if user_state.enabled():
        if parts[2] != "done" and not cron:
            await telegram.answer_callback_query(callback_id, "Independent reminders are unavailable.")
            return
        try:
            message = await user_state.consume(chat_id, "reminder_action", parts[1])
        except Exception:
            await telegram.answer_callback_query(callback_id, "Reminder controls are unavailable. Try again later.")
            return
        action = (chat_id, message, float("inf")) if isinstance(message, str) else None
    else:
        action = reminder_actions.get(parts[1])
    if not action or action[0] != chat_id or action[2] <= time.monotonic():
        await telegram.answer_callback_query(callback_id, "This reminder action has expired.")
        return
    if parts[2] != "done" and not cron:
        await telegram.answer_callback_query(callback_id, "Independent reminders are unavailable.")
        return
    # Consume before awaiting to reject concurrent repeated taps, including ambiguous writes.
    reminder_actions.pop(parts[1], None)
    if parts[2] == "done":
        await telegram.answer_callback_query(callback_id, "Done.")
        return
    minutes = int(parts[2])
    due = (datetime.now(settings.timezone) + timedelta(minutes=minutes)).replace(second=0, microsecond=0)
    try:
        await cron.create_reminder(chat_id, action[1], due)
    except Exception:
        await telegram.answer_callback_query(callback_id, "Snooze unconfirmed. Check reminders before retrying.")
        return
    await telegram.answer_callback_query(callback_id, f"Snoozed for {minutes} minutes.")


async def dashboard(chat_id, day, settings, telegram, calendar, cron, event_line, free_slots, reminder_line):
    sections = [f"📅 {day:%A, %d %B %Y}"]
    try:
        events = await asyncio.to_thread(calendar.list_events_for_day, day)
        sections.append("Events:\n" + ("\n".join(event_line(e) for e in events[:15]) if events else "No events."))
        if len(events) > 15:
            sections.append(f"…and {len(events) - 15} more events.")
        sections.append(free_slots(events, settings, 1, day, 60))
    except Exception:
        sections.append("Calendar and free time unavailable.")
    reminders = []
    try:
        horizon = (day - datetime.now(settings.timezone).date()).days
        if horizon >= 0:
            reminders.extend(await asyncio.to_thread(calendar.list_reminders, max(1, horizon + 1)))
        else:
            sections.append("Past calendar reminders are not available.")
    except Exception:
        sections.append("Calendar reminders unavailable.")
    if cron:
        try:
            reminders.extend(await cron.list_reminders(chat_id))
        except Exception:
            sections.append("Independent reminders unavailable.")
    else:
        sections.append("Independent reminders not configured.")
    reminders = [r for r in reminders if r.due_at.astimezone(settings.timezone).date() == day]
    reminders.sort(key=lambda r: r.due_at)
    sections.append("Reminders (view only; /reminders to manage):\n" + ("\n".join(reminder_line(r, i) for i, r in enumerate(reminders[:12], 1)) if reminders else "No retrieved reminders."))
    key = _add_action(dashboard_actions, chat_id, day, 300)
    text = "\n\n".join(sections)
    if len(text.encode("utf-16-le")) // 2 > 3900:
        text = text[:1800] + "\n… More details in schedule/reminders."
    if user_state.enabled():
        try:
            await user_state.write(chat_id, "dashboard_action", key, day.isoformat(), ttl=300)
        except Exception:
            dashboard_actions.pop(key, None)
            await telegram.send_message(chat_id, text + "\nNavigation unavailable; use /today.")
            return
        dashboard_actions.pop(key, None)
    await telegram.send_message(chat_id, text, {"inline_keyboard": [[
        {"text": "← Previous day", "callback_data": f"dux:{key}:-1"},
        {"text": "Next day →", "callback_data": f"dux:{key}:1"},
    ]]})


def dashboard_day(chat_id, data):
    parts = data.split(":")
    action = dashboard_actions.get(parts[1]) if len(parts) == 3 else None
    if not action or action[0] != chat_id or action[2] <= time.monotonic() or parts[2] not in {"-1", "1"}:
        return None
    dashboard_actions.pop(parts[1], None)
    return action[1] + timedelta(days=int(parts[2]))


async def durable_dashboard_day(chat_id, data):
    if not user_state.enabled():
        return dashboard_day(chat_id, data)
    parts = data.split(":")
    if len(parts) != 3 or parts[2] not in {"-1", "1"}:
        return None
    raw = await user_state.consume(chat_id, "dashboard_action", parts[1])
    if not isinstance(raw, str):
        return None
    return date.fromisoformat(raw) + timedelta(days=int(parts[2]))


def is_shared_free_request(text):
    return bool(re.match(r"^\s*(?:when|what|find|show|check|are|can|do)\b", text, re.I) and re.search(r"\b(?:both free|both available|common free time|shared availability|mutual availability)\b", text, re.I)) or bool(re.fullmatch(r"\s*(?:common free time|shared availability|mutual availability)\s*\??", text, re.I))


def normalize_duration(text):
    words = dict(zip("one two three four five six seven eight nine ten eleven twelve".split(), range(1, 13)))
    return re.sub(r"\b(for\s+)(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)(?=\s+(?:hours?|minutes?|hrs?|mins?)\b)",
                  lambda m: m[1] + str(words[m[2]]), text, flags=re.I)


def parse_weekly_reminder(text, now):
    """Return (message, upcoming timestamp) for explicit weekly independent commands."""
    pattern = r"every\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:at\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)"
    match = re.fullmatch(r"remind\s+me\s+" + pattern + r"\s+(?:to|that)\s+(.+)", text.strip(), re.I)
    if match:
        day, hour, minute, meridiem, message = match.groups()
    else:
        match = re.fullmatch(r"remind\s+me\s+to\s+(.+?)\s+" + pattern, text.strip(), re.I)
        if not match:
            return None
        message, day, hour, minute, meridiem = match.groups()
    if not 1 <= int(hour) <= 12 or int(minute or 0) > 59 or not 1 <= len(message) <= 1000:
        raise ValueError("Please give a valid weekly reminder time and message.")
    week_day = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].index(day.lower())
    due = (now + timedelta(days=(week_day - now.weekday()) % 7)).replace(
        hour=int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0),
        minute=int(minute or 0), second=0, microsecond=0,
    )
    if due <= now:
        due += timedelta(days=7)
    return message, due
