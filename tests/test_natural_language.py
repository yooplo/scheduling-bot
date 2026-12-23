from datetime import datetime, timedelta
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from app import main
from app.natural_language import Intent
from app.models import CalendarEvent

TZ=ZoneInfo("Asia/Singapore")
OWNER=9615

@pytest.fixture
def flow(monkeypatch):
    for name in ("pending_intents","pending_event_drafts","pending_actions","recent_event_lists"):
        monkeypatch.setattr(main,name,{})
    settings=SimpleNamespace(timezone=TZ,user_timezone="Asia/Singapore",telegram_webhook_secret="secret",telegram_group_id=-1)
    telegram,calendar,parser=AsyncMock(),Mock(),Mock()
    now=datetime.now(TZ)
    event=CalendarEvent(event_id="appointment",calendar_id="primary",title="Dentist",start=now+timedelta(days=1),end=now+timedelta(days=1,hours=1))
    calendar.list_events_for_day.return_value=[event]
    calendar.list_events_for_days.return_value=[event]
    calendar.list_events.return_value=[event]
    parser.classify_intent.return_value=Intent(intent="unknown",confidence="low")
    monkeypatch.setattr(main,"dependencies",lambda:(settings,telegram,{OWNER:calendar},parser,None))
    async def send(text):
        req=AsyncMock()
        req.json.return_value={"message":{"chat":{"type":"private","id":OWNER},"from":{"id":OWNER},"text":text}}
        await main.webhook(req,"secret")
        return telegram.send_message.call_args.args
    async def callback(data,owner=OWNER):
        req=AsyncMock()
        req.json.return_value={"callback_query":{"id":"cb","data":data,"from":{"id":owner},"message":{"chat":{"id":owner,"type":"private"}}}}
        await main.webhook(req,"secret")
    return send,callback,telegram,calendar,parser

@pytest.mark.asyncio
@pytest.mark.parametrize("text",["hello","hi","hello there","hey junior","good morning","thanks","how are you?","tomorrow"])
async def test_chat_never_creates_event_draft(flow,text):
    send,_,_,calendar,parser=flow
    reply=await send(text)
    assert "Which date?" not in reply[1]
    assert OWNER not in main.pending_event_drafts
    assert not calendar.mock_calls and not parser.mock_calls

@pytest.mark.asyncio
@pytest.mark.parametrize("text",["whats my plans for tomorrow","what's my schedule tmrw","do I have anything tomorrow?","what am i doing tomorrow","am i busy tomorrow?","schedule tomorrow"])
async def test_conversational_tomorrow_queries_use_calendar_not_ai(flow,text):
    send,_,_,calendar,parser=flow
    reply=await send(text)
    assert "Dentist" in reply[1]
    calendar.list_events_for_day.assert_called_once_with(datetime.now(TZ).date()+timedelta(days=1))
    parser.parse_event.assert_not_called()
    parser.classify_intent.assert_not_called()
    assert OWNER not in main.pending_event_drafts

@pytest.mark.asyncio
async def test_read_query_removes_old_misclassified_draft_but_keeps_real_draft(flow):
    send,_,_,calendar,parser=flow
    now=datetime.now(TZ)
    main.pending_event_drafts[OWNER]=main.PendingEventDraft("hello",now,time.monotonic()+300)
    await send("whats my plans for tomorrow")
    assert OWNER not in main.pending_event_drafts
    main.pending_event_drafts[OWNER]=main.PendingEventDraft("Dentist",now,time.monotonic()+300)
    await send("whats my plans for tomorrow")
    assert main.pending_event_drafts[OWNER].request_text=="Dentist"
    parser.parse_event.assert_not_called()

@pytest.mark.asyncio
async def test_ai_interprets_unfamiliar_read_only_question(flow):
    send,_,telegram,calendar,parser=flow
    parser.classify_intent.return_value=Intent(intent="agenda",confidence="high",query="list tomorrow")
    await send("How packed does my next day look?")
    calendar.list_events_for_day.assert_called_once_with(datetime.now(TZ).date()+timedelta(days=1))
    parser.parse_event.assert_not_called()
    calendar.create_event.assert_not_called()

@pytest.mark.asyncio
async def test_unknown_question_does_not_become_draft_if_ai_fails(flow):
    send,_,_,calendar,parser=flow
    parser.classify_intent.side_effect=RuntimeError("model unavailable")
    reply=await send("Why is the sky blue?")
    assert "not sure" in reply[1]
    assert OWNER not in main.pending_event_drafts
    parser.parse_event.assert_not_called()
    assert not calendar.mock_calls

@pytest.mark.asyncio
async def test_ai_mutation_requires_preview_and_single_use_confirmation(flow,monkeypatch):
    send,callback,telegram,calendar,parser=flow
    parser.classify_intent.return_value=Intent(intent="propose",confidence="high",query="move Dentist to Friday")
    reply=await send("Could we shift that appointment a bit later?")
    assert "Nothing has changed" in reply[1]
    yes=reply[2]["inline_keyboard"][0][0]["callback_data"]
    assert not calendar.mock_calls
    handler=AsyncMock()
    monkeypatch.setattr(main,"handle_message",handler)
    await callback(yes,OWNER+1)
    handler.assert_not_called()
    await callback(yes)
    handler.assert_awaited_once()
    await callback(yes)
    handler.assert_awaited_once()

@pytest.mark.asyncio
async def test_new_message_invalidates_previous_proposal(flow,monkeypatch):
    send,callback,telegram,calendar,parser=flow
    parser.classify_intent.return_value=Intent(intent="propose",confidence="high",query="add Dentist tomorrow")
    reply=await send("Could we arrange a dental appointment?")
    yes=reply[2]["inline_keyboard"][0][0]["callback_data"]
    await send("hello")
    handler=AsyncMock()
    monkeypatch.setattr(main,"handle_message",handler)
    await callback(yes)
    handler.assert_not_called()

@pytest.mark.asyncio
async def test_direct_named_lookup_is_read_only(flow):
    send,_,_,calendar,parser=flow
    reply=await send("when is my dentist?")
    assert "Dentist" in reply[1]
    calendar.list_events.assert_called_once_with(30)
    parser.parse_event.assert_not_called()

@pytest.mark.asyncio
async def test_precise_availability_answers_requested_time(flow):
    send,_,_,calendar,parser=flow
    tomorrow=datetime.now(TZ).date()+timedelta(days=1)
    start=datetime.combine(tomorrow,datetime.min.time(),tzinfo=TZ).replace(hour=16)
    calendar.list_events_for_day.return_value=[CalendarEvent(event_id="test",title="Drills",start=start,end=start+timedelta(hours=1))]
    reply=await send("am I free at 4pm tomorrow?")
    assert "You're busy" in reply[1] and "Drills" in reply[1]
    reply=await send("am I free at 3pm tomorrow?")
    assert "You're free" in reply[1]
    parser.parse_event.assert_not_called()

@pytest.mark.asyncio
async def test_bare_day_after_social_no_draft(flow):
    send,_,_,calendar,parser=flow
    await send("hello")
    reply=await send("tomorrow")
    assert "see your plans" in reply[1]
    assert OWNER not in main.pending_event_drafts

@pytest.mark.asyncio
async def test_day_after_tomorrow_agenda(flow):
    send,_,_,calendar,parser=flow
    await send("whats on the day after tomorrow")
    calendar.list_events_for_day.assert_called_once_with(datetime.now(TZ).date()+timedelta(days=2))
