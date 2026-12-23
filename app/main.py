from __future__ import annotations

import asyncio
import colorsys
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Request, Response
from starlette.background import BackgroundTask

from . import daily_ux, conversation_state, user_state, preferences, private_ux, personal, timetable, natural_language as natural
from .pdf_extract import MAX_BYTES as PDF_LIMIT, extract_pdf
from .calendar_client import CalendarClient, CalendarMoveError
from .config import ConfigurationError, Settings, get_settings
from .cron_client import CronJobClient
from .models import DeleteMatch, CalendarEvent, CalendarInfo, ParsedEdit, ParsedEvent, ParsedStandaloneReminder, ReminderSpec, ScheduledReminder
from .media import PHOTO_LIMIT, VOICE_LIMIT, interpret_media
from .message_formatting import format_media_preview
from .parser import GroqParser, ParseError
from .telegram_client import TelegramClient, valid_webhook_secret
from .reliability import get_ledger, ledger_key, is_definite_rejection, timestamp_text
from .reminder_recovery import (DIRECT_WINDOW, RECOVERY_HORIZON, SWEEP_BUCKET_SECONDS, MAX_JOBS_PER_SWEEP,
                                event_expired, in_catchup_window, occurrence_due)
from .batch_scheduling import PendingBatch, validate_events, preflight_batch
from .smart_scheduling import HORIZON_DAYS, candidate_slots, conflicts_in_intervals, occurrence_intervals, parse_preference

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
app = FastAPI(title="Telegram Calendar Bot")

DELETE_WORDS = ("delete", "cancel", "remove")
EDIT_WORDS = ("change", "edit", "move", "reschedule", "update")
REMINDER_PREFIXES = ("set a reminder", "add a reminder", "remind me")
REMINDER_LIST_PHRASES = ("reminders", "upcoming reminders", "all reminders", "show reminders", "my reminders")
FREE_TIME_PHRASES = ("when am i free", "when i'm free", "find free time", "free timing", "free slot", "availability")
LIST_WORDS = ("list", "show", "what's on", "whats on", "what are my", "upcoming", "plan", "plans", "schedule")
PENDING_TTL_SECONDS = 300
WEEKDAY_NAMES = r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
MONTH_NAMES = r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
NAMED_DATE_PATTERN = rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({MONTH_NAMES})(?:\s+(\d{{4}}))?\b"
NUMERIC_DATE_PATTERN = r"\b(?:(\d{4})-(\d{1,2})-(\d{1,2})|(\d{1,2})[-/](\d{1,2})(?:[-/](\d{4}))?)\b(?![-/]\d)"
DATE_HINT_PATTERN = rf"\b(?:{WEEKDAY_NAMES}|{MONTH_NAMES}|today|tonight|tomorrow|tmr|next|this|last|following|after|before|weeks?|months?)\b|{NUMERIC_DATE_PATTERN}"
NUMBER_WORD_PATTERN = r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|an?|half|quarter|point)"
REMINDER_AMOUNT_PATTERN = rf"(?:[-+−]?(?:\d+(?:[,.]\d+)*(?:/\d+)?|\.\d+)|{NUMBER_WORD_PATTERN})"
REMINDER_QUANTITY_PATTERN = rf"{REMINDER_AMOUNT_PATTERN}(?:[ \t‐‑–—-]+(?:and|{REMINDER_AMOUNT_PATTERN}))*"
REMINDER_LEAD_PATTERN = rf"(?<![\w.+/−-])({REMINDER_QUANTITY_PATTERN})\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w)\s+before\b"
RECURRENCE_HINT_PATTERN = r"\b(?:every|repeat(?:s|ing)?|recurr(?:ing|ence)|daily|weekly|monthly|yearly|once|one[- ]off)\b"
WORD_CLOCK_PATTERN = r"\b(?:noon|midnight|midday)\b"
DURATION_HINT_PATTERN = r"\b(?:hours?|hrs?|minutes?|mins?|days?|weeks?|duration)\b|\b\d+(?:\.\d+)?\s*(?:hours?|hrs?|minutes?|mins?|days?|weeks?|[hm])\b"
TIME_HINT_PATTERN = r"\b\d{1,2}[:.]\d{2}|\b\d{1,2}\s*(?:am|pm)\b|\b(?:all|whole)[\s-]+day\b|\b(?:hours?|minutes?|hrs?|mins?|until|till|duration)\b" + "|" + WORD_CLOCK_PATTERN + "|" + DURATION_HINT_PATTERN
CLOCK_RANGE_PATTERN = re.compile(
    r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*[-–—]\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b",
    flags=re.IGNORECASE,
)


@dataclass
class PendingAction:
    events: list[CalendarEvent]
    expires_at: float
    action: str
    request_text: str
    token: str = ""
    calendars: list[CalendarInfo] = field(default_factory=list)
    series: bool = False
    deleted_resource: dict[str, object] | None = None


@dataclass
class PendingCalendarDeletion:
    calendar: CalendarInfo
    expires_at: float


@dataclass
class PendingReminderList:
    reminders: list[ScheduledReminder]
    expires_at: float


@dataclass
class PendingEventDraft:
    request_text: str
    now: datetime
    expires_at: float


@dataclass
class PendingIntent:
    request_text: str
    token: str
    expires_at: float


pending_intents: dict[int, PendingIntent] = {}
pending_event_drafts: dict[int, PendingEventDraft] = {}
pending_media: dict[int, tuple[str, float]] = {}
standalone_deliveries_in_flight: set[tuple[int, int]] = set()
delivered_standalone_reminders: dict[tuple[int, int], float] = {}
reminder_delivery_history: dict[tuple[int, int], tuple[float, ScheduledReminder]] = {}
processed_message_updates: dict[tuple[int, int], float] = {}
last_reminder_scan: dict[int, int] = {}
last_independent_sweep_bucket: int | None = None


async def _ledger():
    return await asyncio.to_thread(get_ledger)


async def _ledger_call(store, op, key="", owner="", kind="", state="", ttl=86400):
    return await asyncio.to_thread(store.call, op, key, str(owner), kind, state, ttl)


async def _claim_delivery(store, key, owner, kind):
    """Return claimed/delivered/uncertain; retry only definite rejections."""
    if await _ledger_call(store, "claim", key, owner, kind, ttl=9*86400):
        return "claimed"
    state = await _ledger_call(store, "get", key)
    return "delivered" if state in {"delivered", "delivered_late"} else "uncertain"


async def _record_delivery(store, key, owner, kind, state):
    await _ledger_call(store, "set", key, owner, kind, state, ttl=9*86400)


@dataclass
class PendingEventConflict:
    event: ParsedEvent | ParsedEdit
    request_text: str
    now: datetime
    token: str
    expires_at: float
    existing: CalendarEvent | None = None
    series: bool = False
    suggestions: list[ParsedEvent | ParsedEdit] = field(default_factory=list)


@dataclass
class ConversationContext:
    events: list[CalendarEvent]
    expires_at: float


recent_events: dict[int, ConversationContext] = {}
recent_event_lists: dict[int, ConversationContext] = {}
media_requests: dict[int, float] = {}
media_previews: dict[int, PendingEventConflict] = {}
pending_event_conflicts: dict[int, PendingEventConflict] = {}
pending_actions: dict[int, PendingAction] = {}
pending_calendar_deletions: dict[int, PendingCalendarDeletion] = {}
recent_reminder_lists: dict[int, PendingReminderList] = {}
pending_group_schedule_dates: dict[tuple[int, int], tuple[int, float]] = {}
_settings: Settings | None = None
_telegram: TelegramClient | None = None
_calendars: dict[int, CalendarClient] | None = None
_parser: GroqParser | None = None
_cron_client: CronJobClient | None = None


# Each private input owns its async continuations until a newer valid input arrives.
conversation_turns: dict[int, object] = {}
active_conversation_turn: ContextVar[tuple[int, object] | None] = ContextVar("active_conversation_turn", default=None)


def _turn_is_current(chat_id: int) -> bool:
    active = active_conversation_turn.get()
    return active is None or active[0] != chat_id or conversation_turns.get(chat_id) is active[1]


pending_batches: dict[int, PendingBatch] = {}
batch_requests: dict[int, object] = {}

def _private_callback_is_current(chat_id: int, data: str) -> bool:
    parts = data.split(":", 2)
    if len(parts) != 3:
        return False
    store = {"batch": pending_batches, "media": media_previews, "conflict": pending_event_conflicts,
             "select": pending_actions, "created": pending_actions, "delete": pending_actions}.get(parts[0])
    pending = store.get(chat_id) if store is not None else None
    return bool(pending and pending.token == parts[1] and pending.expires_at > time.monotonic())


def _conversation_handler(*, callback=False):
    def decorate(handler):
        @wraps(handler)
        async def run(chat_id, *args, **kwargs):
            if callback:
                data = args[1] if len(args) > 1 else kwargs.get("data", "")
                if not _private_callback_is_current(chat_id, data):
                    return await handler(chat_id, *args, **kwargs)
            active = active_conversation_turn.get()
            if active and active[0] == chat_id:
                if _turn_is_current(chat_id):
                    return await handler(chat_id, *args, **kwargs)
                return
            marker = object()
            conversation_turns[chat_id] = marker
            reset = active_conversation_turn.set((chat_id, marker))
            try:
                return await handler(chat_id, *args, **kwargs)
            finally:
                active_conversation_turn.reset(reset)
                if conversation_turns.get(chat_id) is marker:
                    conversation_turns.pop(chat_id, None)
        return run
    return decorate


def dependencies() -> tuple[Settings, TelegramClient, dict[int, CalendarClient], GroqParser, CronJobClient | None]:
    global _settings, _telegram, _calendars, _parser, _cron_client
    if _settings is None or _telegram is None or _calendars is None or _parser is None:
        # Construct the complete dependency graph locally. Publishing globals
        # one at a time leaves a poisoned partial state if OAuth or discovery
        # initialization raises, causing later requests to receive None values.
        settings = get_settings()
        telegram = TelegramClient(settings.telegram_bot_token)
        calendars = {
            account.telegram_user_id: CalendarClient(settings, account)
            for account in settings.calendar_accounts
        }
        parser = GroqParser(settings.groq_api_key, settings.groq_model)
        cron_client = None
        if settings.cron_job_api_key and settings.service_base_url:
            cron_client = CronJobClient(
                settings.cron_job_api_key, settings.service_base_url,
                settings.scheduler_secret, settings.user_timezone,
            )
        _settings, _telegram, _calendars, _parser, _cron_client = (
            settings, telegram, calendars, parser, cron_client,
        )
    return _settings, _telegram, _calendars, _parser, _cron_client


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "commit": os.getenv("RENDER_GIT_COMMIT", "unknown")}


