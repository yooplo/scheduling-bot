from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo
import asyncio

import pytest

import app.main as main
from app.batch_scheduling import BatchEventSuggestion, validate_events
from app.models import CalendarEvent, CalendarInfo, ParsedEvent
from app.smart_scheduling import candidate_slots, occurrence_intervals, parse_preference

TZ = ZoneInfo("Asia/Singapore")
START = datetime(2031, 1, 6, 18, tzinfo=TZ)


def event(title="Gym", start=START, rule=None):
    return ParsedEvent(title=title, start=start, end=start+timedelta(hours=1), confidence="high", recurrence=rule)


def busy(start, **kwargs):
    return CalendarEvent(event_id="busy", title="Busy", start=start, end=start+timedelta(hours=1), **kwargs)


def test_bounded_occurrences_respect_count_and_frequency():
    e = event(rule="RRULE:FREQ=WEEKLY;COUNT=3")
    intervals = occurrence_intervals(e)
    assert [start for start, _ in intervals] == [START, START+timedelta(days=7), START+timedelta(days=14)]
    assert len(occurrence_intervals(event(rule="RRULE:FREQ=DAILY"))) == 56
    with pytest.raises(ValueError):
        occurrence_intervals(event(rule="RRULE:FREQ=MINUTELY"))


def test_preferred_work_hours_and_busy_times():
    start = START.replace(hour=8)
    result = list(candidate_slots(start, START+timedelta(days=1), timedelta(hours=2), [busy(START)],
        parse_preference("13:00-22:00"), parse_preference("09:00-18:00")))
    assert result[0] == START+timedelta(hours=1)
    assert all(ts.hour >= 13 or ts.weekday() >= 5 for ts in result)


@pytest.mark.asyncio
async def test_future_recurring_conflict_prevents_write_and_offers_confirmation(monkeypatch):
    monkeypatch.setattr(main, "pending_event_conflicts", {})
    calendar, telegram = Mock(), AsyncMock()
    calendar._list_events_between.return_value = [busy(START+timedelta(days=14))]
    e = event(rule="RRULE:FREQ=WEEKLY")
    await main._check_and_create_event(123, e, "Gym every Monday", START, telegram, calendar)
    assert 123 in main.pending_event_conflicts
    calendar.create_event.assert_not_called()
    assert calendar._list_events_between.call_args.args[1] > START+timedelta(days=14)


@pytest.mark.asyncio
async def test_series_checks_ignore_own_instances_but_not_other_events():
    cal = Mock()
    existing = busy(START, recurring_event_id="master", calendar_id="a")
    own = busy(START+timedelta(days=7), recurring_event_id="master", calendar_id="a")
    other = busy(START+timedelta(days=14), recurring_event_id="other", calendar_id="a").model_copy(update={"event_id": "other-instance"})
    cal.series_recurrence.return_value = "RRULE:FREQ=WEEKLY"
    cal._list_events_between.return_value = [own, other]
    assert await main._check_proposed_intervals(cal, event(), existing, True) == [other]


@pytest.fixture
def batch_flow(monkeypatch):
    for name in ("pending_batches", "batch_requests", "pending_event_drafts", "pending_actions",
                 "pending_event_conflicts", "pending_media", "processed_message_updates"):
        monkeypatch.setattr(main, name, {})
    settings = SimpleNamespace(timezone=TZ, user_timezone="Asia/Singapore", telegram_webhook_secret="secret")
    calendar, parser, telegram = Mock(), Mock(), AsyncMock()
    calendar.resolve_calendar.return_value = CalendarInfo(calendar_id="work", name="Work", access_role="writer")
    calendar._list_events_between.return_value = []
    calendar.create_event.side_effect = lambda event, target: SimpleNamespace(title=event.title)
    parser.suggest_batch.return_value = BatchEventSuggestion.model_validate({"events": [
        event().model_dump(), event("Dentist", START+timedelta(days=1)).model_dump()]})
    monkeypatch.setattr(main, "dependencies", lambda:(settings, telegram, {123:calendar}, parser, None))
    return settings, telegram, calendar, parser


