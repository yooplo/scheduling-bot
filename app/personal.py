"""Private task and agenda tools; opt-in bounded scheduled observations."""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import date, datetime, time, timedelta
from uuid import uuid4
from itertools import islice

from .smart_scheduling import candidate_slots, parse_preference
from .reliability import get_ledger, ledger_key

# Root supplies app.user_state, use deferred imports while independent work is developed.
def state():
    from . import user_state
    return user_state

PREF_NS = "personal_preferences"
TASK_NS = "personal_tasks"
OBS_NS = "personal_observations"
MAX_TASKS = 50
MAX_EVENTS = 200
_locks: dict[int, asyncio.Lock] = {}


def is_busy(event):
    return (getattr(event, "transparency", None) != "transparent" and
            getattr(event, "busy", True) is not False and
            not getattr(event, "is_standalone_reminder", False) and
            event.end is not None and event.end > event.start)


def overlap_pairs(events, now):
    busy = sorted((event for event in events if is_busy(event) and event.end > now), key=lambda e: e.start)
    if len(busy) > MAX_EVENTS:
        raise ValueError("Too many events to assess overlaps reliably")
    result = {}
    for index, a in enumerate(busy):
        for b in busy[index+1:]:
            if b.start >= a.end:
                break
            if a.calendar_id == b.calendar_id and a.event_id == b.event_id:
                continue
            identities = sorted([(a.calendar_id or "", a.event_id, a.start.isoformat(), a.end.isoformat()),
                                 (b.calendar_id or "", b.event_id, b.start.isoformat(), b.end.isoformat())])
            key = hashlib.sha256(repr(identities).encode()).hexdigest()
            result[key] = f"• {a.title[:100]} / {b.title[:100]} · {max(a.start,b.start):%a %d %b %H:%M}–{min(a.end,b.end):%a %d %b %H:%M}"
    # Cap stored metadata and avoid treating an incomplete read as accurate.
    if len(result) > 500:
        raise ValueError("Too many overlaps to assess reliably")
    return result


async def task_items(owner):
    tasks = await state().scan(owner, TASK_NS)
    return sorted(tasks.items(), key=lambda pair: (bool(pair[1]["done"]), pair[1]["due"] or "9999-99-99", {"high": 0, "normal": 1, "low": 2}[pair[1]["priority"]], pair[0]))


def _task_line(key, task):
    return f"{'✓' if task['done'] else '•'} {key}  {task['title']} [{task['priority']}, {task['minutes']}m]" + (f" · due {task['due']}" if task['due'] else "")


async def hours_for(owner, settings):
    try:
        from .preferences import effective_hours
    except ImportError:
        account = settings.account_for(owner) if callable(getattr(settings, "account_for", None)) else None
        preferred, work = (account.preferred_hours,account.work_hours) if account else (None,None)
    else:
        preferred,work = await effective_hours(owner,settings)
    return parse_preference(preferred),parse_preference(work)


async def suggested_slots(owner, calendar, settings, now, end, minutes):
    if end <= now:
        return []
    events = await asyncio.to_thread(calendar._list_events_between, now, end)
    preferred, work = await hours_for(owner, settings)
    return list(islice(candidate_slots(now, end, timedelta(minutes=minutes),
                                       [e for e in events if is_busy(e)], preferred, work), 3))


def _task_end(now,due,timezone):
    end = now+timedelta(days=7)
    if due and date.fromisoformat(due)<end.date():
        end = min(end,datetime.combine(date.fromisoformat(due)+timedelta(days=1),time.min,tzinfo=timezone))
    return end


def _slot_line(start, minutes):
    end = start + timedelta(minutes=minutes)
    return f"• {start:%a %d %b %H:%M}–{end:%H:%M}" if start.date() == end.date() else f"• {start:%a %d %b %H:%M}–{end:%a %d %b %H:%M}"