@app.post("/webhook")
async def webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)) -> dict[str, bool]:
    try:
        settings, telegram, calendars, parser, cron = dependencies()
    except ConfigurationError:
        logger.exception("Invalid configuration")
        raise HTTPException(status_code=503, detail="Service is not configured")
    if not valid_webhook_secret(x_telegram_bot_api_secret_token, settings.telegram_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    update = await request.json()
    # Only the authenticated private owner can load or consume their own durable
    # state. Group, unrelated chats and unauthorized senders never access it.
    callback = update.get("callback_query") or {}
    incoming = callback.get("message", {}) if callback else (update.get("message") or {})
    sender = (callback if callback else incoming).get("from", {}).get("id")
    chat = incoming.get("chat", {})
    if (user_state.enabled() and type(sender) is int and sender in calendars
            and chat.get("type") == "private" and chat.get("id") == sender):
        stores = {
            "draft": (pending_event_drafts, PendingEventDraft),
            "preview": (media_previews, PendingEventConflict),
            "conflict": (pending_event_conflicts, PendingEventConflict),
            "action": (pending_actions, PendingAction),
            "calendar_delete": (pending_calendar_deletions, PendingCalendarDeletion),
            "reminders": (recent_reminder_lists, PendingReminderList),
            "events": (recent_events, ConversationContext),
            "event_list": (recent_event_lists, ConversationContext),
            "batch": (pending_batches, PendingBatch),
            "intent": (pending_intents, PendingIntent),
        }
        try:
            async with conversation_state.transaction(sender, stores, (("media_request", media_requests),)):
                return await _process_webhook(update, settings, telegram, calendars, parser, cron)
        except conversation_state.SnapshotSaveError:
            # Do not cause Telegram to retry a possibly successful calendar write.
            logger.warning("Could not persist follow-up state")
            await telegram.send_message(sender, "Follow-up controls could not be saved. Check your calendar before repeating any changes.")
            return {"ok": True}
        except Exception:
            logger.warning("Private state or webhook processing unavailable")
            raise HTTPException(status_code=503, detail="Private state unavailable") from None
    return await _process_webhook(update, settings, telegram, calendars, parser, cron)


async def _process_webhook(update, settings, telegram, calendars, parser, cron):
    callback = update.get("callback_query") or {}
    if callback:
        chat_id = callback.get("message", {}).get("chat", {}).get("id")
        sender_id = callback.get("from", {}).get("id")
        if callback.get("data", "").startswith(("dux:", "rux:")):
            if callback.get("message", {}).get("chat", {}).get("type") != "private" or chat_id != sender_id or sender_id not in calendars:
                await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
                return {"ok": True}
            try:
                if callback["data"].startswith("rux:"):
                    await daily_ux.reminder_callback(chat_id, callback.get("id", ""), callback["data"], telegram, settings, cron)
                else:
                    day = await daily_ux.durable_dashboard_day(chat_id, callback["data"])
                    if day is None:
                        await telegram.answer_callback_query(callback.get("id", ""), "This dashboard has expired.")
                    else:
                        await telegram.answer_callback_query(callback.get("id", ""))
                        await _show_today(chat_id, day, settings, telegram, calendars[sender_id], cron)
            except Exception:
                logger.exception("Daily dashboard callback failed")
                await telegram.send_message(chat_id, "Unable to complete that. Please try again.")
            return {"ok": True}
        if callback.get("data", "").startswith("intent:"):
            if callback.get("message", {}).get("chat", {}).get("type") != "private" or chat_id != sender_id or sender_id not in calendars:
                await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
                return {"ok": True}
            match = re.fullmatch(r"intent:([a-f0-9]{32}):(yes|no)", callback["data"])
            pending = pending_intents.get(chat_id)
            if not match or not pending or pending.token != match[1] or pending.expires_at <= time.monotonic():
                await telegram.answer_callback_query(callback.get("id", ""), "This suggestion expired or was already used.")
                return {"ok": True}
            pending_intents.pop(chat_id, None)
            await telegram.answer_callback_query(callback.get("id", ""))
            if match[2] == "yes":
                await handle_message(chat_id, pending.request_text, settings, telegram, calendars[sender_id], parser, cron)
            else:
                await telegram.send_message(chat_id, "No changes made. Tell me what you'd like instead.")
            return {"ok": True}
        if callback.get("data", "").startswith("batch:"):
            if callback.get("message", {}).get("chat", {}).get("type") != "private" or chat_id != sender_id or sender_id not in calendars:
                await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
                return {"ok": True}
            await handle_batch_callback(chat_id, callback.get("id", ""), callback["data"], telegram, calendars[sender_id])
            return {"ok": True}
        if callback.get("data", "").startswith("ux:"):
            if callback.get("message", {}).get("chat", {}).get("type") != "private" or chat_id != sender_id or sender_id not in calendars:
                await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
                return {"ok": True}
            try:
                await handle_private_ux_callback(chat_id, callback.get("id", ""), callback["data"],
                                                 settings, telegram, calendars[sender_id], parser, cron)
            except Exception:
                logger.exception("Private interface callback failed")
                await telegram.send_message(chat_id, "Unable to complete that. Check your calendar before retrying.")
            return {"ok": True}
        if callback.get("data", "").startswith(("conflict:", "select:", "help:", "created:", "delete:", "media:")):
            if callback.get("message", {}).get("chat", {}).get("type") != "private" or chat_id != sender_id or sender_id not in calendars:
                await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
                return {"ok": True}
            try:
                current_callback = _private_callback_is_current(chat_id, callback["data"])
                if current_callback or callback["data"].startswith("help:"):
                    pending_batches.pop(chat_id, None)
                    batch_requests.pop(chat_id, None)
                    if callback["data"].startswith("help:") and (chat_id in pending_media or chat_id in media_requests):
                        conversation_turns.pop(chat_id, None)
                    pending_media.pop(chat_id, None)
                    if not callback["data"].startswith("media:"):
                        if chat_id in media_requests:
                            pending_event_drafts.pop(chat_id, None)
                        media_requests.pop(chat_id, None)
                        media_previews.pop(chat_id, None)
                if callback["data"].startswith("media:"):
                    await handle_media_callback(chat_id, callback.get("id", ""), callback["data"], settings, telegram, calendars[sender_id])
                elif callback["data"].startswith("help:"):
                    topic = callback["data"].removeprefix("help:")
                    await telegram.answer_callback_query(callback.get("id", ""))
                    if topic == "menu" or topic in HELP_TOPICS:
                        await _send_help(chat_id, telegram, topic)
                elif callback["data"].startswith("select:"):
                    await handle_selection_callback(chat_id, callback.get("id", ""), callback["data"], settings, telegram, calendars[sender_id], parser, cron)
                elif callback["data"].startswith("created:"):
                    await handle_created_callback(chat_id, callback.get("id", ""), callback["data"], telegram, calendars[sender_id])
                elif callback["data"].startswith("delete:"):
                    await handle_delete_callback(chat_id, callback.get("id", ""), callback["data"], telegram, calendars[sender_id])
                else:
                    await handle_conflict_callback(chat_id, callback.get("id", ""), callback["data"], settings, telegram, calendars[sender_id])
            except Exception:
                logger.exception("Failed handling private callback chat_id=%s", chat_id)
                await telegram.send_message(chat_id, "Sorry, I couldn't complete that. Please check your calendar before trying again.")
            return {"ok": True}
        if chat_id != settings.telegram_group_id or sender_id not in calendars:
            await telegram.answer_callback_query(callback.get("id", ""), "Not available here.")
            return {"ok": True}
        try:
            await handle_schedule_callback(
                chat_id, sender_id, callback.get("id", ""), callback.get("data", ""),
                settings, telegram, calendars,
            )
        except Exception:
            logger.exception("Failed handling Telegram callback chat_id=%s", chat_id)
            await telegram.send_message(chat_id, "Sorry, I couldn't complete that. Please try again.")
        return {"ok": True}
    message = update.get("message") or {}
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    sender_id = message.get("from", {}).get("id")
    first_name = (message.get("from", {}).get("first_name") or "").strip()
    text = (message.get("text") or "").strip()
    calendar = calendars.get(sender_id)
    has_media = any(message.get(key) for key in ("voice", "audio", "photo", "document", "video", "video_note", "animation", "sticker"))
    if not chat_id or (not text and not has_media):
        return {"ok": True}
    if chat.get("type") in {"group", "supergroup"} and chat_id != settings.telegram_group_id:
        return {"ok": True}
    if calendar is None:
        await telegram.send_message(chat_id, _unauthorised_message())
        return {"ok": True}
    update_id = update.get("update_id")
    if isinstance(update_id, int):
        now = time.monotonic()
        for key, expiry in list(processed_message_updates.items()):
            if expiry <= now:
                processed_message_updates.pop(key, None)
        key = (chat_id, update_id)
        store = await _ledger()
        if store and not await _ledger_call(store, "claim", ledger_key("update", chat_id, update_id), chat_id, "update"):
            return {"ok": True}
        if key in processed_message_updates:
            return {"ok": True}
        if len(processed_message_updates) >= 10000:
            processed_message_updates.pop(next(iter(processed_message_updates)))
        # Record before awaiting: a failed response may follow a successful write.
        processed_message_updates[key] = now + 86400
    try:
        if chat.get("type") in {"group", "supergroup"}:
            if text:
                await handle_group_schedule(chat_id, sender_id, text, settings, telegram, calendars)
            return {"ok": True}
        if chat.get("type") != "private" or chat_id != sender_id:
            return {"ok": True}
        if has_media:
            pending_intents.pop(chat_id, None)
            pending_batches.pop(chat_id, None)
            batch_requests.pop(chat_id, None)
            conversation_turns.pop(chat_id, None)
            await handle_media_message(chat_id, message, settings, telegram, calendar, parser)
            return {"ok": True}
        pending_media.pop(chat_id, None)
        if text.lower() == "use media":
            if not media_previews.get(chat_id) and not (chat_id in media_requests and chat_id in pending_event_drafts):
                await telegram.send_message(chat_id, "No active event suggestion. Send a photo or voice note with event details, or type your request.")
                return {"ok": True}
            text = "add event" if chat_id in media_previews else "retry"
        if re.match(r"^/start(?:@\w+)?(?:\s|$)", text, flags=re.IGNORECASE):
            conversation_turns.pop(chat_id, None)
            pending_event_drafts.pop(chat_id, None)
            pending_event_conflicts.pop(chat_id, None)
            pending_actions.pop(chat_id, None)
            _clear_conversation(chat_id)
            await telegram.send_message(chat_id, _welcome_message(first_name))
            return {"ok": True}
        await handle_message(chat_id, text, settings, telegram, calendar, parser, cron)
    except Exception:
        logger.exception("Failed handling Telegram message chat_id=%s", chat_id)
        await telegram.send_message(chat_id, "Sorry, I couldn't complete that. Please try again.")
    return {"ok": True}


async def handle_media(chat_id: int, message: dict, settings: Settings, telegram: TelegramClient) -> tuple[str, float] | None:
    # A new input invalidates both previous previews and unrelated pending actions.
    for store in (pending_media, pending_event_drafts, pending_event_conflicts,
                  pending_actions, pending_calendar_deletions, recent_reminder_lists):
        store.pop(chat_id, None)
    for key, value in list(pending_media.items()):
        if value[1] <= time.monotonic():
            pending_media.pop(key, None)
    marker = ("", time.monotonic() + PENDING_TTL_SECONDS)
    pending_media[chat_id] = marker
    try:
        voice = message.get("voice")
        kind = "voice" if voice else "photo"
        info = voice or max(message["photo"], key=lambda photo: photo.get("width", 0) * photo.get("height", 0))
        limit = VOICE_LIMIT if voice else PHOTO_LIMIT
        if info.get("file_size", 0) > limit or (voice and voice.get("duration", 0) > 120):
            pending_media.pop(chat_id, None)
            await telegram.send_message(chat_id, "Please send a photo at most 4 MiB or a voice note at most 10 MiB and 2 minutes.")
            return
        data = await telegram.download_file(info["file_id"], limit)
        text = await interpret_media(data, kind, message.get("caption") or "", settings)
        # A newer message or callback can supersede a slow model response.
        if pending_media.get(chat_id) is not marker:
            return
        marker = (text, time.monotonic() + PENDING_TTL_SECONDS)
        pending_media[chat_id] = marker
        await telegram.send_message(chat_id, format_media_preview(text, photo=kind == "photo"), parse_mode="HTML")
        if pending_media.get(chat_id) is marker:
            return marker
    except Exception:
        # HTTP errors may include the bot token in the URL; do not log exceptions.
        if pending_media.get(chat_id) is marker:
            pending_media.pop(chat_id, None)
            await telegram.send_message(chat_id, "I couldn't read that media. Try a clearer photo or shorter voice note, or send the request as text.")


async def handle_group_schedule(
    chat_id: int,
    sender_id: int,
    text: str,
    settings: Settings,
    telegram: TelegramClient,
    calendars: dict[int, CalendarClient],
) -> None:
    """Serve full-detail, read-only schedules in the single allowed group."""
    lowered = text.lower()
    if daily_ux.is_shared_free_request(text):
        pending_group_schedule_dates.pop((chat_id, sender_id), None)
        if chat_id != settings.telegram_group_id or sender_id not in calendars or len(calendars) != 2:
            await telegram.send_message(chat_id, "Shared availability requires both configured users in the authorized group.")
            return
        now = datetime.now(settings.timezone)
        normalized = daily_ux.normalize_duration(lowered)
        try:
            target_day, minutes = _availability_request(normalized, settings, now)
            if "weekend" in normalized:
                if "next weekend" in normalized:
                    first = now.date() + timedelta(days=((5 - now.weekday()) % 7) + (7 if now.weekday() == 5 else 0))
                    days = 2
                else:
                    first = now.date() + timedelta(days=(5-now.weekday()) % 7 if now.weekday() != 6 else 0)
                    days = 1 if now.weekday() == 6 else 2
                if target_day is not None:
                    raise ValueError("Please choose a date or this weekend, not both.")
            else:
                first, days = (target_day, 1) if target_day is not None else (now.date(), 7)
        except ValueError as exc:
            await telegram.send_message(chat_id, str(exc))
            return
        try:
            a, b = await asyncio.gather(*(asyncio.to_thread(client.list_events_for_days, first, days) for client in calendars.values()))
        except Exception:
            await telegram.send_message(chat_id, "Shared availability unavailable. Both calendars must be accessible.")
            return
        await telegram.send_message(chat_id, "Both calendars — " + _format_free_slots(a + b, settings, days, first, minutes))
        return
    pending_key = (chat_id, sender_id)
    if _telegram_command(text) == "help":
        pending_group_schedule_dates.pop(pending_key, None)
        buttons = [[{"text": f"@{account.telegram_username or account.telegram_user_id}",
                     "callback_data": f"schedule:user:{account.telegram_user_id}"}]
                   for account in settings.calendar_accounts]
        await telegram.send_message(chat_id,
            "Group help — read-only schedules\n\n"
            "when are we both free for two hours this weekend? — shared time only\n"
            "/schedule — choose a person and date\n"
            "/schedule @username tomorrow — replace @username with a person below\n"
            "check my schedule on 19 September\n\n"
            "Use Yesterday / Tomorrow to step from the displayed date, Pick date to enter another date, "
            "or Change person to compare schedules. Send /help anytime.", {"inline_keyboard": buttons})
        return
    pending = pending_group_schedule_dates.get(pending_key)
    if pending and (pending[1] <= time.monotonic() or lowered.startswith("/")):
        pending_group_schedule_dates.pop(pending_key, None)
        pending = None
    if pending:
        day = (
            datetime.now(settings.timezone).date() + timedelta(days=1)
            if "tomorrow" in lowered or "tmr" in lowered
            else datetime.now(settings.timezone).date() if "today" in lowered
            else _calendar_date_from_text(lowered, settings) or _upcoming_weekday_from_text(lowered, settings)
        )
        if day is None:
            await telegram.send_message(chat_id, "I couldn't read that date. Reply with something like 19 September.", {"force_reply": True})
            return
        pending_group_schedule_dates.pop(pending_key, None)
        target = settings.account_for(pending[0])
        if target:
            await _send_group_schedule(chat_id, target, calendars[target.telegram_user_id], telegram, settings, day)
        return
    if re.fullmatch(r"/schedule(?:@\w+)?", lowered.strip()):
        buttons = [[{
            "text": f"@{account.telegram_username or account.telegram_user_id}",
            "callback_data": f"schedule:user:{account.telegram_user_id}",
        }] for account in settings.calendar_accounts]
        await telegram.send_message(chat_id, "Whose schedule?", {"inline_keyboard": buttons})
        return
    if not any(word in lowered for word in LIST_WORDS):
        await telegram.send_message(chat_id, "Group access is read-only. Ask me to check a schedule.")
        return
    mentioned = [
        account for account in settings.calendar_accounts
        if account.telegram_username and re.search(rf"(?<!\w)@{re.escape(account.telegram_username)}(?!\w)", lowered)
    ]
    if len(mentioned) > 1:
        await telegram.send_message(chat_id, "Please check one person's schedule at a time.")
        return
    target = mentioned[0] if mentioned else settings.account_for(sender_id)
    if target is None:
        await telegram.send_message(chat_id, _unauthorised_message())
        return

    calendar = calendars[target.telegram_user_id]
    explicit_day = _calendar_date_from_text(lowered, settings)
    weekday = _upcoming_weekday_from_text(lowered, settings)
    if "tomorrow" in lowered or "tmr" in lowered or explicit_day or weekday:
        day = explicit_day or weekday or (datetime.now(settings.timezone).date() + timedelta(days=1))
    elif "today" in lowered:
        day = datetime.now(settings.timezone).date()
    else:
        day = None
    await _send_group_schedule(chat_id, target, calendar, telegram, settings, day)


async def _send_group_schedule(chat_id, target, calendar, telegram, settings, day=None) -> None:
    if day:
        events = await asyncio.to_thread(calendar.list_events_for_day, day)
        heading = f"@{target.telegram_username or target.telegram_user_id} — {day:%A, %d %B}"
    else:
        events = await asyncio.to_thread(calendar.list_events, 7)
        heading = f"@{target.telegram_username or target.telegram_user_id} — upcoming events"
    body = "\n\n".join(_format_event_listing(event, index=index) for index, event in enumerate(events, 1))
    anchor = day or datetime.now(settings.timezone).date()
    target_id = target.telegram_user_id
    buttons = [[
        {"text": label, "callback_data": f"schedule:day:{target_id}:{date.fromordinal(anchor.toordinal() + offset).isoformat()}"}
        for label, offset in (("Yesterday", -1), ("Tomorrow", 1))
        if date.min.toordinal() <= anchor.toordinal() + offset <= date.max.toordinal()
    ], [
        {"text": "Pick date", "callback_data": f"schedule:day:{target_id}:specific"},
        {"text": "Change person", "callback_data": f"schedule:people:{day.isoformat() if day else 'week'}"},
    ]]
    await telegram.send_message(chat_id, f"{heading}:\n\n{body or 'No events.'}", {"inline_keyboard": buttons})


async def handle_schedule_callback(
    chat_id: int,
    sender_id: int,
    callback_id: str,
    data: str,
    settings: Settings,
    telegram: TelegramClient,
    calendars: dict[int, CalendarClient],
) -> None:
    await telegram.answer_callback_query(callback_id)
    people_match = re.fullmatch(r"schedule:people:(\d{4}-\d{2}-\d{2}|week)", data)
    if people_match:
        value = people_match.group(1)
        if value != "week":
            try:
                date.fromisoformat(value)
            except ValueError:
                return
        pending_group_schedule_dates.pop((chat_id, sender_id), None)
        buttons = [[{
            "text": f"@{account.telegram_username or account.telegram_user_id}",
            "callback_data": f"schedule:user:{account.telegram_user_id}:{value}",
        }] for account in settings.calendar_accounts if account.telegram_user_id in calendars]
        await telegram.send_message(chat_id, "Whose schedule?", {"inline_keyboard": buttons})
        return
    user_match = re.fullmatch(r"schedule:user:(\d+)(?::(\d{4}-\d{2}-\d{2}|week))?", data)
    if user_match:
        target_id = int(user_match.group(1))
        if target_id not in calendars:
            return
        if user_match.group(2):
            await _show_selected_schedule(chat_id, sender_id, target_id, user_match.group(2), settings, telegram, calendars)
            return
        pending_group_schedule_dates.pop((chat_id, sender_id), None)
        buttons = [[
            {"text": "Today", "callback_data": f"schedule:day:{target_id}:today"},
            {"text": "Tomorrow", "callback_data": f"schedule:day:{target_id}:tomorrow"},
        ], [
            {"text": "Specific date", "callback_data": f"schedule:day:{target_id}:specific"},
        ]]
        await telegram.send_message(chat_id, "Which day?", {"inline_keyboard": buttons})
        return
    day_match = re.fullmatch(r"schedule:day:(\d+):(today|tomorrow|week|specific|\d{4}-\d{2}-\d{2})", data)
    if not day_match or int(day_match.group(1)) not in calendars:
        return
    target = settings.account_for(int(day_match.group(1)))
    choice = day_match.group(2)
    if target is None:
        return
    if choice == "specific":
        pending_group_schedule_dates[(chat_id, sender_id)] = (target.telegram_user_id, time.monotonic() + PENDING_TTL_SECONDS)
        await telegram.send_message(chat_id, "Reply with a date, for example: 19 September", {"force_reply": True})
        return
    if choice not in {"today", "tomorrow"}:
        await _show_selected_schedule(chat_id, sender_id, target.telegram_user_id, choice, settings, telegram, calendars)
        return
    pending_group_schedule_dates.pop((chat_id, sender_id), None)
    day = datetime.now(settings.timezone).date() + timedelta(days=1 if choice == "tomorrow" else 0)
    await _send_group_schedule(chat_id, target, calendars[target.telegram_user_id], telegram, settings, day)


async def _show_selected_schedule(chat_id, sender_id, target_id, value, settings, telegram, calendars):
    try:
        day = None if value == "week" else date.fromisoformat(value)
    except ValueError:
        return
    target = settings.account_for(target_id)
    if target is None:
        return
    pending_group_schedule_dates.pop((chat_id, sender_id), None)
    await _send_group_schedule(chat_id, target, calendars[target_id], telegram, settings, day)


def _reminder_notification(text, due_at, delayed=False):
    if not delayed:
        return f"⏰ {text}"
    return f"⏰ Delayed reminder (originally due {_format_time(due_at)}):\n{text}"


async def _send_calendar_reminder(telegram_user_id, calendar, reminder, telegram, store, now):
    delayed = in_catchup_window(reminder.due_at, now)
    if event_expired(reminder, now) or (delayed and not store):
        return
    if delayed and not await asyncio.to_thread(calendar.current_reminder_matches, reminder):
        return
    text = reminder.reminder.message or (f"Reminder: {reminder.event_title} starts at {_format_time(reminder.due_at + timedelta(minutes=reminder.reminder.minutes_before or 0))}" if reminder.event_title else "Reminder")
    key = ledger_key("event", telegram_user_id, reminder.calendar_id, reminder.event_id,
                     reminder.reminder.reminder_id, reminder.due_at.astimezone(timezone.utc).isoformat())
    decision = await _claim_delivery(store, key, telegram_user_id, "event") if store else "claimed"
    if decision not in {"claimed", "delivered"}:
        return
    if decision == "claimed":
        try:
            await telegram.send_message(telegram_user_id, _reminder_notification(text, reminder.due_at, delayed),
                                        await daily_ux.durable_reminder_buttons(telegram_user_id, text))
        except Exception as exc:
            if store:
                await _record_delivery(store, key, telegram_user_id, "event",
                                       "retry" if is_definite_rejection(exc) else "uncertain")
            raise
        if store:
            await _record_delivery(store, key, telegram_user_id, "event", "delivered_late" if delayed else "delivered")
    # Recheck before marking a delayed event in case the user moved or removed it while the alert was sent.
    if not delayed or await asyncio.to_thread(calendar.current_reminder_matches, reminder):
        await asyncio.to_thread(calendar.mark_reminder_sent, reminder.event_id, reminder.reminder.reminder_id, reminder.calendar_id)


def _standalone_occurrence_key(owner, job_id, due_at):
    return ledger_key("standalone", owner, job_id, due_at.astimezone(timezone.utc).isoformat() if due_at else "legacy")


async def _recover_independent_reminders(settings, telegram, calendars, cron, store, now):
    """Budget a sparse provider scan, never relying on a truncated title to send."""
    global last_independent_sweep_bucket
    bucket = int(now.timestamp()) // SWEEP_BUCKET_SECONDS
    if last_independent_sweep_bucket == bucket:
        return
    # A failed provider request still consumes its bucket's API budget. Durable
    # claim also prevents duplicate sweeps after a restart.
    last_independent_sweep_bucket = bucket
    claim = ledger_key("independent-recovery-sweep", bucket)
    if not await _ledger_call(store, "claim", claim, "0", "recovery_sweep", ttl=3 * SWEEP_BUCKET_SECONDS):
        return
    failed = False
    inspected = 0
    try:
        candidates = await cron.recovery_candidates(set(calendars), now)
        for candidate in candidates:
            if inspected >= MAX_JOBS_PER_SWEEP:
                break
            if candidate.owner not in calendars or not in_catchup_window(candidate.due_at, now):
                continue
            durable_key = _standalone_occurrence_key(candidate.owner, candidate.job_id, candidate.due_at)
            state = await _ledger_call(store, "get", durable_key)
            # Claims and uncertain sends may already have reached Telegram. A
            # delivered weekly occurrence needs no cleanup.
            if state not in (None, "retry", "delivered", "delivered_late"):
                continue
            if candidate.recurrence and state in {"delivered", "delivered_late"}:
                continue
            key = (candidate.owner, candidate.job_id)
            if key in standalone_deliveries_in_flight:
                continue
            standalone_deliveries_in_flight.add(key)
            inspected += 1
            try:
                payload = await cron.recovery_payload(candidate, now)
                if payload:
                    await _deliver_standalone_reminder(payload, settings, telegram, calendars, cron,
                                                       recovery=True, verified=True, locked=True, store=store)
            except Exception:
                failed = True
                # Do not log HTTP exceptions, which may include private URLs.
                logger.warning("Could not reconcile an independent reminder")
            finally:
                standalone_deliveries_in_flight.discard(key)
    except Exception:
        failed = True
        logger.warning("Independent reminder catch-up listing unavailable")
    status = ("Some checks failed at " if failed else "Completed at ") + timestamp_text(int(now.timestamp()))
    for owner in calendars:
        await _ledger_call(store, "set", ledger_key("independent-recovery-status", owner),
                           owner, "recovery_scan", status, ttl=9*86400)


async def _safe_independent_recovery(settings, telegram, calendars, cron, store, now):
    try:
        await _recover_independent_reminders(settings, telegram, calendars, cron, store, now)
    except Exception:
        # Ancillary catch-up failures must not auto-disable the fixed event job.
        logger.warning("Independent reminder catch-up failed")


async def _post_scan_observations(settings, telegram, calendars, cron, store, now):
    async def personal_checks():
        local_now = now.astimezone(getattr(settings, "timezone", timezone.utc))
        for owner, calendar in calendars.items():
            try:
                await personal.scheduled(owner, settings, telegram, calendar, local_now)
            except Exception:
                logger.warning("Personal agenda/clash observation unavailable")
    if cron and store:
        await asyncio.gather(_safe_independent_recovery(settings, telegram, calendars, cron, store, now), personal_checks())
    else:
        await personal_checks()


@app.post("/scheduled/reminders")
async def scheduled_reminders(authorization: str | None = Header(default=None)) -> Response:
    settings, telegram, calendars, _, cron = dependencies()
    if authorization != f"Bearer {settings.scheduler_secret}":
        raise HTTPException(status_code=401, detail="Invalid scheduler secret")
    store = await _ledger()
    now = datetime.now(timezone.utc)
    first_failure = None
    for telegram_user_id, calendar in calendars.items():
        scan_failed = False
        try:
            reminders = await asyncio.to_thread(calendar.due_reminders)
        except Exception as exc:
            reminders = []
            first_failure = first_failure or exc
            scan_failed = True
        for reminder in reminders:
            try:
                await _send_calendar_reminder(telegram_user_id, calendar, reminder, telegram, store, now)
            except Exception as exc:
                first_failure = first_failure or exc
                scan_failed = True
        if not scan_failed:
            last_reminder_scan[telegram_user_id] = int(time.time())
            if store:
                await _ledger_call(store, "set", ledger_key("scan", telegram_user_id),
                                   telegram_user_id, "scan", "successful", ttl=9*86400)
    if first_failure:
        if cron and store:
            # The event scan has already failed; still give independent
            # reminders their separate chance rather than starving them.
            await _safe_independent_recovery(settings, telegram, calendars, cron, store, now)
        raise first_failure
    background = BackgroundTask(_post_scan_observations, settings, telegram, calendars, cron, store, now)
    # Ordinary event status reaches the scheduler promptly even if the sparse
    # recovery sweep needs provider/API round trips afterwards.
    return Response(status_code=204, background=background)


@app.post("/scheduled/daily-agenda")
async def scheduled_daily_agenda(authorization: str | None = Header(default=None)) -> Response:
    settings, telegram, calendars, _, _ = dependencies()
    if authorization != f"Bearer {settings.scheduler_secret}":
        raise HTTPException(status_code=401, detail="Invalid scheduler secret")
    for telegram_user_id, calendar in calendars.items():
        events = await asyncio.to_thread(calendar.list_events, 1)
        lines = [_format_event_listing(event, bullet=True) for event in events]
        await telegram.send_message(telegram_user_id, "☀️ Today's agenda:\n\n" + ("\n\n".join(lines) if lines else "No upcoming events today."))
    return Response(status_code=204)


@app.post("/scheduled/standalone-reminder")
async def scheduled_standalone_reminder(request: Request, authorization: str | None = Header(default=None)) -> Response:
    settings, telegram, calendars, _, cron = dependencies()
    if authorization != f"Bearer {settings.scheduler_secret}":
        raise HTTPException(status_code=401, detail="Invalid scheduler secret")
    payload = await request.json()
    return await _deliver_standalone_reminder(payload, settings, telegram, calendars, cron)


async def _deliver_standalone_reminder(payload, settings, telegram, calendars, cron, *,
                                       recovery=False, verified=False, locked=False, store=None):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid standalone reminder")
    try:
        telegram_user_id = int(payload.get("telegram_user_id", 0))
        job_id = int(payload.get("job_id", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid standalone reminder")
    message = str(payload.get("message", "")).strip()
    if telegram_user_id not in calendars or not message or not job_id:
        raise HTTPException(status_code=400, detail="Invalid standalone reminder")
    retention_seconds = 86400
    due_at = None
    if payload.get("recurrence") not in (None, "weekly") or (payload.get("recurrence") and "due_at" not in payload):
        raise HTTPException(status_code=400, detail="Invalid recurrence")
    if "due_at" in payload:
        try:
            due_at = datetime.fromisoformat(payload["due_at"])
            if due_at.tzinfo is None:
                raise ValueError("Missing timezone")
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid reminder due time")
        if payload.get("recurrence") == "weekly":
            due_at = due_at.astimezone(getattr(settings, "timezone", due_at.tzinfo))
        now = datetime.now(due_at.tzinfo)
        due_at = occurrence_due(due_at, now, payload.get("recurrence"))
        deadline = due_at + (RECOVERY_HORIZON if recovery else DIRECT_WINDOW)
        if now < due_at or now > deadline:
            return Response(status_code=204)
        retention_seconds = (deadline - now).total_seconds() + 60
    for key, expiry in list(delivered_standalone_reminders.items()):
        if expiry <= time.monotonic():
            delivered_standalone_reminders.pop(key, None)
    key = (telegram_user_id, job_id)
    if not locked:
        if key in standalone_deliveries_in_flight:
            return Response(status_code=204)
        standalone_deliveries_in_flight.add(key)
    try:
        if not cron:
            raise HTTPException(status_code=503, detail="Independent reminders are not configured")
        recurrence = payload.get("recurrence")
        if not verified:
            valid = (await cron.is_current_reminder(job_id, telegram_user_id, message, payload.get("due_at"), recurrence="weekly")
                     if recurrence == "weekly" else await cron.is_current_reminder(job_id, telegram_user_id, message, payload.get("due_at")))
            if not valid:
                return Response(status_code=204)
        observed_delivery = reminder_delivery_history.get(key)
        if "due_at" in payload and observed_delivery and observed_delivery[1].due_at != due_at:
            # The remote update may have succeeded even if its response was lost.
            delivered_standalone_reminders.pop(key, None)
            reminder_delivery_history.pop(key, None)
        store = store or await _ledger()
        if recovery and (not verified or not store or due_at is None or not in_catchup_window(due_at, now)):
            return Response(status_code=204)
        durable_key = _standalone_occurrence_key(telegram_user_id, job_id, due_at)
        if key not in delivered_standalone_reminders and store:
            decision = await _claim_delivery(store, durable_key, telegram_user_id, "standalone")
            if decision == "delivered":
                delivered_standalone_reminders[key] = time.monotonic() + retention_seconds
            elif decision != "claimed":
                return Response(status_code=204)
        if key not in delivered_standalone_reminders:
            for history_key, (expiry, _) in list(reminder_delivery_history.items()):
                if expiry <= time.monotonic():
                    reminder_delivery_history.pop(history_key, None)
            observed = ScheduledReminder(event_id=f"cron:{job_id}", reminder=ReminderSpec(message=message),
                due_at=due_at if due_at is not None else datetime.now().astimezone(), standalone=True, recurrence=recurrence)
            try:
                await telegram.send_message(telegram_user_id, _reminder_notification(message, due_at, recovery),
                                            await daily_ux.durable_reminder_buttons(telegram_user_id, message))
            except Exception as exc:
                if store:
                    await _record_delivery(store, durable_key, telegram_user_id, "standalone",
                                           "retry" if is_definite_rejection(exc) else "uncertain")
                observed.status = "Failed (delivery not confirmed)"
                reminder_delivery_history[key] = (time.monotonic() + 86400, observed)
                raise
            if store:
                await _record_delivery(store, durable_key, telegram_user_id, "standalone", "delivered_late" if recovery else "delivered")
            observed.status = "Delivered (late)" if recovery else "Delivered"
            reminder_delivery_history[key] = (time.monotonic() + 86400, observed)
            delivered_standalone_reminders[key] = time.monotonic() + retention_seconds
        if cron and payload.get("recurrence") != "weekly":
            try:
                await cron.delete_reminder(job_id)
            except Exception:
                logger.warning("Delivered standalone reminder but could not delete its cron job")
                if recovery:
                    raise
    finally:
        if not locked:
            standalone_deliveries_in_flight.discard(key)
    return Response(status_code=204)


@_conversation_handler()
async def handle_media_message(chat_id, message, settings, telegram, calendar, parser):
    _clear_conversation(chat_id)
    for store in (pending_event_drafts, pending_event_conflicts, pending_actions, recent_reminder_lists, pending_calendar_deletions):
        store.pop(chat_id, None)
    caption = message.get("caption") or ""
    is_timetable = _timetable_text(caption) is not None
    document = message.get("document") or {}
    is_pdf = document.get("mime_type") == "application/pdf"
    if is_pdf or is_timetable:
        if is_timetable:
            try:
                bounds = timetable.caption_bounds(_timetable_text(caption))
            except ValueError:
                await telegram.send_message(chat_id,"For a recurring media timetable, include exact date bounds in the caption, e.g. timetable 2027-01-04 to 2027-03-01.")
                return
        else:
            bounds = None
        if not is_timetable and _batch_text(caption) is None:
            await telegram.send_message(chat_id, "For PDF imports, caption a selectable-text PDF 'batch' or 'timetable'.")
            return
        image = message.get("photo") or document.get("mime_type") in {"image/jpeg","image/png","image/webp"}
        if not is_pdf and not image:
            await telegram.send_message(chat_id, "Send a timetable screenshot or selectable-text PDF with caption 'timetable'.")
            return
        marker = object()
        batch_requests[chat_id] = marker
        try:
            if is_pdf:
                if document.get("file_size",0)>PDF_LIMIT:
                    raise ValueError("Oversized PDF")
                data = await telegram.download_file(document["file_id"],PDF_LIMIT)
                extracted = await asyncio.to_thread(extract_pdf,data)
                supplied = (_timetable_text(caption) if is_timetable else _batch_text(caption)) or ""
                source = supplied+"\nPDF text:\n"+extracted
                if len(source)>8000:
                    raise ValueError("Too much PDF content")
                await _prepare_batch(chat_id,source,settings,telegram,parser,marker,recurring=is_timetable,source=True,bounds=bounds)
            else:
                media = message["photo"][-1] if message.get("photo") else document
                mime = "image/jpeg" if message.get("photo") else document.get("mime_type")
                model = getattr(settings,"groq_vision_model",None)
                if not model:
                    raise ValueError("Vision unavailable")
                limit = PHOTO_LIMIT if message.get("photo") else 10*1024*1024
                if media.get("file_size",0)>limit:
                    raise ValueError("Oversized image")
                data = await telegram.download_file(media["file_id"],limit)
                await _prepare_batch(chat_id,_timetable_text(caption),settings,telegram,parser,marker,data,mime,model,recurring=True,source=True,bounds=bounds)
        except Exception:
            if batch_requests.get(chat_id) is marker and _turn_is_current(chat_id):
                batch_requests.pop(chat_id,None)
                await telegram.send_message(chat_id,"Couldn't read that timetable. Use a clear image or selectable-text PDF under 5 MiB and 10 pages, with explicit dates and times. No events were added.")
        return
    media = message.get("voice") or message.get("audio")
    image = False
    mime_type = None
    if not media and message.get("photo"):
        media = message["photo"][-1]
        image, mime_type = True, "image/jpeg"
    if not media and message.get("document"):
        document = message["document"]
        mime_type = document.get("mime_type")
        if mime_type in {"image/jpeg", "image/png", "image/webp"}:
            media, image = document, True
    if not media:
        await telegram.send_message(chat_id, "Send a voice note, audio file, or JPEG/PNG/WebP image of an appointment or invitation. For selectable-text PDFs, use caption 'batch' or 'timetable'. Videos are not supported.")
        return
    if media.get("file_size", 0) > 10 * 1024 * 1024 or media.get("duration", 0) > 300:
        await telegram.send_message(chat_id, "Please send a file under 10 MiB and audio no longer than 5 minutes.")
        return
    vision_model = getattr(settings, "groq_vision_model", None)
    if image and not vision_model:
        await telegram.send_message(chat_id, "Image suggestions need GROQ_VISION_MODEL configured with a vision-capable Groq model. You can type the event details instead.")
        return
    if image and _batch_text(message.get("caption") or "") is not None:
        original = object()
        batch_requests[chat_id] = original
        try:
            # Same image limits as regular photo import; no writes before preview.
            limit = PHOTO_LIMIT if message.get("photo") else 10 * 1024 * 1024
            data = await telegram.download_file(media["file_id"], limit)
            if batch_requests.get(chat_id) is not original:
                return
            await _prepare_batch(chat_id, _batch_text(message.get("caption") or ""), settings, telegram,
                                 parser, original, data, mime_type, vision_model)
        except Exception:
            if batch_requests.get(chat_id) is original:
                batch_requests.pop(chat_id, None)
                await telegram.send_message(chat_id, "Couldn't read the batch image. No event was added.")
        return
    original_preview = None
    try:
        if message.get("photo") or message.get("voice"):
            original_preview = await handle_media(chat_id, message, settings, telegram)
            if not original_preview or pending_media.get(chat_id) is not original_preview or not original_preview[0]:
                return
            content = original_preview[0] + "\nCaption: " + (message.get("caption") or "")
        else:
            original_preview = ("", time.monotonic() + PENDING_TTL_SECONDS)
            pending_media[chat_id] = original_preview
            data = await telegram.download_media(media["file_id"])
            caption = (message.get("caption") or "").strip()
            content = caption
            if not image:
                transcript = await asyncio.to_thread(parser.transcribe, data, media.get("file_name", "audio.mp3"),
                    getattr(settings, "groq_transcription_model", "whisper-large-v3-turbo"))
                content = f"Transcript: {transcript}\nCaption: {caption}"
            if not image:
                await telegram.send_message(chat_id, format_media_preview(content, photo=False), parse_mode="HTML")
        now = datetime.now(settings.timezone)
        suggestion = await asyncio.to_thread(parser.suggest_media_event, content, now, settings.user_timezone,
            data if image and not message.get("photo") else None, mime_type, vision_model)
        if original_preview is not None and pending_media.get(chat_id) is not original_preview:
            return
        if not suggestion.event_text or not suggestion.event_text.strip():
            await telegram.send_message(chat_id, "I couldn't identify a calendar event in that. Tell me what you'd like to schedule and when.")
            return
        media_requests[chat_id] = time.monotonic() + PENDING_TTL_SECONDS
        # Provider-generated content cannot opt out of the preview or conflict checks.
        request_text = re.sub(r"\badd\s+anyway\b", "add", suggestion.event_text, flags=re.I)
        await _add_event(chat_id, request_text, settings, telegram, calendar, parser, now)
    except Exception:
        if original_preview is not None and pending_media.get(chat_id) is not original_preview:
            return
        media_requests.pop(chat_id, None)
        media_previews.pop(chat_id, None)
        pending_event_drafts.pop(chat_id, None)
        # Do not log provider exceptions: their URLs or payloads may contain credentials/media.
        logger.warning("Media interpretation failed chat_id=%s", chat_id)
        await telegram.send_message(chat_id, "I couldn't read that media. Please resend it or type the event details. No event was added.")


@_conversation_handler(callback=True)
async def handle_media_callback(chat_id, callback_id, data, settings, telegram, calendar):
    match = re.fullmatch(r"media:([a-f0-9]{32}):(add|cancel)", data)
    preview = media_previews.get(chat_id)
    if not match or not preview or preview.token != match.group(1) or preview.expires_at <= time.monotonic():
        if preview and preview.expires_at <= time.monotonic():
            media_previews.pop(chat_id, None)
            media_requests.pop(chat_id, None)
        message = "This suggestion expired or was already used. Please send the media again."
        if callback_id:
            await telegram.answer_callback_query(callback_id, message)
        else:
            await telegram.send_message(chat_id, message)
        return
    media_previews.pop(chat_id, None)
    media_requests.pop(chat_id, None)
    if callback_id:
        await telegram.answer_callback_query(callback_id)
    if match.group(2) == "cancel":
        await telegram.send_message(chat_id, "Event suggestion cancelled.")
        return
    # Recheck the current calendar only after confirmation; source text cannot bypass overlaps.
    request_text = re.sub(r"\badd\s+anyway\b", "add", preview.request_text, flags=re.I)
    await _check_and_create_event(chat_id, preview.event, request_text, preview.now, telegram, calendar)


def _batch_text(text):
    match = re.match(r"^(?:/batch(?:@\w+)?|batch)(?::|\s+|$)", text.strip(), re.I)
    return text.strip()[match.end():].strip() if match else None


def _timetable_text(text):
    match = re.match(r"^(?:/timetable(?:@\w+)?|timetable)(?::|\s+|$)", text.strip(), re.I)
    return text.strip()[match.end():].strip() if match else None


async def _prepare_batch(chat_id, text, settings, telegram, parser, marker, data=None, mime=None, model=None, *, recurring=False, source=False, bounds=None):
    try:
        now = datetime.now(settings.timezone)
        if recurring:
            result = (await asyncio.to_thread(parser.suggest_timetable, text, now, settings.user_timezone, data, mime, model)
                      if source else timetable.parse_text(text))
            events = timetable.validate(result, now, settings.timezone, bounds)
        else:
            result = await asyncio.to_thread(parser.suggest_batch, text, now, settings.user_timezone, data, mime, model)
            events = validate_events(result, now, settings.timezone)
        lead = await preferences.default_reminder(chat_id)
        if lead and not _reminder_instructions(text):
            for event in events:
                event.reminders = [ReminderSpec(minutes_before=lead)]
    except ValueError as exc:
        if batch_requests.get(chat_id) is marker and _turn_is_current(chat_id):
            await telegram.send_message(chat_id, "Could not validate the timetable. Use exact first and last dates, start/end times, up to ten non-overlapping weekly rows, and no exceptions." if recurring else "Could not validate the batch. Please provide exact dates and times, up to ten non-overlapping one-off events.")
        return
    except Exception:
        if batch_requests.get(chat_id) is marker and _turn_is_current(chat_id):
            await telegram.send_message(chat_id, "Couldn't read that batch. No event was added.")
        return
    if batch_requests.get(chat_id) is not marker or not _turn_is_current(chat_id):
        return
    batch_requests.pop(chat_id, None)
    token = uuid4().hex
    pending_batches[chat_id] = PendingBatch(token, time.monotonic() + PENDING_TTL_SECONDS, events)
    rows = [f"{i}. {event.title} — {_format_event_range(event)}"
            + (f" at {event.location}" if event.location else "")
            + f" [{event.calendar_name or 'default'}]" + timetable.preview(event)
            + (" · " + _reminder_confirmation(event.reminders) if event.reminders else "")
            for i, event in enumerate(events, 1)]
    # Telegram messages have a 4096-character limit. Show all rows separately as needed.
    for row in rows:
        await telegram.send_message(chat_id, row)
        if not _turn_is_current(chat_id) or getattr(pending_batches.get(chat_id), "token", None) != token:
            return
    await telegram.send_message(chat_id, f"Add all {len(events)} events? I will check calendars and conflicts again. Confirm within 5 minutes.",
        {"inline_keyboard": [[{"text": "Add batch", "callback_data": f"batch:{token}:add"},
                              {"text": "Cancel", "callback_data": f"batch:{token}:cancel"}]]})


@_conversation_handler(callback=True)
async def handle_batch_callback(chat_id, callback_id, data, telegram, calendar):
    match = re.fullmatch(r"batch:([a-f0-9]{32}):(add|cancel)", data)
    pending = pending_batches.get(chat_id)
    if not match or not pending or pending.token != match[1] or pending.expires_at <= time.monotonic():
        await telegram.answer_callback_query(callback_id, "This batch expired or was already used.")
        return
    pending_batches.pop(chat_id, None)
    await telegram.answer_callback_query(callback_id)
    if match[2] == "cancel":
        await telegram.send_message(chat_id, "Batch cancelled. No events added.")
        return
    try:
        if any(event.recurrence for event in pending.events):
            targets = []
            for event in pending.events:
                target = await preferences.resolve_target(chat_id, calendar, event.calendar_name)
                if target is None or target.access_role not in {"owner", "writer"}:
                    raise ValueError(f"No writable calendar for {event.title}.")
                targets.append(target)
            targets = await asyncio.to_thread(timetable.preflight, calendar, pending.events, targets)
        elif any(not event.calendar_name for event in pending.events):
            default = await preferences.resolve_target(chat_id, calendar)
            if not default or default.access_role not in {"owner", "writer"}:
                raise ValueError("Default calendar unavailable.")
            targets = await asyncio.to_thread(preflight_batch, calendar, pending.events, default)
        else:
            targets = await asyncio.to_thread(preflight_batch, calendar, pending.events)
    except ValueError as exc:
        await telegram.send_message(chat_id, f"{exc} No events were added.")
        return
    except Exception:
        await telegram.send_message(chat_id, "Couldn't check the calendars. No events were added.")
        return
    saved = []
    for event, target in zip(pending.events, targets):
        if not _turn_is_current(chat_id):
            await telegram.send_message(chat_id, f"Batch interrupted. Confirmed saved: {len(saved)} of {len(pending.events)}.")
            return
        try:
            created = await asyncio.to_thread(calendar.create_event, event, target.calendar_id)
            saved.append(created.title)
        except Exception:
            await telegram.send_message(chat_id, f"Batch stopped. Confirmed saved: {', '.join(saved) or 'none'}. The write for {event.title} may be uncertain: check Calendar before retrying.")
            return
    await telegram.send_message(chat_id, f"Added {len(saved)} {'weekly series' if any(event.recurrence for event in pending.events) else 'events'} from the batch.")


def _clear_private_ux_conversation(chat_id):
    # Old async parses lose authority to update state after a menu navigation.
    active = active_conversation_turn.get()
    if not active or active[0] != chat_id:
        conversation_turns.pop(chat_id, None)
    _clear_conversation(chat_id)
    for store in (pending_event_drafts, pending_event_conflicts, pending_actions, recent_reminder_lists, pending_calendar_deletions):
        store.pop(chat_id, None)


async def handle_private_ux_callback(chat_id, callback_id, data, settings, telegram, calendar, parser, cron):
    parts = data.split(":")
    await telegram.answer_callback_query(callback_id)
    if len(parts) == 3 and parts[1] == "menu":
        action = parts[2]
        if action in {"today", "week", "tasks", "reminders", "settings", "help", "list"}:
            _clear_private_ux_conversation(chat_id)
            await handle_message(chat_id, "list" if action == "list" else "/" + action,
                                 settings, telegram, calendar, parser, cron)
        elif action == "home":
            _clear_private_ux_conversation(chat_id)
            await private_ux.menu(chat_id, telegram)
        elif action == "add":
            _clear_private_ux_conversation(chat_id)
            await telegram.send_message(chat_id, "Tell me the event, date and time or duration. For example:\nDinner Friday 7–9pm at La Pasta\nGym every Monday 8–9pm\nOr send a photo or voice note.")
        return
    if parts == ["ux", "settings", "calendar"]:
        await preferences.calendar_picker(chat_id, telegram, calendar)
        return
    cal_match = re.fullmatch(r"ux:cal:([a-f0-9]{32}):(\d{1,2})", data)
    if cal_match:
        if await preferences.select_calendar(chat_id, cal_match[1], int(cal_match[2]), telegram, calendar):
            await preferences.show_settings(chat_id, settings, telegram, calendar)
        return
    event_match = re.fullmatch(r"ux:event:([a-f0-9]{32}):(\d{1,2}):(edit|delete)", data)
    if event_match:
        event = await private_ux.select_event(chat_id, event_match[1], int(event_match[2]), calendar)
        if event is None:
            await telegram.send_message(chat_id, "That event or listing changed or expired. Send 'list' again.")
            return
        _clear_private_ux_conversation(chat_id)
        if event_match[3] == "delete":
            await _ask_delete_confirmation(chat_id, event, telegram, series=False)
        else:
            pending_actions[chat_id] = PendingAction([event], time.monotonic() + PENDING_TTL_SECONDS,
                                                      "created_edit", "", uuid4().hex)
            await telegram.send_message(chat_id, f"Change {event.title} — {_format_event_range(event)}?\nReply with a new time/date (e.g. Friday 4pm), or /cancel.")
        return
    undo_match = re.fullmatch(r"ux:undo:([a-f0-9]{32})", data)
    if undo_match:
        await private_ux.undo(chat_id, undo_match[1], calendar, cron, telegram)


def _clear_conversation(chat_id):
    for store in (recent_events, recent_event_lists, media_requests, media_previews, pending_media,
                  pending_batches, batch_requests, pending_intents):
        store.pop(chat_id, None)


def _remember_event(chat_id, event):
    recent_events[chat_id] = ConversationContext([event], time.monotonic() + PENDING_TTL_SECONDS)
    listing = recent_event_lists.get(chat_id)
    if listing:
        listing.events = [event if (item.event_id, item.calendar_id) == (event.event_id, event.calendar_id) else item
                          for item in listing.events]


def _correction(text):
    return bool(re.match(r"^(?:actually|sorry[, ]|make (?:it|that)|instead\b)", text, re.I))


def _command_text(text: str) -> str:
    return re.sub(r"^(?:(?:please|can you|could you|would you|i want to|i'd like to|i would like to)\s+|(?:actually|sorry|instead|also)[,\s]+)+", "", text.strip(), flags=re.I)


def _management_action(text: str) -> str | None:
    match = re.match(r"^(delete|remove|cancel|disable|change|edit|move|reschedule|update)\b", _command_text(text), flags=re.I)
    if not match:
        return None
    return "delete" if match[1].lower() in {*DELETE_WORDS, "disable"} else "edit"


def _explicit_reminder_target(text: str, verbs: str) -> str | None:
    """Recognize a reminder noun as the command object, outside quoted titles."""
    command = re.match(rf"^(?:{verbs})\s+(.+)$", _command_text(text), flags=re.I)
    if not command:
        return None
    body = command[1]
    for noun in re.finditer(r"\breminders?\b", _instruction_text(body), flags=re.I):
        before, after = body[:noun.start()].strip(), body[noun.end():].strip()
        if before.lower() in {"", "a", "the", "all", "my"}:
            if not after:
                return ""
            connector = re.match(r"^(for|about|on|from|of|to|before|at)\s+(.+)$", after, flags=re.I)
            if connector:
                return connector[2] if connector[1].lower() in {"for", "about", "on", "from", "of"} else ""
        elif not after or re.match(r"^(?:to|before|at|on|for|from)\s+", after, flags=re.I):
            target = re.sub(r"(?:['’]s|(?<=s)['’])$", "", before, flags=re.I)
            return "it" if target.lower() == "its" else target
    return None


def _is_reminder_removal_request(text: str) -> bool:
    return _explicit_reminder_target(text, "delete|remove|cancel|disable") is not None


def _clear_reminder_command(text: str) -> bool:
    return bool(re.fullmatch(r"(?:no reminders?|without reminders?|don't remind me|do not remind me|(?:remove|delete|disable|cancel) (?:(?:the|all) )?reminders?)", _command_text(text), flags=re.I))


def _is_reminder_list_request(text: str) -> bool:
    return bool(re.fullmatch(r"(?:(?:show|list)(?: me)? )?(?:(?:all|my|the|upcoming) )*reminders", _command_text(text).strip(), flags=re.I))


def _read_only_request(text):
    lower = _command_text(text).lower().strip()
    return (_telegram_command(text) in {"now", "calendars", "reminders", "today", "week", "tasks"}
            or _is_calendar_list_request(lower) or _is_reminder_list_request(lower)
            or natural.availability(text) or natural.agenda(text) or bool(natural.lookup(text))
            or any(phrase in lower for phrase in FREE_TIME_PHRASES)
            or (natural.question(text) and _management_action(text) is None
                and not _is_explicit_add_request(text) and not _is_existing_reminder_request(text)))


def _event_reference(text: str) -> str | None:
    """Return a contextual target only when the entire target is a reference."""
    lowered = _command_text(text).lower().strip()
    if _is_existing_reminder_request(lowered) or _is_reminder_removal_request(lowered):
        explicit_target = _explicit_reminder_target(lowered, "set|add|change|edit|update|move|reschedule|delete|remove|cancel|disable")
        target_match = re.search(r"\b(?:before|for|about)\s+(.+)$", lowered)
        if explicit_target:
            target = re.split(r"\s+to\s+(?=\d|an?\b|one\b|two\b|three\b|half\b|quarter\b)", explicit_target, maxsplit=1)[0]
        elif target_match:
            target = target_match.group(1)
        else:
            command = re.match(r"^(?:remind me|(?:set|add|change|update|edit)(?: (?:a|the|another))? reminder)\s+(.+)$", lowered)
            if not command:
                return None
            target = command.group(1)
        # A target may precede its lead time: 'remind me about it one hour before'.
        target = re.split(r"\s+(?:\d+(?:\.\d+)?|an?|one|two|three|half|quarter|the)\s*(?:minutes?|mins?|hours?|hrs?|days?) before\b", target, maxsplit=1)[0]
    else:
        command = re.match(r"^(change|edit|move|reschedule|update|delete|remove|cancel|disable)\s+(.+)$", lowered)
        if not command:
            return None
        target = command.group(2)
        if command.group(1) in EDIT_WORDS:
            target = re.split(r"\s+to\s+", target, maxsplit=1)[0]
    target = target.strip()
    pattern = r"(?:it|that|this event|that event|this series|that series|the series|the (?:first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th)?) (?:one|event))"
    return target if re.fullmatch(pattern, target) else None


def _unqualified_reminder_request(text: str) -> bool:
    text = _command_text(text)
    prefix = r"(?:remind me|(?:set|add|change|update|edit)(?: (?:a|the|another|additional))? reminder)"
    clock = r"\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)"
    leads = rf"{REMINDER_LEAD_PATTERN}(?:\s*(?:,|and|also)\s*{REMINDER_LEAD_PATTERN})*"
    return bool(re.fullmatch(rf"{prefix}\s+(?:(?:to|for|at)\s+)?(?:{leads}|{clock})(?:\s*(?:to\s+|:\s*).+)?", text.strip(), flags=re.I))


def _media_field_correction(text: str) -> bool:
    text = _command_text(text)
    return (_unqualified_reminder_request(text)
            or bool(re.fullmatch(rf"(?:remove|disable|delete|cancel)\s+(?:(?:the|all)\s+)?(?:{REMINDER_LEAD_PATTERN}\s+)?reminders?", text.strip(), flags=re.I))
            or bool(re.fullmatch(r"(?:no reminders?|without reminders?|don't remind me|do not remind me|just once|one[- ]off|don't repeat|do not repeat|stop repeating|no recurrence)", text.strip(), flags=re.I)))


def _replaces_pending_followup(text: str, action: str) -> bool:
    """Separate a new event command from details answering the open question."""
    lowered = _command_text(text).lower().strip()
    if _clear_reminder_command(text) or re.match(r"^(?:delete|remove|cancel|disable)\s+\S", lowered):
        return True
    if _is_existing_reminder_request(lowered):
        if action != "followup_remind":
            return True
        if _event_reference(text):
            return False
        return not _unqualified_reminder_request(text)
    command = re.match(r"^(?:change|edit|move|reschedule|update)\s+(.+)$", lowered)
    if not command:
        return False
    if action != "followup_edit":
        return True
    target = re.split(r"\b(?:to|at|on|for|by|until)\b", command.group(1), maxsplit=1)[0].strip()
    return bool(target) and not re.fullmatch(
        r"(?:the )?(?:it|that|this(?: event)?|event|date|time|duration|length|location|calendar|title|name)", target)


@_conversation_handler()
async def handle_message(chat_id, text, settings, telegram, calendar, parser, cron=None):
    pending_intents.pop(chat_id, None)
    old_draft = pending_event_drafts.get(chat_id)
    if isinstance(old_draft, PendingEventDraft):
        original = old_draft.request_text.split("\nUser follow-up:",1)[0]
        if natural.social(original) or natural.agenda(original) or natural.availability(original) or natural.lookup(original):
            pending_event_drafts.pop(chat_id, None)
            media_requests.pop(chat_id, None)
    # A greeting or acknowledgement never becomes an event or consumes a genuine draft.
    if reply := natural.social(text):
        await telegram.send_message(chat_id, reply)
        return
    alias = natural.alias(text)
    if alias:
        text = alias
    if natural.schedule_verb(text):
        text = re.sub(r"^schedule\s+", "add ", _command_text(text), flags=re.I)
    command = _telegram_command(text)
    if command in {"menu", "settings"}:
        _clear_private_ux_conversation(chat_id)
        if command == "menu":
            await private_ux.menu(chat_id, telegram)
        else:
            await preferences.handle_settings(chat_id, text, settings, telegram, calendar)
        return
    if _telegram_command(text) == "status":
        await _show_service_status(chat_id, telegram, calendar, parser)
        return
    pending_media.pop(chat_id, None)
    lower = text.lower().strip()
    command = _telegram_command(text)
    previous_batch = pending_batches.get(chat_id)
    if previous_batch and lower in {"confirm", "yes", "add batch"}:
        await telegram.send_message(chat_id, "Use the Add batch button to confirm, or /cancel.")
        return
    pending_batches.pop(chat_id, None)
    batch_requests.pop(chat_id, None)
    if personal.command(text):
        _clear_conversation(chat_id)
        for store in (pending_event_drafts,pending_event_conflicts,pending_actions,recent_reminder_lists,pending_calendar_deletions):
            store.pop(chat_id,None)
        await personal.handle(chat_id,text,settings,telegram,calendar)
        return
    if (table_text := _timetable_text(text)) is not None:
        _clear_conversation(chat_id)
        for store in (pending_event_drafts,pending_event_conflicts,pending_actions,recent_reminder_lists,pending_calendar_deletions):
            store.pop(chat_id,None)
        if not table_text:
            await telegram.send_message(chat_id,"Use /timetable Class | 2027-01-04 17:00-18:00 | 2027-03-01 (optional | Calendar). Separate rows with semicolons, or caption an image or PDF 'timetable 2027-01-04 to 2027-03-01'.")
            return
        marker = object()
        batch_requests[chat_id] = marker
        await _prepare_batch(chat_id,table_text,settings,telegram,parser,marker,recurring=True)
        return
    if command == "suggest" or (re.match(r"^suggest (?:a |the |best )?times?\b", lower)
                                and not (lower == "suggest times" and chat_id in pending_event_conflicts)):
        await _suggest_available_times(chat_id, text, settings, telegram, calendar)
        return
    if (batch := _batch_text(text)) is not None:
        _clear_conversation(chat_id)
        for store in (pending_event_drafts, pending_event_conflicts, pending_actions, recent_reminder_lists, pending_calendar_deletions):
            store.pop(chat_id, None)
        marker = object()
        batch_requests[chat_id] = marker
        await _prepare_batch(chat_id, batch, settings, telegram, parser, marker)
        return
    if command == "today":
        await _show_today(chat_id, datetime.now(settings.timezone).date(), settings, telegram, calendar, cron)
        return
    if daily_ux.is_shared_free_request(text):
        await telegram.send_message(chat_id, "Ask in the authorized group to check shared availability.")
        return
    if re.match(r"remind\s+me\s+every\b", lower) or re.fullmatch(
        r"remind\s+me\s+to\s+.+?\s+every\s+(?:" + WEEKDAY_NAMES + r")\s+(?:at\s+)?\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)", lower
    ):
        try:
            weekly = daily_ux.parse_weekly_reminder(text, datetime.now(settings.timezone))
        except ValueError as exc:
            await telegram.send_message(chat_id, str(exc))
            return
        if weekly is None:
            await telegram.send_message(chat_id, "Use 'remind me every Sunday at 8pm to check the roster'.")
            return
        if not cron:
            await telegram.send_message(chat_id, "Independent reminders are not configured.")
            return
        _clear_conversation(chat_id)
        for store in (pending_event_drafts, pending_event_conflicts, pending_actions, recent_reminder_lists, pending_calendar_deletions):
            store.pop(chat_id, None)
        message, due = weekly
        await cron.create_reminder(chat_id, message, due, recurrence="weekly")
        await telegram.send_message(chat_id, f"⏰ Weekly reminder set: {message}\n📅 {_format_time(due)} (repeats weekly)")
        return
    if command == "cancel" or lower == "cancel":
        had_pending = any(chat_id in store for store in (pending_actions, pending_event_drafts, pending_event_conflicts, pending_calendar_deletions, recent_reminder_lists))
        _clear_conversation(chat_id)
        if not had_pending:
            await telegram.send_message(chat_id, "Conversation cancelled.")
            return
    elif command in {"help", "start"}:
        _clear_conversation(chat_id)
        await _handle_message(chat_id, text, settings, telegram, calendar, parser, cron)
        return
    for store in (recent_events, recent_event_lists):
        context = store.get(chat_id)
        if context and context.expires_at <= time.monotonic():
            store.pop(chat_id, None)
    if chat_id in media_requests or chat_id in pending_event_drafts:
        management_action = "followup_remind" if _is_existing_reminder_request(lower) else "followup_edit"
        if _replaces_pending_followup(text, management_action) and not _media_field_correction(text):
            for store in (media_requests, media_previews, pending_event_drafts):
                store.pop(chat_id, None)
    if media_requests.get(chat_id, float("inf")) <= time.monotonic():
        media_requests.pop(chat_id, None)
        media_previews.pop(chat_id, None)
        pending_event_drafts.pop(chat_id, None)
        if not _is_explicit_add_request(lower) and not _read_only_request(text):
            await telegram.send_message(chat_id, "That event suggestion expired. Please send the media again.")
            return
    preview = media_previews.get(chat_id)
    if preview and lower in {"add event", "confirm", "yes"}:
        await handle_media_callback(chat_id, "", f"media:{preview.token}:add", settings, telegram, calendar)
        return
    if preview:
        media_previews.pop(chat_id, None)
        if (_correction(text) or _media_field_correction(text) or re.search(DATE_HINT_PATTERN + "|" + TIME_HINT_PATTERN, text, re.I)
                or re.match(r"^(?:at|in|rename|call it|change|move|remind|set .*reminder)\b", lower)) and (not _is_explicit_add_request(lower) or _media_field_correction(text)) and not _read_only_request(text) and not _is_standalone_reminder_request(lower):
            await _add_event(chat_id, preview.request_text + "\nUser follow-up: " + text, settings, telegram, calendar, parser, preview.now)
            return
        media_requests.pop(chat_id, None)
    draft = pending_event_drafts.get(chat_id)
    if draft and draft.expires_at > time.monotonic() and _read_only_request(text):
        pending_event_drafts.pop(chat_id, None)
        try:
            await _handle_message(chat_id, text, settings, telegram, calendar, parser, cron)
        finally:
            if _turn_is_current(chat_id) and draft.expires_at > time.monotonic():
                pending_event_drafts.setdefault(chat_id, draft)
        if not _turn_is_current(chat_id):
            return
        if draft.expires_at <= time.monotonic():
            await telegram.send_message(chat_id, "That event draft expired during the lookup. Please send its full details again.")
            return
        await telegram.send_message(chat_id, "Your event draft is still open: " + draft.request_text.split("\nUser follow-up:")[0][:300] + "\nReply with the missing details, or /cancel.")
        return
    if (_is_explicit_add_request(lower) and not (chat_id in media_requests and _media_field_correction(text))) or _is_standalone_reminder_request(lower):
        media_requests.pop(chat_id, None)
    # Existing pending selections/confirmations retain priority over contextual references.
    pending = pending_actions.get(chat_id)
    if pending and pending.action in {"followup_edit", "followup_remind", "created_edit"}:
        followup_action = "followup_edit" if pending.action == "created_edit" else pending.action
        replacement = ((text.startswith("/") and not _read_only_request(text)) or _is_explicit_add_request(lower)
                       or _is_standalone_reminder_request(lower) or _replaces_pending_followup(text, followup_action))
        if lower in {"cancel", "/cancel"}:
            pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "Follow-up cancelled. The saved event is unchanged.")
            return
        elif pending.expires_at <= time.monotonic():
            pending_actions.pop(chat_id, None)
            pending = None
            if not replacement and not _read_only_request(text):
                await telegram.send_message(chat_id, "That follow-up expired. Please send a new request with the event name.")
                return
        elif replacement:
            _remember_event(chat_id, pending.events[0])
            pending_actions.pop(chat_id, None)
            pending = None
        elif _read_only_request(text):
            pending_actions.pop(chat_id, None)
            try:
                await _handle_message(chat_id, text, settings, telegram, calendar, parser, cron)
            finally:
                if _turn_is_current(chat_id) and pending.expires_at > time.monotonic():
                    pending_actions.setdefault(chat_id, pending)
            if not _turn_is_current(chat_id):
                return
            if pending.expires_at <= time.monotonic():
                await telegram.send_message(chat_id, "That follow-up expired during the lookup. Please send a new request with the event name.")
                return
            await telegram.send_message(chat_id, f"Your question about {pending.events[0].title} is still open. Reply with the missing details, or /cancel.")
            return
        else:
            pending_actions.pop(chat_id, None)
            combined = (f"move {pending.request_text or 'this event'} to {text}" if pending.action == "created_edit"
                        else pending.request_text + "\nUser follow-up: " + text)
            if followup_action == "followup_edit":
                await _edit_event(chat_id, combined, pending.events[0], settings, telegram, calendar, parser, preserve_clock=True)
            else:
                await _set_reminder(chat_id, combined, pending.events[0], settings, telegram, calendar, parser)
            return
    actionable_pending = pending and pending.action not in {"created", "undo_delete"} and pending.expires_at > time.monotonic()
    if not draft and not actionable_pending and not pending_event_conflicts.get(chat_id):
        reference = _event_reference(text)
        reminder = _is_existing_reminder_request(lower) and not _is_standalone_reminder_request(lower)
        implicit_reminder = reminder and _unqualified_reminder_request(text)
        clear_reminder = _is_reminder_removal_request(lower) or _clear_reminder_command(lower)
        action = "clear_reminder" if clear_reminder else "remind" if reminder else "delete" if _management_action(lower) == "delete" else "edit"
        has_action = bool(re.match(r"^(?:move|change|edit|update|reschedule|delete|remove|disable|cancel|remind|set|add)\b", _command_text(lower)))
        correction = _correction(text) and not _replaces_pending_followup(text, "followup_remind" if reminder else "followup_edit")
        contextual = ((correction or implicit_reminder or _clear_reminder_command(text)) or (reference and has_action)) and not text.startswith("/") and not _read_only_request(text) and (not _is_explicit_add_request(lower) or reminder) and not _is_standalone_reminder_request(lower)
        if contextual:
            contexts = [item for item in (recent_events.get(chat_id), recent_event_lists.get(chat_id)) if item]
            context = max(contexts, key=lambda item: item.expires_at, default=None)
            choices = list(context.events) if context else []
            ordinal = re.fullmatch(r"the (first|second|third|fourth|fifth|last|\d+)(?:st|nd|rd|th)? (?:one|event)", reference or "")
            if ordinal:
                context = recent_event_lists.get(chat_id)
                choices = list(context.events) if context else []
            if ordinal and not context:
                choices = []
            elif ordinal:
                value = ordinal.group(1)
                number = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": len(choices)}.get(value)
                number = number if number is not None else int(value)
                choices = choices[number-1:number] if number > 0 else []
            request = text
            if action == "edit" and _correction(text) and _management_action(text) is None:
                destination = re.sub(r"^(?:actually|sorry|make (?:it|that)|instead)[, ]*", "", text, flags=re.I)
                request = "move this event to " + destination
            if not choices:
                await telegram.send_message(chat_id, "Which event do you mean? Send its name or list your schedule again.")
                return
            pending_actions.pop(chat_id, None)
            recent_reminder_lists.pop(chat_id, None)
            if len(choices) > 1:
                await _ask_to_select(chat_id, action, request, choices, DeleteMatch(ambiguous=True), telegram)
            else:
                selected = choices[0]
                if selected.recurring_event_id == selected.event_id and not re.search(r"\b(?:series|recurring|weekly|every)\b", request, re.I):
                    await telegram.send_message(chat_id, "Do you mean the whole recurring series? Include 'series' in your request to change all sessions, or list your schedule and choose one occurrence.")
                    return
                _remember_event(chat_id, selected)
                if action == "edit":
                    await _edit_event(chat_id, request, choices[0], settings, telegram, calendar, parser, preserve_clock=True)
                else:
                    await _execute_selection(chat_id, PendingAction(choices, 0, action, request), choices[0], settings, telegram, calendar, parser, cron)
            return
    await _handle_message(chat_id, text, settings, telegram, calendar, parser, cron)


async def _handle_message(chat_id: int, text: str, settings: Settings, telegram: TelegramClient, calendar: CalendarClient, parser: GroqParser, cron: CronJobClient | None = None) -> None:
    command = _telegram_command(text)
    lowered = command if command in {"reminders", "calendars", "now"} else text.lower().strip()
    if command == "help":
        pending_event_drafts.pop(chat_id, None)
        pending_event_conflicts.pop(chat_id, None)
        pending_actions.pop(chat_id, None)
        pending_calendar_deletions.pop(chat_id, None)
        recent_reminder_lists.pop(chat_id, None)
        await _send_help(chat_id, telegram)
        return
    if command == "reminder_status" or lowered == "reminder status":
        pending_event_drafts.pop(chat_id, None)
        pending_event_conflicts.pop(chat_id, None)
        pending_actions.pop(chat_id, None)
        recent_reminder_lists.pop(chat_id, None)
        await _show_reminder_status(chat_id, telegram, calendar, cron)
        return
    saved = pending_actions.get(chat_id)
    if saved and saved.action in {"created", "created_calendar", "created_moving"}:
        pending_actions.pop(chat_id, None)
        if lowered == "cancel" or command == "cancel":
            message = "The calendar change was already submitted. Please check its result." if saved.action == "created_moving" else "Event shortcuts cancelled. The saved event is unchanged."
            await telegram.send_message(chat_id, message)
            return
    elif saved and saved.action == "undo_delete" and lowered != "undo":
        pending_actions.pop(chat_id, None)
    conflict = pending_event_conflicts.get(chat_id)
    if conflict:
        choice = {"add anyway": "add", "apply anyway": "add", "change time": "change", "suggest times": "suggest", "cancel": "cancel", "/cancel": "cancel"}.get(lowered)
        if choice:
            await handle_conflict_callback(chat_id, "", f"conflict:{conflict.token}:{choice}", settings, telegram, calendar)
            return
        pending_event_conflicts.pop(chat_id, None)
    draft = pending_event_drafts.get(chat_id)
    if draft:
        if lowered == "cancel" or command == "cancel":
            pending_event_drafts.pop(chat_id, None)
            await telegram.send_message(chat_id, "Event creation cancelled.")
            return
        if text.lstrip().startswith("/") or (_is_explicit_add_request(lowered) and not (chat_id in media_requests and _media_field_correction(text))) or _is_standalone_reminder_request(lowered):
            pending_event_drafts.pop(chat_id, None)
        elif draft.expires_at <= time.monotonic():
            pending_event_drafts.pop(chat_id, None)
            await telegram.send_message(chat_id, "That event draft has expired. Please send the event details again.")
            return
        else:
            combined = draft.request_text if lowered == "retry" else f"{draft.request_text}\nUser follow-up: {text}"
            await _add_event(chat_id, combined, settings, telegram, calendar, parser, draft.now)
            return
    recent_reminders = recent_reminder_lists.get(chat_id)
    if recent_reminders and recent_reminders.expires_at <= time.monotonic():
        recent_reminder_lists.pop(chat_id, None)
        recent_reminders = None
    numbered_removal = re.fullmatch(r"(?:remove|delete|cancel)\s+([1-9]\d*)", lowered)
    if recent_reminders and (lowered == "cancel" or command == "cancel"):
        recent_reminder_lists.pop(chat_id, None)
        await telegram.send_message(chat_id, "Reminder selection cancelled.")
        return
    numbered_edit = re.fullmatch(r"(?:update|move|change|edit|reschedule)\s+(\d+)\b(.*)", lowered)
    if numbered_edit:
        if not recent_reminders:
            await telegram.send_message(chat_id, "Please send 'reminders' again, then update a number from that list.")
            return
        index = int(numbered_edit.group(1)) - 1
        if not 0 <= index < len(recent_reminders.reminders):
            await telegram.send_message(chat_id, f"Choose a reminder number from 1 to {len(recent_reminders.reminders)}.")
            return
        selected_reminder = recent_reminders.reminders[index]
        clock = re.fullmatch(r"\s+to\s+(1[0-2]|[1-9])(?:[:.](\d{2}))?\s*(am|pm)", numbered_edit.group(2))
        if not clock or int(clock.group(2) or 0) > 59:
            await telegram.send_message(chat_id, "Use 'update 1 to 11.30am' to change the time on the reminder's existing date.")
            return
        if not selected_reminder.event_id.startswith("cron:") or not cron:
            await telegram.send_message(chat_id, "Numbered time changes support independent reminders only. For an event reminder, specify the event and lead time, such as 'set a reminder for Dental 1 hour before'.")
            return
        due_at = selected_reminder.due_at.astimezone(settings.timezone).replace(
            hour=int(clock.group(1)) % 12 + (12 if clock.group(3) == "pm" else 0),
            minute=int(clock.group(2) or 0), second=0, microsecond=0,
        )
        if due_at <= datetime.now(settings.timezone):
            await telegram.send_message(chat_id, "That reminder time is in the past. Choose a future time on the reminder's date.")
            return
        job_id = int(selected_reminder.event_id.removeprefix("cron:"))
        key = (chat_id, job_id)
        if key in standalone_deliveries_in_flight:
            await telegram.send_message(chat_id, "That reminder is being delivered or updated. Please try again shortly.")
            return
        recent_reminder_lists.pop(chat_id, None)
        label = selected_reminder.reminder.message or "Reminder"
        standalone_deliveries_in_flight.add(key)
        try:
            await cron.update_reminder(job_id, chat_id, due_at)
            delivered_standalone_reminders.pop(key, None)
            reminder_delivery_history.pop(key, None)
        finally:
            standalone_deliveries_in_flight.discard(key)
        await telegram.send_message(chat_id, f"✅ Reminder updated: {label}\n📅 {_format_time(due_at)}")
        return
    if recent_reminders and numbered_removal:
        index = int(numbered_removal.group(1)) - 1
        if index >= len(recent_reminders.reminders):
            await telegram.send_message(chat_id, f"Choose a reminder number from 1 to {len(recent_reminders.reminders)}.")
            return
        selected_reminder = recent_reminders.reminders[index]
        recent_reminder_lists.pop(chat_id, None)
        if selected_reminder.event_id.startswith("cron:"):
            job_id = int(selected_reminder.event_id.removeprefix("cron:"))
            key = (chat_id, job_id)
            if not cron or key in standalone_deliveries_in_flight:
                await telegram.send_message(chat_id, "This reminder is unavailable or being delivered. Please list reminders again.")
                return
            standalone_deliveries_in_flight.add(key)
            try:
                current = await cron.list_reminders(chat_id)
                if not any(r.event_id == selected_reminder.event_id and r.due_at == selected_reminder.due_at
                           and r.reminder.message == selected_reminder.reminder.message
                           and r.recurrence == selected_reminder.recurrence for r in current):
                    await telegram.send_message(chat_id, "That reminder changed. Please list reminders again.")
                    return
                verifier = getattr(cron, "verified_removal_snapshot", None)
                if verifier:
                    verified = await verifier(chat_id, selected_reminder)
                    if not isinstance(verified, ScheduledReminder):
                        await telegram.send_message(chat_id, "That reminder changed or could not be verified. Please list reminders again.")
                        return
                    selected_reminder = verified
                await _remove_scheduled_reminder(selected_reminder, calendar, cron)
            finally:
                standalone_deliveries_in_flight.discard(key)
        elif not selected_reminder.standalone:
            if not await asyncio.to_thread(calendar.remove_scheduled_reminder_checked, selected_reminder):
                await telegram.send_message(chat_id, "That reminder changed. Please list reminders again.")
                return
        else:
            await _remove_scheduled_reminder(selected_reminder, calendar, cron)
        label = selected_reminder.reminder.message or selected_reminder.event_title or "Reminder"
        button = None
        if selected_reminder.status != "Legacy timing unverified" and selected_reminder.due_at > datetime.now(settings.timezone) + timedelta(minutes=1) and (
                selected_reminder.event_id.startswith("cron:") or not selected_reminder.standalone):
            try:
                button = await private_ux.register_undo(chat_id, {"kind": "reminder",
                    "reminder": selected_reminder.model_dump(mode="json")})
            except Exception:
                logger.warning("Couldn't store reminder undo")
        message = f"🔕 Reminder removed: {label}"
        if button:
            await telegram.send_message(chat_id, message, {"inline_keyboard": [[button]]})
        else:
            await telegram.send_message(chat_id, message)
        return
    if recent_reminders and not any(phrase in lowered for phrase in REMINDER_LIST_PHRASES):
        recent_reminder_lists.pop(chat_id, None)

    pending_calendar = pending_calendar_deletions.get(chat_id)
    if pending_calendar and pending_calendar.expires_at <= time.monotonic():
        pending_calendar_deletions.pop(chat_id, None)
        pending_calendar = None
    if pending_calendar and lowered in {"confirm delete calendar", "/confirm_delete_calendar"}:
        pending_calendar_deletions.pop(chat_id, None)
        await asyncio.to_thread(calendar.delete_calendar, pending_calendar.calendar)
        await telegram.send_message(chat_id, f"✅ Deleted calendar: {pending_calendar.calendar.name}")
        return
    if pending_calendar and lowered in {"cancel", "cancel delete calendar", "/cancel"}:
        pending_calendar_deletions.pop(chat_id, None)
        await telegram.send_message(chat_id, "Calendar deletion cancelled.")
        return

    pending = pending_actions.get(chat_id)
    if pending and pending.action in {"delete_confirm", "undo_delete"}:
        if pending.expires_at <= time.monotonic():
            pending_actions.pop(chat_id, None)
            if lowered in {"cancel", "/cancel"} or command == "cancel":
                await telegram.send_message(chat_id, "That deletion choice expired. Nothing else was changed.")
                return
            if pending.action == "delete_confirm" and lowered in {"confirm delete", "confirm deletion"}:
                await telegram.send_message(chat_id, "That deletion confirmation expired. Please send a new delete request.")
                return
            if pending.action == "undo_delete" and lowered == "undo":
                await telegram.send_message(chat_id, "That Undo option expired. Please check Google Calendar.")
                return
        elif pending.action == "delete_confirm" and (lowered in {"cancel", "/cancel"} or command == "cancel"):
            pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "Event deletion cancelled.")
            return
        elif pending.action == "delete_confirm" and lowered in {"confirm delete", "confirm deletion"}:
            pending_actions.pop(chat_id, None)
            await _complete_event_deletion(chat_id, pending, telegram, calendar)
            return
        elif pending.action == "undo_delete" and lowered == "undo":
            pending_actions.pop(chat_id, None)
            await _restore_deleted_event(chat_id, pending, telegram, calendar)
            return
        else:
            pending_actions.pop(chat_id, None)
    elif pending and pending.expires_at > time.monotonic():
        if lowered == "cancel" or command == "cancel":
            pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "Selection cancelled.")
            return
        selected = _selection(text, pending.events)
        if selected:
            pending_actions.pop(chat_id, None)
            await _execute_selection(chat_id, pending, selected, settings, telegram, calendar, parser, cron)
            return
        pending_actions.pop(chat_id, None)
    if command == "now":
        now = datetime.now(settings.timezone)
        await telegram.send_message(chat_id, f"🕒 {now:%A}, {now.day} {now:%B %Y} · {_format_clock(now)}\n🌏 {settings.user_timezone}")
        return
    if (_is_explicit_add_request(lowered) and not _calendar_create_name(text)
            and not _is_standalone_reminder_request(lowered) and not _is_existing_reminder_request(lowered)):
        await _add_event(chat_id, text, settings, telegram, calendar, parser)
        return
    if calendar_name := _calendar_create_name(text):
        existing = await asyncio.to_thread(calendar.list_calendars)
        if not _turn_is_current(chat_id):
            return
        if any(item.name.casefold() == calendar_name.casefold() for item in existing):
            await telegram.send_message(chat_id, f"A calendar named '{calendar_name}' already exists.")
            return
        created_calendar = await asyncio.to_thread(calendar.create_calendar, calendar_name)
        await telegram.send_message(chat_id, f"✅ Created calendar: {created_calendar.name}")
    elif calendar_name := _calendar_delete_name(text):
        target_calendar = await asyncio.to_thread(calendar.resolve_calendar, calendar_name)
        if not _turn_is_current(chat_id):
            return
        if target_calendar is None:
            await telegram.send_message(chat_id, f"I couldn't find a calendar named '{calendar_name}'. Send 'calendars' to see available calendars.")
            return
        if target_calendar.primary:
            await telegram.send_message(chat_id, "The primary Google Calendar cannot be deleted.")
            return
        if target_calendar.access_role != "owner":
            await telegram.send_message(chat_id, f"You do not own {target_calendar.name}, so I cannot delete it.")
            return
        pending_calendar_deletions[chat_id] = PendingCalendarDeletion(
            target_calendar, time.monotonic() + PENDING_TTL_SECONDS,
        )
        await telegram.send_message(
            chat_id,
            f"⚠️ Delete the entire calendar '{target_calendar.name}' and all of its events? Reply 'confirm delete calendar' within 5 minutes, or 'cancel'.",
        )
    elif _management_action(lowered) is None and (natural.availability(text) or any(phrase in lowered for phrase in FREE_TIME_PHRASES)):
        await _show_availability_request(chat_id, lowered, settings, telegram, calendar)
    elif _management_action(lowered) is None and _is_calendar_list_request(lowered):
        calendars = await asyncio.to_thread(calendar.list_calendars)
        await telegram.send_message(chat_id, _format_calendar_list(calendars))
    elif _is_standalone_reminder_request(lowered):
        if not cron:
            await telegram.send_message(chat_id, "Independent reminders are not configured. Add CRON_JOB_API_KEY and SERVICE_BASE_URL to the service environment.")
            return
        now = datetime.now(settings.timezone)
        standalone = _simple_weekday_reminder(text, now)
        if standalone is None:
            standalone = await asyncio.to_thread(parser.parse_standalone_reminder, text, now, settings.user_timezone)
        if not _turn_is_current(chat_id):
            return
        _apply_standalone_clock_from_text(standalone, text, now)
        if standalone.confidence == "low" or standalone.due_at.tzinfo is None:
            await telegram.send_message(chat_id, "Tell me what to remind you about and when, for example: 'remind me to pay the bill tomorrow at 9am'.")
            return
        if standalone.due_at <= now:
            await telegram.send_message(chat_id, "That reminder time is in the past. Please specify a future date and time.")
            return
        await cron.create_reminder(chat_id, standalone.message, standalone.due_at)
        await telegram.send_message(chat_id, f"⏰ Reminder set: {standalone.message}\n📅 {_format_time(standalone.due_at)}")
    elif _is_reminder_removal_request(lowered):
        events = await asyncio.to_thread(calendar.list_events, 30)
        events += await asyncio.to_thread(calendar.list_standalone_reminder_events, 30)
        if cron:
            cron_reminders = await cron.list_reminders(chat_id)
            events += [CalendarEvent(
                event_id=reminder.event_id, title=reminder.reminder.message or "Reminder",
                start=reminder.due_at, end=reminder.due_at, is_standalone_reminder=True,
            ) for reminder in cron_reminders]
        match = await asyncio.to_thread(parser.match_event, text, events)
        if not _turn_is_current(chat_id):
            return
        selected = next((event for event in events if event.event_id == match.matched_event_id), None)
        if selected and not match.ambiguous:
            if selected.event_id.startswith("cron:") and cron:
                await cron.delete_reminder(int(selected.event_id.removeprefix("cron:")))
            elif selected.is_standalone_reminder:
                await asyncio.to_thread(calendar.delete_event, selected)
            else:
                await asyncio.to_thread(calendar.clear_reminder, selected)
            await telegram.send_message(chat_id, f"🔕 Reminder removed: {selected.title}")
            return
        await _ask_to_select(chat_id, "clear_reminder", text, events, match, telegram)
    elif _is_reminder_list_request(lowered):
        now = datetime.now(settings.timezone)
        reminders = []
        unavailable_sources = []
        try:
            reminders.extend(
                reminder for reminder in await asyncio.to_thread(calendar.list_reminders, 30)
                if reminder.due_at >= now
            )
        except Exception:
            unavailable_sources.append("Google Calendar")
            logger.exception("Could not list Google Calendar reminders chat_id=%s", chat_id)
        if cron:
            try:
                reminders.extend(reminder for reminder in await cron.list_reminders(chat_id) if reminder.due_at >= now)
            except Exception:
                unavailable_sources.append("independent reminders")
                logger.exception("Could not list cron-job.org reminders chat_id=%s", chat_id)
        if not _turn_is_current(chat_id):
            return
        reminders.sort(key=lambda reminder: reminder.due_at)
        if not reminders:
            recent_reminder_lists.pop(chat_id, None)
            if unavailable_sources:
                sources = " and ".join(unavailable_sources)
                await telegram.send_message(chat_id, f"I couldn't retrieve {sources} right now. Please try again shortly.")
            else:
                await telegram.send_message(chat_id, "No upcoming Telegram reminders.")
        else:
            recent_reminder_lists[chat_id] = PendingReminderList(
                reminders, time.monotonic() + PENDING_TTL_SECONDS,
            )
            lines = [_format_reminder_listing(reminder, index) for index, reminder in enumerate(reminders, 1)]
            footer = f"⚠️ Could not retrieve: {', '.join(unavailable_sources)}." if unavailable_sources else None
            for message in _chunk_section_message("Upcoming reminders:", lines, footer):
                await telegram.send_message(chat_id, message)
    elif _management_action(lowered) == "delete":
        events = await asyncio.to_thread(calendar.list_events, 30)
        if not events:
            await telegram.send_message(chat_id, "There are no events in the next 30 days to delete.")
            return
        if ("weekly" in lowered or "recurring" in lowered) and (series_matches := [event for event in events if event.title.lower() in lowered and event.recurring_event_id]):
            unique_series = {event.recurring_event_id for event in series_matches}
            if len(unique_series) == 1:
                await _ask_delete_confirmation(chat_id, series_matches[0], telegram, series=True)
                return
        exact_matches = [event for event in events if event.title.casefold() in lowered.casefold()]
        if len(exact_matches) == 1:
            await _ask_delete_confirmation(
                chat_id, exact_matches[0], telegram,
                series=_is_explicit_series_delete(text, exact_matches[0]),
            )
            return
        match = await asyncio.to_thread(parser.match_event, text, events)
        if not _turn_is_current(chat_id):
            return
        selected = next((e for e in events if e.event_id == match.matched_event_id), None)
        if selected and not match.ambiguous:
            await _ask_delete_confirmation(
                chat_id, selected, telegram, series=_is_explicit_series_delete(text, selected),
            )
            return
        await _ask_to_select(chat_id, "delete", text, events, match, telegram)
    elif _is_existing_reminder_request(lowered):
        events = await asyncio.to_thread(calendar.list_events, 30)
        if not events:
            await telegram.send_message(chat_id, "There are no events in the next 30 days to remind you about.")
            return
        match = await asyncio.to_thread(parser.match_event, text, events)
        if not _turn_is_current(chat_id):
            return
        selected = next((event for event in events if event.event_id == match.matched_event_id), None)
        if selected and not match.ambiguous:
            await _set_reminder(chat_id, text, selected, settings, telegram, calendar, parser)
            return
        await _ask_to_select(chat_id, "remind", text, events, match, telegram)
    elif _management_action(lowered) == "edit":
        events = await asyncio.to_thread(calendar.list_events, 30)
        if not events:
            await telegram.send_message(chat_id, "There are no events in the next 30 days to edit.")
            return
        match = await asyncio.to_thread(parser.match_event, text, events)
        if not _turn_is_current(chat_id):
            return
        selected = next((event for event in events if event.event_id == match.matched_event_id), None)
        if selected and not match.ambiguous:
            await _edit_event(chat_id, text, selected, settings, telegram, calendar, parser)
            return
        await _ask_to_select(chat_id, "edit", text, events, match, telegram)
    elif title := natural.lookup(text):
        await _lookup_named_event(chat_id, title, settings, telegram, calendar)
    elif natural.agenda(text) and not _is_explicit_add_request(lowered):
        await _show_agenda_request(chat_id, lowered, settings, telegram, calendar)
    else:
        if text.startswith("/"):
            await telegram.send_message(chat_id, "I don't recognize that command. Try /menu or tell me what you'd like to do.")
        elif natural.bare_day(text):
            await telegram.send_message(chat_id, "Do you want to see your plans for that day, or add something to your calendar?")
        elif natural.clear_event_phrase(text) and (re.search(DATE_HINT_PATTERN + "|" + TIME_HINT_PATTERN, text, re.I) or len(text.split()) <= 3):
            await _add_event(chat_id, text, settings, telegram, calendar, parser)
        else:
            handled = await _route_natural_intent(chat_id, text, settings, telegram, calendar, parser, cron)
            if not handled and natural.clear_event_phrase(text) and (len(text.split()) <= 8 or re.search(DATE_HINT_PATTERN + "|" + TIME_HINT_PATTERN, text, re.I)):
                await _add_event(chat_id, text, settings, telegram, calendar, parser)
            elif not handled:
                await telegram.send_message(chat_id, "I’m not sure what you want to do. Ask me about your schedule, free time, or tell me an event or reminder to add.")


