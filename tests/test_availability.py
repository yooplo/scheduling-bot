from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

import app.main as main
from app.calendar_client import CalendarClient
from app.models import CalendarEvent, CalendarInfo


SG = ZoneInfo("Asia/Singapore")
SETTINGS = SimpleNamespace(timezone=SG, user_timezone="Asia/Singapore")
FRIDAY = date(2030, 10, 18)


def busy(start, end, **kwargs):
    return CalendarEvent(
        event_id=start, title="Busy", start=datetime.fromisoformat(start),
        end=datetime.fromisoformat(end), **kwargs,
    )


@pytest.fixture(autouse=True)
def freeze_calendar_clock(monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2030, 10, 16, 10, tzinfo=SG).astimezone(tz)

    monkeypatch.setattr(main, "datetime", FrozenDateTime)


@pytest.mark.asyncio
async def test_friday_availability_requires_only_requested_gap_and_no_writes():
    calendar, parser, telegram = Mock(), Mock(), AsyncMock()
    calendar.list_events_for_day.return_value = [
        busy("2030-10-17T23:00:00+08:00", "2030-10-18T10:00:00+08:00"),
        busy("2030-10-18T10:30:00+08:00", "2030-10-19T03:00:00+08:00"),
    ]

    await main.handle_message(1, "when am I free Friday for 30 minutes?", SETTINGS, telegram, calendar, parser)

    calendar.list_events_for_day.assert_called_once_with(FRIDAY)
    assert len(calendar.mock_calls) == 1
    assert parser.mock_calls == []
    reply = telegram.send_message.await_args.args[1]
    assert "at least 30 minutes" in reply
    assert "10:00 AM–10:30 AM" in reply
    assert len(reply.splitlines()) == 2

    await main.handle_message(1, "when am I free Friday?", SETTINGS, telegram, calendar, parser)
    assert "No gaps of at least 60 minutes found." in telegram.send_message.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text,target", [
    ("when am I free today?", date(2030, 10, 16)),
    ("when am I free tmr for 1.5 hours?", date(2030, 10, 17)),
    ("when am I free on 18/10/2030?", FRIDAY),
    ("when am I free next Wednesday?", date(2030, 10, 23)),
])
async def test_date_routing_is_read_only(request_text, target):
    calendar, parser, telegram = Mock(), Mock(), AsyncMock()
    calendar.list_events_for_day.return_value = []
    await main.handle_message(1, request_text, SETTINGS, telegram, calendar, parser)
    calendar.list_events_for_day.assert_called_once_with(target)
    assert len(calendar.mock_calls) == 1
    assert parser.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text", [
    "when am I free Friday for 0 minutes?",
    "when am I free Friday for 25 hours?",
    "when am I free Friday for -30 minutes?",
    "when am I free Friday for 1 hour 30 minutes?",
    "when am I free Monday 18 October 2030?",
    "when am I free on 31/02/2030?",
    "when am I free today or tomorrow?",
])
async def test_invalid_duration_or_date_does_not_read_or_write(request_text):
    calendar, parser, telegram = Mock(), Mock(), AsyncMock()
    await main.handle_message(1, request_text, SETTINGS, telegram, calendar, parser)
    assert calendar.mock_calls == []
    assert parser.mock_calls == []
    telegram.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_week_lookup_uses_local_days_and_preserves_pending_draft(monkeypatch):
    calendar, parser, telegram = Mock(), Mock(), AsyncMock()
    calendar.list_events_for_days.return_value = []
    draft = main.PendingEventDraft("Dentist tomorrow", datetime(2030, 10, 16, 10, tzinfo=SG), float("inf"))
    monkeypatch.setattr(main, "pending_event_drafts", {1: draft})
    await main.handle_message(1, "find free time this week for 2 hours", SETTINGS, telegram, calendar, parser)
    calendar.list_events_for_days.assert_called_once_with(date(2030, 10, 16), 7)
    assert main.pending_event_drafts[1] is draft
    first, prompt = [call.args[1] for call in telegram.send_message.await_args_list]
    assert "at least 120 minutes" in first
    assert "Wed 16 Oct" in first and "Tue 22 Oct" in first
    assert "Your event draft is still open" in prompt


def test_all_day_and_overlapping_intervals_block_each_local_day():
    events = [
        busy("2030-10-17T00:00:00+08:00", "2030-10-19T00:00:00+08:00", all_day=True),
        busy("2030-10-18T23:00:00+08:00", "2030-10-19T01:00:00+08:00"),
        busy("2030-10-19T00:30:00+08:00", "2030-10-19T02:30:00+08:00"),
        busy("2030-10-19T02:30:00+08:00", "2030-10-19T03:00:00+08:00"),
    ]
    reply = main._format_free_slots(events, SETTINGS, 3, date(2030, 10, 17), 60)
    assert reply.splitlines()[1:] == ["• Sat 19 Oct: 3:00 AM–midnight"]


def test_a_block_ending_at_midnight_does_not_block_next_day():
    events = [busy("2030-10-17T23:00:00+08:00", "2030-10-18T00:00:00+08:00")]
    reply = main._format_free_slots(events, SETTINGS, 1, FRIDAY, 1440)
    assert reply.splitlines()[1:] == ["• Fri 18 Oct: 12:00 AM–midnight"]


def test_week_event_read_follows_pages_and_uses_local_midnight_bounds():
    client = CalendarClient.__new__(CalendarClient)
    client._timezone = "Asia/Singapore"
    client.list_calendars = Mock(return_value=[CalendarInfo(calendar_id="work", name="Work")])
    client._service = Mock()
    endpoint = client._service.events.return_value.list
    endpoint.return_value.execute.side_effect = [
        {"items": [], "nextPageToken": "second"},
        {"items": [{
            "id": "overnight", "summary": "Busy",
            "start": {"dateTime": "2030-10-17T23:00:00+08:00"},
            "end": {"dateTime": "2030-10-18T03:00:00+08:00"},
        }]},
    ]

    assert [event.event_id for event in client.list_events_for_days(FRIDAY, 7)] == ["overnight"]
    first, next_page = [call.kwargs for call in endpoint.call_args_list]
    assert first["timeMin"] == "2030-10-18T00:00:00+08:00"
    assert first["timeMax"] == "2030-10-25T00:00:00+08:00"
    assert "pageToken" not in first
    assert next_page == {**first, "pageToken": "second"}
