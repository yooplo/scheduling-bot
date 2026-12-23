from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from app import main, preferences, private_ux, user_state
from app.config import CalendarAccount
from app.models import CalendarEvent, CalendarInfo, ParsedEvent, ParsedEdit, ReminderSpec, ScheduledReminder

OWNER = 123
TZ = ZoneInfo("Asia/Singapore")


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    for name in ("SCHEDULER_LEDGER_SUPABASE_URL", "SCHEDULER_LEDGER_SUPABASE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    settings = SimpleNamespace(timezone=TZ, user_timezone="Asia/Singapore", telegram_webhook_secret="secret",
                               telegram_group_id=-1, account_for=lambda owner: CalendarAccount(owner,"unused","primary",
                                                                                             preferred_hours="08:00-16:00",work_hours=None))
    telegram, calendar, parser, cron = AsyncMock(), Mock(), Mock(), AsyncMock()
    work = CalendarInfo(calendar_id="work", name="Work", access_role="owner")
    primary = CalendarInfo(calendar_id="primary", name="Personal", access_role="owner")
    shared = CalendarInfo(calendar_id="shared", name="Shared", access_role="reader")
    calendar.list_calendars.return_value = [primary, work, shared]
    calendar.resolve_calendar.side_effect = lambda name: {None:primary,"Work":work,"Shared":shared}.get(name)
    calendar.list_events.return_value = []
    calendar._list_events_between.return_value = []
    monkeypatch.setattr(main, "dependencies", lambda: (settings, telegram, {OWNER: calendar, OWNER+1: calendar}, parser, cron))
    for name in ("pending_actions", "pending_event_drafts", "pending_event_conflicts", "recent_reminder_lists", "pending_calendar_deletions"):
        monkeypatch.setattr(main, name, {})
    return settings, telegram, calendar, parser, cron


async def callback(data, chat=OWNER, sender=OWNER, chat_type="private"):
    req = AsyncMock()
    req.json.return_value={"callback_query":{"id":"cb","data":data,"from":{"id":sender},"message":{"chat":{"id":chat,"type":chat_type}}}}
    await main.webhook(req, "secret")


def message_args(telegram):
    return telegram.send_message.call_args.args


def button_data(telegram, label):
    return next(b["callback_data"] for row in message_args(telegram)[2]["inline_keyboard"] for b in row if b["text"] == label)


@pytest.mark.asyncio
async def test_menu_dispatch_and_private_only_callbacks(fixture):
    settings, telegram, calendar, parser, cron = fixture
    await main.handle_message(OWNER, "/menu", settings, telegram, calendar, parser, cron)
    buttons = message_args(telegram)[2]["inline_keyboard"]
    assert {item["callback_data"] for row in buttons for item in row} >= {
        "ux:menu:today","ux:menu:week","ux:menu:add","ux:menu:reminders","ux:menu:tasks","ux:menu:settings"}
    add = button_data(telegram, "➕ Add event")
    telegram.reset_mock()
    await callback(add,chat=-1,sender=OWNER,chat_type="group")
    telegram.send_message.assert_not_awaited()
    assert "Not available here" in telegram.answer_callback_query.call_args.args[1]
    await callback(add)
    assert "Dinner Friday" in message_args(telegram)[1]
    calendar.create_event.assert_not_called()