def _natural_date_text(text):
    return re.sub(r"\b(?:tmrw|tmr|tomoz)\b", "tomorrow", text.lower())


async def _show_availability_request(chat_id, text, settings, telegram, calendar):
    now=datetime.now(settings.timezone)
    lowered=daily_ux.normalize_duration(_natural_date_text(text))
    if "day after tomorrow" in lowered:
        lowered=lowered.replace("day after tomorrow",(now.date()+timedelta(days=2)).isoformat())
    if "tonight" in lowered:
        lowered=lowered.replace("tonight","today")
    try:
        target_day,min_minutes=_availability_request(lowered,settings,now)
        clocks=_clock_range_from_text(lowered)
    except ValueError as exc:
        await telegram.send_message(chat_id,str(exc))
        return
    # When an actual clock or range is given, answer that question rather than
    # dumping every free period across the day. Duration is never invented.
    point=re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",lowered)
    if point and (not point[3] and point[2] is None) and not clocks:
        await telegram.send_message(chat_id,"Did you mean AM or PM? For example, 4pm tomorrow.")
        return
    if clocks or point:
        target_day=target_day or now.date()
        if clocks:
            start=datetime.combine(target_day,datetime.min.time(),tzinfo=settings.timezone).replace(hour=clocks[0][0],minute=clocks[0][1])
            end=start.replace(hour=clocks[1][0],minute=clocks[1][1])
            if end<start:
                end+=timedelta(days=1)
            if end==start:
                await telegram.send_message(chat_id,"Please give an end time after the start time.")
                return
            interval=True
        else:
            hour,minute=int(point[1]),int(point[2] or 0)
            if minute>=60 or (point[3] and not 1<=hour<=12) or (not point[3] and hour>=24):
                await telegram.send_message(chat_id,"That time isn't valid. Could you check it?")
                return
            if point[3]:
                hour=hour%12+(12 if point[3]=="pm" else 0)
            start=datetime.combine(target_day,datetime.min.time(),tzinfo=settings.timezone).replace(hour=hour,minute=minute)
            interval=bool(re.search(r"\bfor\s+(?:at least\s+)?\d+\s*(?:hours?|hrs?|minutes?|mins?|h|m)\b",lowered))
            end=start+timedelta(minutes=min_minutes) if interval else start
        # Fetch the actual local day(s), including overnight events. Existing
        # list_events_for_day includes events that carry over from prior days.
        days=(end.date()-start.date()).days+1
        events=await asyncio.to_thread(calendar.list_events_for_days,start.date(),days) if days>1 else await asyncio.to_thread(calendar.list_events_for_day,start.date())
        if not _turn_is_current(chat_id):
            return
        conflicts=[e for e in events if e.blocks_time and e.end and
                   (e.start<end and e.end>start if interval else e.start<=start<e.end)]
        label=f"{start:%a %d %b} at {_format_clock(start)}"+(f"–{_format_clock(end)}" if interval else "")
        if conflicts:
            details="\n".join(f"• {e.title} — {_format_event_range(e)}" for e in conflicts[:8])
            await telegram.send_message(chat_id,f"You're busy {label}:\n{details}")
        else:
            await telegram.send_message(chat_id,f"You're free {label} based on your calendar.")
        return
    if target_day is not None:
        first_day,days=target_day,1
    elif "weekend" in lowered:
        first_day=now.date()+timedelta(days=(5-now.weekday())%7)
        if "next weekend" in lowered:
            first_day+=timedelta(days=7)
        elif now.weekday()==6:
            first_day=now.date()
        days=1 if first_day.weekday()==6 else 2
    elif "next week" in lowered:
        first_day,days=now.date()+timedelta(days=7-now.weekday()),7
    else:
        first_day,days=now.date(),7
    if target_day is not None:
        events=await asyncio.to_thread(calendar.list_events_for_day,target_day)
    else:
        events=await asyncio.to_thread(calendar.list_events_for_days,first_day,days)
    if _turn_is_current(chat_id):
        await telegram.send_message(chat_id,_format_free_slots(events,settings,days,first_day,min_minutes))


