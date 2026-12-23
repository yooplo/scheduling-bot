from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import google_auth_httplib2
import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import HttpRequest

from .config import CalendarAccount, Settings
from .models import CalendarEvent, CalendarInfo, ParsedEdit, ParsedEvent, ReminderSpec, ScheduledReminder
from .reminder_recovery import event_expired

CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
REMINDER_CALENDAR_NAME = "Telegram Reminders"
REMINDER_CALENDAR_MARKER = "SchedulingBot internal standalone reminder storage"


class CalendarMoveError(RuntimeError):
    """The event moved, but its private metadata could not be restored."""

    def __init__(self, event: CalendarEvent):
        super().__init__("Event moved but reminder metadata restoration failed")
        self.event = event


def _request_builder(credentials: Credentials):
    """Give each Google API request its own non-shared HTTP transport."""
    def build_request(_http, *args, **kwargs):
        authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http())
        return HttpRequest(authorized_http, *args, **kwargs)

    return build_request


class CalendarClient:
    def __init__(self, settings: Settings, account: CalendarAccount) -> None:
        credentials = Credentials(
            token=None,
            refresh_token=account.google_refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            scopes=[CALENDAR_SCOPE],
        )
        credentials.refresh(Request())
        self._service = build(
            "calendar", "v3", credentials=credentials, cache_discovery=False,
            requestBuilder=_request_builder(credentials),
        )
        self._calendar_id = account.google_calendar_id
        self._timezone = settings.user_timezone
        self._reminder_calendar_id: str | None = None

    def create_event(self, event: ParsedEvent, calendar_id: str | None = None) -> CalendarEvent:
        target_calendar_id = calendar_id or self._calendar_id
        body = {"summary": event.title, **self._event_time_body(event.start, event.end, event.all_day)}
        if event.location:
            body["location"] = event.location
        reminders = event.reminders or ([ReminderSpec(minutes_before=event.reminder_minutes)] if event.reminder_minutes else [])
        if reminders:
            body["extendedProperties"] = {"private": {"telegram_reminders": _serialize_reminders(reminders)}}
        if event.recurrence:
            body["recurrence"] = [event.recurrence]
        item = self._service.events().insert(calendarId=target_calendar_id, body=body).execute()
        return _to_event(item, self._timezone, target_calendar_id)

    def list_calendars(self) -> list[CalendarInfo]:
        return self._list_calendars(show_hidden=False)

    def create_calendar(self, name: str) -> CalendarInfo:
        item = self._service.calendars().insert(
            body={"summary": name, "timeZone": self._timezone},
        ).execute()
        return CalendarInfo(
            calendar_id=item["id"], name=item.get("summary") or name,
            background_color=item.get("backgroundColor"), access_role="owner",
        )

    def delete_calendar(self, calendar: CalendarInfo) -> None:
        if calendar.primary:
            raise ValueError("The primary calendar cannot be deleted")
        if calendar.access_role != "owner":
            raise PermissionError("Only an owned calendar can be deleted")
        self._service.calendars().delete(calendarId=calendar.calendar_id).execute()

    def _list_calendars(self, show_hidden: bool) -> list[CalendarInfo]:
        calendars: list[CalendarInfo] = []
        page_token = None
        while True:
            result = self._service.calendarList().list(pageToken=page_token, showHidden=show_hidden).execute()
            for item in result.get("items", []):
                calendars.append(CalendarInfo(
                    calendar_id=item["id"], name=item.get("summaryOverride") or item.get("summary") or item["id"],
                    background_color=item.get("backgroundColor"), access_role=item.get("accessRole"), primary=item.get("primary", False),
                ))
            page_token = result.get("nextPageToken")
            if not page_token:
                return calendars

    def _get_reminder_calendar_id(self) -> str | None:
        if getattr(self, "_reminder_calendar_id", None):
            return self._reminder_calendar_id
        page_token = None
        while True:
            result = self._service.calendarList().list(pageToken=page_token, showHidden=True).execute()
            for item in result.get("items", []):
                if item.get("description") == REMINDER_CALENDAR_MARKER:
                    self._reminder_calendar_id = item["id"]
                    return self._reminder_calendar_id
            page_token = result.get("nextPageToken")
            if not page_token:
                break
        return None

    def resolve_calendar(self, name: str | None) -> CalendarInfo | None:
        calendars = self.list_calendars()
        if not name:
            return next((calendar for calendar in calendars if calendar.calendar_id == self._calendar_id
                         or (self._calendar_id == "primary" and calendar.primary)), None)
        normalized = re.sub(r"\s+calendar\s*$", "", name.strip(), flags=re.IGNORECASE).casefold()
        exact = [calendar for calendar in calendars if calendar.name.casefold() == normalized]
        if len(exact) == 1:
            return exact[0]
        partial = [calendar for calendar in calendars if normalized in calendar.name.casefold()]
        return partial[0] if len(partial) == 1 else None

    def move_event(self, event: CalendarEvent, destination: CalendarInfo) -> CalendarEvent:
        source_id = event.calendar_id or self._calendar_id
        calendars = self.list_calendars()
        for calendar_id in (source_id, destination.calendar_id):
            if not any(c.calendar_id == calendar_id and c.access_role in {"owner", "writer"} for c in calendars):
                raise PermissionError("Both calendars must be writable")
        if source_id == destination.calendar_id:
            raise ValueError("The event is already in this calendar")
        events = self._service.events()
        event_id = event.recurring_event_id or event.event_id
        source = events.get(calendarId=source_id, eventId=event_id).execute()
        private = source.get("extendedProperties", {}).get("private", {})
        item = events.move(calendarId=source_id, eventId=event_id, destination=destination.calendar_id).execute()
        moved = _to_event(item, self._timezone, destination.calendar_id, destination.name)
        if private and any(item.get("extendedProperties", {}).get("private", {}).get(k) != v for k, v in private.items()):
            try:
                item = events.patch(calendarId=destination.calendar_id, eventId=item["id"],
                                    body={"extendedProperties": {"private": private}}).execute()
                moved = _to_event(item, self._timezone, destination.calendar_id, destination.name)
            except Exception as exc:
                raise CalendarMoveError(moved) from exc
        if event.recurring_event_id:
            moved = moved.model_copy(update={"recurring_event_id": moved.event_id})
        return moved

    def list_events(self, days_ahead: int = 7) -> list[CalendarEvent]:
        now = datetime.now(timezone.utc)
        return self._list_events_between(now, now + timedelta(days=days_ahead))

    def list_events_for_day(self, day: date) -> list[CalendarEvent]:
        return self.list_events_for_days(day, 1)

    def list_events_for_days(self, first_day: date, days: int) -> list[CalendarEvent]:
        local_timezone = ZoneInfo(self._timezone)
        start = datetime.combine(first_day, time.min, tzinfo=local_timezone)
        end = datetime.combine(first_day + timedelta(days=days), time.min, tzinfo=local_timezone)
        return self._list_events_between(start, end)

    def _list_events_between(self, start: datetime, end: datetime, include_internal: bool = False) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        calendars = self.list_calendars()
        if include_internal and (reminder_calendar_id := self._get_reminder_calendar_id()):
            calendars.append(CalendarInfo(calendar_id=reminder_calendar_id, name=REMINDER_CALENDAR_NAME, access_role="owner"))
        for calendar in calendars:
            page_token = None
            while True:
                query = dict(
                    calendarId=calendar.calendar_id, timeMin=start.isoformat(),
                    timeMax=end.isoformat(), singleEvents=True, orderBy="startTime",
                )
                if page_token:
                    query["pageToken"] = page_token
                result = self._service.events().list(**query).execute()
                events.extend(_to_event(item, self._timezone, calendar.calendar_id, calendar.name)
                              for item in result.get("items", []) if item.get("status") != "cancelled")
                page_token = result.get("nextPageToken")
                if not page_token:
                    break
        # Google may include events that began before timeMin but overlap it. Do
        # not show an event once its end time has passed.
        return sorted([event for event in events if (include_internal or not event.is_standalone_reminder) and (event.end is None or event.end > start)], key=lambda event: event.start)

    def delete_event(self, event: CalendarEvent) -> None:
        request = self._service.events().delete(calendarId=event.calendar_id or self._calendar_id, eventId=event.event_id)
        if event.etag:
            request.headers["If-Match"] = event.etag
        request.execute()

    def delete_event_with_undo(self, event: CalendarEvent) -> dict[str, object]:
        calendar_id = event.calendar_id or self._calendar_id
        events = self._service.events()
        resource = events.get(calendarId=calendar_id, eventId=event.event_id).execute()
        if event.etag and resource.get("etag") != event.etag:
            raise ValueError("The event changed. List events again before deleting.")
        request = events.delete(calendarId=calendar_id, eventId=event.event_id)
        if event.etag:
            request.headers["If-Match"] = event.etag
        request.execute()
        return resource

    def restore_deleted_event(
        self, resource: dict[str, object], calendar_id: str | None = None, calendar_name: str | None = None,
    ) -> CalendarEvent:
        read_only_fields = {
            "kind", "etag", "id", "status", "htmlLink", "created", "updated",
            "creator", "organizer", "iCalUID", "sequence", "recurringEventId",
            "originalStartTime", "privateCopy", "locked", "hangoutLink",
            "attendeesOmitted",
        }
        body = {key: value for key, value in resource.items() if key not in read_only_fields}
        target_calendar_id = calendar_id or self._calendar_id
        item = self._service.events().insert(
            calendarId=target_calendar_id,
            body=body,
            supportsAttachments=True,
            conferenceDataVersion=1,
            sendUpdates="none",
        ).execute()
        return _to_event(item, self._timezone, target_calendar_id, calendar_name)

    def delete_series(self, event: CalendarEvent) -> None:
        self._service.events().delete(calendarId=event.calendar_id or self._calendar_id, eventId=event.recurring_event_id or event.event_id).execute()

    def list_reminders(self, days_ahead: int = 30, include_sent: bool = False) -> list[ScheduledReminder]:
        now = datetime.now(timezone.utc)
        reminders: list[ScheduledReminder] = []
        for event in self._list_events_between(now - timedelta(days=8), now + timedelta(days=days_ahead), include_internal=True):
            for reminder in event.reminders:
                if reminder.sent and not include_sent:
                    continue
                due_at = event.start if event.is_standalone_reminder else event.start - timedelta(minutes=reminder.minutes_before or 0)
                scheduled = ScheduledReminder(event_id=event.event_id, calendar_id=event.calendar_id, reminder=reminder, due_at=due_at, event_title=None if event.is_standalone_reminder else event.title,
                    event_end=event.end, standalone=event.is_standalone_reminder,
                    status="Delivered" if reminder.sent else "Overdue" if due_at < now else "Scheduled")
                if not reminder.sent and event_expired(scheduled, now):
                    scheduled.status = "Expired (not eligible for delayed delivery)"
                reminders.append(scheduled)
        return sorted(reminders, key=lambda reminder: reminder.due_at)

    def list_standalone_reminder_events(self, days_ahead: int = 30) -> list[CalendarEvent]:
        now = datetime.now(timezone.utc)
        return [event for event in self._list_events_between(now, now + timedelta(days=days_ahead), include_internal=True) if event.is_standalone_reminder]

    def due_reminders(self) -> list[ScheduledReminder]:
        now = datetime.now(timezone.utc)
        return [reminder for reminder in self.list_reminders(8) if reminder.due_at <= now]

    def current_reminder_matches(self, reminder: ScheduledReminder) -> bool:
        """Check a delayed reminder against the current Google event, not a stale scan."""
        from googleapiclient.errors import HttpError

        try:
            item = self._service.events().get(calendarId=reminder.calendar_id or self._calendar_id,
                                              eventId=reminder.event_id).execute()
        except HttpError as exc:
            if exc.resp.status in (404, 410):
                return False
            raise
        if item.get("status") == "cancelled":
            return False
        event = _to_event(item, self._timezone, reminder.calendar_id)
        if event.is_standalone_reminder != reminder.standalone:
            return False
        if reminder.event_title is not None and not reminder.reminder.message and reminder.event_title != event.title:
            return False
        if not event.is_standalone_reminder and event.end and event.end <= datetime.now(timezone.utc):
            return False
        for current in event.reminders:
            if current.reminder_id != reminder.reminder.reminder_id or current.sent:
                continue
            due = event.start if event.is_standalone_reminder else event.start - timedelta(minutes=current.minutes_before or 0)
            return (due == reminder.due_at and current.message == reminder.reminder.message
                    and current.minutes_before == reminder.reminder.minutes_before)
        return False

    def mark_reminder_sent(self, event_id: str, reminder_id: str, calendar_id: str | None = None) -> None:
        target_calendar_id = calendar_id or self._calendar_id
        item = self._service.events().get(calendarId=target_calendar_id, eventId=event_id).execute()
        private = item.get("extendedProperties", {}).get("private", {})
        if private.get("telegram_reminder_type") == "standalone":
            self._service.events().delete(calendarId=target_calendar_id, eventId=event_id).execute()
            return
        reminders = _reminders_from_properties(private)
        for reminder in reminders:
            if reminder.reminder_id == reminder_id:
                reminder.sent = True
        private["telegram_reminders"] = _serialize_reminders(reminders)
        private.pop("telegram_reminder_minutes", None)
        private.pop("telegram_reminder_sent", None)
        self._service.events().patch(calendarId=target_calendar_id, eventId=event_id, body={"extendedProperties": {"private": private}}).execute()

    def set_reminder(self, event: CalendarEvent, reminder_minutes: int, message: str | None = None, append: bool = False) -> None:
        target_calendar_id = event.calendar_id or self._calendar_id
        item = self._service.events().get(calendarId=target_calendar_id, eventId=event.event_id).execute()
        private = item.get("extendedProperties", {}).get("private", {})
        reminders = _reminders_from_properties(private) if append else []
        reminders.append(ReminderSpec(minutes_before=reminder_minutes, message=message))
        private["telegram_reminders"] = _serialize_reminders(reminders)
        private.pop("telegram_reminder_minutes", None)
        private.pop("telegram_reminder_sent", None)
        self._service.events().patch(calendarId=target_calendar_id, eventId=event.event_id, body={"extendedProperties": {"private": private}}).execute()

    def clear_reminder(self, event: CalendarEvent) -> None:
        target_calendar_id = event.calendar_id or self._calendar_id
        item = self._service.events().get(calendarId=target_calendar_id, eventId=event.event_id).execute()
        private = item.get("extendedProperties", {}).get("private", {})
        private.pop("telegram_reminders", None)
        private.pop("telegram_reminder_minutes", None)
        private.pop("telegram_reminder_sent", None)
        self._service.events().patch(calendarId=target_calendar_id, eventId=event.event_id, body={"extendedProperties": {"private": private}}).execute()

    def remove_reminder(self, event_id: str, reminder_id: str, calendar_id: str | None = None) -> None:
        target_calendar_id = calendar_id or self._calendar_id
        item = self._service.events().get(calendarId=target_calendar_id, eventId=event_id).execute()
        private = item.get("extendedProperties", {}).get("private", {})
        reminders = [item for item in _reminders_from_properties(private) if item.reminder_id != reminder_id]
        if reminders:
            private["telegram_reminders"] = _serialize_reminders(reminders)
        else:
            private.pop("telegram_reminders", None)
        private.pop("telegram_reminder_minutes", None)
        private.pop("telegram_reminder_sent", None)
        self._service.events().patch(
            calendarId=target_calendar_id, eventId=event_id,
            body={"extendedProperties": {"private": private}},
        ).execute()

    def update_event(self, existing: CalendarEvent, event: ParsedEdit) -> CalendarEvent:
        body = {
            "summary": event.title,
            "location": event.location or "",
            **self._event_time_body(event.start, event.end, event.all_day),
        }
        request = self._service.events().patch(
            calendarId=existing.calendar_id or self._calendar_id, eventId=existing.event_id, body=body
        )
        if existing.etag:
            request.headers["If-Match"] = existing.etag
        item = request.execute()
        return _to_event(item, self._timezone, existing.calendar_id, existing.calendar_name)

    def remove_scheduled_reminder_checked(self, removed: ScheduledReminder) -> bool:
        """Delete only the displayed reminder if its event revision is still current."""
        target_id = removed.calendar_id or self._calendar_id
        item = self._service.events().get(calendarId=target_id, eventId=removed.event_id).execute()
        if item.get("status") == "cancelled" or not item.get("etag"):
            return False
        event = _to_event(item, self._timezone, target_id)
        current = next((r for r in event.reminders if r.reminder_id == removed.reminder.reminder_id), None)
        if not current or current.sent or current != removed.reminder or current.minutes_before is None:
            return False
        if event.start - timedelta(minutes=current.minutes_before) != removed.due_at:
            return False
        private = item.get("extendedProperties", {}).get("private", {})
        reminders = [r for r in event.reminders if r.reminder_id != current.reminder_id]
        # A null value explicitly clears this extended property in Google's PATCH API.
        private["telegram_reminders"] = _serialize_reminders(reminders) if reminders else None
        private["telegram_reminder_minutes"] = None
        private["telegram_reminder_sent"] = None
        request = self._service.events().patch(calendarId=target_id, eventId=removed.event_id,
                                                body={"extendedProperties": {"private": private}})
        request.headers["If-Match"] = item["etag"]
        request.execute()
        return True

    def read_writable_event(self, event: CalendarEvent) -> CalendarEvent | None:
        target_id = event.calendar_id or self._calendar_id
        target = next((item for item in self.list_calendars()
                       if item.calendar_id == target_id or (target_id == "primary" and item.primary)), None)
        if target is None or target.access_role not in {"owner", "writer"}:
            return None
        item = self._service.events().get(calendarId=target_id, eventId=event.event_id).execute()
        if item.get("status") == "cancelled":
            return None
        return _to_event(item, self._timezone, target_id, target.name)

    def restore_edit(self, current: CalendarEvent, previous: CalendarEvent) -> CalendarEvent:
        if not current.etag or previous.end is None or current.recurring_event_id or previous.recurring_event_id:
            raise ValueError("No safe revision to restore.")
        body = {"summary": previous.title, "location": previous.location or "",
                **self._event_time_body(previous.start, previous.end, previous.all_day)}
        request = self._service.events().patch(calendarId=current.calendar_id or self._calendar_id,
                                                eventId=current.event_id, body=body)
        request.headers["If-Match"] = current.etag
        item = request.execute()
        return _to_event(item, self._timezone, current.calendar_id, current.calendar_name)

    def restore_removed_reminder(self, removed: ScheduledReminder) -> None:
        target_id = removed.calendar_id or self._calendar_id
        target = next((item for item in self.list_calendars()
                       if item.calendar_id == target_id or (target_id == "primary" and item.primary)), None)
        if target is None or target.access_role not in {"owner", "writer"}:
            raise ValueError("The calendar is no longer writable.")
        item = self._service.events().get(calendarId=target_id, eventId=removed.event_id).execute()
        if item.get("status") == "cancelled" or not item.get("etag"):
            raise ValueError("The original event no longer has a safe revision.")
        event = _to_event(item, self._timezone, target_id, target.name)
        if event.is_standalone_reminder or removed.reminder.sent or removed.reminder.minutes_before is None:
            raise ValueError("This reminder cannot be safely restored.")
        due_at = event.start - timedelta(minutes=removed.reminder.minutes_before)
        if due_at != removed.due_at or due_at <= datetime.now(timezone.utc) + timedelta(minutes=1):
            raise ValueError("The event or original reminder time has changed.")
        private = item.get("extendedProperties", {}).get("private", {})
        reminders = _reminders_from_properties(private)
        if any(r.reminder_id == removed.reminder.reminder_id or
               (r.minutes_before, r.message) == (removed.reminder.minutes_before, removed.reminder.message)
               for r in reminders):
            raise ValueError("An equivalent reminder already exists.")
        reminders.append(removed.reminder)
        private["telegram_reminders"] = _serialize_reminders(reminders)
        private["telegram_reminder_minutes"] = None
        private["telegram_reminder_sent"] = None
        request = self._service.events().patch(calendarId=target_id, eventId=removed.event_id,
                                                body={"extendedProperties": {"private": private}})
        request.headers["If-Match"] = item["etag"]
        request.execute()

    def series_recurrence(self, existing: CalendarEvent) -> str:
        item = self._service.events().get(
            calendarId=existing.calendar_id or self._calendar_id,
            eventId=existing.recurring_event_id or existing.event_id,
        ).execute()
        rules = item.get("recurrence", [])
        if len(rules) != 1 or not rules[0].startswith("RRULE:"):
            raise ValueError("Complex recurrence requires a manual calendar edit.")
        return rules[0]

    def update_series(self, event: CalendarEvent, edited: ParsedEdit) -> CalendarEvent:
        """Patch a recurring-event master so the change applies to every occurrence."""
        series_id = event.recurring_event_id or event.event_id
        body = {
            "summary": edited.title,
            "location": edited.location or "",
            **self._event_time_body(edited.start, edited.end, edited.all_day),
        }
        # Omit recurrence to preserve the current rule; supply it to replace it.
        if edited.recurrence:
            body["recurrence"] = [edited.recurrence]
        item = self._service.events().patch(
            calendarId=event.calendar_id or self._calendar_id, eventId=series_id, body=body
        ).execute()
        return _to_event(item, self._timezone, event.calendar_id, event.calendar_name)

    def _event_time_body(self, start: datetime, end: datetime, all_day: bool) -> dict:
        if not all_day:
            return {
                "start": {"dateTime": start.isoformat(), "timeZone": self._timezone},
                "end": {"dateTime": end.isoformat(), "timeZone": self._timezone},
            }
        start_date = start.date()
        end_date = end.date()
        if end_date <= start_date:
            end_date = start_date + timedelta(days=1)
        return {"start": {"date": start_date.isoformat()}, "end": {"date": end_date.isoformat()}}


