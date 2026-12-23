from datetime import datetime,timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from zoneinfo import ZoneInfo

import pytest
from app import main,personal,timetable,user_state
from app.models import CalendarEvent,CalendarInfo,ParsedEvent
from app.batch_scheduling import BatchEventSuggestion
from app.pdf_extract import extract_pdf

TZ=ZoneInfo("Asia/Singapore")
NOW=datetime(2031,1,6,8,0,tzinfo=TZ)
SETTINGS=SimpleNamespace(timezone=TZ,user_timezone="Asia/Singapore",telegram_webhook_secret="secret",groq_vision_model="vision",telegram_group_id=-100)

@pytest.fixture
def flow(monkeypatch,tmp_path):
    for attr in ("SCHEDULER_LEDGER_SUPABASE_URL","SCHEDULER_LEDGER_SUPABASE_KEY"):
        monkeypatch.delenv(attr,raising=False)
    monkeypatch.setenv("SCHEDULER_LEDGER_SQLITE",str(tmp_path/"state.db"))
    for name in ("pending_batches","batch_requests","pending_event_drafts","pending_actions",
                 "pending_event_conflicts","pending_media","processed_message_updates"):
        monkeypatch.setattr(main,name,{})
    personal._locks.clear()
    settings=SETTINGS
    calendar,parser,telegram=Mock(),Mock(),AsyncMock()
    calendar._list_events_between.return_value=[]
    calendar.resolve_calendar.return_value=CalendarInfo(calendar_id="work",name="Work",access_role="writer")
    calendar.create_event.side_effect=lambda event,target: SimpleNamespace(title=event.title)
    monkeypatch.setattr(main,"dependencies",lambda:(settings,telegram,{123:calendar,456:calendar},parser,None))
    return settings,telegram,calendar,parser


def event(key,title,start=NOW,**kwargs):
    return CalendarEvent(event_id=key,title=title,start=start,end=start+timedelta(hours=2),**kwargs)


def data(telegram):
    return telegram.send_message.call_args.args[2]["inline_keyboard"][0][0]["callback_data"]


@pytest.mark.asyncio
async def test_tasks_persist_private_and_offer_slots(flow):
    settings,telegram,calendar,parser=flow
    await main.handle_message(123,"/task add Revise chapter | 2031-01-15 | high | 90",settings,telegram,calendar,parser)
    saved=await user_state.scan(123,personal.TASK_NS)
    key=next(iter(saved))
    assert saved[key]["priority"]=="high" and saved[key]["minutes"]==90
    assert "Possible time" in telegram.send_message.call_args.args[1]
    await main.handle_message(456,f"/task done {key}",settings,telegram,calendar,parser)
    assert "not found" in telegram.send_message.call_args.args[1]
    assert not (await user_state.read(123,personal.TASK_NS,key))["done"]
    request=AsyncMock()
    request.json.return_value={"message":{"chat":{"id":-100,"type":"group"},"from":{"id":123},"text":f"/task done {key}"}}
    await main.webhook(request,"secret")
    assert not (await user_state.read(123,personal.TASK_NS,key))["done"]
    await main.handle_message(123,f"/task done {key}",settings,telegram,calendar,parser)
    assert (await user_state.read(123,personal.TASK_NS,key))["done"]
    await main.handle_message(123,f"/task confirm remove {key}",settings,telegram,calendar,parser)
    assert await user_state.read(123,personal.TASK_NS,key)
    await main.handle_message(123,f"/task remove {key}",settings,telegram,calendar,parser)
    await main.handle_message(123,f"/task confirm remove {key}",settings,telegram,calendar,parser)
    assert await user_state.read(123,personal.TASK_NS,key) is None
    calendar.create_event.assert_not_called()