async def _show_agenda_request(chat_id, text, settings, telegram, calendar):
    lowered = _natural_date_text(text)
    now = datetime.now(settings.timezone)
    if "day after tomorrow" in lowered:
        lowered=lowered.replace("day after tomorrow",(now.date()+timedelta(days=2)).isoformat())
    try:
        explicit_day = _explicit_schedule_date(lowered, settings, now)
        weekday = _relative_weekday_date(lowered, now)
    except ValueError as exc:
        await telegram.send_message(chat_id, str(exc))
        return
    if explicit_day and (question := _weekday_date_question(lowered, settings, now)):
        await telegram.send_message(chat_id, question)
        return
    if explicit_day or weekday or re.search(r"\b(?:tomorrow|today|tonight|yesterday)\b", lowered):
        target = explicit_day or weekday or (now.date()+timedelta(days=1 if "tomorrow" in lowered else -1 if "yesterday" in lowered else 0))
        events = await asyncio.to_thread(calendar.list_events_for_day,target)
        heading = ("Tomorrow's events" if target == now.date()+timedelta(days=1) and not explicit_day and not weekday else
                   "Today's events" if target == now.date() and not explicit_day and not weekday else
                   f"Events on {target:%a} {target.day} {target:%b}")
    elif "weekend" in lowered:
        saturday = now.date()+timedelta(days=(5-now.weekday())%7)
        if "next weekend" in lowered:
            saturday += timedelta(days=7)
        elif now.weekday()==6:
            saturday=now.date()-timedelta(days=1)
        events=await asyncio.to_thread(calendar.list_events_for_days,saturday,2)
        heading="Weekend events"
    elif "next week" in lowered:
        first=now.date()+timedelta(days=7-now.weekday())
        events=await asyncio.to_thread(calendar.list_events_for_days,first,7)
        heading="Next week's events"
    else:
        events=await asyncio.to_thread(calendar.list_events,7)
        heading="Upcoming events"
    if not _turn_is_current(chat_id):
        return
    recent_event_lists[chat_id] = ConversationContext(list(events), time.monotonic() + PENDING_TTL_SECONDS)
    if not events:
        await telegram.send_message(chat_id, f"No events for {heading.lower().replace(' events', '')}.")
    else:
        token = None
        for offset in range(0, len(events), 10):
            chunk = events[offset:offset+10]
            lines = [_format_event_listing(event, index=index) for index, event in enumerate(chunk, offset+1)]
            try:
                markup, token = await private_ux.listing_markup(chat_id, events, offset, token)
            except Exception:
                markup = {"inline_keyboard": []}
                logger.warning("Couldn't store schedule listing buttons")
            if offset >= 90:
                markup = {"inline_keyboard": []}
            for j, message in enumerate(_chunk_section_message(heading + ":", lines)):
                if j == 0 and markup["inline_keyboard"]:
                    await telegram.send_message(chat_id, message, markup)
                else:
                    await telegram.send_message(chat_id, message)


