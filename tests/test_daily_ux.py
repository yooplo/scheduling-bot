from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, ANY
from zoneinfo import ZoneInfo

import pytest
import app.main as main
from app import daily_ux
from app.cron_client import CronJobClient
from app.models import CalendarEvent

TZ = ZoneInfo("Asia/Singapore")
settings = SimpleNamespace(timezone=TZ, telegram_group_id=-100, telegram_webhook_secret="secret")

@pytest.fixture(autouse=True)
def clear():
    daily_ux.dashboard_actions.clear()
    daily_ux.reminder_actions.clear()
    yield
    daily_ux.dashboard_actions.clear()
    daily_ux.reminder_actions.clear()


@pytest.mark.asyncio
async def test_today_and_navigation_is_private_read_only():
    telegram, cron, cal = AsyncMock(), AsyncMock(), Mock()
    cal.list_events_for_day.return_value = []
    cal.list_reminders.return_value = []
    cron.list_reminders.return_value = []
    await main.handle_message(123, "/today", settings, telegram, cal, Mock(), cron)
    chat, message, markup = telegram.send_message.call_args.args
    assert chat == 123 and "Free time" in message and "No events" in message
    token = markup["inline_keyboard"][0][1]["callback_data"]
    today = datetime.now(TZ).date()
    assert daily_ux.dashboard_day(999, token) is None
    assert daily_ux.dashboard_day(123, token) == today + timedelta(days=1)
    assert daily_ux.dashboard_day(123, token) is None
    cal.create_event.assert_not_called()
    cron.create_reminder.assert_not_awaited()


@pytest.mark.asyncio
async def test_snooze_is_single_use_authorized_and_done_does_not_create():
    telegram, cron = AsyncMock(), AsyncMock()
    markup = daily_ux.reminder_buttons(123, "check roster")
    token = markup["inline_keyboard"][0][1]["callback_data"]
    await daily_ux.reminder_callback(999,"c",token,telegram,settings,cron)
    cron.create_reminder.assert_not_awaited()
    await daily_ux.reminder_callback(123,"c",token,telegram,settings,cron)
    await daily_ux.reminder_callback(123,"c",token,telegram,settings,cron)
    cron.create_reminder.assert_awaited_once_with(123, "check roster", ANY)
    due = cron.create_reminder.call_args.args[-1]
    assert timedelta(minutes=14) <= due - datetime.now(TZ) <= timedelta(minutes=16)
    token = daily_ux.reminder_buttons(123,"another")["inline_keyboard"][1][0]["callback_data"]
    await daily_ux.reminder_callback(123,"d",token,telegram,settings,cron)
    assert cron.create_reminder.await_count == 1


@pytest.mark.asyncio
async def test_snooze_failure_is_not_success_and_repeated_tap_no_mutation():
    telegram, cron = AsyncMock(), AsyncMock()
    cron.create_reminder.side_effect = RuntimeError("network error")
    token = daily_ux.reminder_buttons(123,"another")["inline_keyboard"][0][0]["callback_data"]
    await daily_ux.reminder_callback(123,"c",token,telegram,settings,cron)
    assert "unconfirmed" in telegram.answer_callback_query.call_args.args[1]
    await daily_ux.reminder_callback(123,"c",token,telegram,settings,cron)
    cron.create_reminder.assert_awaited_once()


@pytest.mark.asyncio
async def test_shared_schedule_only_free_intervals_and_fail_closed():
    telegram = AsyncMock()
    cal1, cal2 = Mock(), Mock()
    today = datetime.now(TZ).replace(hour=10,minute=0,second=0,microsecond=0)
    cal1.list_events_for_days.return_value = [CalendarEvent(event_id="a",title="private event A",start=today,end=today+timedelta(hours=1))]
    cal2.list_events_for_days.return_value = [CalendarEvent(event_id="b",title="private event B",start=today+timedelta(hours=1),end=today+timedelta(hours=1,minutes=30))]
    calendars = {123:cal1,456:cal2}
    await main.handle_group_schedule(-100,123,"when are we both free for two hours today?",settings,telegram,calendars)
    message = telegram.send_message.call_args.args[1]
    assert "120 minutes" in message and "private event" not in message and "11:30 AM" in message
    cal2.list_events_for_days.side_effect=RuntimeError("unavailable")
    await main.handle_group_schedule(-100,123,"when are we both free for two hours today?",settings,telegram,calendars)
    assert "unavailable" in telegram.send_message.call_args.args[1]
    cal1.reset_mock(); cal2.reset_mock()
    await main.handle_group_schedule(-999,123,"when are we both free?",settings,telegram,calendars)
    cal1.list_events_for_days.assert_not_called()


@pytest.mark.asyncio
async def test_weekly_command_uses_scheduler_only():
    telegram, cron, cal = AsyncMock(), AsyncMock(), Mock()
    await main.handle_message(123,"remind me every Sunday at 8pm to check the roster",settings,telegram,cal,Mock(),cron)
    cron.create_reminder.assert_awaited_once_with(123,"check the roster",ANY,recurrence="weekly")
    due = cron.create_reminder.call_args.args[2]
    assert due.weekday()==6 and due.hour==20 and due>datetime.now(TZ)
    cal.create_event.assert_not_called()
    job = CronJobClient("key","https://bot.example","secret","Asia/Singapore")._job_payload(123,"check the roster",due,recurrence="weekly")
    assert job["schedule"]["expiresAt"]==0
    assert job["schedule"]["wdays"]==[0]
    assert job["schedule"]["minutes"]==[0,1,2,3,4,5]


@pytest.mark.asyncio
async def test_weekly_callback_next_week_and_no_delete(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return cls(2030,9,15,20,2,tzinfo=TZ)
    monkeypatch.setattr(main,"datetime",Clock)
    telegram, cron = AsyncMock(), AsyncMock()
    cron.is_current_reminder.return_value=True
    monkeypatch.setattr(main,"dependencies",lambda:(SimpleNamespace(scheduler_secret="secret"),telegram,{123:object()},None,cron))
    payload={"job_id":876,"telegram_user_id":123,"message":"roster","due_at":"2030-09-08T20:00:00+08:00","recurrence":"weekly"}
    request=AsyncMock();request.json.return_value=payload
    try:
        await main.scheduled_standalone_reminder(request,"Bearer secret")
        await main.scheduled_standalone_reminder(request,"Bearer secret")
        telegram.send_message.assert_awaited_once_with(123,"⏰ roster",ANY)
        cron.delete_reminder.assert_not_awaited()
        assert main.reminder_delivery_history[(123,876)][1].due_at.day==15
    finally:
        main.reminder_delivery_history.pop((123,876),None)
        main.delivered_standalone_reminders.pop((123,876),None)


def test_shared_availability_does_not_intercept_reminder_message():
    assert daily_ux.is_shared_free_request("when are we both free for two hours?")
    assert not daily_ux.is_shared_free_request("remind me tomorrow to see if we are both free")


@pytest.mark.asyncio
async def test_weekly_reminder_replaces_unfinished_event_draft():
    telegram, cron, calendar = AsyncMock(), AsyncMock(), Mock()
    main.pending_event_drafts[123] = main.PendingEventDraft("Dentist tomorrow", datetime.now(TZ), float("inf"))
    try:
        await main.handle_message(123,"remind me every Sunday at 8pm to check the roster",settings,telegram,calendar,Mock(),cron)
        assert 123 not in main.pending_event_drafts
        cron.create_reminder.assert_awaited_once()
        calendar.create_event.assert_not_called()
    finally:
        main.pending_event_drafts.pop(123, None)