@pytest.mark.asyncio
async def test_preferences_persist_isolate_validate_and_reset(fixture):
    settings, telegram, calendar, parser, cron = fixture
    async def command(text):
        await main.handle_message(OWNER,text,settings,telegram,calendar,parser,cron)
    await command("/settings work 09:00-18:00")
    await command("/settings preferred off")
    await command("/settings calendar Work")
    await command("/settings reminder 15")
    assert await preferences.effective_hours(OWNER,settings) == (None,"09:00-18:00")
    assert await preferences.effective_hours(OWNER+1,settings) == ("08:00-16:00",None)
    assert (await preferences.resolve_target(OWNER,calendar)).calendar_id == "work"
    assert (await preferences.resolve_target(OWNER+1,calendar)).calendar_id == "primary"
    assert await preferences.default_reminder(OWNER) == 15
    await command("/settings work 18:00-09:00")
    await command("/settings calendar Shared")
    await command("/settings reminder 10081")
    assert await preferences.effective_hours(OWNER,settings) == (None,"09:00-18:00")
    assert (await preferences.resolve_target(OWNER,calendar)).calendar_id == "work"
    assert await preferences.default_reminder(OWNER) == 15
    await command("/settings preferred reset")
    await command("/settings reminder off")
    assert await preferences.effective_hours(OWNER,settings) == ("08:00-16:00","09:00-18:00")
    assert await preferences.default_reminder(OWNER) is None
    calendar.list_calendars.return_value = []
    assert await preferences.resolve_target(OWNER,calendar) is None
    # Explicit calendar still wins over lost stored default.
    assert (await preferences.resolve_target(OWNER,calendar,"Work")).calendar_id == "work"
    await command("/settings calendar reset")
    assert (await preferences.resolve_target(OWNER,calendar)).calendar_id == "primary"


@pytest.mark.asyncio
async def test_default_calendar_and_reminder_apply_to_normal_add_and_explicit_optout(fixture):
    settings, telegram, calendar, parser, cron = fixture
    await preferences.handle_settings(OWNER, "/settings calendar Work", settings, telegram, calendar)
    await preferences.handle_settings(OWNER, "/settings reminder 30", settings, telegram, calendar)
    start = datetime.now(TZ) + timedelta(days=2)
    parser.parse_event.return_value=ParsedEvent(title="Appointment",start=start,end=start+timedelta(hours=1),confidence="high")
    calendar.create_event.side_effect=lambda parsed, cid: CalendarEvent(event_id="saved", title=parsed.title, start=parsed.start,end=parsed.end,calendar_id=cid)
    await main.handle_message(OWNER,"Appointment",settings,telegram,calendar,parser,cron)
    event,target=calendar.create_event.call_args.args
    assert event.reminders[0].minutes_before == 30 and target == "work"
    await main.handle_message(OWNER,"Appointment with no reminders",settings,telegram,calendar,parser,cron)
    assert calendar.create_event.call_args.args[0].reminders == []
    await main.handle_message(OWNER,"Appointment remind me 15 minutes before",settings,telegram,calendar,parser,cron)
    assert calendar.create_event.call_args.args[0].reminders[0].minutes_before == 15


def event():
    start = datetime.now(TZ) + timedelta(days=3)
    return CalendarEvent(event_id="eid",calendar_id="work",calendar_name="Work",title="Meeting",start=start,end=start+timedelta(hours=1),etag='"v1"')


@pytest.mark.asyncio
async def test_listing_buttons_target_exact_event_and_confirm_delete(fixture):
    settings, telegram, calendar, parser, cron = fixture
    e = event()
    calendar.list_events.return_value=[e]
    calendar.read_writable_event.return_value=e
    await main.handle_message(OWNER,"list",settings,telegram,calendar,parser,cron)
    delete = button_data(telegram,"Delete 1")
    await callback(delete,chat=OWNER+1,sender=OWNER+1)
    assert "expired" in message_args(telegram)[1]
    calendar.read_writable_event.assert_not_called()
    await callback(delete)
    assert "Delete this event?" in message_args(telegram)[1]
    calendar.read_writable_event.assert_called_once()
    calendar.delete_event_with_undo.assert_not_called()
    confirm = button_data(telegram,"Confirm deletion")
    calendar.delete_event_with_undo.return_value={"id":"eid","summary":"Meeting"}
    await callback(confirm)
    calendar.delete_event_with_undo.assert_called_once()
    await callback(delete)
    assert "expired" in message_args(telegram)[1]


