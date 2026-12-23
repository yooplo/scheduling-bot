import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest

import app.main as main
from app.calendar_client import CalendarClient, _to_event
from app.cron_client import CronJobClient
from app.models import CalendarEvent, CalendarInfo, ParsedEdit, ParsedEvent, ReminderSpec, ScheduledReminder
from app.reliability import SQLiteLedger, ledger_key
from app.reminder_recovery import RecoveryCandidate

SG = ZoneInfo("Asia/Singapore")
NOW = datetime(2031, 1, 6, 12, tzinfo=SG)


def free_range(start, end, *, transparency="transparent", **kw):
    return CalendarEvent(event_id=f"{start}-{end}", title="Registration deadline", start=start, end=end,
                         transparency=transparency, **kw)


def event_at(start, recurrence=None):
    return ParsedEvent(title="Drills", start=start, end=start + timedelta(hours=1),
                       confidence="high", recurrence=recurrence)


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr("app.cron_client.datetime", Clock)
    monkeypatch.setattr("app.calendar_client.datetime", Clock)
    return Clock


def test_google_free_is_preserved_in_listing_and_reminder_metadata():
    reminder = ReminderSpec(minutes_before=15, message="register")
    raw = {"id": "registration", "summary": "Registration", "start": {"date": "2031-01-07"},
           "end": {"date": "2031-01-10"}, "transparency": "transparent",
           "extendedProperties": {"private": {"telegram_reminders": json.dumps([reminder.model_dump()])}}}
    event = _to_event(raw, "Asia/Singapore", "nus", "School")
    assert event.all_day and not event.blocks_time
    assert event.reminders == [reminder]
    assert "Free (does not block time)" in main._format_event_listing(event, bullet=True)
    for value in [None, "opaque", "unknown"]:
        assert _to_event({**raw, "transparency": value}, "Asia/Singapore").blocks_time


@pytest.mark.asyncio
async def test_availability_and_shared_group_ignore_free_multiday_keep_busy_overnight(clock):
    settings = SimpleNamespace(timezone=SG, user_timezone="Asia/Singapore", telegram_group_id=-100)
    telegram, calendar, partner, parser = AsyncMock(), Mock(), Mock(), Mock()
    tomorrow = NOW.replace(hour=0) + timedelta(days=1)
    registration = free_range(tomorrow-timedelta(days=1), tomorrow+timedelta(days=2), all_day=True)
    busy = free_range(tomorrow-timedelta(hours=2), tomorrow+timedelta(hours=3), transparency="opaque")
    calendar.list_events_for_day.return_value = [registration, busy]
    await main.handle_message(123, "when am I free tomorrow for 1 hour?", settings, telegram, calendar, parser)
    assert "3:00 AM–midnight" in telegram.send_message.await_args.args[1]
    calendar.list_events_for_days.return_value = [registration]
    partner.list_events_for_days.return_value = [busy]
    await main.handle_group_schedule(-100, 123, "when are we both free for two hours tomorrow?",
                                     settings, telegram, {123: calendar, 456: partner})
    reply = telegram.send_message.await_args.args[1]
    assert "Both calendars" in reply and "3:00 AM–midnight" in reply
    assert registration.title not in reply


@pytest.mark.asyncio
async def test_suggestions_and_recurring_create_ignore_free(clock, monkeypatch):
    monkeypatch.setattr(main, "pending_event_conflicts", {})
    settings = SimpleNamespace(timezone=SG, user_timezone="Asia/Singapore")
    telegram, calendar, parser = AsyncMock(), Mock(), Mock()
    tomorrow = NOW.replace(hour=0) + timedelta(days=1)
    registration = free_range(tomorrow, tomorrow+timedelta(days=30), all_day=True)
    calendar._list_events_between.return_value = [registration]
    await main.handle_message(123, "/suggest 60 minutes tomorrow", settings, telegram, calendar, parser)
    assert "12:00 AM–1:00 AM" in telegram.send_message.await_args.args[1]
    calendar.resolve_calendar.return_value = CalendarInfo(calendar_id="me", name="Me", access_role="owner")
    event = event_at(tomorrow+timedelta(hours=15), "RRULE:FREQ=WEEKLY")
    calendar.create_event.return_value = CalendarEvent(event_id="new", title=event.title, start=event.start, end=event.end)
    await main._check_and_create_event(123, event, "Drills every Tuesday", NOW, telegram, calendar)
    calendar.create_event.assert_called_once()
    assert 123 not in main.pending_event_conflicts


@pytest.mark.asyncio
async def test_busy_conflicts_and_batch_keep_real_busy_but_free_edit_does_not_conflict(clock):
    from app.batch_scheduling import preflight_batch

    start = NOW+timedelta(days=1)
    free = free_range(start, start+timedelta(hours=1), calendar_id="school")
    busy = free_range(start, start+timedelta(hours=1), transparency="opaque", calendar_id="work")
    calendar = Mock()
    calendar.resolve_calendar.return_value = CalendarInfo(calendar_id="me", name="Me", access_role="owner")
    calendar._list_events_between.return_value = [free, busy]
    proposed = event_at(start)
    assert await main._check_proposed_intervals(calendar, proposed) == [busy]
    assert await main._check_proposed_intervals(calendar, proposed, free) == []
    with pytest.raises(ValueError, match="overlaps"):
        preflight_batch(calendar, [proposed])
    calendar._list_events_between.return_value = [free]
    assert preflight_batch(calendar, [proposed]) == [calendar.resolve_calendar.return_value]