async def _lookup_named_event(chat_id,title,settings,telegram,calendar):
    if not title or len(title)>300:
        await telegram.send_message(chat_id,"Which event are you looking for?")
        return
    events=await asyncio.to_thread(calendar.list_events,30)
    if not _turn_is_current(chat_id):
        return
    needle=re.sub(r"[^a-z0-9]+"," ",title.casefold()).strip()
    matches=[event for event in events if needle and needle in re.sub(r"[^a-z0-9]+"," ",event.title.casefold()).strip()]
    if not matches:
        await telegram.send_message(chat_id,f"I couldn't find an upcoming event called {title} in the next 30 days.")
        return
    recent_event_lists[chat_id]=ConversationContext(matches,time.monotonic()+PENDING_TTL_SECONDS)
    for message in _chunk_section_message("Matching events:",[_format_event_listing(event,index=i) for i,event in enumerate(matches,1)]):
        await telegram.send_message(chat_id,message)


async def _route_natural_intent(chat_id,text,settings,telegram,calendar,parser,cron):
    classify=getattr(parser,"classify_intent",None)
    if not callable(classify):
        return False
    try:
        intent=await asyncio.to_thread(classify,text,datetime.now(settings.timezone),settings.user_timezone)
    except Exception:
        logger.warning("Natural-language intent interpretation unavailable")
        return False
    if not _turn_is_current(chat_id):
        return True
    if not isinstance(intent,natural.Intent):
        return False
    if intent.confidence!="high" or intent.intent=="unknown":
        await telegram.send_message(chat_id,"I’m not quite sure what you mean. Do you want to check your schedule, find free time, or add something?")
        return True
    if intent.intent=="agenda" and intent.query and natural.agenda(intent.query):
        await _show_agenda_request(chat_id,intent.query,settings,telegram,calendar)
    elif intent.intent=="availability" and intent.query and natural.availability(intent.query):
        await _handle_message(chat_id,intent.query,settings,telegram,calendar,parser,cron)
    elif intent.intent=="lookup" and intent.query:
        await _lookup_named_event(chat_id,intent.query,settings,telegram,calendar)
    elif intent.intent=="tasks":
        await personal.handle(chat_id,"/tasks",settings,telegram,calendar)
    elif intent.intent in {"now","calendars","reminders","help"}:
        await _handle_message(chat_id,"/"+intent.intent,settings,telegram,calendar,parser,cron)
    elif intent.intent=="chat":
        await telegram.send_message(chat_id,"I'm here to help with your schedule, tasks and reminders. What would you like to plan?")
    elif intent.intent=="propose" and natural.allowed_proposal(intent.query):
        token=uuid4().hex
        pending_intents[chat_id]=PendingIntent(intent.query,token,time.monotonic()+PENDING_TTL_SECONDS)
        await telegram.send_message(chat_id,"Did I understand you correctly?\n"+intent.query+"\nNothing has changed yet.",
            {"inline_keyboard":[[{"text":"Yes, continue","callback_data":f"intent:{token}:yes"},{"text":"No","callback_data":f"intent:{token}:no"}]]})
    else:
        await telegram.send_message(chat_id,"I’m not sure I understood. Try a different way of asking, or open /menu.")
    return True


async def _add_event(chat_id, text, settings, telegram, calendar, parser, now=None):
    if not _turn_is_current(chat_id):
        return
    media_generation = media_requests.get(chat_id)
    media_source = None
    if media_generation is not None:
        media_source = ("", time.monotonic() + PENDING_TTL_SECONDS)
        pending_media[chat_id] = media_source
    lowered = text.lower()
    now = now or datetime.now(settings.timezone)
    date_text = _latest_detail_text(text, DATE_HINT_PATTERN, remove_ranges=True)
    time_text = _latest_detail_text(text, TIME_HINT_PATTERN)
    try:
        question = _weekday_date_question(date_text, settings, now)
        clocks = _clock_range_from_text(time_text)
    except ValueError as exc:
        question = str(exc)
    if question:
        await _ask_event_detail(chat_id, text, question, now, telegram)
        return
    if (
        _is_explicit_add_request(lowered)
        and "\nUser follow-up:" not in text
        and _date_from_text(lowered, settings)
        and not _has_explicit_event_time(lowered)
        and not re.search(r"\b(?:all|whole)[\s-]+day\b", lowered)
    ):
        await _ask_event_detail(chat_id, text, "What time? You can also say 'all day'.", now, telegram)
        return
    try:
        event = _explicit_all_day_event(text, settings) or await asyncio.to_thread(
            parser.parse_event, _event_parser_text(text), now, settings.user_timezone,
        )
    except Exception:
        if not _turn_is_current(chat_id) or (media_generation is not None and (media_requests.get(chat_id) != media_generation or pending_media.get(chat_id) is not media_source)):
            return
        await _ask_event_detail(chat_id, text, "I couldn't interpret that just now. Your draft is retained. Reply 'retry', give clearer details, or /cancel. No event was added.", now, telegram)
        return
    if not _turn_is_current(chat_id) or (media_generation is not None and (media_requests.get(chat_id) != media_generation or pending_media.get(chat_id) is not media_source)):
        return
    if clocks:
        _apply_clock_range(event, clocks, date_text, settings, now)
    missing = getattr(event, "missing_fields", [])
    question = next((prompt for field, prompt in (
        ("date", "Which date?"),
        ("time", "What time? You can also say 'all day'."),
        ("duration", "How long? For example, '1 hour' or 'until 4pm'."),
    ) if field in missing and (field == "date" or not event.all_day)), None)
    if question or event.confidence == "low" or event.start is None or event.end is None:
        await _ask_event_detail(chat_id, text, question or "What date and time should I use? Include an end time or duration, or say 'all day'.", now, telegram)
        return
    event = ParsedEvent.model_validate(event.model_dump())
    try:
        event.reminders = _reminders_from_text(text)
    except ValueError as exc:
        await _ask_event_detail(chat_id, text, str(exc), now, telegram)
        return
    reminder_instructions = _reminder_instructions(text)
    if reminder_instructions and any(action.endswith("_model") for action, _ in reminder_instructions[:-1]):
        await _ask_event_detail(chat_id, text, "Please restate all desired reminders in minutes, for example '60 minutes before and 15 minutes before'.", now, telegram)
        return
    if reminder_instructions and reminder_instructions[-1][0].endswith("_model"):
        action, instruction = reminder_instructions[-1]
        if len(re.findall(REMINDER_LEAD_PATTERN, _instruction_text(instruction), flags=re.I)) > 1:
            await _ask_event_detail(chat_id, text, "Please restate all desired reminders in minutes, for example '60 minutes before and 15 minutes before'.", now, telegram)
            return
        if action == "remove_model" or not event.reminder_minutes:
            await _ask_event_detail(chat_id, text, "Please specify the reminder lead time in minutes, for example '15 minutes before'.", now, telegram)
            return
        reminder = ReminderSpec(minutes_before=event.reminder_minutes, message=_reminder_message_from_text(instruction))
        if not any((item.minutes_before, item.message) == (reminder.minutes_before, reminder.message) for item in event.reminders):
            event.reminders.append(reminder)
    elif reminder_instructions is None and not event.reminders and event.reminder_minutes:
        event.reminders = [ReminderSpec(minutes_before=event.reminder_minutes, message=_reminder_message_from_text(text))]
    if reminder_instructions is None and not event.reminders and not re.search(r"\b(?:no|without|disable|skip) (?:a )?reminders?\b", text, re.I):
        lead = await preferences.default_reminder(chat_id)
        if lead:
            event.reminders = [ReminderSpec(minutes_before=lead)]
    event.reminder_minutes = event.reminders[0].minutes_before if event.reminders else None
    _apply_recurrence_from_text(event, text)
    if event.start.tzinfo is not None and event.end.tzinfo is not None:
        _apply_all_day_from_text(event, time_text, settings)
    if event.start.tzinfo is None or event.end.tzinfo is None:
        await _ask_event_detail(chat_id, text, "I couldn't resolve the date/time in your timezone. Please resend the intended date and time.", now, telegram)
        return
    if event.end <= event.start:
        await _ask_event_detail(chat_id, text, "When should it end? Please give an end time after the start, or a positive duration.", now, telegram)
        return
    pending_event_drafts.pop(chat_id, None)
    _apply_weekday_from_text(event, date_text, now)
    if chat_id in media_requests:
        token = uuid4().hex
        media_previews[chat_id] = PendingEventConflict(event, text, now, token, time.monotonic() + PENDING_TTL_SECONDS)
        media_requests[chat_id] = time.monotonic() + PENDING_TTL_SECONDS
        details = f"Suggested event: {event.title} — {_format_event_range(event)}"
        if event.location:
            details += f"\n📍 {event.location}"
        details += f"\nCalendar: {event.calendar_name or 'your default calendar'}"
        if event.recurrence:
            details += f"\nRepeats: {event.recurrence}"
        if event.reminders:
            details += "\n⏰ " + _reminder_confirmation(event.reminders)
        await telegram.send_message(chat_id, details + "\nAdd this event? You can correct the details first. Choose within 5 minutes.", {
            "inline_keyboard": [[{"text": "Add event", "callback_data": f"media:{token}:add"},
                                 {"text": "Cancel", "callback_data": f"media:{token}:cancel"}]]})
        return
    await _check_and_create_event(chat_id, event, text, now, telegram, calendar)


async def _suggest_available_times(chat_id, text, settings, telegram, calendar):
    query = re.sub(r"^/suggest(?:@\w+)?\s*", "", text.lower())
    # /suggest 2 hours tomorrow and natural-language "suggest a time for 2 hours tomorrow".
    if re.match(r"^\d", query):
        query = "for " + query
    if not re.search(r"\bfor\s+(?:at least\s+)?\d+(?:\.\d+)?\s*(?:hours?|hrs?|h|minutes?|mins?|m)\b", query):
        await telegram.send_message(chat_id, "Tell me the duration, e.g. /suggest 90 minutes tomorrow.")
        return
    now = datetime.now(settings.timezone)
    try:
        day, minutes = _availability_request(query, settings, now)
        first = datetime.combine(day or now.date(), datetime.min.time(), tzinfo=settings.timezone)
        end = first + timedelta(days=1 if day else 7)
        start = max(first, now)
        if start >= end:
            await telegram.send_message(chat_id, "That date has already passed.")
            return
        events = await asyncio.to_thread(calendar._list_events_between, start, end)
        preferred_value, work_value = await preferences.effective_hours(chat_id, settings)
        preferred, work = parse_preference(preferred_value), parse_preference(work_value)
        duration = timedelta(minutes=minutes)
        slots = []
        for candidate in candidate_slots(start, end, duration, events, preferred, work):
            slots.append(_format_event_range(ParsedEvent(title="Available", start=candidate, end=candidate+duration,
                                                         confidence="high")))
            if len(slots) == 3:
                break
    except ValueError as exc:
        await telegram.send_message(chat_id, str(exc))
        return
    if not _turn_is_current(chat_id):
        return
    heading = f"Suggested free times ({minutes} min, local time)"
    heading += ", using your configured hours:" if preferred or work else " (no preferred/work hours configured):"
    await telegram.send_message(chat_id, heading + ("\n" + "\n".join(f"• {slot}" for slot in slots)
                                if slots else "\nNo available slots of that duration. Try a different date or duration."))


async def _check_proposed_intervals(calendar, event, existing=None, series=False):
    rule = event.recurrence
    if series and not rule:
        rule = await asyncio.to_thread(calendar.series_recurrence, existing)
    tzname = getattr(calendar, "_timezone", None)
    tz = ZoneInfo(tzname) if isinstance(tzname, str) else None
    intervals = occurrence_intervals(event, rule, tz)
    if existing is not None and not existing.blocks_time:
        return []
    events = await asyncio.to_thread(calendar._list_events_between, intervals[0][0], max(end for _, end in intervals))
    return conflicts_in_intervals(events, intervals, existing, series)


async def _check_and_create_event(chat_id, event, text, now, telegram, calendar):
    if not _turn_is_current(chat_id):
        return
    lowered = text.lower()
    try:
        conflicts = await _check_proposed_intervals(calendar, event)
    except ValueError:
        await telegram.send_message(chat_id, "I couldn't safely check this recurrence. Please use a supported recurrence or edit it directly in Calendar.")
        return
    if not _turn_is_current(chat_id):
        return
    if conflicts and "add anyway" not in lowered:
        details = "\n".join(f"• {existing.title} — {_format_event_range(existing)}" for existing in conflicts[:3])
        token = uuid4().hex
        pending_event_conflicts[chat_id] = PendingEventConflict(event, text, now, token, time.monotonic() + PENDING_TTL_SECONDS)
        buttons = [[{"text": label, "callback_data": f"conflict:{token}:{action}"} for label, action in (
            ("Add anyway", "add"), ("Change time", "change"), ("Cancel", "cancel"),
        )]]
        if not event.all_day:
            buttons.append([{"text": "Suggest times", "callback_data": f"conflict:{token}:suggest"}])
        await telegram.send_message(chat_id, f"⚠️ This overlaps with:\n{details}\n\nPending: {event.title} — {_format_event_range(event)}\nChoose an option within 5 minutes.", {"inline_keyboard": buttons})
        return
    await _create_event(chat_id, event, telegram, calendar)