@pytest.mark.asyncio
async def test_listing_replacement_and_stale_revision(fixture):
    settings, telegram, calendar, parser, cron = fixture
    e = event()
    calendar.list_events.return_value=[e]
    await main.handle_message(OWNER,"list",settings,telegram,calendar,parser,cron)
    stale = button_data(telegram,"Edit 1")
    await main.handle_message(OWNER,"list",settings,telegram,calendar,parser,cron)
    current = button_data(telegram,"Edit 1")
    await callback(stale)
    calendar.read_writable_event.assert_not_called()
    calendar.read_writable_event.return_value=e.model_copy(update={"etag":'"v2"'})
    await callback(current)
    assert "changed or expired" in message_args(telegram)[1]
    assert OWNER not in main.pending_actions


@pytest.mark.asyncio
async def test_edit_undo_is_single_use_revision_checked_and_conflict_checked(fixture):
    settings, telegram, calendar, parser, cron = fixture
    old = event()
    updated = old.model_copy(update={"start":old.start+timedelta(hours=2),"end":old.end+timedelta(hours=2),"etag":'"v2"'})
    calendar.update_event.return_value=updated
    edited=ParsedEdit(title=old.title,start=updated.start,end=updated.end,confidence="high")
    await main._commit_edit(OWNER,old,edited,False,telegram,calendar)
    token=button_data(telegram,"Undo")
    calendar.read_writable_event.return_value=updated
    calendar._list_events_between.return_value=[]
    await callback(token)
    calendar.restore_edit.assert_called_once_with(updated,old)
    await callback(token)
    calendar.restore_edit.assert_called_once()
    await main._commit_edit(OWNER,old,edited,False,telegram,calendar)
    token=button_data(telegram,"Undo")
    calendar.read_writable_event.return_value=updated.model_copy(update={"etag":'"v3"'})
    await callback(token)
    assert "changed since" in message_args(telegram)[1]
    calendar.restore_edit.assert_called_once()
    await main._commit_edit(OWNER,old,edited,False,telegram,calendar)
    token=button_data(telegram,"Undo")
    calendar.read_writable_event.return_value=updated
    calendar._list_events_between.return_value=[old.model_copy(update={"event_id":"other"})]
    await callback(token)
    assert "occupied" in message_args(telegram)[1]
    calendar.restore_edit.assert_called_once()


@pytest.mark.asyncio
async def test_reminder_undo_restores_only_future_reminder_and_never_duplicates(fixture):
    settings, telegram, calendar, parser, cron = fixture
    calendar.list_reminders.return_value=[]
    reminder=ScheduledReminder(event_id="cron:45",reminder=ReminderSpec(message="Collect parcel"),
        due_at=datetime.now(timezone.utc)+timedelta(hours=3),standalone=True)
    cron.list_reminders.return_value=[reminder]
    canonical=reminder.model_copy(update={"reminder":reminder.reminder.model_copy(update={"message":"Collect parcel from locker; remember the ID"})})
    cron.verified_removal_snapshot.return_value=canonical
    await main.handle_message(OWNER,"/reminders",settings,telegram,calendar,parser,cron)
    await main.handle_message(OWNER,"remove 1",settings,telegram,calendar,parser,cron)
    token=button_data(telegram,"Undo")
    cron.delete_reminder.assert_awaited_once_with(45)
    cron.list_reminders.return_value=[]
    await callback(token)
    cron.create_reminder.assert_awaited_once_with(OWNER,"Collect parcel from locker; remember the ID",reminder.due_at,recurrence=None)
    await callback(token)
    cron.create_reminder.assert_awaited_once()
    # Equivalent reminder already scheduled; no duplicate.
    token=(await private_ux.register_undo(OWNER,{"kind":"reminder","reminder":reminder.model_dump(mode="json")}))["callback_data"]
    cron.list_reminders.return_value=[reminder]
    await callback(token)
    assert "equivalent reminder" in message_args(telegram)[1]
    cron.create_reminder.assert_awaited_once()