@pytest.mark.asyncio
async def test_batch_confirmation_single_use(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    await main.handle_message(123, "/batch dated timetable", settings, telegram, calendar, parser)
    calendar.create_event.assert_not_called()
    data = telegram.send_message.call_args.args[2]["inline_keyboard"][0][0]["callback_data"]
    await asyncio.gather(*(main.handle_batch_callback(123, "cb", data, telegram, calendar) for _ in range(2)))
    assert calendar.create_event.call_count == 2


@pytest.mark.asyncio
async def test_batch_preflight_conflict_stops_every_write(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    await main.handle_message(123, "/batch dated timetable", settings, telegram, calendar, parser)
    data = telegram.send_message.call_args.args[2]["inline_keyboard"][0][0]["callback_data"]
    calendar._list_events_between.side_effect = [[], [busy(START+timedelta(days=1))]]
    await main.handle_batch_callback(123, "cb", data, telegram, calendar)
    calendar.create_event.assert_not_called()


@pytest.mark.asyncio
async def test_batch_cancel_and_wrong_chat_cannot_write(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    await main.handle_message(123, "/batch dated timetable", settings, telegram, calendar, parser)
    data = telegram.send_message.call_args.args[2]["inline_keyboard"][0][0]["callback_data"]
    request = AsyncMock()
    request.json.return_value = {"callback_query":{"id":"cb","data":data,
        "from":{"id":123},"message":{"chat":{"id":555,"type":"group"}}}}
    await main.webhook(request, "secret")
    calendar.create_event.assert_not_called()
    await main.handle_message(123, "/cancel", settings, telegram, calendar, parser)
    await main.handle_batch_callback(123, "cb", data, telegram, calendar)
    calendar.create_event.assert_not_called()


@pytest.mark.asyncio
async def test_batch_partial_failure_reports_confirmed_not_unknown(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    await main.handle_message(123, "/batch dated timetable", settings, telegram, calendar, parser)
    data = telegram.send_message.call_args.args[2]["inline_keyboard"][0][0]["callback_data"]
    calendar.create_event.side_effect = [SimpleNamespace(title="Gym"), RuntimeError("uncertain")]
    await main.handle_batch_callback(123, "cb", data, telegram, calendar)
    msg = telegram.send_message.call_args.args[1]
    assert "Gym" in msg and "Dentist" in msg and "uncertain" in msg


@pytest.mark.asyncio
async def test_photo_explicit_batch_preview(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    settings.groq_vision_model = "vision"
    telegram.download_file.return_value = b"photo"
    await main.handle_media_message(123, {"caption":"batch", "photo":[{"file_id":"img"}]},
                                    settings, telegram, calendar, parser)
    assert parser.suggest_batch.call_args.args[3] == b"photo"
    assert 123 in main.pending_batches
    calendar.create_event.assert_not_called()


def test_batch_duplicate_and_missing_dates_rejected():
    result = BatchEventSuggestion.model_validate({"events":[event().model_dump(),event().model_dump()]})
    with pytest.raises(ValueError):
        validate_events(result, START-timedelta(days=1), TZ)
    result = BatchEventSuggestion.model_validate({"events":[dict(event().model_dump(),start=None)]})
    with pytest.raises(ValueError):
        validate_events(result, START-timedelta(days=1), TZ)


@pytest.mark.asyncio
async def test_read_only_standalone_suggestions_require_duration(batch_flow):
    settings, telegram, calendar, parser = batch_flow
    await main.handle_message(123, "/suggest", settings, telegram, calendar, parser)
    assert "duration" in telegram.send_message.call_args.args[1]
    calendar._list_events_between.assert_not_called()
    await main.handle_message(123, "/suggest 90 minutes tomorrow", settings, telegram, calendar, parser)
    assert "90 min" in telegram.send_message.call_args.args[1]
    assert "no preferred/work hours configured" in telegram.send_message.call_args.args[1]
    calendar.create_event.assert_not_called()