@pytest.mark.asyncio
async def test_clash_optin_baseline_and_once(flow):
    settings,telegram,calendar,parser=flow
    first=event("a","Class")
    old=event("b","Meeting",NOW+timedelta(minutes=30))
    free=event("free","Registration").model_copy(update={"transparency":"transparent"})
    calendar._list_events_between.return_value=[first,old,free]
    assert len(personal.overlap_pairs([first,old,free],NOW))==1
    await personal.scheduled(123,settings,telegram,calendar,NOW)
    telegram.send_message.assert_not_awaited()
    await user_state.write(123,personal.PREF_NS,"alerts",True)
    await personal.scheduled(123,settings,telegram,calendar,NOW)
    telegram.send_message.assert_not_awaited()
    calendar._list_events_between.return_value=[first,old,free,event("c","Clinic",NOW+timedelta(hours=1))]
    later=NOW+timedelta(minutes=15)
    await personal.scheduled(123,settings,telegram,calendar,later)
    assert "Clinic" in telegram.send_message.call_args.args[1] and "Registration" not in telegram.send_message.call_args.args[1]
    await personal.scheduled(123,settings,telegram,calendar,later+timedelta(minutes=1))
    telegram.send_message.assert_awaited_once()
    await user_state.write(123,personal.PREF_NS,"alerts",False)
    await personal.scheduled(123,settings,telegram,calendar,later+timedelta(minutes=15))
    telegram.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_weekly_digest_once_and_unavailable_not_free(flow):
    settings,telegram,calendar,parser=flow
    await user_state.write(123,personal.PREF_NS,"weekly",True)
    await user_state.write(123,personal.TASK_NS,"abc",{"title":"Essay","done":False,"due":"2031-01-09","priority":"high","minutes":90})
    calendar._list_events_between.side_effect=RuntimeError("outage")
    await personal.scheduled(123,settings,telegram,calendar,NOW)
    body=telegram.send_message.call_args.args[1]
    assert "unavailable" in body and "Essay" in body and "Possible one-hour" not in body
    await personal.scheduled(123,settings,telegram,calendar,NOW+timedelta(minutes=15))
    telegram.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_timetable_full_horizon_and_preview(flow):
    settings,telegram,calendar,parser=flow
    await main.handle_message(123,"/timetable Class | 2031-01-06 17:00-18:00 | 2031-04-07",settings,telegram,calendar,parser)
    calendar.create_event.assert_not_called()
    assert any("weekly x14" in str(call) and "07 Apr 2031" in str(call) for call in telegram.send_message.call_args_list)
    token=data(telegram)
    calendar._list_events_between.return_value=[event("late","Conflict",datetime(2031,3,31,17,0,tzinfo=TZ))]
    await main.handle_batch_callback(123,"cb",token,telegram,calendar)
    assert "overlaps" in telegram.send_message.call_args.args[1]
    calendar.create_event.assert_not_called()
    assert calendar._list_events_between.call_args.args[1] >= datetime(2031,4,7,18,0,tzinfo=TZ)


@pytest.mark.asyncio
async def test_timetable_add_cancel_stale_partial(flow):
    settings,telegram,calendar,parser=flow
    text="/timetable Class | 2031-01-06 17:00-18:00 | 2031-02-01; Tutorial | 2031-01-07 17:00-18:00 | 2031-02-01"
    await main.handle_message(123,text,settings,telegram,calendar,parser)
    token=data(telegram)
    await main.handle_message(123,"/cancel",settings,telegram,calendar,parser)
    await main.handle_batch_callback(123,"cb",token,telegram,calendar)
    calendar.create_event.assert_not_called()
    await main.handle_message(123,text,settings,telegram,calendar,parser)
    token=data(telegram)
    calendar.create_event.side_effect=[SimpleNamespace(title="Class"),RuntimeError("Unknown outcome")]
    await main.handle_batch_callback(123,"cb",token,telegram,calendar)
    message=telegram.send_message.call_args.args[1]
    assert "Class" in message and "Tutorial" in message and "uncertain" in message
    assert calendar.create_event.call_args_list[0].args[0].recurrence=="RRULE:FREQ=WEEKLY;COUNT=4"
    await main.handle_batch_callback(123,"cb",token,telegram,calendar)
    assert calendar.create_event.call_count==2


@pytest.mark.asyncio
async def test_recurring_media_needs_explicit_range_and_preview(flow):
    settings,telegram,calendar,parser=flow
    image={"photo":[{"file_id":"img"}]}
    await main.handle_media_message(123,dict(image,caption="timetable"),settings,telegram,calendar,parser)
    telegram.download_file.assert_not_awaited()
    assert "date bounds" in telegram.send_message.call_args.args[1]
    parser.suggest_timetable.return_value=timetable.TimetableSuggestion(rows=[timetable.TimetableRow(
        title="Class",first_date="2031-01-06",last_date="2031-03-01",start_time="17:00",end_time="18:00")])
    telegram.download_file.return_value=b"image"
    await main.handle_media_message(123,dict(image,caption="timetable 2031-01-06 to 2031-03-01"),settings,telegram,calendar,parser)
    assert 123 in main.pending_batches
    calendar.create_event.assert_not_called()


def pdf_bytes(text):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject,NameObject,DecodedStreamObject
    writer=PdfWriter()
    page=writer.add_blank_page(width=612,height=792)
    font=DictionaryObject({NameObject("/Type"):NameObject("/Font"),NameObject("/Subtype"):NameObject("/Type1"),NameObject("/BaseFont"):NameObject("/Helvetica")})
    page[NameObject("/Resources")]=DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):writer._add_object(font)})})
    stream=DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")]=writer._add_object(stream)
    out=BytesIO(); writer.write(out);return out.getvalue()


@pytest.mark.asyncio
async def test_selectable_pdf_batch_preview(flow):
    settings,telegram,calendar,parser=flow
    pdf=pdf_bytes("Class 2031-01-06 17:00-18:00")
    assert "Class" in extract_pdf(pdf)
    telegram.download_file.return_value=pdf
    parser.suggest_batch.return_value=BatchEventSuggestion.model_validate({"events":[ParsedEvent(
        title="Class",start=NOW+timedelta(hours=9),end=NOW+timedelta(hours=10),confidence="high").model_dump()]})
    await main.handle_media_message(123,{"document":{"mime_type":"application/pdf","file_id":"pdf"},"caption":"batch"},settings,telegram,calendar,parser)
    assert "Class 2031-01-06" in parser.suggest_batch.call_args.args[0]
    assert 123 in main.pending_batches
    calendar.create_event.assert_not_called()
    with pytest.raises(ValueError):
        extract_pdf(b"%PDF-invalid")