@_conversation_handler(callback=True)
async def handle_conflict_callback(chat_id, callback_id, data, settings, telegram, calendar):
    match = re.fullmatch(r"conflict:([a-f0-9]{32}):(add|change|cancel|suggest|slot:[01])", data)
    pending = pending_event_conflicts.get(chat_id)
    if not match or not pending or match.group(1) != pending.token or pending.expires_at <= time.monotonic():
        if pending and pending.expires_at <= time.monotonic():
            pending_event_conflicts.pop(chat_id, None)
        message = "This choice has expired or was already used. Please send the event details again."
        if callback_id:
            await telegram.answer_callback_query(callback_id, message)
        else:
            await telegram.send_message(chat_id, message)
        return
    # Consume before awaiting so repeated taps cannot create the same draft twice.
    pending_event_conflicts.pop(chat_id, None)
    action = match.group(2)
    if action == "suggest":
        lookup_token = uuid4().hex
        pending.token = lookup_token
        pending_event_conflicts[chat_id] = pending
        if callback_id:
            await telegram.answer_callback_query(callback_id)
        await _suggest_conflict_times(chat_id, pending, telegram, calendar, lookup_token, settings)
        return
    if callback_id:
        await telegram.answer_callback_query(callback_id)
    if action.startswith("slot:"):
        index = int(action[-1])
        if index >= len(pending.suggestions):
            await telegram.send_message(chat_id, "That time choice is no longer available. Please send a new request.")
            return
        proposed = pending.suggestions[index]
        if pending.existing:
            try:
                conflicts = await _check_proposed_intervals(calendar, proposed, pending.existing, pending.series)
            except ValueError:
                await telegram.send_message(chat_id, "I couldn't safely check the series recurrence. Please edit it directly in Calendar.")
                return
            if not _turn_is_current(chat_id):
                return
            if conflicts:
                await telegram.send_message(chat_id, "That slot is now occupied. Please send a new time for the event.")
                return
            await _commit_edit(chat_id, pending.existing, proposed, pending.series, telegram, calendar)
        else:
            request_text = re.sub(r"\badd\s+anyway\b", "add", pending.request_text, flags=re.I)
            await _check_and_create_event(chat_id, proposed, request_text, pending.now, telegram, calendar)
        return
    if action == "cancel":
        await telegram.send_message(chat_id, "Event edit cancelled." if pending.existing else "Event creation cancelled.")
    elif pending.existing:
        if action != "add":
            await telegram.send_message(chat_id, "Please send a new edit request to change the time.")
            return
        await _commit_edit(chat_id, pending.existing, pending.event, pending.series, telegram, calendar)
    elif action == "change":
        duration = (pending.event.end - pending.event.start).total_seconds() / 60
        text = _event_parser_text(pending.request_text)
        text += f"\nUser follow-up: Change the event's date/time using my next answer. Keep its duration of {duration:g} minutes unless I explicitly change it. Its current start is {pending.event.start.isoformat()}."
        await _ask_event_detail(chat_id, text, "What date or time should I use instead? For example, 'tomorrow at 4pm'.", pending.now, telegram)
    else:
        await _create_event(chat_id, pending.event, telegram, calendar)


async def _suggest_conflict_times(chat_id, pending, telegram, calendar, lookup_token, settings=None):
    def is_current():
        if not _turn_is_current(chat_id) or pending_event_conflicts.get(chat_id) is not pending or pending.token != lookup_token:
            return False
        if pending.expires_at <= time.monotonic():
            pending_event_conflicts.pop(chat_id, None)
            return False
        return True

    if not is_current():
        return
    if pending.event.all_day:
        pending_event_conflicts.pop(chat_id, None)
        await telegram.send_message(chat_id, "Please choose another date for this all-day event.")
        return
    start = max(pending.event.end, datetime.now(pending.event.start.tzinfo))
    horizon = start + timedelta(days=7)
    duration = pending.event.end - pending.event.start
    try:
        events = await asyncio.to_thread(calendar._list_events_between, start, horizon)
    except Exception:
        if is_current():
            pending_event_conflicts.pop(chat_id, None)
            raise
        return
    if not is_current():
        return
    occupied = sorted((event for event in events if not pending.existing or
                       (event.event_id, event.calendar_id) != (pending.existing.event_id, pending.existing.calendar_id)), key=lambda event: event.start)
    preferred_value, work_value = await preferences.effective_hours(chat_id, settings)
    preferred, work = parse_preference(preferred_value), parse_preference(work_value)
    if settings and (preferred or work):
        start = start.astimezone(settings.timezone)
        horizon = start + timedelta(days=7)
    choices = []
    for index, candidate in enumerate(candidate_slots(start, horizon, duration, occupied, preferred, work)):
        if index >= 12:  # bounded calendar reads for series candidates
            break
        proposal = pending.event.model_copy(update={"start": candidate, "end": candidate + duration})
        if pending.series or proposal.recurrence:
            try:
                if await _check_proposed_intervals(calendar, proposal, pending.existing, pending.series):
                    continue
            except ValueError:
                break
            if not is_current():
                return
        choices.append(proposal)
        if len(choices) == 2:
            break
    if not choices:
        pending_event_conflicts.pop(chat_id, None)
        await telegram.send_message(chat_id, "I couldn't find another slot of that length in the next 7 days. Try a different date or duration.")
        return
    pending.token = uuid4().hex
    pending.expires_at = time.monotonic() + PENDING_TTL_SECONDS
    pending.suggestions = choices
    pending_event_conflicts[chat_id] = pending
    buttons = [[{"text": _format_event_range(choice), "callback_data": f"conflict:{pending.token}:slot:{i}"}] for i, choice in enumerate(choices)]
    buttons.append([{"text": "Cancel", "callback_data": f"conflict:{pending.token}:cancel"}])
    await telegram.send_message(chat_id, f"Other available times for {pending.event.title}:\nChoose within 5 minutes; I'll check again before saving.", {"inline_keyboard": buttons})


async def _create_event(chat_id, event, telegram, calendar):
    if not _turn_is_current(chat_id):
        return
    target_calendar = await preferences.resolve_target(chat_id, calendar, event.calendar_name)
    if not _turn_is_current(chat_id):
        return
    if target_calendar is None:
        await telegram.send_message(chat_id, f"I couldn't find the {event.calendar_name or 'configured default'} calendar. Send 'calendar types' to see your available calendars.")
        return
    if target_calendar.access_role not in {"owner", "writer"}:
        await telegram.send_message(chat_id, f"I can see {target_calendar.name}, but you do not have permission to add events to it.")
        return
    created = await asyncio.to_thread(calendar.create_event, event, target_calendar.calendar_id)
    reminder_confirmation = ""
    if event.reminders:
        reminder_confirmation = "\n⏰ " + _reminder_confirmation(event.reminders)
    recurrence_confirmation = ""
    if event.recurrence:
        frequency = re.search(r"(?:^|[;:])FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(?:;|$)", event.recurrence)
        label = "Repeats " + frequency[1].lower() if frequency else "Recurring event"
        if re.search(r"(?:^|;)INTERVAL=(?!1(?:;|$))", event.recurrence):
            label = "Recurring event"
        recurrence_confirmation = "\n🔁 " + label + "\nConflict check: first 56 days only."
    calendar_confirmation = f"\n🗓️ Calendar: {target_calendar.name}"
    created = created.model_copy(update={"calendar_name": target_calendar.name})
    await _send_saved_event(chat_id, created, bool(event.recurrence), telegram,
                            f"✅ Added: {created.title} — {_format_event_range(created)}{calendar_confirmation}{recurrence_confirmation}{reminder_confirmation}")


async def _send_saved_event(chat_id, created, recurring, telegram, message, undo_button=None):
    if not _turn_is_current(chat_id):
        await telegram.send_message(chat_id, message)
        return
    token = uuid4().hex
    if recurring:
        created = created.model_copy(update={"recurring_event_id": created.event_id})
    _remember_event(chat_id, created)
    pending_actions[chat_id] = PendingAction([created], time.monotonic() + PENDING_TTL_SECONDS,
                                           "created", "recurring series" if recurring else "", token)
    buttons = [{"text": label, "callback_data": f"created:{token}:{action}"} for label, action in (
        ("Change series date/time" if recurring else "Change date/time", "change"),
        ("Change series calendar" if recurring else "Change calendar", "calendar"),
        ("Delete series" if recurring else "Delete this event", "delete"),
    )]
    controls = "\nThese buttons affect the whole series." if recurring else ""
    await telegram.send_message(chat_id, f"{message}{controls}\nChange or delete using the buttons within 5 minutes.", {"inline_keyboard": [buttons[:2], buttons[2:]] + ([[undo_button]] if undo_button else [])})


@_conversation_handler(callback=True)
async def handle_created_callback(chat_id, callback_id, data, telegram, calendar):
    match = re.fullmatch(r"created:([a-f0-9]{32}):(change|delete|calendar|cancel|pick:(\d+))", data)
    pending = pending_actions.get(chat_id)
    action = match.group(2) if match else ""
    expected_state = "created_calendar" if action.startswith("pick:") or action == "cancel" else "created"
    if not match or not pending or pending.action != expected_state or pending.token != match.group(1) or pending.expires_at <= time.monotonic():
        if pending and pending.expires_at <= time.monotonic():
            pending_actions.pop(chat_id, None)
        await telegram.answer_callback_query(callback_id, "These event shortcuts expired or were already used. Please send a new edit/delete request.")
        return
    pending_actions.pop(chat_id, None)
    if action == "change":
        pending.action = "created_edit"
        pending.token = uuid4().hex
        pending.expires_at = time.monotonic() + PENDING_TTL_SECONDS
        pending_actions[chat_id] = pending
    elif action == "calendar" or action.startswith("pick:"):
        pending.action = "created_calendar" if action == "calendar" else "created_moving"
        pending.token = uuid4().hex
        pending.expires_at = time.monotonic() + PENDING_TTL_SECONDS
        pending_actions[chat_id] = pending
    await telegram.answer_callback_query(callback_id)
    if not _turn_is_current(chat_id):
        return
    event = pending.events[0]
    if action == "cancel":
        await telegram.send_message(chat_id, "Calendar change cancelled. The saved event is unchanged.")
        return
    if action == "calendar":
        if event.recurring_event_id and not pending.request_text:
            if pending_actions.get(chat_id) is pending:
                pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "Changing calendar for one recurring occurrence is unavailable. Please send an explicit request for the whole series.")
            return
        try:
            choices = await asyncio.to_thread(calendar.list_calendars)
        except Exception:
            if pending_actions.get(chat_id) is pending:
                pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "I couldn't load your calendars. The event is unchanged. Please send a new request.")
            return
        if pending_actions.get(chat_id) is not pending:
            return
        pending.calendars = [c for c in choices if c.access_role in {"owner", "writer"} and c.calendar_id != event.calendar_id]
        if not pending.calendars:
            pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "There are no other writable calendars. The saved event is unchanged.")
            return
        buttons = [[{"text": c.name, "callback_data": f"created:{pending.token}:pick:{i}"}] for i, c in enumerate(pending.calendars)]
        buttons.append([{"text": "Cancel", "callback_data": f"created:{pending.token}:cancel"}])
        scope = "whole series" if pending.request_text else "event"
        await telegram.send_message(chat_id, f"Choose a calendar for this {scope}: {event.title}\nCurrent calendar: {event.calendar_name}\nChoose within 5 minutes, or send /cancel.", {"inline_keyboard": buttons})
        return
    if action.startswith("pick:"):
        index = int(match.group(3))
        if index >= len(pending.calendars):
            if pending_actions.get(chat_id) is pending:
                pending_actions.pop(chat_id, None)
            await telegram.send_message(chat_id, "Invalid calendar choice. Please send a new request.")
            return
        try:
            moved = await asyncio.to_thread(calendar.move_event, event, pending.calendars[index])
        except CalendarMoveError as exc:
            await telegram.send_message(chat_id, f"The event moved to {exc.event.calendar_name}, but reminder preservation failed. Please inspect its reminders before retrying.")
            return
        except Exception:
            logger.exception("Calendar move failed")
            await telegram.send_message(chat_id, "I couldn't complete the calendar change. Please inspect your calendars before sending a new request.")
            return
        finally:
            still_current = pending_actions.get(chat_id) is pending
            if still_current:
                pending_actions.pop(chat_id, None)
        message = f"✅ Moved: {moved.title} — {_format_event_range(moved)}\n🗓️ Calendar: {moved.calendar_name}"
        if still_current:
            await _send_saved_event(chat_id, moved, bool(pending.request_text), telegram, message)
        else:
            await telegram.send_message(chat_id, message)
        return
    if match.group(2) == "delete":
        await _ask_delete_confirmation(chat_id, event, telegram, series=bool(pending.request_text))
    else:
        scope = "the whole series" if pending.request_text else "this event"
        question = "What date or time should I use"
        example = "For example, 'Tue', '4pm' or 'Tue 8-10pm'. Date-only replies keep the current time and duration."
        await telegram.send_message(chat_id, f"{question} for {scope}: {event.title} — {_format_event_range(event)}?\n{example} Reply within 5 minutes, or send /cancel.")


async def _ask_event_detail(chat_id, text, question, now, telegram):
    if not _turn_is_current(chat_id):
        return
    if chat_id in media_requests:
        media_requests[chat_id] = time.monotonic() + PENDING_TTL_SECONDS
    pending_event_drafts[chat_id] = PendingEventDraft(text, now, time.monotonic() + PENDING_TTL_SECONDS)
    await telegram.send_message(chat_id, f"{question}\nFor: {text.split(chr(10))[0][:300]}\nReply within 5 minutes, or send /cancel.")


def _is_explicit_series_delete(text: str, event: CalendarEvent) -> bool:
    if not event.recurring_event_id:
        return False
    lowered = text.casefold()
    return (
        any(term in lowered for term in ("weekly", "recurring", "series", "every "))
        or ("all" in lowered and any(term in lowered for term in ("session", "occurrence")))
    )


async def _ask_delete_confirmation(
    chat_id: int, event: CalendarEvent, telegram: TelegramClient, *, series: bool = False,
) -> None:
    if not _turn_is_current(chat_id):
        return
    token = uuid4().hex
    pending_actions[chat_id] = PendingAction(
        [event], time.monotonic() + PENDING_TTL_SECONDS, "delete_confirm", "",
        token, series=series,
    )
    target = "the entire recurring series" if series else "this event"
    undo_note = (
        "This deletion cannot be undone by the bot."
        if series or event.recurring_event_id
        else "You can undo this deletion for 5 minutes."
    )
    await telegram.send_message(
        chat_id,
        f"⚠️ Delete {target}?\n{event.title} — {_format_event_range(event)}"
        f"{f' · {event.calendar_name}' if event.calendar_name else ''}\n{undo_note}",
        {"inline_keyboard": [[
            {"text": "Confirm deletion", "callback_data": f"delete:{token}:confirm"},
            {"text": "Cancel", "callback_data": f"delete:{token}:cancel"},
        ]]},
    )


async def _complete_event_deletion(chat_id: int, pending: PendingAction, telegram, calendar) -> None:
    if not _turn_is_current(chat_id):
        return
    event = pending.events[0]
    _clear_conversation(chat_id)
    if pending.series:
        await asyncio.to_thread(calendar.delete_series, event)
        await telegram.send_message(chat_id, f"✅ Deleted recurring series: {event.title}. This cannot be undone by the bot.")
        return
    if event.recurring_event_id:
        await asyncio.to_thread(calendar.delete_event, event)
        await telegram.send_message(chat_id, f"✅ Deleted recurring occurrence: {event.title} — {_format_time(event.start)}. This cannot be undone by the bot.")
        return
    resource = await asyncio.to_thread(calendar.delete_event_with_undo, event)
    if not _turn_is_current(chat_id) or chat_id in pending_actions:
        await telegram.send_message(
            chat_id, f"✅ Deleted: {event.title} — {_format_time(event.start)}",
        )
        return
    token = uuid4().hex
    pending_actions[chat_id] = PendingAction(
        [event], time.monotonic() + PENDING_TTL_SECONDS, "undo_delete", "",
        token, deleted_resource=resource,
    )
    await telegram.send_message(
        chat_id, f"✅ Deleted: {event.title} — {_format_time(event.start)}",
        {"inline_keyboard": [[{
            "text": "Undo", "callback_data": f"delete:{token}:undo",
        }]]},
    )


async def _restore_deleted_event(chat_id: int, pending: PendingAction, telegram, calendar) -> None:
    if not _turn_is_current(chat_id):
        return
    event = pending.events[0]
    if pending.deleted_resource is None:
        await telegram.send_message(chat_id, "I no longer have the deleted event details needed to restore it. Please check Google Calendar.")
        return
    restored = await asyncio.to_thread(
        calendar.restore_deleted_event,
        pending.deleted_resource,
        event.calendar_id,
        event.calendar_name,
    )
    await telegram.send_message(
        chat_id,
        f"↩️ Restored: {restored.title} — {_format_event_range(restored)}"
        f"{f' · {restored.calendar_name}' if restored.calendar_name else ''}",
    )


@_conversation_handler(callback=True)
async def handle_delete_callback(chat_id, callback_id, data, telegram, calendar) -> None:
    match = re.fullmatch(r"delete:([a-f0-9]{32}):(confirm|cancel|undo)", data)
    pending = pending_actions.get(chat_id)
    action = match.group(2) if match else ""
    expected_action = "undo_delete" if action == "undo" else "delete_confirm"
    if (
        not match or not pending or pending.action != expected_action
        or pending.token != match.group(1) or pending.expires_at <= time.monotonic()
    ):
        if pending and pending.expires_at <= time.monotonic():
            pending_actions.pop(chat_id, None)
        await telegram.answer_callback_query(callback_id, "This deletion choice expired or was already used.")
        return
    pending_actions.pop(chat_id, None)
    await telegram.answer_callback_query(callback_id)
    if action == "cancel":
        await telegram.send_message(chat_id, "Event deletion cancelled.")
    elif action == "undo":
        await _restore_deleted_event(chat_id, pending, telegram, calendar)
    else:
        await _complete_event_deletion(chat_id, pending, telegram, calendar)


async def _remove_scheduled_reminder(reminder: ScheduledReminder, calendar: CalendarClient, cron: CronJobClient | None) -> None:
    if reminder.event_id.startswith("cron:"):
        if not cron:
            raise RuntimeError("Independent reminders are not configured")
        await cron.delete_reminder(int(reminder.event_id.removeprefix("cron:")))
    elif reminder.standalone:
        await asyncio.to_thread(calendar.delete_event, CalendarEvent(
            event_id=reminder.event_id,
            title=reminder.reminder.message or "Reminder",
            start=reminder.due_at,
            end=reminder.due_at,
            calendar_id=reminder.calendar_id,
            is_standalone_reminder=True,
        ))
    else:
        await asyncio.to_thread(
            calendar.remove_reminder,
            reminder.event_id, reminder.reminder.reminder_id, reminder.calendar_id,
        )


async def _edit_event(chat_id: int, text: str, existing: CalendarEvent, settings: Settings, telegram: TelegramClient, calendar: CalendarClient, parser: GroqParser, *, preserve_clock=False) -> None:
    if not _turn_is_current(chat_id):
        return
    now = datetime.now(settings.timezone)
    destination = re.split(r"\bto\b", text, maxsplit=1, flags=re.IGNORECASE)[-1]
    date_text = _latest_detail_text(destination, DATE_HINT_PATTERN, remove_ranges=True)
    time_text = _latest_detail_text(destination, TIME_HINT_PATTERN)
    try:
        question = _weekday_date_question(date_text, settings, now)
        clocks = _clock_range_from_text(time_text)
    except ValueError as exc:
        question = str(exc)
    if question:
        await telegram.send_message(chat_id, f"{question}\nPlease resend the edit with the intended date and time.")
        return
    location_match = re.search(r"\b(?:to\s+be\s+)?at\s+(.+?)\s*$", text, flags=re.IGNORECASE)
    if location_match and not _has_explicit_event_time(text):
        edited = ParsedEdit(
            title=existing.title, start=existing.start, end=existing.end or existing.start,
            location=location_match.group(1).strip(), confidence="high", all_day=existing.all_day,
        )
    else:
        edited = await asyncio.to_thread(parser.parse_edit, text, existing, settings.user_timezone)
        if not _turn_is_current(chat_id):
            return
        if clocks:
            if not re.search(DATE_HINT_PATTERN, _without_clock_ranges(date_text), flags=re.IGNORECASE):
                edited.start = existing.start
                edited.end = existing.start
            _apply_clock_range(edited, clocks, date_text, settings, now)
        if edited.start.tzinfo is not None and edited.end.tzinfo is not None:
            _apply_weekday_from_text(edited, date_text, now)
    if edited.confidence == "low" or edited.start.tzinfo is None or edited.end.tzinfo is None:
        pending_actions[chat_id] = PendingAction([existing], time.monotonic() + PENDING_TTL_SECONDS, "followup_edit", text)
        await telegram.send_message(chat_id, f"What date or time should I use for {existing.title} — {_format_event_range(existing)}? For example, 'Friday after 7pm for 1 hour'. Reply within 5 minutes, or /cancel.")
        return
    _apply_all_day_from_text(edited, time_text, settings)
    if (preserve_clock and not _has_explicit_event_time(time_text)
            and not re.search(DURATION_HINT_PATTERN, time_text, flags=re.I)
            and not re.search(r"\b(?:all|whole)[\s-]+day\b", time_text, flags=re.I)):
        target = _local_schedule_date(date_text, settings, now) or edited.start.astimezone(settings.timezone).date()
        local_start = existing.start.astimezone(settings.timezone)
        local_end = (existing.end or existing.start).astimezone(settings.timezone)
        shift = target - local_start.date()
        edited.start, edited.end = local_start + shift, local_end + shift
        edited.all_day = existing.all_day
    if edited.end <= edited.start:
        await telegram.send_message(chat_id, "Please give an end time after the start.")
        return
    series = _is_series_edit(text, existing)
    if series:
        _apply_recurrence_from_text(edited, text)
    if edited.start != existing.start or edited.end != existing.end or edited.recurrence:
        try:
            conflicts = await _check_proposed_intervals(calendar, edited, existing, series)
        except ValueError:
            await telegram.send_message(chat_id, "I couldn't safely check this recurrence. Please edit the series directly in Calendar.")
            return
        if not _turn_is_current(chat_id):
            return
        if conflicts:
            token = uuid4().hex
            pending_event_conflicts[chat_id] = PendingEventConflict(edited, text, datetime.now(settings.timezone), token,
                time.monotonic() + PENDING_TTL_SECONDS, existing, series)
            details = "\n".join(f"• {event.title} — {_format_event_range(event)}" for event in conflicts[:3])
            await telegram.send_message(chat_id, f"⚠️ This edit overlaps with:\n{details}\n\nProposed: {edited.title} — {_format_event_range(edited)}\nChoose within 5 minutes.",
                {"inline_keyboard": [[{"text": "Apply anyway", "callback_data": f"conflict:{token}:add"}, {"text": "Cancel", "callback_data": f"conflict:{token}:cancel"}]] +
                 ([[{"text": "Suggest times", "callback_data": f"conflict:{token}:suggest"}]] if not edited.all_day else [])})
            return
    await _commit_edit(chat_id, existing, edited, series, telegram, calendar)


async def _commit_edit(chat_id, existing, edited, series, telegram, calendar):
    if not _turn_is_current(chat_id):
        return
    current_pending = pending_actions.get(chat_id)
    if series:
        updated = await asyncio.to_thread(calendar.update_series, existing, edited)
        message = _format_series_update_confirmation(updated, edited.recurrence)
    else:
        updated = await asyncio.to_thread(calendar.update_event, existing, edited)
        message = _format_update_confirmation(updated)
    if pending_actions.get(chat_id) is current_pending:
        undo_button = None
        if not series and not existing.recurring_event_id and not updated.recurring_event_id and updated.etag and existing.end:
            try:
                undo_button = await private_ux.register_undo(chat_id, {"kind": "edit",
                    "old": existing.model_dump(mode="json"), "updated": updated.model_dump(mode="json")})
            except Exception:
                logger.warning("Couldn't store edit undo")
        await _send_saved_event(chat_id, updated, series, telegram, message, undo_button)
    else:
        await telegram.send_message(chat_id, message)


