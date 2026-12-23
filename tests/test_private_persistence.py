from datetime import datetime, timezone
from unittest.mock import AsyncMock
import asyncio
import time

import pytest

from app import user_state, conversation_state, daily_ux
from app.main import PendingAction, PendingEventDraft, PendingEventConflict
from app.models import CalendarEvent, ParsedEdit

@pytest.mark.asyncio
async def test_state_owner_and_atomic_consume(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    await user_state.write(123, "tasks", "one", {"title": "secret"})
    assert await user_state.read(124, "tasks", "one") is None
    assert await user_state.scan(124, "tasks") == {}
    assert await user_state.scan(123, "tasks") == {"one": {"title":"secret"}}
    results = await asyncio.gather(*(user_state.consume(123, "tasks", "one") for _ in range(5)))
    assert results.count({"title":"secret"}) == 1
    assert results.count(None) == 4

@pytest.mark.asyncio
async def test_snapshot_restart_consumption_and_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    owner = 123
    now = datetime.now(timezone.utc)
    drafts, actions, conflicts = {}, {}, {}
    stores = {"draft": (drafts, PendingEventDraft), "action": (actions, PendingAction),
              "conflict": (conflicts, PendingEventConflict)}
    expires = time.monotonic()+100
    original = CalendarEvent(event_id="e", title="Drills", start=now)
    edit = ParsedEdit(title="Drills", start=now, end=now, confidence="high")
    async with conversation_state.transaction(owner, stores):
        drafts[owner] = PendingEventDraft("Drills tomorrow", now, expires)
        actions[owner] = PendingAction([original], expires, "created", "Drills", "token")
        conflicts[owner] = PendingEventConflict(edit, "move", now, "t", expires, original)
    drafts.clear(); actions.clear(); conflicts.clear()
    async with conversation_state.transaction(owner, stores):
        assert drafts[owner].request_text == "Drills tomorrow"
        assert actions[owner].events[0] == original
        assert actions[owner].expires_at == pytest.approx(expires, abs=0.05)
        assert conflicts[owner].event == edit
        assert await user_state.read(owner,"conversation","pending") is None
        drafts.clear(); actions.clear(); conflicts.clear()
    assert await user_state.read(owner,"conversation","pending") is None

@pytest.mark.asyncio
async def test_concurrent_requests_save_only_final_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    drafts = {}
    stores = {"draft": (drafts, PendingEventDraft)}
    started, resume = asyncio.Event(), asyncio.Event()
    async def older():
        async with conversation_state.transaction(123, stores):
            drafts[123] = PendingEventDraft("old", datetime.now(timezone.utc), time.monotonic()+300)
            started.set()
            await resume.wait()
    async def newer():
        await started.wait()
        async with conversation_state.transaction(123, stores):
            drafts[123] = PendingEventDraft("new", datetime.now(timezone.utc), time.monotonic()+300)
        resume.set()
    await asyncio.gather(older(), newer())
    drafts.clear()
    async with conversation_state.transaction(123, stores):
        assert drafts[123].request_text == "new"

@pytest.mark.asyncio
async def test_durable_snooze_restart_and_wrong_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    keyboard = await daily_ux.durable_reminder_buttons(123, "check roster")
    token = keyboard["inline_keyboard"][0][0]["callback_data"]
    daily_ux.reminder_actions.clear()
    telegram, cron = AsyncMock(), AsyncMock()
    class Settings:
        timezone = timezone.utc
    await daily_ux.reminder_callback(124, "query", token, telegram, Settings(), cron)
    cron.create_reminder.assert_not_called()
    await daily_ux.reminder_callback(123, "query", token, telegram, Settings(), cron)
    cron.create_reminder.assert_awaited_once()
    await daily_ux.reminder_callback(123, "query", token, telegram, Settings(), cron)
    cron.create_reminder.assert_awaited_once()

@pytest.mark.asyncio
async def test_durable_store_failure_no_silent_fallback(monkeypatch):
    monkeypatch.setenv("SCHEDULER_LEDGER_SUPABASE_URL", "https://example.invalid")
    monkeypatch.delenv("SCHEDULER_LEDGER_SUPABASE_KEY", raising=False)
    with pytest.raises(ValueError):
        await user_state.write(123, "tasks", "one", "lost")

@pytest.mark.asyncio
async def test_private_webhook_resumes_draft_after_memory_cleared(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo
    from app import main
    from app.models import ParsedEventDraft, CalendarInfo
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE", str(tmp_path / "state.db"))
    owner=123
    settings=SimpleNamespace(timezone=ZoneInfo("Asia/Singapore"),user_timezone="Asia/Singapore",
                             telegram_webhook_secret="test-secret",telegram_group_id=-1)
    telegram, calendar, parser=AsyncMock(),Mock(),Mock()
    calendar.resolve_calendar.return_value=CalendarInfo(calendar_id="home",name="Personal",access_role="owner")
    calendar._list_events_between.return_value=[]
    calendar.create_event.side_effect=lambda event, target: CalendarEvent(event_id="new",calendar_id=target,**event.model_dump(exclude={"action"}))
    parser.parse_event.side_effect=[
        ParsedEventDraft(title="Dentist",start=None,end=None,confidence="low",missing_fields=["date","time","duration"]),
        ParsedEventDraft(title="Dentist",start="2030-09-13T14:00:00+08:00",end="2030-09-13T15:00:00+08:00",confidence="high"),
    ]
    monkeypatch.setattr(main,"dependencies",lambda:(settings,telegram,{owner:calendar},parser,None))
    monkeypatch.setattr(main,"pending_event_drafts",{})
    monkeypatch.setattr(main,"pending_actions",{})
    async def send(text, update_id):
        req=AsyncMock()
        req.json.return_value={"update_id":update_id,"message":{"chat":{"id":owner,"type":"private"},"from":{"id":owner},"text":text}}
        return await main.webhook(req,"test-secret")
    await send("Dentist",70001)
    assert "Which date?" in telegram.send_message.call_args.args[1]
    main.pending_event_drafts.clear()  # Simulate process restart between webhook requests.
    await send("13 September 2030, 2-3pm",70002)
    calendar.create_event.assert_called_once()
    assert "Dentist" in parser.parse_event.call_args.args[0] and "User follow-up" in parser.parse_event.call_args.args[0]
    await send("13 September 2030, 2-3pm",70002)
    calendar.create_event.assert_called_once()
