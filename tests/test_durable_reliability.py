import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import app.main as main
from app.models import ReminderSpec, ScheduledReminder
from app.reliability import SQLiteLedger, SupabaseLedger, ledger_key


def test_durable_claim_persists_and_is_private(tmp_path):
    path = str(tmp_path / "ledger.db")
    one = SQLiteLedger(path)
    key = ledger_key("event", 7, "private title")
    assert one.call("claim", key, "7", "event")
    assert not SQLiteLedger(path).call("claim", key, "7", "event")
    one.call("set", key, "7", "event", "delivered")
    assert SQLiteLedger(path).call("get", key) == "delivered"
    assert SQLiteLedger(path).call("list", owner="8") == []
    assert b"private title" not in (tmp_path / "ledger.db").read_bytes()


@pytest.mark.asyncio
async def test_restart_duplicate_webhook_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    settings = SimpleNamespace(telegram_webhook_secret="secret", telegram_group_id=None)
    telegram, handler = AsyncMock(), AsyncMock()
    monkeypatch.setattr(main, "dependencies", lambda: (settings, telegram, {7: object()}, object(), None))
    monkeypatch.setattr(main, "handle_message", handler)
    request = AsyncMock()
    request.json.return_value = {"update_id": 321, "message": {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "text": "add dentist"}}
    await main.webhook(request, "secret")
    main.processed_message_updates.clear()
    await main.webhook(request, "secret")
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_event_sent_marker_failure_does_not_resend_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    telegram, calendar = AsyncMock(), Mock()
    reminder = ScheduledReminder(event_id="dentist", calendar_id="private",
        reminder=ReminderSpec(message="bring card"), due_at=datetime.now(timezone.utc)-timedelta(minutes=2))
    calendar.due_reminders.return_value = [reminder]
    calendar.mark_reminder_sent.side_effect = [RuntimeError("Calendar unavailable"), None]
    monkeypatch.setattr(main, "dependencies", lambda: (SimpleNamespace(scheduler_secret="secret"), telegram, {7: calendar}, None, None))
    with pytest.raises(RuntimeError):
        await main.scheduled_reminders("Bearer secret")
    assert (await main.scheduled_reminders("Bearer secret")).status_code == 204
    telegram.send_message.assert_awaited_once()
    assert calendar.mark_reminder_sent.call_count == 2
    assert any(r["state"] == "delivered" for r in SQLiteLedger(str(tmp_path / "ledger.db")).call("list", owner="7"))


@pytest.mark.asyncio
async def test_confirmed_rejection_retries_but_ambiguous_send_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    telegram, calendar = AsyncMock(), Mock()
    reminder = ScheduledReminder(event_id="dentist", reminder=ReminderSpec(message="bring card"),
                                due_at=datetime.now(timezone.utc))
    calendar.due_reminders.return_value = [reminder]
    telegram.send_message.side_effect = [httpx.HTTPStatusError("rate limit", request=httpx.Request("POST","https://example.test"), response=httpx.Response(429)), None]
    monkeypatch.setattr(main, "dependencies", lambda: (SimpleNamespace(scheduler_secret="secret"), telegram, {7: calendar}, None, None))
    with pytest.raises(httpx.HTTPStatusError):
        await main.scheduled_reminders("Bearer secret")
    await main.scheduled_reminders("Bearer secret")
    assert telegram.send_message.await_count == 2
    reminder.event_id = "other"
    telegram.send_message.side_effect = [RuntimeError("ambiguous"), None]
    with pytest.raises(RuntimeError):
        await main.scheduled_reminders("Bearer secret")
    await main.scheduled_reminders("Bearer secret")
    assert telegram.send_message.await_count == 3