async def week_text(owner, settings, calendar, now=None):
    now = now or datetime.now(settings.timezone)
    end = datetime.combine(now.date() + timedelta(days=7), time.min, tzinfo=settings.timezone)
    sections = [f"📅 Seven-day overview · {now:%d %b}–{end - timedelta(days=1):%d %b}"]
    try:
        events = await asyncio.to_thread(calendar._list_events_between, now, end)
        lines = [f"• {e.start:%a %d %b} {'all day' if e.all_day else e.start.strftime('%H:%M')} · {e.title[:100]}" for e in sorted(events, key=lambda e: e.start)[:8]]
        if len(events) > 8:
            lines.append(f"… {len(events)-8} more events; use schedule for details.")
        sections.append("Calendar\n" + ("\n".join(lines) or "No upcoming events."))
        preferred, work = await hours_for(owner, settings)
        slots = list(islice(candidate_slots(now, end, timedelta(hours=1), [e for e in events if is_busy(e)], preferred, work), 3))
        sections.append("Possible one-hour free windows\n" + ("\n".join(_slot_line(s, 60) for s in slots) or "None found."))
    except Exception:
        sections.append("Calendar or availability unavailable; could not verify free time.")
    try:
        tasks = [(k,t) for k,t in await task_items(owner) if not t["done"] and t["due"] and t["due"] <= (end.date()-timedelta(days=1)).isoformat()]
        sections.append("Deadlines (including overdue)\n" + ("\n".join(_task_line(k,t) for k,t in tasks[:5]) or "No task deadlines in this period."))
        if len(tasks) > 5:
            sections.append(f"… {len(tasks)-5} more; /tasks to see them.")
    except Exception:
        sections.append("Task deadlines unavailable.")
    return "\n\n".join(sections)


def command(text):
    match = re.match(r"^/(week|weekly|alerts|tasks|task)(?:@\w+)?(?:\s+(.*))?$", text.strip(), re.I|re.S)
    return (match[1].lower(), (match[2] or "").strip()) if match else None


async def handle(owner, text, settings, telegram, calendar):
    requested = command(text)
    if not requested:
        return False
    kind, args = requested
    now = datetime.now(settings.timezone)
    async with _locks.setdefault(owner, asyncio.Lock()):
        if kind == "week":
            await telegram.send_message(owner, await week_text(owner, settings, calendar, now))
        elif kind in {"alerts", "weekly"}:
            if args.lower() not in {"on", "off"}:
                enabled = await state().read(owner, PREF_NS, kind)
                await telegram.send_message(owner, f"{kind.title()}: {'on' if enabled else 'off'}. Use /{kind} on or /{kind} off.")
            elif args.lower() == "off":
                await state().write(owner, PREF_NS, kind, False)
                await telegram.send_message(owner, f"{kind.title()} turned off.")
            else:
                if kind == "alerts" and not await state().read(owner, PREF_NS, kind):
                    # Establish baseline before opting in, never claim the calendar was checked if it wasn't.
                    events = await asyncio.to_thread(calendar._list_events_between, now, now+timedelta(days=7))
                    await state().write(owner, OBS_NS, "overlaps", list(overlap_pairs(events, now)))
                await state().write(owner, PREF_NS, kind, True)
                await telegram.send_message(owner, "Clash alerts are on for newly detected overlaps in the next 7 days." if kind == "alerts" else "Weekly agenda is on for Monday mornings (local time).")
        elif kind == "tasks":
            tasks = await task_items(owner)
            if not tasks:
                await telegram.send_message(owner, "No tasks yet. Add one with /task add Revise chapter | 2027-01-15 | high | 90")
            else:
                for offset in range(0, len(tasks), 10):
                    await telegram.send_message(owner, "📝 Tasks\n" + "\n".join(_task_line(k,t) for k,t in tasks[offset:offset+10]))
        elif args.startswith("add "):
            parts = [part.strip() for part in args[4:].split("|")]
            try:
                if len(parts) != 4:
                    raise ValueError
                title, due, priority, estimate = parts
                priority = priority.lower()
                if not 1 <= len(title) <= 160 or "\n" in title or priority not in {"high", "normal", "low"} or not 5 <= int(estimate) <= 480:
                    raise ValueError
                if due != "-" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}",due):
                    raise ValueError
                due = None if due == "-" else date.fromisoformat(due).isoformat()
            except (TypeError, ValueError):
                await telegram.send_message(owner, "Use /task add Title | YYYY-MM-DD (or -) | high/normal/low | minutes (5–480).")
                return True
            if len(await task_items(owner)) >= MAX_TASKS:
                await telegram.send_message(owner, "Task limit reached (50). Remove a finished task first.")
                return True
            key = uuid4().hex[:12]
            task = {"title": title, "due": due, "priority": priority, "minutes": int(estimate), "done": False}
            await state().write(owner, TASK_NS, key, task)
            message = "Task added:\n" + _task_line(key, task) + f"\nFind time again: /task suggest {key}"
            if not state().enabled():
                message += "\nTemporary storage only: tasks may be lost on restart."
            try:
                slots = await suggested_slots(owner,calendar,settings,now,_task_end(now,due,settings.timezone),task["minutes"])
                if slots:
                    message += "\nPossible time to complete it:\n" + "\n".join(_slot_line(slot,task["minutes"]) for slot in slots)
                else:
                    message += "\nNo fitting time found before the deadline."
            except Exception:
                message += "\nTask saved, but calendar suggestions unavailable right now."
            await telegram.send_message(owner,message)
        else:
            match = re.fullmatch(r"(done|suggest|remove|confirm\s+remove)\s+([a-f0-9]{12})", args, re.I)
            if not match:
                await telegram.send_message(owner, "Use /tasks, /task add Title | YYYY-MM-DD | high | 90, /task done ID, /task suggest ID, or /task remove ID.")
                return True
            action,key = match[1].lower(),match[2].lower()
            task = await state().read(owner,TASK_NS,key)
            if task is None:
                await telegram.send_message(owner,"Task not found. Use /tasks for task IDs.")
                return True
            if action == "done":
                task["done"] = True
                await state().write(owner,TASK_NS,key,task)
                await telegram.send_message(owner,"Task completed: " + task["title"])
            elif action == "remove":
                await state().write(owner, OBS_NS, "remove:"+key, True, ttl=300)
                await telegram.send_message(owner, f"Remove {task['title']}? Confirm within 5 minutes: /task confirm remove {key}")
            elif action.startswith("confirm"):
                if not await state().consume(owner,OBS_NS,"remove:"+key):
                    await telegram.send_message(owner,"Removal expired. Use /task remove again.")
                    return True
                await state().delete(owner,TASK_NS,key)
                await telegram.send_message(owner,"Task removed.")
            elif task["done"]:
                await telegram.send_message(owner,"That task is already completed.")
            else:
                end = _task_end(now,task["due"],settings.timezone)
                slots = await suggested_slots(owner, calendar, settings, now, end, task["minutes"])
                await telegram.send_message(owner, f"Possible time for {task['title']} ({task['minutes']} min):\n" + ("\n".join(_slot_line(s,task["minutes"]) for s in slots) if slots else "No fitting slot before the deadline. Try a shorter task or different deadline.") + "\nNo event created.")
    return True