@pytest.mark.asyncio
async def test_reminder_removal_refuses_changed_cron_schedule(fixture):
    settings, telegram, calendar, parser, cron = fixture
    calendar.list_reminders.return_value=[]
    reminder=ScheduledReminder(event_id="cron:45",reminder=ReminderSpec(message="Collect parcel"),
        due_at=datetime.now(timezone.utc)+timedelta(hours=3),standalone=True)
    cron.list_reminders.return_value=[reminder]
    await main.handle_message(OWNER,"/reminders",settings,telegram,calendar,parser,cron)
    cron.list_reminders.return_value=[reminder.model_copy(update={"due_at":reminder.due_at+timedelta(hours=1)})]
    await main.handle_message(OWNER,"remove 1",settings,telegram,calendar,parser,cron)
    assert "changed" in message_args(telegram)[1]
    cron.delete_reminder.assert_not_awaited()


def test_provider_undo_restores_reminder_with_revision_and_keeps_other_reminders():
    from app.calendar_client import CalendarClient, _serialize_reminders
    e = event()
    kept = ReminderSpec(reminder_id="kept",minutes_before=45)
    removed = ReminderSpec(reminder_id="removed",minutes_before=15,message="bring ID")
    resource = {"id": e.event_id,"summary":e.title,"etag":'"fresh"',
                "start":{"dateTime":e.start.isoformat()},"end":{"dateTime":e.end.isoformat()},
                "extendedProperties":{"private":{"telegram_reminders":_serialize_reminders([kept])}}}
    client = CalendarClient.__new__(CalendarClient)
    client._service=Mock()
    client._calendar_id="primary"
    client._timezone="Asia/Singapore"
    client.list_calendars=Mock(return_value=[CalendarInfo(calendar_id=e.calendar_id,name="Work",access_role="writer")])
    provider=client._service.events.return_value
    provider.get.return_value.execute.return_value=resource
    request=provider.patch.return_value
    request.headers={}
    r=ScheduledReminder(event_id=e.event_id,calendar_id=e.calendar_id,reminder=removed,due_at=e.start-timedelta(minutes=15),event_title=e.title)
    client.restore_removed_reminder(r)
    assert request.headers["If-Match"] == '"fresh"'
    payload=provider.patch.call_args.kwargs["body"]["extendedProperties"]["private"]["telegram_reminders"]
    assert '"reminder_id":"removed"' in payload and '"reminder_id":"kept"' in payload
    provider.patch.reset_mock()
    with pytest.raises(ValueError,match="already exists"):
        client.restore_removed_reminder(r)
    provider.patch.assert_not_called()


def test_provider_remove_reminder_rejects_stale_reminder_and_clears_last_property():
    from app.calendar_client import CalendarClient,_serialize_reminders
    e=event()
    spec=ReminderSpec(reminder_id="old",minutes_before=15)
    resource={"id":e.event_id,"summary":e.title,"etag":'"fresh"',
              "start":{"dateTime":e.start.isoformat()},"end":{"dateTime":e.end.isoformat()},
              "extendedProperties":{"private":{"telegram_reminders":_serialize_reminders([spec])}}}
    client=CalendarClient.__new__(CalendarClient)
    client._service=Mock()
    client._calendar_id="primary"
    client._timezone="Asia/Singapore"
    provider=client._service.events.return_value
    provider.get.return_value.execute.return_value=resource
    request=provider.patch.return_value
    request.headers={}
    r=ScheduledReminder(event_id=e.event_id,calendar_id=e.calendar_id,reminder=spec,due_at=e.start-timedelta(minutes=15))
    assert not client.remove_scheduled_reminder_checked(r.model_copy(update={"due_at":r.due_at+timedelta(hours=1)}))
    provider.patch.assert_not_called()
    assert client.remove_scheduled_reminder_checked(r)
    assert request.headers["If-Match"] == '"fresh"'
    assert provider.patch.call_args.kwargs["body"]["extendedProperties"]["private"]["telegram_reminders"] is None