async def _set_reminder(chat_id: int, text: str, event: CalendarEvent, settings: Settings, telegram: TelegramClient, calendar: CalendarClient, parser: GroqParser) -> None:
    if not _turn_is_current(chat_id):
        return
    _remember_event(chat_id, event)
    reminder = await asyncio.to_thread(parser.parse_reminder_for_event, text, event, settings.user_timezone)
    if not _turn_is_current(chat_id):
        return
    if reminder.confidence == "low":
        pending_actions[chat_id] = PendingAction([event], time.monotonic() + PENDING_TTL_SECONDS, "followup_remind", text)
        await telegram.send_message(chat_id, f"When should I remind you about {event.title}? For example, '1 hour before'. Reply within 5 minutes, or /cancel.")
        return
    message = _reminder_message_from_text(text)
    reminder_instructions = _reminder_instructions(text)
    append = reminder_instructions[-1][0] in {"append", "append_model"} if reminder_instructions else any(word in text.split("\nUser follow-up:")[-1].lower() for word in ("another", "also", "additional"))
    await asyncio.to_thread(calendar.set_reminder, event, reminder.reminder_minutes, message, append)
    unit = "minute" if reminder.reminder_minutes == 1 else "minutes"
    action = "Additional reminder set" if append else "Reminder set"
    message_line = f"\n📝 {message}" if message else ""
    await telegram.send_message(chat_id, f"⏰ {action}: {event.title} — {reminder.reminder_minutes} {unit} before {_format_time(event.start)}{message_line}")


def _is_existing_reminder_request(text: str) -> bool:
    text = _command_text(text)
    return bool(re.match(r"^(?:remind me|(?:set|add) (?:a|another|additional) reminder)\b", text, flags=re.I)
                or _explicit_reminder_target(text, "set|add|change|edit|update|move|reschedule") is not None)


def _is_standalone_reminder_request(text: str) -> bool:
    lowered = _command_text(text).lower()
    if lowered.startswith(("remind me to ", "remind me at ", "remind me in ")):
        return True

    # A lead time links a reminder to an existing event (for example,
    # "set a reminder one day before IPPT"). An absolute/relative clock time
    # instead describes an independent notification.
    if re.search(REMINDER_LEAD_PATTERN, lowered, flags=re.I) or re.search(r"\b(?:minutes?|mins?|hours?|hrs?|days?|weeks?)\s+before\b", lowered):
        return False
    command = re.match(
        r"^(?:please\s+)?(?:remind\s+me|(?:set(?:\s+me)?|add)(?:\s+up)?\s+(?:a\s+)?reminder)\b",
        lowered,
    )
    if not command:
        return False
    schedule = lowered[command.end():]
    return bool(re.search(
        r"\b(?:in\s+\d+\s*(?:minutes?|mins?|hours?|hrs?|days?)\b|"
        r"today|tonight|tomorrow|tmr|at\s+\d{1,2}(?::|\.)?\d{0,2}\s*(?:am|pm)?|"
        r"on\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d{1,2}\b))",
        schedule,
    ))


def _is_calendar_list_request(text: str) -> bool:
    normalized = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    compact = normalized.replace(" ", "")
    return (
        normalized in {"calendar", "calendars", "calendar list", "calendars list", "calendar types"}
        or compact in {"calendarlist", "calendarslist"}
        or any(phrase in normalized for phrase in ("list calendars", "show calendars", "my calendars", "what calendars"))
    )


def _telegram_command(text: str) -> str | None:
    """Return a normalized Telegram slash command, including @bot suffix forms."""
    match = re.match(r"^/([a-z][a-z0-9_]*)(?:@\w+)?(?:\s|$)", text.strip(), flags=re.IGNORECASE)
    return match.group(1).lower() if match else None


def _calendar_create_name(text: str) -> str | None:
    return _calendar_name_from_command(text, r"create|add|make", r"a(?:\s+new)?|new")


def _calendar_delete_name(text: str) -> str | None:
    return _calendar_name_from_command(text, r"delete|remove", r"the|my")


def _calendar_name_from_command(text: str, verbs: str, determiner: str) -> str | None:
    prefix = re.match(
        rf"^(?:{verbs})\s+(?:(?:{determiner})\s+)?calend[ae]r(?:\s+(?:called|named))?\s+(.+?)\s*$",
        text, flags=re.IGNORECASE,
    )
    if prefix:
        return _clean_calendar_name(prefix.group(1))

    suffix = re.match(
        rf"^(?:{verbs})\s+(?:(?:{determiner})\s+)?(.+?)\s+calend[ae]r\s*$",
        text, flags=re.IGNORECASE,
    )
    if not suffix:
        return None
    candidate = suffix.group(1).strip()
    # Suffix wording is inherently more ambiguous. Do not reinterpret an
    # event request such as "add meeting tomorrow in School calendar" as a
    # request to create a calendar with the entire event text as its name.
    if len(candidate.split()) > 6 or re.search(
        r"\b(?:in|on|at|from|tomorrow|today|tonight|every|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
        r"\d{1,2}(?::|\.)\d{2}|\d{1,2}\s*(?:am|pm))\b",
        candidate, flags=re.IGNORECASE,
    ):
        return None
    return _clean_calendar_name(candidate)


def _clean_calendar_name(name: str) -> str | None:
    cleaned = name.strip().strip("\"'").strip()
    return cleaned[:300] or None


def _is_explicit_add_request(text: str) -> bool:
    return bool(re.match(r"^(?:add|create|put)\b", _command_text(text), flags=re.I))


def _has_explicit_event_time(text: str) -> bool:
    """Recognize clock times without mistaking a date or location for one."""
    lowered = text.lower()
    return bool(
        re.search(r"\b\d{1,2}(?::|\.)\d{2}\s*(?:am|pm)?\b", lowered)
        or re.search(r"\b\d{1,2}\s*(?:am|pm)\b", lowered)
        or re.search(r"\b(?:at|from)\s+\d{1,2}\s+(?:to|until|till|-)\s+\d{1,2}\b", lowered)
        or re.search(WORD_CLOCK_PATTERN, lowered)
    )


def _event_parser_text(text: str) -> str:
    """Remove routing controls and normalize all-day synonyms before LLM parsing."""
    normalized = re.sub(r"^\s*add\s+anyway\b", "add", text, flags=re.IGNORECASE)
    return re.sub(r"\bwhole[\s-]+day\b", "all day", normalized, flags=re.IGNORECASE)


def _explicit_all_day_event(text: str, settings: Settings) -> ParsedEvent | None:
    """Parse concise '<day> whole day with <title>' requests without the LLM."""
    normalized = re.sub(r"^\s*add(?:\s+anyway)?\s+", "", text.strip(), flags=re.IGNORECASE)
    match = re.match(
        rf"(?P<when>(?:on\s+)?(?:{WEEKDAY_NAMES}|"
        r"\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
        r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:\s+\d{4})?))"
        r"\s+(?:all|whole)[\s-]+day\s+(?:with|for)\s+(?P<title>.+?)\s*$",
        normalized, flags=re.IGNORECASE,
    )
    if not match:
        return None
    when = re.sub(r"^on\s+", "", match.group("when"), flags=re.IGNORECASE).strip()
    weekday = _upcoming_weekday_from_text(when, settings)
    day = weekday or _calendar_date_from_text(when, settings)
    if day is None:
        return None
    start = datetime.combine(day, datetime.min.time(), tzinfo=settings.timezone)
    return ParsedEvent(
        title=match.group("title").strip(), start=start, end=start + timedelta(days=1),
        confidence="high", all_day=True,
    )


def _calendar_date_from_text(text: str, settings: Settings, now=None):
    match = re.search(NAMED_DATE_PATTERN, text, flags=re.IGNORECASE)
    if not match:
        return None
    year = int(match.group(3) or (now or datetime.now(settings.timezone)).year)
    month = "Sep" if match.group(2).lower() == "sept" else match.group(2)
    value = f"{match.group(1)} {month} {year}"
    for format_string in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, format_string).date()
        except ValueError:
            continue
    return None


def _is_series_edit(text: str, event: CalendarEvent) -> bool:
    """Require explicit series wording so ordinary edits affect one occurrence."""
    if not event.recurring_event_id:
        return False
    lowered = text.lower()
    return (
        any(phrase in lowered for phrase in ("series", "recurring", "weekly", "every "))
        or ("all" in lowered and any(word in lowered for word in ("session", "sessions", "occurrence", "occurrences")))
    )


def _availability_request(text: str, settings: Settings, now: datetime) -> tuple[date | None, int]:
    min_minutes = 60
    durations = list(re.finditer(
        r"\bfor\s+(?:at least\s+)?([+\-−]?\d{1,6}(?:\.\d{1,4})?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b",
        text,
    ))
    if durations:
        match = durations[0]
        amount = Decimal(match[1].replace("−", "-")) * (60 if match[2].startswith("h") else 1)
        tail = text[match.end():]
        if len(durations) != 1 or re.match(r"\s*(?:and\s+)?\d", tail) or not 1 <= amount <= 1440 or amount % 1:
            raise ValueError("Please give one duration between 1 minute and 24 hours, like 'for 90 minutes'.")
        min_minutes = int(amount)
        text = text[:match.start()] + text[match.end():]

    date_text = _without_clock_ranges(text)
    date_count = len(re.findall(NAMED_DATE_PATTERN, date_text, flags=re.I)) + len(re.findall(NUMERIC_DATE_PATTERN, date_text))
    relative_words = set(re.findall(r"\b(today|tomorrow|tmr)\b", date_text))
    relative_days = {1 if word in {"tomorrow", "tmr"} else 0 for word in relative_words}
    weekdays = re.findall(rf"\b({WEEKDAY_NAMES})\b", date_text, flags=re.I)
    if date_count > 1 or len(relative_days) > 1 or len(weekdays) > 1 or (date_count and relative_days):
        raise ValueError("Which day should I check? Please give one date or weekday.")
    if question := _weekday_date_question(date_text, settings, now):
        raise ValueError(question)
    if day := _explicit_schedule_date(date_text, settings, now):
        return day, min_minutes
    if relative_days:
        day = now.date() + timedelta(days=next(iter(relative_days)))
        if weekdays and weekdays[0][:3].lower() != day.strftime("%a").lower():
            raise ValueError("Those days don't match. Which day should I check?")
        return day, min_minutes
    return _relative_weekday_date(date_text, now), min_minutes


def _format_free_slots(
    events: list[CalendarEvent], settings: Settings, days: int, first_day: date, min_minutes: int,
) -> str:
    tz = settings.timezone
    minimum = timedelta(minutes=min_minutes)
    busy = sorted(
        (event.start.astimezone(timezone.utc), event.end.astimezone(timezone.utc))
        for event in events if event.end is not None and event.blocks_time
    )
    slots: list[str] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        opening = datetime.combine(day, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        closing = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        cursor = opening

        def add_gap(start: datetime, end: datetime) -> None:
            if end - start >= minimum:
                first = _format_clock(start.astimezone(tz))
                last = "midnight" if end == closing else _format_clock(end.astimezone(tz))
                slots.append(f"• {day:%a} {day.day} {day:%b}: {first}–{last}")

        for start, end in busy:
            if end <= max(opening, start):
                continue
            if start >= closing:
                break
            add_gap(cursor, start)
            cursor = max(cursor, min(end, closing))
            if cursor >= closing:
                break
        add_gap(cursor, closing)
        if len(slots) >= 8:
            break
    duration = f"{min_minutes} minute{'s' if min_minutes != 1 else ''}"
    return f"Free time (at least {duration}, local time):\n" + (
        "\n".join(slots[:8]) if slots else f"No gaps of at least {duration} found."
    )


async def _show_today(chat_id, day, settings, telegram, calendar, cron):
    recent_reminder_lists.pop(chat_id, None)  # Dashboard entries are not a management list.
    await daily_ux.dashboard(chat_id, day, settings, telegram, calendar, cron,
                             lambda event: _format_event_listing(event, bullet=True),
                             _format_free_slots, _format_reminder_listing)


def _date_from_text(text: str, settings: Settings):
    return _calendar_date_from_text(text, settings)


def _without_clock_ranges(text: str) -> str:
    return CLOCK_RANGE_PATTERN.sub(
        lambda match: "" if match[3] or match[6] or (match[2] is not None and match[5] is not None) else match[0], text,
    )


def _scheduling_text(text: str) -> str:
    field = re.match(r"^\s*(?:(?:actually|sorry|instead)[, ]+)?(?:call it|rename|(?:change|set) (?:the )?(?:title|name|location|calendar) to)\b", text, flags=re.I)
    title = re.match(r"^\s*(?:(?:add|create|put)\s+)?(?P<title>'[^'\n]*'|\"[^\"\n]*\")", text, flags=re.I)
    if title:
        start, end = title.span("title")
        text = text[:start] + " " * (end - start) + text[end:]
    location = re.match(r"^\s*(?:(?:actually|sorry|instead)[, ]+)?at\s+(?!\d|noon\b|midnight\b|midday\b)", text, flags=re.I)
    if field or location:
        data_end = (field or location).end()
        # Only explicit schedule boundaries end the literal field value. Mask
        # quoted data first so 'Cafe on Sunday' cannot introduce a date.
        boundary = re.search(
            rf"\b(?:on\s+(?={DATE_HINT_PATTERN}|\d)|(?:this|next)\s+(?:{WEEKDAY_NAMES})\b|today\b|tomorrow\b|tmr\b|tonight\b|at\s+(?=\d|noon\b|midnight\b|midday\b)|every\s+|remind me\b)",
            _instruction_text(text)[data_end:], flags=re.I,
        )
        if boundary is None and location:
            boundary = re.search(r"\b\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\b|" + WORD_CLOCK_PATTERN,
                                 _instruction_text(text)[data_end:], flags=re.I)
        text = text[data_end + boundary.start():] if boundary else ""
    reminder = re.search(r"\b(?:remind me|(?:set|add|change)(?: (?:a|the|another))? reminder)\b|" + REMINDER_LEAD_PATTERN, _instruction_text(text), flags=re.I)
    return text[:reminder.start()] if reminder else text


def _latest_detail_text(text: str, pattern: str, *, remove_ranges=False) -> str:
    parts = text.split("\nUser follow-up:")
    for part in reversed(parts):
        if part.strip().startswith("Change the event's date/time using my next answer."):
            continue
        scheduling = _scheduling_text(part)
        if re.search(pattern, _without_clock_ranges(scheduling) if remove_ranges else scheduling, flags=re.IGNORECASE):
            return scheduling
    return _scheduling_text(parts[0])


def _explicit_schedule_date(text: str, settings: Settings, now: datetime):
    text = _without_clock_ranges(text)
    named = list(re.finditer(NAMED_DATE_PATTERN, text, flags=re.IGNORECASE))
    numeric = list(re.finditer(NUMERIC_DATE_PATTERN, text))
    if len(named) + len(numeric) != 1:
        return None
    if named:
        day = _calendar_date_from_text(text, settings, now)
        if day is None:
            raise ValueError("That date is invalid. Which date should I use?")
        return day
    match = numeric[0]
    year, month, day = (int(match[1]), int(match[2]), int(match[3])) if match[1] else (
        int(match[6] or now.year), int(match[5]), int(match[4]),
    )
    try:
        return datetime(year, month, day).date()
    except ValueError as exc:
        raise ValueError("That date is invalid. Which date should I use?") from exc


def _weekday_date_question(text: str, settings: Settings, now: datetime) -> str | None:
    day = _explicit_schedule_date(text, settings, now)
    weekdays = re.findall(rf"\b({WEEKDAY_NAMES})\b", text, flags=re.IGNORECASE)
    if day is not None and len(weekdays) == 1 and weekdays[0][:3].lower() != day.strftime("%a").lower():
        return f"{weekdays[0].capitalize()} and {day.day} {day:%B %Y} ({day:%A}) don't match. Which date should I use?"
    return None


def _clock_range_from_text(text: str):
    matches = [match for match in CLOCK_RANGE_PATTERN.finditer(text)
               if match[3] or match[6] or (match[2] is not None and match[5] is not None)]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Which time range should I use? Please give one start and end time.")
    match = matches[0]
    clocks = []
    for hour, minute, period in ((match[1], match[2], match[3] or match[6]), (match[4], match[5], match[6] or match[3])):
        hour, minute = int(hour), int(minute or 0)
        if minute > 59 or not (1 <= hour <= 12 if period else 0 <= hour <= 23):
            raise ValueError("Please give a valid time range, such as '8pm-10pm' or '20:00-22:00'.")
        if period:
            hour = hour % 12 + (12 if period.lower() == "pm" else 0)
        clocks.append((hour, minute))
    if clocks[0] == clocks[1] or (bool(match[3]) != bool(match[6]) and clocks[1] < clocks[0]):
        raise ValueError("Please make the start and end clear, including both AM/PM markers, such as '11pm-1am'.")
    return clocks


def _local_schedule_date(text, settings, now):
    day = _relative_weekday_date(text, now) or _explicit_schedule_date(text, settings, now)
    relative = re.findall(r"\b(today|tonight|tomorrow|tmr)\b", text, flags=re.IGNORECASE)
    if day is None and len(relative) == 1:
        day = now.date() + timedelta(days=relative[0].lower() in {"tomorrow", "tmr"})
    return day


def _apply_clock_range(event, clocks, text, settings, now):
    if event.all_day or (event.start is not None and event.start.tzinfo is None):
        return
    day = _local_schedule_date(text, settings, now)
    local_day = day or (event.start.astimezone(now.tzinfo).date() if event.start is not None else None)
    if local_day is None:
        return
    span = 0
    multiple_dates = len(re.findall(NAMED_DATE_PATTERN, text, flags=re.IGNORECASE)) + len(re.findall(NUMERIC_DATE_PATTERN, _without_clock_ranges(text))) > 1
    multiple_weekdays = len(re.findall(rf"\b({WEEKDAY_NAMES})\b", text, flags=re.IGNORECASE)) > 1
    if (multiple_dates or multiple_weekdays) and event.start is not None and event.end is not None and event.end.tzinfo is not None:
        span = max(0, (event.end.astimezone(now.tzinfo).date() - local_day).days)
    start = now.replace(year=local_day.year, month=local_day.month, day=local_day.day,
                        hour=clocks[0][0], minute=clocks[0][1], second=0, microsecond=0)
    end = start.replace(hour=clocks[1][0], minute=clocks[1][1]) + timedelta(days=span)
    if end < start:
        end += timedelta(days=1)
    event.start, event.end = start, end
    missing = getattr(event, "missing_fields", [])
    if missing:
        event.missing_fields = [field for field in missing if field not in {"time", "duration"} and not (field == "date" and day is not None)]
        if not event.missing_fields:
            event.confidence = "high"


def _apply_weekday_from_text(event: ParsedEvent, text: str, now: datetime) -> None:
    """Resolve a single relative weekday locally before checking conflicts."""
    target = _relative_weekday_date(text, now)
    if target is None:
        return
    local_start = event.start.astimezone(now.tzinfo)
    local_end = event.end.astimezone(now.tzinfo)
    shift = target - local_start.date()
    event.start = local_start + shift
    event.end = local_end + shift


def _relative_weekday_date(text: str, now: datetime):
    weekdays = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    matches = list(re.finditer(
        rf"\b(?:(next|this|on|every)\s+)?({WEEKDAY_NAMES})\b",
        text, flags=re.IGNORECASE,
    ))
    date_text = _without_clock_ranges(text)
    # Leave date ranges and qualified calendar dates to the parser.
    if len(matches) != 1 or re.search(
        r"\b\d{1,4}[-/]\d{1,2}|\b\d{1,2}(?:st|nd|rd|th)\b|"
        rf"\b(?:{MONTH_NAMES})\b|"
        r"\b(?:last|following|after|before|weeks?|months?|today|tomorrow)\b",
        date_text, flags=re.IGNORECASE,
    ):
        return
    match = matches[0]
    offset = (weekdays.index(match.group(2)[:3].lower()) - now.weekday()) % 7
    if offset == 0 and (match.group(1) or "").lower() == "next":
        offset = 7
    return now.date() + timedelta(days=offset)


def _upcoming_weekday_from_text(text: str, settings: Settings):
    match = re.search(rf"\b({WEEKDAY_NAMES})\b", text, flags=re.IGNORECASE)
    if not match:
        return None
    weekday_names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    today = datetime.now(settings.timezone).date()
    offset = (weekday_names.index(match.group(1)[:3].lower()) - today.weekday()) % 7
    return today + timedelta(days=offset)


async def _execute_selection(chat_id, pending, selected, settings, telegram, calendar, parser, cron):
    if not _turn_is_current(chat_id):
        return
    _remember_event(chat_id, selected)
    if pending.action == "delete":
        await _ask_delete_confirmation(
            chat_id, selected, telegram,
            series=_is_explicit_series_delete(pending.request_text, selected),
        )
    elif pending.action == "edit":
        await _edit_event(chat_id, pending.request_text, selected, settings, telegram, calendar, parser, preserve_clock=True)
    elif pending.action == "clear_reminder":
        if selected.event_id.startswith("cron:") and cron:
            await cron.delete_reminder(int(selected.event_id.removeprefix("cron:")))
        elif selected.is_standalone_reminder:
            await asyncio.to_thread(calendar.delete_event, selected)
        else:
            await asyncio.to_thread(calendar.clear_reminder, selected)
        await telegram.send_message(chat_id, f"🔕 Reminder removed: {selected.title}")
    else:
        await _set_reminder(chat_id, pending.request_text, selected, settings, telegram, calendar, parser)


async def _ask_to_select(chat_id: int, action: str, request_text: str, events: list[CalendarEvent], match, telegram: TelegramClient) -> None:
    if not _turn_is_current(chat_id):
        return
    choices = [event for event in events if event.event_id in {candidate.event_id for candidate in match.candidates}] or events[:5]
    token = uuid4().hex
    pending_actions[chat_id] = PendingAction(choices, time.monotonic() + PENDING_TTL_SECONDS, action, request_text, token)
    lines = [f"{i}. {event.title} — {_format_time(event.start)}" for i, event in enumerate(choices, 1)]
    verb = {"edit": "edit", "delete": "delete", "remind": "set a reminder for", "clear_reminder": "remove the reminder for"}[action]
    buttons = [[{
        "text": f"{i}. {event.title[:60]} — {_format_time(event.start)}" + (f" · {event.calendar_name[:30]}" if event.calendar_name else ""),
        "callback_data": f"select:{token}:{i}",
    }] for i, event in enumerate(choices, 1)]
    buttons.append([{"text": "Cancel", "callback_data": f"select:{token}:cancel"}])
    await telegram.send_message(chat_id, f"Which event should I {verb}? Tap an event below.\n" + "\n".join(lines) + "\nChoose within 5 minutes. You can also reply with a number.", {"inline_keyboard": buttons})


@_conversation_handler(callback=True)
async def handle_selection_callback(chat_id, callback_id, data, settings, telegram, calendar, parser, cron=None):
    match = re.fullmatch(r"select:([a-f0-9]{32}):(cancel|[1-9]\d*)", data)
    pending = pending_actions.get(chat_id)
    if not match or not pending or pending.action in {
        "created", "created_edit", "created_calendar", "created_moving",
        "delete_confirm", "undo_delete",
    } or pending.token != match.group(1) or pending.expires_at <= time.monotonic():
        if pending and pending.expires_at <= time.monotonic():
            pending_actions.pop(chat_id, None)
        await telegram.answer_callback_query(callback_id, "This selection expired or was already used. Please send your request again.")
        return
    choice = match.group(2)
    if choice != "cancel" and int(choice) > len(pending.events):
        await telegram.answer_callback_query(callback_id, "Please choose one of the displayed events.")
        return
    pending_actions.pop(chat_id, None)
    await telegram.answer_callback_query(callback_id)
    if choice == "cancel":
        await telegram.send_message(chat_id, "Selection cancelled.")
        return
    await _execute_selection(chat_id, pending, pending.events[int(choice) - 1], settings, telegram, calendar, parser, cron)


def _selection(text: str, events: list[CalendarEvent]) -> CalendarEvent | None:
    match = re.fullmatch(r"\s*([1-9]\d*)\s*", text)
    if match and (index := int(match.group(1))) <= len(events):
        return events[index - 1]
    ordinals = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4}
    index = ordinals.get(text.lower().strip())
    return events[index] if index is not None and index < len(events) else None


def _format_time(value: datetime | None) -> str:
    if not value:
        return "time unavailable"
    hour = value.hour % 12 or 12
    return f"{value:%a} {value.day} {value:%b} {hour}:{value:%M} {value:%p}"