async def _once(owner, kind, period, ttl):
    ledger = await asyncio.to_thread(get_ledger)
    if ledger:
        return await asyncio.to_thread(ledger.call, "claim", ledger_key("personal", kind, owner, period), str(owner), "personal", "", ttl)
    key = kind+":"+period
    if await state().read(owner, OBS_NS, key):
        return False
    await state().write(owner, OBS_NS, key, True, ttl=ttl)
    return True


async def scheduled(owner, settings, telegram, calendar, now=None):
    now = now or datetime.now(settings.timezone)
    # Only check in the first two minutes of a quarter-hour, protecting free-tier
    # quota/latency even if the existing reminder endpoint runs every minute.
    if now.minute % 15 > 1:
        return
    async with _locks.setdefault(owner, asyncio.Lock()):
        preferences = await state().scan(owner,PREF_NS)
        if preferences.get("alerts"):
            period = f"{now:%Y%m%d%H}:{now.minute//15}"
            if await _once(owner, "clash-scan", period, 3600):
                events = await asyncio.to_thread(calendar._list_events_between, now, now+timedelta(days=7))
                pairs = overlap_pairs(events, now)
                previous = await state().read(owner, OBS_NS,"overlaps")
                await state().write(owner, OBS_NS,"overlaps", list(pairs))
                if previous is not None:
                    new = [message for key,message in pairs.items() if key not in set(previous)]
                    if new:
                        await telegram.send_message(owner,"⚠️ New calendar clashes:\n"+"\n".join(new[:5])+(f"\n… and {len(new)-5} more." if len(new)>5 else "")+"\nNothing was changed.")
        if now.weekday() == 0 and 8 <= now.hour < 12 and preferences.get("weekly"):
            period = now.date().isoformat()
            if await _once(owner,"weekly",period,8*86400):
                await telegram.send_message(owner,await week_text(owner,settings,calendar,now))