def _to_event(item: dict, timezone_name: str = "UTC", calendar_id: str | None = None, calendar_name: str | None = None) -> CalendarEvent:
    all_day = "date" in item.get("start", {})
    start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date")
    end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date")
    calendar_timezone = ZoneInfo(timezone_name)
    def parse(value: str | None) -> datetime | None:
        if not value:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=calendar_timezone)

    properties = item.get("extendedProperties", {}).get("private", {})
    reminders = _reminders_from_properties(properties)
    reminder = properties.get("telegram_reminder_minutes")
    is_standalone = properties.get("telegram_reminder_type") == "standalone"
    title = reminders[0].message if is_standalone and reminders and reminders[0].message else item.get("summary") or "(untitled)"
    return CalendarEvent(
        event_id=item["id"], title=title, etag=item.get("etag"),
        start=parse(start),
        end=parse(end),
        location=item.get("location"),
        reminder_minutes=int(reminder) if reminder and reminder.isdigit() else None,
        reminder_sent=properties.get("telegram_reminder_sent") == "true",
        reminders=reminders,
        is_standalone_reminder=is_standalone,
        recurring_event_id=item.get("recurringEventId"),
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        all_day=all_day,
        transparency="transparent" if item.get("transparency") == "transparent" else "opaque",
    )


def _reminders_from_properties(properties: dict) -> list[ReminderSpec]:
    raw = properties.get("telegram_reminders")
    if raw:
        try:
            return [ReminderSpec.model_validate(value) for value in json.loads(raw)]
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    minutes = properties.get("telegram_reminder_minutes")
    if minutes and minutes.isdigit():
        return [ReminderSpec(reminder_id="legacy", minutes_before=int(minutes), sent=properties.get("telegram_reminder_sent") == "true")]
    return []


def _serialize_reminders(reminders: list[ReminderSpec]) -> str:
    return json.dumps([reminder.model_dump() for reminder in reminders], separators=(",", ":"))