HELP_TOPICS = {
    "events": ("Events", "📅 Create events\n\n"
        "Try typing:\n"
        "• Dentist tomorrow 2–3pm\n"
        "• Add Drills at TSA@JK on Monday 8-10pm\n"
        "• add Friday whole day with Ames\n"
        "• Gym every Monday at 8pm for 1 hour\n\n"
        "A weekday means the next matching day, including today; 'next Monday' on Monday means one week later. "
        "If weekday and date disagree, I ask. Overnight: '11pm-1am' or '23:00-01:00'.\n\n"
        "I ask for missing details and check conflicts, even months ahead. Recurring events check conflicts for the next 56 days. "
        "Choose Add anyway only if you want the overlap."),
    "manage": ("Manage events", "✏️ View, edit and delete\n\n"
        "• list — next 7 days\n• what are my plans tomorrow?\n"
        "• move Drills to Tue 20:00-22:00\n• delete Dentist tomorrow\n\n"
        "Tap Edit/Delete beside a numbered event. Change date/time, Change calendar and Delete this event buttons work for 5 minutes after saving. "
        "You can type 'actually Sunday' or 'make it 4pm'. Say 'weekly series' to change all sessions.\n\n"
        "Deletion requires confirmation. Use Undo within 5 minutes for supported one-off changes; if an event changed since the edit, Undo will refuse."),
    "reminders": ("Reminders", "🔔 Get reminded\n\n"
        "• remind me in 10 minutes to check the oven\n"
        "• remind me every Sunday at 8pm to check the roster\n"
        "• remind me 15 minutes before Dental\n"
        "• add another reminder for Dental 1 hour before\n\n"
        "/reminders — upcoming reminders\n"
        "After listing, 'update 1 to 11.30am' changes an independent reminder; 'remove 2' removes item 2. "
        "Undo can restore supported future removals for 5 minutes. Tap Snooze or Done on notifications.\n\n"
        "/reminder_status — delivery history\n/status — service availability\n"
        "Late catch-up is bounded; uncertain sends are not automatically repeated."),
    "availability": ("Availability", "🕒 Find time\n\n"
        "• am I free at 4pm tomorrow?\n"
        "• when am I free Friday for 30 minutes?\n"
        "• find free time this week\n"
        "• /suggest 90 minutes tomorrow\n\n"
        "Calendar events marked Free do not block availability. Busy all-day and overnight events do. "
        "The default gap is 1 hour; without a date I check 7 days. /settings sets preferred/work hours for smart suggestions. "
        "In the authorized group, ask 'when are we both free for two hours this weekend?'"),
    "calendars": ("Calendars", "🗂 Manage calendars\n\n"
        "• /calendars — list calendars and colours\n"
        "• create calendar School\n"
        "• Team meeting tomorrow 2–3pm in Work calendar\n"
        "• delete calendar School\n\n"
        "Deletion requires 'confirm delete calendar'. Your primary calendar cannot be deleted. "
        "Use /settings calendar Work for future events."),
    "settings": ("Settings", "⚙️ Personal preferences\n\n"
        "/settings — show values and choose a calendar\n"
        "/settings work 09:00-18:00 — weekdays\n"
        "/settings preferred 18:00-22:00 — daily\n"
        "/settings calendar Work — default calendar\n"
        "/settings reminder 15 — minutes before new events\n\n"
        "Use off for hours/reminders, reset for hours/calendar. Explicit instructions override defaults."),
    "assistant": ("Planning & tasks", "📝 Plan the week\n\n"
        "/week — calendar, deadlines and free windows\n/tasks — list tasks\n"
        "/task add Review notes | 2027-01-15 | high | 60\n"
        "/task suggest <id> — find time\n/task done <id> — complete\n"
        "/task remove <id> — then /task confirm remove <id>\n\n"
        "/alerts on or off — new clash alerts\n/weekly on or off — Monday agenda\nBoth notifications are off by default."),
    "import": ("Import", "📎 Import events\n\n"
        "Send a photo, voice note, or audio file for a single event preview.\n"
        "For dated one-offs: /batch Dentist 12 Jan 2027 2pm-3pm; Drills 13 Jan 2027 6pm-7pm. "
        "Or caption a photo or text PDF 'batch'.\n\n"
        "Weekly timetable: /timetable Class | 2027-01-04 17:00-18:00 | 2027-03-01. "
        "Caption a photo or text PDF 'timetable 2027-01-04 to 2027-03-01' with actual dates. "
        "Up to ten rows, 26 weekly occurrences, no OCR or term-break exceptions. Review and confirm before anything is added."),
}


async def _send_help(chat_id, telegram, topic="menu"):
    if topic == "menu":
        text = "What would you like to do? Choose a category for example messages.\n\n/menu — interactive dashboard\n/today — events, free slots and reminders\n/week — week overview\n/tasks — task list\n/now — local date, time, timezone\nSend a photo or voice note for an event preview.\nTap a topic below for examples. Natural questions work too; I'll ask before acting on an unfamiliar request."
        choices = [{"text": title, "callback_data": f"help:{key}"} for key, (title, _) in HELP_TOPICS.items()]
        buttons = [choices[i:i+2] for i in range(0, len(choices), 2)]
    else:
        text = HELP_TOPICS[topic][1]
        buttons = [[{"text": "Back", "callback_data": "help:menu"}]]
    await telegram.send_message(chat_id, text, {"inline_keyboard": buttons})


def _welcome_message(first_name: str) -> str:
    name = first_name or "there"
    return (
        f"Hi {name}! 👋 Welcome to SchedulingBot.\n\n"
        "I can manage your personal Google Calendar. Try:\n"
        "• Dinner tomorrow 7–9pm at La Pasta\n"
        "• What are my plans on 19 Aug?\n"
        "• When am I free tomorrow?\n"
        "• Remind me 30 minutes before IPPT\n\n"
        "Commands: /menu · /today · /week · /tasks · /reminders · /settings\n"
        "Send /help to explore features, or ‘list’ to see upcoming events."
    )


def _unauthorised_message() -> str:
    return "Sorry, you do not have permission to use this bot. Please contact @juzteeeen for access."


def _format_event_range(event: CalendarEvent) -> str:
    """Format one event with a compact but unambiguous date/time range."""
    start = event.start
    end = event.end
    if event.all_day:
        if not end or end.date() <= start.date() + timedelta(days=1):
            return f"{start:%a} {start.day} {start:%b} · All day"
        final_day = end.date() - timedelta(days=1)
        return f"{start:%a} {start.day} {start:%b} → {final_day:%a} {final_day.day} {final_day:%b} · All day"
    if not end:
        return _format_time(start)
    start_date = f"{start:%a} {start.day} {start:%b}"
    start_time = _format_clock(start)
    end_time = _format_clock(end)
    if start.date() == end.date():
        return f"{start_date} · {start_time}–{end_time}"
    end_date = f"{end:%a} {end.day} {end:%b}"
    return f"{start_date} {start_time} → {end_date} {end_time}"


def _format_event_listing(event: CalendarEvent, index: int | None = None, bullet: bool = False) -> str:
    prefix = "•" if bullet else f"{index}."
    lines = [f"{prefix} {event.title}", f"   {_format_event_range(event)}"]
    if event.transparency == "transparent":
        lines.append("   Free (does not block time)")
    if event.calendar_name:
        lines.append(f"   🗓️ {event.calendar_name}")
    if event.location:
        lines.append(f"   📍 {event.location}")
    return "\n".join(lines)


def _format_update_confirmation(event: CalendarEvent) -> str:
    lines = [f"✅ Updated: {event.title}", f"📅 {_format_event_range(event)}"]
    if event.calendar_name:
        lines.append(f"🗓️ {event.calendar_name}")
    if event.location:
        lines.append(f"📍 {event.location}")
    return "\n".join(lines)


def _format_series_update_confirmation(event: CalendarEvent, recurrence: str | None) -> str:
    lines = [f"✅ Updated recurring series: {event.title}", f"📅 {_format_event_range(event)}"]
    if event.location:
        lines.append(f"📍 {event.location}")
    if recurrence:
        lines.append("🔁 Recurrence rule updated")
    return "\n".join(lines)


def _format_calendar_list(calendars) -> str:
    if not calendars:
        return "I couldn't find any calendars available to this Google account."
    lines = []
    for calendar in calendars:
        default = " (default)" if calendar.primary else ""
        lines.append(f"{_calendar_colour_emoji(calendar.background_color)} {calendar.name}{default}")
    return "Your calendars:\n\n" + "\n".join(lines)


def _calendar_colour_emoji(hex_colour: str | None) -> str:
    if not hex_colour or not re.fullmatch(r"#[0-9a-fA-F]{6}", hex_colour):
        return "⬜"
    red, green, blue = (int(hex_colour[index:index + 2], 16) for index in (1, 3, 5))
    hue, saturation, value = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
    if saturation < 0.18:
        return "⬛" if value < 0.45 else "⬜"
    if hue < 0.04 or hue >= 0.95:
        return "🟥"
    if hue < 0.12:
        return "🟧"
    if hue < 0.20:
        return "🟨"
    if hue < 0.45:
        return "🟩"
    if hue < 0.70:
        return "🟦"
    if hue < 0.90:
        return "🟪"
    return "🟥"


async def _show_service_status(chat_id, telegram, calendar, parser):
    async def probe(fn):
        try:
            return "Available" if await asyncio.wait_for(fn(), timeout=12) is not False else "Unavailable"
        except Exception:
            return "Unavailable (probe failed)"
    async def google():
        await asyncio.to_thread(calendar.list_calendars)
        return True
    async def ai():
        return await asyncio.to_thread(parser.check_model)
    google_state, telegram_state, ai_state = await asyncio.gather(
        probe(google), probe(telegram.check_connection), probe(ai))
    scan = last_reminder_scan.get(chat_id)
    ledger_status = "Not configured (restart loses delivery observations)"
    recovery_status = "Not configured"
    try:
        store = await _ledger()
        if store:
            rows = await _ledger_call(store, "list", owner=chat_id)
            scan = next((row["updated"] for row in rows if row["kind"] == "scan"), scan)
            ledger_status = "Available"
            recovery_status = await _ledger_call(store, "get", ledger_key("independent-recovery-status", chat_id)) or "No sweep yet"
    except Exception:
        ledger_status = "Unavailable"
        recovery_status = "Unavailable"
    await telegram.send_message(chat_id, (
        "Service status (read-only probes):\n"
        f"Google Calendar: {google_state}\nTelegram API/webhook: {telegram_state}\n"
        f"AI model visibility: {ai_state}\nLast successful reminder scan: {timestamp_text(scan)}\n"
        f"Delivery ledger: {ledger_status}\n"
        f"Independent catch-up: {recovery_status}\n"
        "A healthy probe does not guarantee future delivery."
    ))


async def _show_reminder_status(chat_id, telegram, calendar, cron):
    reminders = []
    unavailable = []
    try:
        reminders.extend(await asyncio.to_thread(calendar.list_reminders, 30, include_sent=True))
    except Exception:
        logger.exception("Could not retrieve calendar reminder status chat_id=%s", chat_id)
        unavailable.append("Google Calendar")
    if cron:
        try:
            reminders.extend(await cron.list_reminders(chat_id, include_history=True))
        except Exception:
            logger.exception("Could not retrieve independent reminder status chat_id=%s", chat_id)
            unavailable.append("independent reminders")
    else:
        unavailable.append("independent reminders (not configured)")
    for key, (expiry, observed) in list(reminder_delivery_history.items()):
        if expiry <= time.monotonic():
            reminder_delivery_history.pop(key, None)
        elif key[0] == chat_id:
            reminders = [item for item in reminders if not (item.standalone and item.event_id == observed.event_id)]
            reminders.append(observed)
    reminders.sort(key=lambda item: item.due_at)
    lines = [f"{_format_reminder_listing(item, i)}\n   Status: {item.status}" for i, item in enumerate(reminders, 1)]
    footer = "Independent delivery history covers observations from this process for 24 hours and is lost on restart."
    try:
        store = await _ledger()
        if store:
            entries = await _ledger_call(store, "list", owner=chat_id)
            durable = [item for item in entries if item["kind"] != "scan"]
            if durable:
                footer += "\nDurable delivery records (most recent 25; no message content):"
                footer += "".join(f"\n{item['kind']}: {item['state'].replace('_', ' ')} — {timestamp_text(item['updated'])}" for item in durable)
            recovery_status = await _ledger_call(store, "get", ledger_key("independent-recovery-status", chat_id)) or "No sweep yet"
            footer += f"\nIndependent catch-up: {recovery_status}."
            footer += "\nConfigured ledger records survive process restart; claimed/uncertain does not mean delivered. Catch-up is limited to 24 hours."
    except Exception:
        unavailable.append("delivery ledger")
    if unavailable:
        footer += f"\nUnavailable: {', '.join(unavailable)}."
    for message in _chunk_section_message("Reminder status:", lines or ["No reminder records found."], footer):
        await telegram.send_message(chat_id, message)


def _format_reminder_listing(reminder: ScheduledReminder, index: int) -> str:
    text = reminder.reminder.message or (f"{reminder.event_title} reminder" if reminder.event_title else "Standalone reminder")
    if reminder.standalone:
        kind = "Weekly independent reminder" if reminder.recurrence == "weekly" else "Independent reminder"
        return f"{index}. {text}\n   🔔 {kind}\n   ⏰ {_format_time(reminder.due_at)}"
    minutes = reminder.reminder.minutes_before or 0
    unit = "minute" if minutes == 1 else "minutes"
    return f"{index}. {text}\n   🔗 Event reminder\n   ⏰ {_format_time(reminder.due_at)} ({minutes} {unit} before)\n   📅 {reminder.event_title}"


def _chunk_section_message(heading: str, sections: list[str], footer: str | None = None, limit: int = 3900) -> list[str]:
    """Keep structured Telegram replies below the platform message limit."""
    chunks = []
    current = heading
    for section in sections:
        candidate = current + "\n\n" + section
        if len(candidate) <= limit:
            current = candidate
            continue
        chunks.append(current)
        current = heading + " (continued):\n\n" + section
    if footer:
        candidate = current + "\n\n" + footer
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = footer
    chunks.append(current)
    return chunks


def _reminder_confirmation(reminders: list[ReminderSpec]) -> str:
    leads = []
    for reminder in reminders:
        minutes = reminder.minutes_before or 0
        unit = "minute" if minutes == 1 else "minutes"
        suffix = f" — {reminder.message}" if reminder.message else ""
        leads.append(f"{minutes} {unit} before{suffix}")
    return "Reminders set: " + "; ".join(leads)


def _reminder_message_from_text(text: str) -> str | None:
    for answer in reversed(text.split("\nUser follow-up:")):
        match = re.search(r"\bbefore\s*(?:to\s+|:\s*)(.+)$", answer, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def _instruction_text(text: str) -> str:
    # Quoted titles and message text are data, never reminder control clauses.
    return re.sub(r"(?<!\w)(?:'[^'\n]*'|\"[^\"\n]*\")(?!\w)", lambda match: " " * len(match[0]), text)


def _local_reminder_amount(amount: str) -> float | None:
    words = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "half": .5, "half a": .5, "half an": .5, "one and a half": 1.5, "two and a half": 2.5, "three and a half": 3.5}
    amount = re.sub(r"\s+", " ", amount.lower())
    if amount in words:
        return words[amount]
    try:
        return float(amount)
    except ValueError:
        return None


def _reminder_instructions(text: str) -> list[tuple[str, str]] | None:
    instructions = []
    for part in text.split("\nUser follow-up:"):
        control = _instruction_text(part)
        leads = list(re.finditer(REMINDER_LEAD_PATTERN, control, flags=re.I))
        lead = leads[0] if leads else None
        if lead:
            prefix = control[:lead.start()]
            if re.match(r"^\s*(?:(?:actually|sorry|instead)[, ]+)?(?:remove|delete|disable|cancel)\b", prefix, flags=re.I):
                action = "remove"
            elif re.search(r"\b(?:also|another|additional)\b", prefix, flags=re.I):
                action = "append"
            else:
                action = "replace"
            if any(_local_reminder_amount(match[1]) is None for match in leads):
                action += "_model"
            instructions.append((action, part))
        elif re.search(r"\b(?:no|without|remove|delete|disable|cancel)\s+(?:(?:the|any|all)\s+)?reminders?\b|\b(?:don't|do not) remind me\b", control, flags=re.I):
            instructions.append(("clear", part))
        elif re.search(r"\b(?:remind me|(?:set|add|change|update) (?:a |the |another |additional )?reminder)\b", control, flags=re.I) and re.search(r"\bbefore\b", control, flags=re.I):
            action = "append_model" if re.search(r"\b(?:also|another|additional)\b", re.split("before", control, maxsplit=1, flags=re.I)[0], flags=re.I) else "replace_model"
            if re.match(r"^\s*(?:(?:actually|sorry|instead)[, ]+)?(?:remove|delete|disable|cancel)\b", part, flags=re.I):
                action = "remove_model"
            instructions.append((action, part))
    if not instructions:
        return None
    reset = max((i for i, (action, _) in enumerate(instructions) if action in {"replace", "clear", "replace_model"}), default=0)
    return instructions[reset:]


def _reminders_from_text(text: str) -> list[ReminderSpec]:
    reminders = []
    for action, part in _reminder_instructions(text) or []:
        if action in {"clear", "replace_model"}:
            reminders = []
            continue
        if action.endswith("_model"):
            continue
        parsed = []
        matches = list(re.finditer(REMINDER_LEAD_PATTERN, _instruction_text(part), flags=re.I))
        for index, match in enumerate(matches):
            amount = _local_reminder_amount(match[1])
            unit = match[2].lower()
            minutes = amount * (10080 if unit.startswith("w") else 1440 if unit.startswith("d") else 60 if unit.startswith("h") else 1)
            if not float(minutes).is_integer() or not 1 <= minutes <= 10080:
                raise ValueError("Reminder lead times must be whole minutes between 1 minute and 7 days.")
            remainder = part[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(part)]
            message_match = re.match(r"\s*(?:to\s+|:\s*)([^,;.]+)", remainder, flags=re.I)
            message = re.sub(r"\s+(?:and|also)\s*$", "", message_match[1].strip(), flags=re.I) if message_match else None
            parsed.append(ReminderSpec(minutes_before=int(minutes), message=message))
        if action == "remove":
            removed = {reminder.minutes_before for reminder in parsed}
            reminders = [reminder for reminder in reminders if reminder.minutes_before not in removed]
        else:
            if action == "replace":
                reminders = []
            for reminder in parsed:
                if not any((item.minutes_before, item.message) == (reminder.minutes_before, reminder.message) for item in reminders):
                    reminders.append(reminder)
    return reminders


def _simple_weekday_reminder(text: str, now: datetime) -> ParsedStandaloneReminder | None:
    schedule = (
        r"(?P<schedule>(?:(?:on|this|next)\s+)?"
        r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
        r"\s*(?:at\s+)?(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2}))?\s*(?:am|pm))"
    )
    match = re.fullmatch(
        r"remind\s+me\s+to\s+(?P<message>.+?)\s+" + schedule + r"\s*[.!]?",
        text.strip(), flags=re.IGNORECASE,
    ) or re.fullmatch(
        r"remind\s+me\s+" + schedule + r"\s+(?:to|that)\s+(?P<message>.+)",
        text.strip(), flags=re.IGNORECASE,
    )
    if (not match or not 1 <= int(match['hour']) <= 12
            or int(match['minute'] or 0) > 59
            or not 1 <= len(match['message']) <= 1000):
        return None
    if re.match(r"remind\s+me\s+to\b", text.strip(), flags=re.IGNORECASE) and _relative_weekday_date(text, now) is None:
        return None
    schedule = re.sub(r"(?<=[a-z])(?=\d)", " ", match['schedule'], flags=re.IGNORECASE)
    if _relative_weekday_date(schedule, now) is None:
        return None
    reminder = ParsedStandaloneReminder(message=match['message'], due_at=now, confidence="high")
    _apply_standalone_clock_from_text(reminder, f"remind me {schedule} to {match['message']}", now)
    return reminder


def _apply_standalone_clock_from_text(reminder, text: str, now: datetime) -> None:
    """Resolve simple local clocks without using dates inside the reminder message."""
    command = re.match(
        r"^(?:(?:set|add)(?:\s+me)?\s+(?:a\s+)?reminder|remind\s+me)\b(?P<schedule>.*?)\b(?:to|that)\b",
        text.strip(), flags=re.IGNORECASE,
    )
    if not command:
        return
    schedule = re.sub(r"(?<=[a-z])(?=\d)", " ", command.group("schedule"), flags=re.IGNORECASE)
    if not schedule.strip():
        # Message-first wording: only a simple trailing weekday/clock is a schedule.
        suffix = re.search(
            r"\b(?:(?:on|this|next)\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
            r"\s+(?:at\s+)?\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\s*[.!]?\s*$",
            text[command.end():], flags=re.IGNORECASE,
        )
        if not suffix or _relative_weekday_date(text[command.end():], now) is None:
            return
        schedule = suffix.group()
    weekday = _relative_weekday_date(schedule, now)
    clock = re.search(r"\b(?:at\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)\b", schedule, flags=re.IGNORECASE)
    if not clock or (weekday is None and re.search(
        r"\b(?:on|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
        schedule, flags=re.IGNORECASE,
    )):
        return
    hour = int(clock.group(1))
    minute = int(clock.group(2) or 0)
    if not 1 <= hour <= 12 or minute > 59:
        return
    if clock.group(3).lower() == "pm" and hour != 12:
        hour += 12
    elif clock.group(3).lower() == "am" and hour == 12:
        hour = 0
    due_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if weekday is not None:
        reminder.due_at = due_at.replace(year=weekday.year, month=weekday.month, day=weekday.day)
        return
    relative_day = re.search(r"\b(today|tonight|tomorrow|tmr)\b", schedule, flags=re.IGNORECASE)
    if relative_day:
        if relative_day.group(1).lower() in {"tomorrow", "tmr"}:
            due_at += timedelta(days=1)
    elif due_at <= now:
        due_at += timedelta(days=1)
    reminder.due_at = due_at


def _reminder_minutes_from_text(text: str) -> int | None:
    """Handle common reminder expressions even if the LLM omits the optional field."""
    reminders = _reminders_from_text(text)
    return reminders[0].minutes_before if reminders else None


def _apply_recurrence_from_text(event, text: str) -> None:
    """Repair only an unqualified weekly rule from the latest scheduling answer."""
    instruction = _instruction_text(_latest_detail_text(text, RECURRENCE_HINT_PATTERN + "|" + DATE_HINT_PATTERN, remove_ranges=True))
    if re.search(r"\b(?:(?:just|only)\s+once|one[- ]off)\b|\b(?:no|not|stop|remove|disable)\s+(?:repeat(?:s|ing)?|recurrence)\b|\b(?:don't|do not) repeat\b", instruction, flags=re.I):
        event.recurrence = None
        return
    match = re.search(rf"\bevery\s+({WEEKDAY_NAMES})\b", instruction, flags=re.I)
    if not match or len(re.findall(rf"\b(?:{WEEKDAY_NAMES})\b", instruction, flags=re.I)) != 1:
        return
    if re.search(r"\b(?:until|through|ending|count|interval|other)\b|\bfor\s+(?:\d+|one|two|three)\s+(?:weeks?|months?|times?|occurrences?)", instruction, flags=re.I):
        return
    weekdays = {"mon": (0, "MO"), "tue": (1, "TU"), "wed": (2, "WE"), "thu": (3, "TH"), "fri": (4, "FR"), "sat": (5, "SA"), "sun": (6, "SU")}
    target_day, rrule_day = weekdays[match[1][:3].lower()]
    offset = (target_day - event.start.weekday()) % 7
    if offset:
        event.start += timedelta(days=offset)
        event.end += timedelta(days=offset)
    event.recurrence = f"RRULE:FREQ=WEEKLY;BYDAY={rrule_day}"


def _apply_all_day_from_text(event, text: str, settings: Settings) -> None:
    """Convert explicit all-day wording to native date-only boundaries."""
    if not re.search(r"\b(?:all|whole)[\s-]?day\b", text, flags=re.IGNORECASE):
        return
    local_start = event.start.astimezone(settings.timezone)
    local_end = event.end.astimezone(settings.timezone)
    start_day = local_start.date()
    end_day = local_end.date()
    if local_end.time() != datetime.min.time():
        end_day += timedelta(days=1)
    if end_day <= start_day:
        end_day = start_day + timedelta(days=1)
    event.start = datetime.combine(start_day, datetime.min.time(), tzinfo=settings.timezone)
    event.end = datetime.combine(end_day, datetime.min.time(), tzinfo=settings.timezone)
    event.all_day = True


def _format_clock(value: datetime) -> str:
    hour = value.hour % 12 or 12
    return f"{hour}:{value:%M} {value:%p}"
