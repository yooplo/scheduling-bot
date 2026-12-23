"""Private validated scheduling preferences, independent of deployment config."""
from __future__ import annotations

import asyncio
import re

from . import user_state
from .smart_scheduling import parse_preference

NS = "preferences"


async def effective_hours(owner, settings):
    saved = await user_state.scan(owner, NS)
    account = settings.account_for(owner) if callable(getattr(settings, "account_for", None)) else None
    return tuple((saved.get(field, getattr(account, field, None)) or None) for field in ("preferred_hours", "work_hours"))


async def default_reminder(owner):
    value = await user_state.read(owner, NS, "default_reminder_minutes")
    return value if type(value) is int and 1 <= value <= 10080 else None


async def resolve_target(owner, calendar, explicit_name=None):
    """A saved ID must still be visible; a removed preference never falls back."""
    if explicit_name:
        return await asyncio.to_thread(calendar.resolve_calendar, explicit_name)
    selected = await user_state.read(owner, NS, "default_calendar_id")
    if not selected:
        return await asyncio.to_thread(calendar.resolve_calendar, None)
    return next((c for c in await asyncio.to_thread(calendar.list_calendars) if c.calendar_id == selected), None)


async def show_settings(owner, settings, telegram, calendar):
    preferred, work = await effective_hours(owner, settings)
    lead = await default_reminder(owner)
    label = "Deployment default"
    saved = await user_state.read(owner, NS, "default_calendar_id")
    if saved:
        target = await resolve_target(owner, calendar)
        label = target.name if target and target.access_role in {"owner", "writer"} else "Unavailable — select a new calendar"
    text = (f"⚙️ Your settings\n\n"
            f"Work hours (Mon–Fri): {work or 'Off'}\n"
            f"Preferred hours (daily): {preferred or 'Off'}\n"
            f"Default calendar: {label}\n"
            f"Default reminder: {str(lead) + ' min before' if lead else 'Off'}\n\n"
            "Change a setting by sending:\n"
            "/settings work 09:00-18:00\n"
            "/settings preferred 18:00-22:00\n"
            "/settings calendar Work\n"
            "/settings reminder 15\n\n"
            "Use 'off' for hours or reminders, 'reset' for deployment hours/calendar. "
            "Explicit calendar/reminder requests override defaults.")
    if not user_state.enabled():
        text += "\n\nSettings are temporary until the bot restarts (durable storage is not configured)."
    await telegram.send_message(owner, text, {"inline_keyboard":[
        [{"text":"Choose calendar", "callback_data":"ux:settings:calendar"}],
        [{"text":"Main menu", "callback_data":"ux:menu:home"}]]})


async def handle_settings(owner, text, settings, telegram, calendar):
    match = re.fullmatch(r"/settings(?:@\w+)?(?:\s+(\S+)\s+(.+))?\s*", text.strip(), re.I)
    if not match:
        await telegram.send_message(owner, "Use /settings to see examples.")
        return
    field, value = match.groups()
    if not field:
        await show_settings(owner, settings, telegram, calendar)
        return
    field, value = field.lower(), value.strip()
    if field in {"work", "preferred"}:
        key = field + "_hours"
        if value.lower() == "reset":
            await user_state.delete(owner, NS, key)
        elif value.lower() == "off":
            # Distinguish explicitly disabled from deployment fallback.
            await user_state.write(owner, NS, key, "")
        else:
            try:
                parse_preference(value)
            except ValueError:
                await telegram.send_message(owner, "Use HH:MM-HH:MM with end after start, e.g. /settings work 09:00-18:00.")
                return
            await user_state.write(owner, NS, key, value)
    elif field == "calendar":
        if value.lower() == "reset":
            await user_state.delete(owner, NS, "default_calendar_id")
        else:
            target = await asyncio.to_thread(calendar.resolve_calendar, value)
            if not target or target.access_role not in {"owner", "writer"}:
                await telegram.send_message(owner, "Choose a unique writable calendar. Use /calendars or /settings to list options.")
                return
            await user_state.write(owner, NS, "default_calendar_id", target.calendar_id)
    elif field == "reminder":
        if value.lower() in {"off", "reset"}:
            await user_state.delete(owner, NS, "default_reminder_minutes")
        elif re.fullmatch(r"\d{1,5}", value) and 1 <= int(value) <= 10080:
            await user_state.write(owner, NS, "default_reminder_minutes", int(value))
        else:
            await telegram.send_message(owner, "Use /settings reminder 15 (1–10080 minutes), or /settings reminder off.")
            return
    else:
        await telegram.send_message(owner, "Unknown setting. Use /settings for available settings.")
        return
    await show_settings(owner, settings, telegram, calendar)


async def calendar_picker(owner, telegram, calendar):
    from uuid import uuid4
    choices = [c for c in await asyncio.to_thread(calendar.list_calendars) if c.access_role in {"owner", "writer"}][:90]
    token = uuid4().hex
    await user_state.write(owner, "settings_picker", token, [c.calendar_id for c in choices], ttl=300)
    keyboard = [[{"text": c.name[:96], "callback_data": f"ux:cal:{token}:{i}"}] for i,c in enumerate(choices)]
    keyboard.append([{"text":"Back", "callback_data":"ux:menu:settings"}])
    await telegram.send_message(owner, "Select your default calendar. This changes only future additions.", {"inline_keyboard":keyboard})


async def select_calendar(owner, token, index, telegram, calendar):
    choices = await user_state.consume(owner, "settings_picker", token)
    if not choices or not 0 <= index < len(choices):
        await telegram.send_message(owner, "That choice expired. Open /settings again.")
        return False
    target = next((c for c in await asyncio.to_thread(calendar.list_calendars)
                   if c.calendar_id == choices[index] and c.access_role in {"owner", "writer"}), None)
    if target is None:
        await telegram.send_message(owner, "That calendar is no longer writable. Open /settings again.")
        return False
    await user_state.write(owner, NS, "default_calendar_id", target.calendar_id)
    return True