@pytest.mark.asyncio
async def test_status_private_read_only_preserves_draft(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    owner = 7
    store = SQLiteLedger(str(tmp_path / "ledger.db"))
    store.call("set", ledger_key("scan",owner), str(owner), "scan","successful")
    calendar, telegram, parser = Mock(), AsyncMock(), Mock()
    telegram.check_connection.return_value = True
    parser.check_model.return_value = False
    draft = main.PendingEventDraft("Dentist tomorrow", datetime.now(timezone.utc), float("inf"))
    main.pending_event_drafts[owner] = draft
    try:
        await main.handle_message(owner,"/status",SimpleNamespace(),telegram,calendar,parser)
        reply = telegram.send_message.await_args.args[1]
        assert "Google Calendar: Available" in reply
        assert "Telegram API/webhook: Available" in reply
        assert "AI model visibility: Unavailable" in reply
        assert "Last successful reminder scan: Unknown" not in reply
        assert main.pending_event_drafts[owner] is draft
        calendar.list_calendars.assert_called_once()
    finally:
        main.pending_event_drafts.pop(owner,None)


@pytest.mark.asyncio
async def test_concurrent_claim_never_confuses_existing_claim_for_owned(tmp_path):
    store = SQLiteLedger(str(tmp_path / "ledger.db"))
    outcomes = await asyncio.gather(*[
        main._claim_delivery(store, "same", 7, "event") for _ in range(5)
    ])
    assert outcomes.count("claimed") == 1
    assert outcomes.count("uncertain") == 4


@pytest.mark.asyncio
async def test_weekly_reminder_durable_ledger_uses_occurrence_and_preserves_snooze(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Singapore")

    class Clock(datetime):
        current = datetime(2030, 9, 15, 20, 2, tzinfo=tz)

        @classmethod
        def now(cls, zone=None):
            return cls.current.astimezone(zone) if zone else cls.current.replace(tzinfo=None)

    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(main, "datetime", Clock)
    telegram, cron = AsyncMock(), AsyncMock()
    cron.is_current_reminder.return_value = True
    settings = SimpleNamespace(scheduler_secret="secret", timezone=tz)
    monkeypatch.setattr(main, "dependencies", lambda: (settings, telegram, {123: object()}, None, cron))
    payload = {"job_id": 987, "telegram_user_id": 123, "message": "check roster",
               "due_at": "2030-09-08T20:00:00+08:00", "recurrence": "weekly"}
    request = AsyncMock()
    request.json.return_value = payload
    key = (123, 987)
    try:
        assert (await main.scheduled_standalone_reminder(request, "Bearer secret")).status_code == 204
        markup = telegram.send_message.await_args.args[2]
        assert markup["inline_keyboard"][0][0]["text"] == "Snooze 5 min"
        # Simulate a process restart without discarding the durable database.
        main.reminder_delivery_history.clear()
        main.delivered_standalone_reminders.clear()
        assert (await main.scheduled_standalone_reminder(request, "Bearer secret")).status_code == 204
        telegram.send_message.assert_awaited_once()
        cron.delete_reminder.assert_not_awaited()
        # The next weekly occurrence must not inherit the prior occurrence claim.
        main.reminder_delivery_history.clear()
        main.delivered_standalone_reminders.clear()
        Clock.current += timedelta(weeks=1)
        assert (await main.scheduled_standalone_reminder(request, "Bearer secret")).status_code == 204
        assert telegram.send_message.await_count == 2
        cron.delete_reminder.assert_not_awaited()
        entries = SQLiteLedger(str(tmp_path / "ledger.db")).call("list", owner="123")
        assert len([row for row in entries if row["kind"] == "standalone" and row["state"] == "delivered"]) == 2
    finally:
        main.reminder_delivery_history.pop(key, None)
        main.delivered_standalone_reminders.pop(key, None)

@pytest.mark.parametrize("key,expected_auth", [
    ("sb_secret_test_placeholder", None),
    ("legacy-test-jwt", "Bearer legacy-test-jwt"),
])
def test_supabase_ledger_sends_compatible_server_credentials(monkeypatch, key, expected_auth):
    client = Mock()
    client.post.return_value = httpx.Response(200, json=True, request=httpx.Request("POST", "https://db.example.test"))
    context = Mock()
    context.__enter__ = Mock(return_value=client)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("app.reliability.httpx.Client", Mock(return_value=context))
    ledger = SupabaseLedger("https://db.example.test", key)
    assert ledger.call("claim", "hashed", "7", "event") is True
    url = client.post.call_args.args[0]
    headers = client.post.call_args.kwargs["headers"]
    assert url == "https://db.example.test/rest/v1/rpc/scheduler_ledger"
    assert headers["apikey"] == key
    assert headers.get("Authorization") == expected_auth