@pytest.fixture
def recovery(clock, monkeypatch, tmp_path):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    for name in ["last_reminder_scan", "delivered_standalone_reminders", "reminder_delivery_history"]:
        monkeypatch.setattr(main, name, {})
    monkeypatch.setattr(main, "standalone_deliveries_in_flight", set())
    monkeypatch.setattr(main, "last_independent_sweep_bucket", None)
    telegram, calendar = AsyncMock(), Mock()
    calendar.due_reminders.return_value = []
    cron = CronJobClient("key", "https://bot.example.test", "secret", "Asia/Singapore")
    jobs = {}
    requests = []
    settings = SimpleNamespace(scheduler_secret="secret", timezone=SG)
    monkeypatch.setattr(main, "dependencies", lambda: (settings, telegram, {123: calendar}, None, cron))

    def add_job(job_id, due, owner=123, *, enabled=True, recurrence=None, message="bring ID"):
        job = cron._job_payload(owner, message, due, recurrence=recurrence)
        job.update(jobId=job_id, enabled=enabled)
        job["extendedData"]["body"] = json.dumps({
            "job_id": job_id, "telegram_user_id": owner, "message": message, "due_at": due.isoformat(),
            **({"recurrence": recurrence} if recurrence else {})})
        jobs[job_id] = job
        return job

    def provider(request):
        path = request.url.path
        requests.append((request.method, path))
        if path == "/jobs":
            return httpx.Response(200, json={"jobs": list(jobs.values())})
        job_id = int(path.rsplit("/", 1)[-1])
        if job_id not in jobs:
            return httpx.Response(404)
        if request.method == "DELETE":
            jobs.pop(job_id)
            return httpx.Response(200)
        return httpx.Response(200, json={"jobDetails": jobs[job_id]})

    # Isolate only the cron client's HTTP transport, without replacing the
    # actual ASGI client used below.
    original = httpx.AsyncClient
    monkeypatch.setattr("app.cron_client.httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: original(transport=httpx.MockTransport(provider), **kwargs)))
    store = SQLiteLedger(str(tmp_path / "ledger.db"))

    async def run(auth="Bearer secret"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await client.post("/scheduled/reminders", headers={"Authorization": auth})

    return SimpleNamespace(telegram=telegram, calendar=calendar, cron=cron, clock=clock, jobs=jobs,
                           requests=requests, add_job=add_job, run=run, store=store)


@pytest.mark.asyncio
async def test_bounded_catchup_uses_full_message_current_job_and_persistent_claim(recovery):
    r = recovery
    message = "Bring the detailed registration documentation. " * 7
    due = NOW-timedelta(hours=1)
    job = r.add_job(42, due, message=message)
    assert len(job["title"]) == 128
    assert (await r.run("Bearer wrong")).status_code == 401
    assert not r.requests
    assert (await r.run()).status_code == 204
    sent = r.telegram.send_message.await_args.args
    assert sent[0] == 123 and "Delayed reminder" in sent[1] and message.strip() in sent[1]
    r.telegram.send_message.assert_awaited_once()
    assert 42 not in r.jobs
    key = main._standalone_occurrence_key(123, 42, due)
    assert r.store.call("get", key) == "delivered_late"
    # Even after restart, the bucket claim suppresses repeated provider scans.
    main.last_independent_sweep_bucket = None
    main.delivered_standalone_reminders.clear()
    main.reminder_delivery_history.clear()
    await r.run()
    assert r.requests == [("GET", "/jobs"), ("GET", "/jobs/42"), ("DELETE", "/jobs/42")]
    # Simulate provider retaining a confirmed job after a missed cleanup result.
    r.jobs[42] = job
    r.clock.current += timedelta(hours=2)
    await r.run()
    r.telegram.send_message.assert_awaited_once()
    assert 42 not in r.jobs


@pytest.mark.asyncio
async def test_catchup_excludes_wrong_owner_disabled_future_old_and_rescheduled_jobs(recovery):
    r = recovery
    valid_due = NOW-timedelta(minutes=20)
    r.add_job(10, valid_due, owner=456)
    r.add_job(11, valid_due, enabled=False)
    r.add_job(12, NOW+timedelta(minutes=30))
    r.add_job(13, NOW-timedelta(days=2))
    pending = r.add_job(14, valid_due)
    body = json.loads(pending["extendedData"]["body"])
    body["due_at"] = (NOW+timedelta(hours=1)).isoformat()  # rescheduled between summary/details
    pending["extendedData"]["body"] = json.dumps(body)
    wrong_header = r.add_job(15, valid_due)
    wrong_header["extendedData"]["headers"]["Authorization"] = "Bearer different"
    await r.run()
    r.telegram.send_message.assert_not_awaited()
    assert r.requests == [("GET", "/jobs"), ("GET", "/jobs/14"), ("GET", "/jobs/15")]


@pytest.mark.asyncio
async def test_catchup_weekly_preserves_series_and_next_occurrence(recovery):
    r = recovery
    due = NOW-timedelta(hours=1, weeks=1)
    r.add_job(42, due, recurrence="weekly")
    await r.run()
    r.telegram.send_message.assert_awaited_once()
    assert 42 in r.jobs and not any(method == "DELETE" for method, _ in r.requests)
    main.delivered_standalone_reminders.clear()
    main.reminder_delivery_history.clear()
    r.clock.current += timedelta(weeks=1)
    await r.run()
    assert r.telegram.send_message.await_count == 2
    assert 42 in r.jobs
    # Both occurrences use the same job but separate durable keys.
    first = main._standalone_occurrence_key(123, 42, due+timedelta(weeks=1))
    second = main._standalone_occurrence_key(123, 42, due+timedelta(weeks=2))
    assert r.store.call("get", first) == r.store.call("get", second) == "delivered_late"


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [True, False])
async def test_catchup_retry_only_after_definite_rejection(recovery, rejected):
    r = recovery
    due = NOW-timedelta(minutes=30)
    r.add_job(42, due)
    exc = httpx.HTTPStatusError("rate limit", request=httpx.Request("POST", "https://example.test"),
                               response=httpx.Response(429)) if rejected else RuntimeError("uncertain delivery")
    r.telegram.send_message.side_effect = [exc, None]
    assert (await r.run()).status_code == 204
    key = main._standalone_occurrence_key(123, 42, due)
    assert r.store.call("get", key) == ("retry" if rejected else "uncertain")
    r.clock.current += timedelta(hours=2)
    await r.run()
    assert r.telegram.send_message.await_count == (2 if rejected else 1)
    assert (42 not in r.jobs) == rejected
    assert r.store.call("get", key) == ("delivered_late" if rejected else "uncertain")


@pytest.mark.asyncio
async def test_catchup_provider_budget_and_direct_callback_window(recovery):
    r = recovery
    for job_id in range(1, 6):
        r.add_job(job_id, NOW-timedelta(hours=job_id))
    payload = json.loads(r.jobs[1]["extendedData"]["body"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        assert (await client.post("/scheduled/standalone-reminder", json=payload,
                                  headers={"Authorization": "Bearer secret"})).status_code == 204
    assert not r.requests
    r.telegram.send_message.assert_not_awaited()
    await asyncio.gather(r.run(), r.run())
    assert r.telegram.send_message.await_count == 3
    assert set(r.jobs) == {1, 2}
    assert sum(method == "GET" and path == "/jobs" for method, path in r.requests) == 1


@pytest.mark.asyncio
async def test_calendar_delay_recovery_skips_ended_or_stale_and_keeps_event_delivery_ledger(recovery):
    r = recovery
    def reminder(event_id, due, **kwargs):
        return ScheduledReminder(event_id=event_id, calendar_id="school", due_at=due,
            reminder=ReminderSpec(message=event_id), **kwargs)
    valid = reminder("register", NOW-timedelta(hours=2), event_end=NOW+timedelta(days=1))
    expired = reminder("expired", NOW-timedelta(days=2))
    ended = reminder("ended", NOW-timedelta(hours=1), event_end=NOW-timedelta(minutes=10))
    stale = reminder("rescheduled", NOW-timedelta(hours=1), event_end=NOW+timedelta(hours=1))
    r.calendar.due_reminders.return_value = [expired, ended, stale, valid]
    r.calendar.current_reminder_matches.side_effect = lambda item: item.event_id == valid.event_id
    await r.run()
    assert r.telegram.send_message.await_count == 1
    assert "Delayed reminder" in r.telegram.send_message.await_args.args[1]
    assert "register" in r.telegram.send_message.await_args.args[1]
    r.calendar.mark_reminder_sent.assert_called_once_with("register", valid.reminder.reminder_id, "school")
    main.last_independent_sweep_bucket = None
    await r.run()
    r.telegram.send_message.assert_awaited_once()


def test_current_event_reminder_must_still_match_due_and_identity(clock):
    client = CalendarClient.__new__(CalendarClient)
    client._service = Mock()
    client._timezone = "Asia/Singapore"
    reminder = ReminderSpec(minutes_before=60, message="register")
    start = NOW+timedelta(minutes=20)
    item = {"id": "e", "summary": "Deadline", "transparency": "transparent",
            "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start+timedelta(days=1)).isoformat()},
            "extendedProperties": {"private": {"telegram_reminders": json.dumps([reminder.model_dump()])}}}
    get = client._service.events.return_value.get.return_value.execute
    get.return_value = item
    scheduled = ScheduledReminder(event_id="e", calendar_id="nus", reminder=reminder, due_at=start-timedelta(hours=1))
    assert client.current_reminder_matches(scheduled)
    get.return_value = {**item, "start": {"dateTime": (start+timedelta(hours=1)).isoformat()}}
    assert not client.current_reminder_matches(scheduled)
    get.return_value = {**item, "status": "cancelled"}
    assert not client.current_reminder_matches(scheduled)
