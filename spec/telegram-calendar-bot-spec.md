# Spec: Telegram → Google Calendar Bot

## Current extensions

The following contracts define the second upgrade and supersede older
in-memory-only or five-minute-only assumptions where stated:

- [Availability accuracy and missed reminder recovery](phase1-accuracy-recovery.md)
- [Durable private state](phase1-persistent-state.md)
- [Telegram interface and preferences](phase2-ux-settings.md)
- [Personal assistant, tasks and import](phase3-personal-assistant.md)
- [Natural-language intent routing](natural-language-routing.md)

[User guide](../docs/user-guide.md) · [Deployment and operations](../docs/deployment.md)

## 1. Overview

A private Telegram bot that lets one or two preconfigured users manage their own Google Calendar account using natural-language messages and slash commands. It creates, lists, edits, and deletes events and secondary calendars; handles weekly recurrence and multiple calendars; reports availability; and delivers independent or event-linked Telegram reminders.

Deterministic routing handles commands, common reminder forms, calendar management, and concise all-day requests; Groq converts interpretation-heavy free text into validated structured data. Google Calendar stores events and event-linked reminder metadata. Independent reminders are expiring jobs managed through the cron-job.org REST API, so they create no Calendar entry. The service runs as a FastAPI webhook application on Render.

## 2. Goals / Non-Goals

**Goals**
- Add timed or native all-day one-off and weekly recurring events, with optional locations, target calendars, and multiple custom reminders
- List upcoming events, daily schedules, reminders, and free time
- Delete/cancel or edit events and reminders via free-text reference (fuzzy match against
  upcoming events)
- Support independent reminders and reminders linked to existing events
- Create owned secondary calendars and delete them only after confirmation
- Isolate one or two fixed Telegram users, each with a separate Google authorization
- Allow those users to read either user's full event details in one allowlisted private Telegram group
- Confirm every action back to the user in chat
- Run reliably on a free-tier host with a webhook (no polling)

**Non-goals (v1)**
- Open registration, dynamic account linking, or more than two configured users
- Attendee invitations, arbitrary recurrence rules, and general undo (supported one-off edits/deletions and eligible numbered future reminder removals have a five-minute shortcut)

## 3. Architecture

### 3.1 Technology Stack

| Layer | Technology | Purpose |
|---|---|---|
| Bot transport | Telegram Bot API webhooks | Receive messages and send replies |
| Web service | Python 3.12, FastAPI, Uvicorn | HTTPS webhook and scheduler endpoints |
| Natural-language parsing | Groq API (`openai/gpt-oss-20b`) | Extract event, edit, delete, and reminder data |
| Calendar | Google Calendar API v3, OAuth 2.0 | Calendar and multi-calendar event CRUD, calendar colours, reminder metadata, and availability data |
| Hosting | Render free web service | Public HTTPS runtime and GitHub deployment |
| External scheduler | cron-job.org | Event-reminder polling, daily agenda delivery, and one-time independent reminder jobs |
| Private state | Supabase RPC / SQLite | User-owned preferences/tasks, expiring conversation controls, content-free delivery ledger |
| Testing | pytest and pytest-asyncio | Parser, routing, dependency initialization, Calendar/cron clients, confirmation flows, and formatting tests |

### 3.2 Scheduled Notifications

- `POST /scheduled/reminders` is called every minute by a fixed cron-job.org job. It validates `SCHEDULER_SECRET`, finds due event-linked reminders for every configured user, sends Telegram messages, and marks them sent in private event metadata.
- Each independent reminder creates an expiring cron-job.org job through `CRON_JOB_API_KEY`. The due minute and following five minutes are eligible for secured `POST /scheduled/standalone-reminder` callbacks containing the job ID, Telegram user ID, message, and absolute due time. The endpoint checks the delivery window, sends Telegram, and deletes the completed job. No Google Calendar event is created.
- cron-job.org calls `POST /scheduled/daily-agenda` once daily at `DAILY_AGENDA_HOUR` in `USER_TIMEZONE`. The endpoint sends each configured user the upcoming events returned by the bot's one-day (24-hour) window.
- Scheduler requests use an `Authorization: Bearer <SCHEDULER_SECRET>` header; direct unauthorised calls are rejected.
- Users can add reminders while creating an event, request one for an existing event, or schedule an independent reminder. Existing-event reminders use the same event matching and disambiguation flow as edits and deletes. The `reminders` command combines both types chronologically and labels them as independent or event-linked.
- **Deployment status:** the fixed event-reminder and daily-agenda jobs are configured and verified; successful scheduled calls return `204 No Content`. Dynamically created independent-reminder jobs must be verified after `CRON_JOB_API_KEY` and `SERVICE_BASE_URL` are configured in Render.
```
Telegram (user) → Telegram webhook → Web app (FastAPI) → Router
                                                              ├─ Add flow    → deterministic/LLM parse → Google Calendar API (insert)
                                                              ├─ List flow   → Google Calendar API (list)
                                                              ├─ Delete flow → Google Calendar API (list) → LLM/fuzzy match → Google Calendar API (delete)
                                                              ├─ Edit flow   → Google Calendar API (list) → LLM (parse change) → Google Calendar API (patch)
                                                              ├─ Calendar    → deterministic command → Google Calendar API
                                                              └─ Reminder    → deterministic/LLM parse → Calendar metadata or cron-job.org
                                                              ↓
                                                        Reply to Telegram

cron-job.org → /scheduled/reminders → due metadata → Telegram notification
             → /scheduled/daily-agenda → today's events → Telegram agenda
             → /scheduled/standalone-reminder → Telegram notification → delete one-time job
```

- **Transport**: Telegram Bot API, webhook mode (not long polling)
- **Web framework**: FastAPI (async, plays well with webhook handlers)
- **NLP parsing**: Groq API, prompted to return structured JSON
- **Calendar**: Google Calendar API v3, OAuth 2.0 (installed-app flow, one-time),
  with a separate refresh token stored as a secret/env var for each fixed user
- **Hosting**: Render free web service, single process

## 4. File / Project Structure

```
calendar-bot/
├── app/
│   ├── main.py              # FastAPI app, /webhook route, dispatch logic
│   ├── telegram_client.py   # Send messages, verify webhook secret
│   ├── cron_client.py       # Create, list, and delete independent reminder jobs
│   ├── parser.py            # Groq parsing for events, edits, matching, and reminders
│   ├── calendar_client.py   # Multi-calendar CRUD, recurrence, and reminder metadata
│   ├── config.py            # Loads env vars, validates required secrets
│   └── models.py            # Pydantic models for events, matching, and reminders
├── auth/
│   └── get_refresh_token.py # One-time local script for Google OAuth
├── tests/
│   ├── test_parser.py
│   ├── test_calendar_client.py
│   ├── test_config.py
│   ├── test_cron_client.py
│   ├── test_dependencies.py
│   ├── test_calendar_management.py
│   └── test_event_formatting.py
├── requirements.txt
├── .env.example
├── render.yaml               # Render Blueprint and environment variables
└── README.md
```

## 5. External Services & Credentials

| Service | Purpose | Credential |
|---|---|---|
| Telegram Bot API | Receive/send messages | `TELEGRAM_BOT_TOKEN` |
| Telegram webhook | Verify incoming requests are genuine | `TELEGRAM_WEBHOOK_SECRET` |
| Groq API | Parse natural language into structured event data | `GROQ_API_KEY` |
| Google Calendar API | Create/list/delete calendars and events | Shared `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`; per-user `GOOGLE_USER_1_REFRESH_TOKEN` and optional `GOOGLE_USER_2_REFRESH_TOKEN` |
| cron-job.org | Invoke reminders and daily agenda; persist independent reminders | Callback bearer token `SCHEDULER_SECRET`; REST API key `CRON_JOB_API_KEY`; public `SERVICE_BASE_URL` |

All secrets are stored as environment variables on the host. `.env.example`
documents every required variable with a placeholder value and a comment.

## 6. Data Contracts

### 6.1 ParsedEventDraft / ParsedEvent (parser → app)

Groq is prompted to return **only** this JSON shape, no prose:

```json
{
  "action": "add",
  "title": "string",
  "start": "ISO 8601 datetime with timezone or null",
  "end": "ISO 8601 datetime with timezone or null",
  "missing_fields": ["date", "time", "duration"],
  "location": "string or null",
  "confidence": "high | low",
  "reminder_minutes": "integer or null",
  "recurrence": "RFC5545 RRULE string or null",
  "calendar_name": "string or null",
  "all_day": "boolean"
}
```

- `confidence: low` triggers a clarifying reply instead of creating the
  event outright (e.g. ambiguous date, missing time).
- `missing_fields` lists only missing or ambiguous scheduling details; a complete
  request has an empty list. Groq returns a `ParsedEventDraft`, allowing null
  start/end while details are missing. Only a complete draft is converted to
  `ParsedEvent` for calendar operations.
- Timed events require an end time or duration; the bot asks "How long?" instead
  of assuming one hour. Reminder lead times do not count as event durations.
- Explicit `all day` or `whole day` wording sets `all_day: true`. Concise `<weekday/date> whole day with <title>` forms bypass Groq. Google Calendar writes use `start.date` and an exclusive `end.date`, never `dateTime` values such as 00:00–23:59.
- Prompt must include the current datetime and the user's timezone so
  relative phrases ("tomorrow", "next Tuesday") resolve correctly.

### 6.2 DeleteMatch (Groq/fuzzy match → app)

For delete requests, the app first fetches upcoming events (e.g. next 30
days) from Google Calendar, then asks Groq to pick the best match:

```json
{
  "action": "delete",
  "matched_event_id": "string or null",
  "matched_title": "string or null",
  "ambiguous": true,
  "candidates": [
    {"event_id": "string", "title": "string", "start": "ISO 8601"}
  ]
}
```

- If `ambiguous: true` or no confident match, the bot replies with
  candidate-selection buttons and waits for the user to pick one (typed
  numbers remain supported)
  (simple in-memory pending-action state keyed by chat ID, with a
  short TTL).
- A direct match or a selected candidate is not deleted immediately: the bot
  asks for a separate confirmation. A confirmed one-off deletion offers a
  five-minute Undo; recurring occurrences and whole-series deletions are not
  undoable by the bot. See §8.3 for pending-state and failure behavior.

### 6.3 Telegram outgoing messages

All replies are plain text, no Markdown parsing issues — escape any
special characters if using Telegram's MarkdownV2 mode, or default to
plain text mode to avoid formatting bugs.

### 6.4 Reminder contracts

- `ReminderSpec` contains a stable reminder ID, an optional number of minutes before an event, optional custom Telegram text, and a sent flag. Multiple specs are serialized into the event's private `telegram_reminders` extended property.
- `ParsedStandaloneReminder` contains the notification message, an absolute timezone-aware `due_at`, and parse confidence.
- `ScheduledReminder` normalizes both reminder types for listing and delivery. It contains the due time, source calendar/event IDs, optional event title, and a `standalone` flag.
- Independent `ScheduledReminder` values are reconstructed from enabled cron-job.org jobs scoped by Telegram user ID. Event-linked reminders are due at `event.start - minutes_before`.

## 7. Command / Message Handling

`/help` (including `/help@bot`) opens a private-chat menu with Events,
Reminders, Availability, and Calendars buttons. Each category shows concise,
plain-text examples that can be copied into a new message, plus a Back button.
The menu also mentions `/now`. Examples cover all-day and recurring events,
event selection and conflict choices, independent/event reminders and status,
free-time queries, and calendar management. Events help includes `Add Drills at TSA@JK on Monday 8-10pm` and `move Drills to Tue 20:00-22:00`, explains weekday abbreviations, 24-hour and explicit overnight ranges, date/weekday clarification and conflict checks months ahead. It states that recurring events check a bounded horizon of 56 days. Weekdays use the next matching day, including today; `next Monday` requested on Monday means one week later. `/start` advertises `/help`.
Help does not call Groq or perform calendar/reminder operations.
Events help also advertises the five-minute Change date/time/Change calendar/Delete this event shortcuts on successful additions and updates and says that recurring-event shortcuts affect the whole series. Deletion requires an additional confirmation. Undo is available for five minutes after deleting a one-off event, but not after deleting a recurring occurrence or series.

In the configured group, `/help` shows only read-only schedule examples and
buttons for configured users, reusing the existing user/date selection flow.
Group help explains the result navigation buttons. Existing user and group
authorization applies. Private category callbacks are rejected in groups or
another user's chat, and unknown categories are acknowledged without action.
Sending `/help` clears the sender's pending private conversation choices or
group date prompt; browsing category buttons does not alter pending requests.
Keep help examples aligned with this spec when supported features change.
`tests/test_help.py` covers private categories and Back navigation, pending
state handling, group scope, invalid topics, callback authorization, and the
welcome link. Help responses are deterministic; live Telegram rendering is
not verified by these mocked tests.

`/reminder_status` (or `reminder status`) is a read-only view of scheduled,
overdue/retrying, delivered, failed, expired, and disabled reminders. It combines
calendar reminder metadata with cron-job.org job state and independent delivery
results observed by this process during the last 24 hours. A failed scheduler
request is not proof of failed Telegram delivery; locally observed successful
sends take precedence. Deleted independent jobs have no remote history in this
view; in-memory observations are lost on restart, while the configured durable ledger retains operational delivery records for up to 9 days. Source failures are labelled,
and this view does not install numbered reminder-removal selections.

Authenticated Telegram message updates are deduplicated by chat and `update_id`
before executing a command, including concurrent deliveries. IDs are retained
for 24 hours, up to 10,000 entries per process. Failed attempts remain recorded
because an external write may already have succeeded; the user receives the
existing error response and must send a new request to retry. Missing IDs retain
legacy handling. Without the optional durable ledger this protection is not shared across workers or restarts.

Regression coverage in `tests/test_reliability_features.py` checks repeated,
concurrent, failed, expired, and unauthorized message updates; saved-edit
conflicts and cancellation; status merging, source outages, and user isolation.
`tests/test_cron_client.py` covers scheduler status classification, while
`tests/test_standalone_delivery.py` checks observed send outcomes.

Messages are routed deterministically where possible, with Groq used only when semantic extraction or matching is needed. Slash commands are optional aliases for common read-only actions:

| User intent (examples) | Detected action |
|---|---|
| "dentist checkup tomorrow 2-3pm" | add |
| "SPD offer email all day on 19 Aug" | add a native all-day event |
| "add Friday whole day with Ames" | deterministically add a native all-day event titled `Ames` |
| "cancel my dentist appointment" / "delete the 2pm meeting" | delete |
| "move IPPT to 4pm" / "change dentist to Friday" | edit |
| "reminders" / "show upcoming reminders" | list reminders |
| "when am I free tmr?" | find free time |
| "Gym every Monday at 8pm" | add weekly recurring event |
| "change the weekly gym series to Tuesdays at 7pm" | edit every occurrence and its recurrence rule |
| "disable reminder for IPPT" | remove reminder |
| "remind me to pay the bill tomorrow at 9am" | independent Telegram reminder |
| "set me a reminder tonight at 11.50pm to book the court" | independent Telegram reminder |
| "set a reminder in 15 minutes to shower" | independent Telegram reminder |
| "remind me in an hour to call Amelia" | independent Telegram reminder using relative-delay-first wording |
| "remind me 15 minutes before Dental" | match Dental and attach an event reminder |
| "what's on my calendar this week" / "list upcoming" | list |
| "what are my plans on 19 Aug" | list events for that specific day |
| "what are my plans on Monday" | list events for the next matching weekday |
| "calendar types" / "show my calendars" | list accessible calendars and their colours |
| "Team meeting tomorrow 2pm in Work calendar" | add to the named writable calendar |
| `/start` | personalised welcome message with usage examples |
| `/reminders` | list upcoming reminders |
| `/calendars` | list accessible calendars and colours |
| `/now` | show the current date and time in `USER_TIMEZONE` |
| Reply to a pending disambiguation (`2` or `second`) | resolve pending delete, edit, reminder attachment, or reminder removal |
| After `reminders`, reply `remove 2` / `delete 2` / `cancel 2` | remove the numbered reminder, not an event |
| "create calendar School" / "add School calender" | create a secondary calendar |
| "delete calendar School" / "remove School calendar" | request confirmed calendar deletion |

The implemented router uses keyword/phrase checks and command parsers before invoking Groq. Groq is used for general event extraction, event matching, edits, and reminder interpretation; formatted replies are deterministic application templates rather than LLM-generated prose.

## 8. Core Flows

### 8.1 Add event
1. Receive message → deterministic intent checks do not match another flow → treat as add
2. Normalize routing controls (`add anyway`) and all-day synonyms. Check simple date/weekday disagreements and invalid or ambiguous clock ranges before parsing; retain the request and ask for clarification without writing. Concise `<weekday/date> whole day with <title>` requests are parsed locally; otherwise call `parser.parse_event(message, now, timezone)`
3. Apply locally recognized scheduling details to the parsed draft before deciding whether scheduling details are missing. If details are still missing, retain the request and ask one question:
   "Which date?", "What time?", or "How long?", in that order. All-day events
   require only a date. Other low-confidence results receive a clarification
   prompt and retain the request as well. Do not create an incomplete event.
4. For explicit all-day wording, normalize to local-midnight date boundaries and set `all_day`; otherwise retain timed values
5. Resolve simple scheduling details locally in the user's timezone before checking conflicts. Weekday names and three-letter abbreviations (`Mon` through `Sun`) are case-insensitive; `Tues` is also accepted as Tuesday. Bare weekdays and `this`, `on`, or `every` use the next matching day, including today; `next` uses seven days later when today already matches. Shift both start and end by the same number of local calendar days, preserving clock times and overnight spans. Explicit AM/PM ranges (`8-10pm`, `8–10pm`, `8pm-10pm`) and 24-hour ranges (`20:00–22:00`) determine the clock times locally. Colons and dots in minutes are supported. An omitted AM/PM marker inherits the other endpoint's marker; if this would reverse the clocks, ask for both markers. Explicit overnight ranges end on the following local date. Bare numeric ranges without minutes or AM/PM remain parser-managed.
6. Skip relative weekday correction for qualified dates and ranges: multiple weekday mentions, numeric dates, ordinal dates, month names, or qualifiers such as `last`, `following`, `after`, `before`, `week(s)`, `month(s)`, `today`, and `tomorrow`. AM/PM and 24-hour clock ranges are times rather than numeric dates and must not skip weekday correction; an explicit date elsewhere in the request still does. Locally applied ranges use a single explicit date or simple today/tomorrow date when supplied; otherwise they retain the parser's date. Multi-date/weekday spans retain the parser's date boundaries.
7. Query accessible calendars for the corrected event's exact start/end interval, including requests beyond 30 days and all-day/overnight spans. On overlap, retain the complete event and offer Add anyway, Change time, and Cancel buttons unless the request already includes `add anyway`. Calendar read failures prevent creation. For recurring requests, this checks occurrences within 56 days, not every future occurrence.
8. Resolve the requested calendar or configured default to its actual name/ID and verify write permission before creation. Missing or inaccessible defaults prevent a write. Call `calendar_client.create_event(parsed_event)` using Google `date` fields for all-day events or `dateTime` fields for timed events
9. Reply with the actual calendar name (including the configured default) and created event range; native all-day events are labelled `All day`. Offer Change date/time, Change calendar and Delete this event buttons for the saved event for five minutes.

Successful private-chat additions, including Add anyway, retain the returned event ID and calendar ID in the existing pending-action store (durable when configured) with a unique token and five-minute expiry. Only the latest successful addition, update or calendar move's shortcuts are active. Any new message dismisses unused shortcuts and follows normal routing; Cancel or `/cancel` dismisses them without deleting the event. `/start`, `/help`, replacement choices invalidate them; restart invalidates them only without durable state. Callbacks require the configured user's own private chat, validate action/token/expiry, and consume the choice before awaiting external calls. Stale or repeated callbacks cannot act on a newer request or write twice.

- **Delete this event** deletes the saved event directly without fuzzy matching or another confirmation. A failure consumes the shortcut; the user must inspect the calendar and issue a fresh delete request.
- **Change date/time** consumes the buttons and asks for a new date/time, identifying the saved event. The next non-command reply within five minutes edits that same event using the existing edit parser, local scheduling corrections and conflict checks. A clock-only answer preserves duration; patching preserves calendar and event reminder metadata. This never creates a second event. `cancel` or `/cancel` leaves the saved event unchanged. New slash commands, explicit add/create/put requests, or a recognized new independent-reminder request replace the prompt. Expiry (or restart without durable state) requires a fresh edit request. The answer is consumed before parsing/writing; an invalid answer or a service failure requires a fresh full edit request, following the existing edit clarification behavior. The same prompt accepts a date, for example `13 October 2030` or `Tue`. A date-only reply preserves the saved local start/end clock times, duration, overnight span and all-day status. A supplied time/range or explicit all-day change can also change those details. Simple dates are resolved locally; qualified dates retain parser-managed resolution. Authorization, consumption, conflict confirmation, expiry, cancellation and replacement follow the same edit flow.
- **Change calendar** offers writable calendars other than the current calendar, plus Cancel. The picker uses a fresh token and five-minute expiry; new messages and cancellation dismiss it; restart without durable state also dismisses it. Destination selection consumes the token before writing and rechecks source/destination permissions. Once submitted, cancellation cannot undo an in-flight move; completion must not replace a newer request. Calendar-list failures dismiss the picker and leave the event unchanged. Google's native event move preserves dates, duration, all-day boundaries and recurrence without recreating the event. Fresh private reminder metadata, including sent markers, is restored if needed; a restoration failure explicitly reports that the event moved but reminder preservation failed. Other service failures consume the choice and ask the user to inspect their calendars before retrying. A successful move displays the destination calendar and renews the saved-event shortcuts with the returned event/calendar IDs. No additional conflict check is needed because the interval is unchanged.
- For a recurring addition, buttons are labelled **Change series date/time**, **Change series calendar** and **Delete series**, and the reply says they affect the whole series. They use the returned series master directly; series edits check the proposed first 56 days of occurrences, as in the existing series flow.

Example: `Add Drills Mon 8-10pm` → Added reply → Change date/time → `Tue 20:00-22:00` → updates the same event to Tuesday, or offers Apply anyway/Cancel on overlap. Delete this event instead removes only that saved event. No live integration verification is implied by mocked regression tests.
`tests/test_created_event_controls.py` covers saved calendar/event targeting, authorization, repeated/stale buttons, cancellation, expiry, replacement, restart, all-day and recurring targets, conflict confirmation, calendar moves, reminder preservation, in-flight replacement, and write failures.

Regression coverage in `tests/test_weekday_scheduling.py` verifies that a `next Monday` request on 9 September 2026 is corrected from an erroneous parser date of 12 September to 14 September before conflict checking and creation. It also covers `next Monday` requested on Monday, preservation of an overnight interval in the user's timezone, and leaving qualified dates and ranges unchanged.

Saved-event regression: with a local reference date of 9 October 2026 and Drills saved on Monday 12 October, Change date/time followed by a fresh `Tues 9-10pm` message must propose Tuesday 13 October, 9-10 PM before checking conflicts, even if the edit parser returns Saturday 17 October, 8-10 PM. A date-only `Tues` reply preserves the saved clocks. Telegram message edits (`edited_message`) are ignored; corrections must be sent as new messages.

Regression example: with a local reference date of 8 October 2026, `Add Drills at TSA@JK on Monday 8-10pm` must create Drills on Monday 12 October, 8–10 PM, even if the parser returns Saturday 10 October. Conflict checks use the corrected Monday interval.

When a single supplied weekday disagrees with an explicit date, ask which date to use before any calendar write. Named dates, ISO dates, and numeric day/month dates (with an optional four-digit year) are checked; dates without a year use the original request's local reference year. For example, `Mon 10 October 2026 8-10pm` asks for clarification because 10 October is Saturday. The existing five-minute add draft retains all supplied details. A later date or weekday answer replaces the earlier date choice; a later clock/duration answer replaces earlier time details. Cancellation, expiry, replacement, and restart follow the existing draft contract. Qualified weekdays and multiple-date requests keep parser-managed dates. `tests/test_local_scheduling.py` covers local ranges and abbreviations, clarification and its lifecycle, destination edits, future timed/all-day/overnight conflicts, and read failures.

Private-chat event clarification retains the original request and successive
answers for five minutes after each question. Replies bypass normal intent
routing and return to event parsing, preserving the title, location, calendar,
recurrence and reminders. One answer can supply several details. Relative dates
use the original request's reference datetime throughout the conversation.
`cancel` or `/cancel` cancels the draft; read-only `/now` and `/calendars` preserve it. Other new slash commands or explicit
`add`/`create`/`put` request or recognized new independent-reminder request discards it and follows normal handling, including when the draft or edit prompt has expired. `/start`
also clears it. An expired draft's next non-command reply asks the user to
resend the event instead of treating the answer as a new event. Drafts are
isolated by private chat and retained through restart until expiry when durable state is configured. Conflict handling and
calendar permissions still apply once the event is complete. This flow covers
event creation; uncertain edits also retain their target for a follow-up as described in the conversational context section. Standalone reminders retain their existing behavior.

Examples (each question also states the five-minute timeout and `/cancel`):

- `Dentist tomorrow` → "What time?" → `2pm` → "How long?" → `1 hour`
  → creates Dentist tomorrow, 2–3pm.
- `Dentist at 2pm for 30 minutes` → "Which date?" → `13 September 2030`
  → creates Dentist on that date, 2–2:30pm.
- `add Holiday on 13 Sept 2030` → "What time?" → `all day`
  → creates an all-day event without a duration question.
- `Dentist` → "Which date?" → `tomorrow 2–3pm`
  → creates the event without further questions.

`tests/test_event_clarification.py` covers multi-step replies, multiple details
in one reply, natural time answers, all-day completion, cancellation, expiry,
chat isolation, replacement requests, retained context, and conflict checking.

Conflict choices in private chats retain the parsed event, original request,
reference datetime, unique choice token and a five-minute expiry:

- **Add anyway** creates the saved event directly without reparsing. Title,
  times, location, calendar, recurrence and reminders are retained. Calendar
  existence and write permissions are still checked.
- **Change time** starts the existing clarification flow and asks for a new
  date or time. The original request and resolved start/duration are retained;
  later answers can change the date, time, duration or all-day status. The new
  interval is checked for conflicts again and may produce a fresh warning.
- **Cancel** discards the event without writing to Google Calendar.
- Plain replies `add anyway`, `change time`, `cancel`, and `/cancel` perform
  the same actions. Other messages discard the conflict choice and follow
  normal routing. `/start` also clears it.
- Callbacks are restricted to the configured user's own private chat. Tokens
  are specific to one warning and consumed before awaiting external calls,
  preventing repeated taps from submitting the same saved event twice.
  Expired, replaced or already-used buttons display an expiry/used message;
  an old token cannot act on a newer event. Saved conflicts survive restart until original expiry when durable state is configured.

`tests/test_event_conflicts.py` covers saved-event creation, repeated and stale
buttons, changed-time conflict checks, cancellation, expiry, new commands,
calendar permissions, and webhook authorization.

### 8.2 List upcoming
1. Detect "list" intent
2. Call `calendar_client.list_events(days_ahead=7)` (default window;
   allow "this month" etc. to adjust window later)
3. Reply with a formatted list, one line per event

Private-chat schedule and free-time queries use the same calendar-date parser
as group queries: `Sept`, `Sep`, and `September` are accepted case-insensitively,
ordinal days are supported, and explicit four-digit years are honored. Without
a year, the configured timezone's current year is used. Invalid calendar dates
are rejected by the parser. Regression coverage is in `tests/test_event_formatting.py`.

### 8.3 Delete event

Ambiguous event selection uses one inline button per candidate, labelled with
its number, title, date/time, and calendar when available. This applies to
delete, edit, attaching reminders, and removing reminders. A Cancel button
discards the pending action. Plain numbers and ordinal replies remain supported.
Each prompt has a unique token and five-minute expiry, scoped to the user's
private chat. Old, expired, or already-used buttons cannot execute an action or
select from a newer prompt. Consume a valid selection before external calls to
prevent repeated taps from executing the action twice. `/start` and new messages
that are not selections discard the pending action. Callbacks require the
configured user's own private chat. Event and series deletion now requires a
separate confirmation after a direct match or candidate selection.

Confirmation and undo buttons are private-chat, token- and expiry-bound,
consumed before external writes, and invalidated by a later message,
replacement request, or restart without durable state. Confirming a one-off event deletion offers an
Undo button for five minutes. Undo recreates the event from its saved Google
Calendar resource, preserving available event metadata and reminders; Google
may assign it a new event ID. A recurring occurrence can be deleted only after
confirmation and has no undo. Deleting a whole recurring series also requires
confirmation and cannot be undone by the bot. Calendar deletion and reminder
removal are unchanged. A failed or ambiguous Calendar API write requires the
user to inspect Google Calendar before retrying.

Example: `move Dentist to 4pm` with two matching appointments displays a
button for each date. Tapping the intended appointment applies the original
time change to that event. `cancel Dentist` similarly offers event buttons
when the match is ambiguous; tapping Cancel discards the request. Regression
coverage in `tests/test_event_selection.py` verifies action dispatch, retained
edit/reminder requests, cancellation, expiry, stale/repeated taps, typed
selection compatibility, and private-chat webhook authorization.

1. Detect "delete" intent
2. Call `calendar_client.list_events(days_ahead=30)`
3. Call `parser.match_event(message, candidate_events)`
4. For a direct exact-title or non-ambiguous match, ask the user to confirm
   the specific event before deleting it.
5. If ambiguous → reply with candidate buttons, store pending state
   `{chat_id: [event_ids]}` with a 5-minute TTL
6. After the user selects a candidate, ask for a separate confirmation.
   Explicit recurring-series requests identify the whole series in the
   confirmation. A typed or button confirmation is consumed before the
   Calendar write; cancel, expiry, another message, replacement, or restart without durable state
   prevents the deletion.
7. After confirming a one-off event deletion, retain the Google event
   resource in process memory and offer Undo for five minutes. Undo reinserts
   the resource and may yield a new event ID. Recurring occurrences and series
   have no undo. A repeated or stale confirmation or undo button cannot write
   twice.

The undo snapshot is short-lived, per-chat in-memory state and is lost on
restart. Event deletion Undo covers one-off events only; other supported ordinary edits and numbered future reminder removals are described in the Phase 2 contract.
6. On next message, if pending state exists and message looks like a
   selection (digit or ordinal), resolve and delete; otherwise clear
   pending state and treat as a new message

### 8.4 Edit event

When an edit changes start/end or recurrence, check the proposed interval
against calendar events in that interval, excluding the edited event by both
calendar and event ID. On overlap, retain the edit for five minutes and show
Apply anyway and Cancel buttons; selecting Apply anyway performs the saved
edit without reparsing. It never creates another event. Repeated/stale buttons,
authorization, cancellation, and replacement follow the existing conflict
flow. The check covers the displayed occurrence's proposed interval, including
dates beyond 30 days, not every future occurrence of a recurring series.
Location-only edits do not need a conflict check. Invalid time ranges are
rejected. Supplied clock times must not be mistaken for location text.
Simple destination weekdays and clock ranges use the same local correction as additions. In `move Monday Drills to Tue 20:00–22:00`, only the destination after `to` determines the new date. A range without a new date keeps the selected event's local date. A destination date/weekday disagreement or invalid range performs no write and asks the user to resend the edit with the intended date/time; invalid local dates/ranges require a fresh edit request; low-confidence parsed edits retain their target for a follow-up.
1. Detect an edit keyword such as "change", "move", "reschedule", or "update"
2. Fetch upcoming events for the next 30 days and match the referenced event
3. If ambiguous, present candidate buttons and retain the original edit request for five minutes
4. Parse the requested change against the selected event, preserving fields the user did not change
5. If confident, patch the Google Calendar event and confirm the updated time. Successful Updated replies, including ordinary edits and Apply anyway, offer the same Change date/time, Change calendar and Delete this event buttons as Added replies, using the returned event details and a fresh token/five-minute expiry. Series updates retain the series labels and master target. Failed or cancelled updates do not issue new shortcuts. Old buttons remain invalid, and an update finishing after a newer pending request must not replace that request. Subsequent edits use the latest saved dates; subsequent deletes and calendar moves use the latest IDs. For a single recurring occurrence, date/time and deletion continue to affect only that occurrence; Change calendar refuses to move its whole series and asks for an explicit series request.

### 8.5 Reminders, recurring events, conflicts, and free time
- Simple message-first weekday requests (`remind me to <message> on Wednesday 10am`, also bare/`this`/`next` weekdays and an optional `at`) are parsed locally without calling Groq. Preserve the message, including course codes and numbers. At 30 October 2026, 2:10 PM in Asia/Singapore, `remind me to reply PF1101A Tutorial session 5 discussion thread on wednesday 10am` schedules one independent reminder for 4 November at 10 AM. Invalid clocks, explicit dates and qualified weekdays retain parser-managed handling. Existing past-time rejection, pending-flow replacement and scheduler failure behavior apply.
- A recognized new independent-reminder request replaces an unfinished event-creation draft or saved-event date/time prompt instead of being combined with that event. For example, at 13 October 2026, 11:35 AM in Asia/Singapore, `remind me tmr at 9am to do the pf1101a group thing` schedules one independent reminder for Wednesday 14 October, 9 AM, without asking for an event duration, matching an event, or writing to Google Calendar. Existing event-linked lead-time routing is unchanged. Missing reminder configuration, low-confidence parsing or scheduler failures do not revive the discarded event prompt.
- `remind me tmr at around 12pm to collect shopee parcel at j9` and `set a reminder tmr at 12pm to collect shopee parcel at j9` both create independent reminders. With a local reference time of 13 September 2026 at 10:20 PM, both are due 14 September at noon, without event selection or Calendar writes. A simple `today`, `tonight`, `tomorrow`, or `tmr` plus an AM/PM clock before `to` is resolved deterministically in the home timezone; dates inside the notification remain message text. Past due times are rejected with a request for a future time and no scheduler write.
- An event can have multiple attached reminders, each with optional custom Telegram text. `another`, `also`, or `additional` appends instead of replacing the current reminder metadata.
- Schedule-first weekday requests also accept `that` as the message delimiter and no space before the AM/PM clock. Resolve only the schedule before `to`/`that`; dates and times in the notification remain message text. Regression: at 16 November 2026, 5:19 PM in Asia/Singapore, `remind me on tuesday 7pm that i have an interview on wednesday at 3pm` creates one independent reminder for Tuesday 17 November at 7 PM, with message `i have an interview on wednesday at 3pm`. `Tuesday7pm` also works. Simple forms bypass Groq; past times are rejected without scheduler writes.
- Simple weekday reminder schedules are resolved locally in the home timezone, before `to` or as a trailing weekday and AM/PM clock after the message. Bare/`on`/`this` weekdays include today; `next` moves seven days ahead when today matches. Past times are rejected. Explicit dates and qualified weekdays remain parser-managed. Regression: at 11:47 PM on 30 September 2026, `remind me to Bring Darren’s Paddle on Friday 8pm` creates only an independent reminder for Friday 2 October at 8 PM, even if the parser returns Thursday 1 October.
- Reminder intent is determined before generic event creation. A due time or delay (`tonight at 11.50pm`, `tomorrow at 9am`, `in 15 minutes`, or `remind me in an hour to call Amelia`) creates an independent reminder. A lead time before a referenced event (`15 minutes before Dental`) invokes event matching and attaches the reminder.
- An independent reminder is not linked to an existing event and never creates a Google Calendar entry. The bot creates a disabled cron-job.org job covering the requested local minute and a five-minute recovery window. After creation it patches the secured callback body with the returned job ID and absolute due time, enabling the job in the same patch. If that patch fails, creation is rolled back by deleting the incomplete job. The job expires five minutes after its due time.
- `reminders`, `/reminders`, and equivalent phrases combine unsent event-linked reminders from the next 30 days with active independent cron jobs, sorted chronologically. Output identifies `Independent reminder` or `Event reminder`; linked entries also show the event name and lead time. Long output is split below Telegram's message limit, and failure of one source does not suppress reminders retrieved from the other source.
- The displayed reminder list is retained in memory for five minutes. `remove N`, `delete N`, or `cancel N` removes the selected reminder. Removing a standalone reminder deletes its cron-job.org job; removing an event-linked reminder removes only that reminder's metadata and preserves other reminders on the same event.
- After listing reminders, `update 1 to 11.30am` (also `move`, `change`, or `edit`) changes an independent cron reminder's clock time on its existing local date, preserving its message and job ID. Past times, invalid numbers, unsupported date/time forms, and event-linked reminder edits are rejected without calendar writes. Numbered edits without an active list (including expiry or restart without durable state) ask the user to list reminders again and never fall through to event matching. Successful writes consume the list before submission; failed writes require a fresh list. Unrelated messages, `cancel`, and `/cancel` dismiss the list; another reminder listing replaces it.
- For an unqualified clock before the message delimiter—`at 11.55pm to book ... for 7 September`—the next occurrence of 11:55 PM is the due time and the later date remains message text. An explicit schedule date must occur before `to`, such as `at 11.55pm on 7 September to ...`.
- The Calendar API's calendar list is used to show each accessible calendar's name and `backgroundColor` hex value. Users can create secondary calendars with either `create calendar School` or natural reversed wording such as `add School calendar` (including the common `calender` misspelling). Delete/remove supports both word orders and requires explicit confirmation within five minutes. The primary calendar and calendars the user does not own cannot be deleted. Lists, free-time checks, edits, deletes, and reminders span accessible calendars. A new event uses the default configured calendar unless its message explicitly names one; read-only calendars are never selected for insertion.
- The scheduler checks reminder metadata every minute and sends the Telegram notification once.
- Common weekly wording (`every Monday`) becomes a Google Calendar `RRULE:FREQ=WEEKLY;BYDAY=...` series. Recurring-series deletion removes the series master.
- Before inserting an event, the app checks its exact requested interval for overlap across accessible calendars, including dates beyond 30 days. A conflict warning retains the event and offers Add anyway, Change time, and Cancel for five minutes. Recurring requests check a bounded 56-day horizon. The full textual `add anyway` request remains supported; those control words are removed before event-title parsing.
- Private free-time requests read all visible calendars and never write events or reminders. Without a date, they search the next seven local calendar days, including today. `today`, `tomorrow`, a single named weekday, or an explicit date narrow the search to that local day. Invalid or conflicting dates prompt for clarification.
- The default minimum gap is one hour. An optional duration, such as `when am I free Friday for 30 minutes?` or `find free time this week for 2 hours`, selects gaps at least that long. Use minutes or hours; the duration must be a whole number of minutes from 1 to 1440.
- Results show at most eight chronological gaps clipped to each local calendar day (midnight to midnight). Busy overnight and multi-day events block every day they overlap; Free events do not block availability; adjacent and overlapping events cannot invent gaps. A busy block ending exactly at midnight does not block the next day. The calendar read includes all result pages, and read failure does not produce availability.

## 9. Error Handling

Independent-reminder direct callbacks use a five-minute attempt window: schedule
the due minute and the following five minutes, deleting the job after delivery.
New jobs remain disabled until their complete callback body (including the
absolute `due_at`) is installed and they are enabled in the same update.
A direct callback does not deliver before `due_at` or after its five-minute window; configured durable recovery may separately deliver eligible late occurrences.
Cron field combinations can match extra times at hour/day boundaries; the
absolute timestamp guard prevents those matches from delivering early.
Reminder lists show the original due time, not the next recovery attempt.
New one-time jobs use the `SchedulingBot reminder v3:` title prefix and a 24-hour expiry for bounded catch-up. Existing v2 jobs retain their five-minute expiry; with the durable delivery ledger, a sparse sweep may recover still-enabled, verifiable reminders up to 24 hours late. See the accuracy/recovery contract.

Concurrent callbacks and repeated callbacks after a successful Telegram send
are suppressed in the running process; failed sends can retry on the next
scheduled minute, and failed job deletion is retried without sending again.
Rescheduling uses the same per-user/job in-flight guard as delivery. An edit
while delivery is running asks the user to retry; callbacks during an edit
do no work and can retry on a subsequent scheduled minute. Only a successful
schedule update clears that job's delivered marker and observed status history;
failed updates preserve both and always release the guard. Before sending or
deleting, a callback checks its user, job, message, and due time against the
current cron job's stored callback body. Stale callbacks (including legacy
callbacks without a due time after a reschedule) and deleted jobs do no work,
even after restart. This adds one cron API read per eligible callback; API
failures prevent delivery and deletion so a later recovery attempt can retry.
If an update was applied remotely but its response was lost, a verified callback
for the new due time clears tracking for the old due time before delivery.
Regression coverage includes failed deletion followed by rescheduling, old
callbacks, successful new delivery, failed updates, and overlapping operations.
This is bounded recovery, not guaranteed delivery: without configured durable tracking, in-memory duplicate state is lost on restart and is not shared across workers. An ambiguous Telegram network failure can produce a duplicate in that mode; the configured ledger retains uncertain claims rather than automatically resending. Legacy callbacks stay
compatible, but existing missed jobs are not migrated automatically. No live
delivery verification is implied by mocked tests.

Regression coverage in `tests/test_cron_client.py` and
`tests/test_standalone_delivery.py` checks recovery schedule boundaries,
disabled creation and atomic activation, rollback on activation failure,
original due-time listing, missed-minute recovery, early/expired callbacks,
send/deletion failures, concurrent callbacks, legacy compatibility, and
callback authentication. The observed incident had no cron-job.org execution
history; the precise reason the first scheduled minute was missed remains
unconfirmed. This change removes the single-attempt failure mode.

- Google API errors (expired token, quota, network) → catch, log, reply
  with a generic "couldn't reach your calendar, try again" message —
  never expose raw stack traces to the user
- Groq API errors/timeouts → same pattern, generic retry message
- Malformed/unparseable JSON from Groq → retry once with a stricter
  prompt; if it fails again, ask the user to rephrase
- Telegram webhook requests without the correct secret token → reject
  with 401, do not process
- All exceptions logged server-side with enough context to debug
  (message text, action detected, timestamp) — no need for a full
  logging stack, stdout logs on the host are sufficient for v1
- Reminder listing isolates Google Calendar and cron-job.org failures, returns any partial results, and labels unavailable sources.

## 10. Timezone Handling

- The home timezone is a fixed config value (`USER_TIMEZONE`, default `Asia/Singapore`) shared by the one or two fixed users.
- All relative date/time phrases are resolved against this timezone
- All events are created in Google Calendar with this timezone explicitly
  set (not UTC-naive)

## 11. Security Notes

- Telegram webhook secret token validated on every request
- Bot performs calendar operations only for configured Telegram user IDs
  (`TELEGRAM_USER_1_ID` and optional `TELEGRAM_USER_2_ID`); other users receive
  an access-denied response
- Every configured Telegram ID maps to exactly one Google refresh token and
  calendar. Requests, reminders, and agendas use only that user's calendar.
- Private chats retain full calendar management. One configured private group or
  supergroup may show full event listings, but only for the two configured users
  and only for read-only schedule requests. `/schedule` opens user and date
  selection buttons, with a five-minute forced-reply flow for specific dates.
  Every group schedule result, including an empty result, has Yesterday,
  Tomorrow, Pick date, and Change person buttons. Yesterday/Tomorrow step one
  day backward/forward from the displayed date, including month/year boundaries;
  their callbacks contain absolute dates so old results keep their context.
  For an upcoming-events result, these buttons use the home timezone's date
  at rendering time as their starting point. Pick date reuses the five-minute
  forced-reply prompt for the displayed person. Change person opens the user
  picker and then shows the selected person's schedule for the same date
  (or preserves the upcoming-events view). Each lookup sends a new result
  with fresh navigation buttons. Navigation clears only the tapping user's
  pending date prompt in that group; other users' prompts are unaffected.
  Invalid dates and unconfigured calendar targets are ignored. The existing
  configured-group and authorized-user restrictions apply to all navigation.
  Navigation regression coverage is in `tests/test_group_schedule.py`.
  Specific-date replies accept `13 Sept`, `13 Sep`, and `13 September`
  case-insensitively, including ordinal days and an optional four-digit year
  (for example, `13th Sept 2026`). An omitted year uses the current year in
  the configured home timezone. Invalid dates such as `31 Sept` are rejected.
  `tests/test_group_schedule.py` covers these September spellings, date
  selection, and clearing the pending reply after a successful lookup.
  A new slash command cancels only that sender's pending date reply in that
  chat and follows normal group command handling. `/schedule` (including its
  bot-addressed form) restarts user selection; `/schedule @username 13 Sept 2030`
  directly reads the requested user's date. Unsupported commands retain the
  read-only guidance. Other users' pending replies are unaffected.
  All other groups are ignored.
- No secrets committed to source control; `.env` gitignored
- Google refresh token has calendar scope only
  (`https://www.googleapis.com/auth/calendar`), not broader Google
  account access
- An External Google OAuth app left in Testing issues Calendar refresh tokens with a seven-day lifetime; the deployed app must use a valid production-status authorization or renew expired/revoked tokens.

### 11.1 Photo and voice input

Implemented behavior (covered by mocked regression tests in `tests/test_media.py`;
live media integrations have not been verified):
- Authorized private chats accept Telegram photos (JPEG) and voice notes (OGG);
  groups never download or interpret media. Audio files and JPEG/PNG/WebP image
  documents are also supported (10 MiB; supplied audio duration at most five
  minutes). Albums as one request and video are outside this scope. Each album photo is separate.
- Download media from Telegram into bounded memory only (4 MiB photos,
  10 MiB voice; voice duration at most 120 seconds). Reject oversized files
  before download where metadata permits, and enforce the byte limit while streaming.
- Use the existing Groq key with independently configurable `GROQ_VISION_MODEL`
  (default `qwen/qwen3.8-27b`) and
  `GROQ_TRANSCRIPTION_MODEL` (default `whisper-large-v3-turbo`). The default
  vision model uses instruct mode (`reasoning_effort=none`) for concise previews.
  Photo captions
  guide interpretation; default to describing the image and extracting visible
  event details without inventing dates, times, or scheduling commands. Voice
  notes are transcribed verbatim. Results are limited to 3000 characters.
- Photo previews render Markdown bold, inline code, headings, and bullet lists
  as Telegram HTML with escaped user/model content. Raw HTML is displayed as
  text, never trusted as markup. Unmatched formatting markers remain literal.
  Voice transcripts are escaped and displayed verbatim. Only preview display
  changes; the original interpretation remains the pending request text.
- Image summaries focus on the main content and useful dates/details; omit
  phone status bars and app controls unless the caption asks for them. Use
  short paragraphs or bullets with blank lines between sections.
- Show the interpreted text without calendar or reminder operations, then
  extract one relevant event suggestion. Ask for missing details and show
  Add event/Cancel for a complete suggestion. `use media` confirms a complete
  suggestion or retries its incomplete draft; it never routes media content
  into edit/delete/reminder command execution. Ordinary conflict checks and
  permissions apply after confirmation.
- Previews are per private chat, in memory, consumed before routing, replaced
  by new media or unrelated requests, and retained until original expiry across restart with durable state. Corrections preserve
  the event suggestion confirmation requirement. `cancel` or `/cancel` dismisses a preview without writes. Expired
  or absent `use media` requests ask for resubmission and cannot create events.
  New media dismisses previous conversation prompts to avoid attaching media
  text to unrelated pending actions. Failed interpretation leaves no preview.
- Media is sent to Groq for processing; it is not persisted or logged by the
  application. Download/provider errors produce a concise retry message without
  logging token-bearing Telegram URLs or media content. Mocked tests do not
  establish live model availability or deployment verification.

## 12. Build Milestones

1. **Skeleton**: FastAPI app + Telegram webhook wired up, echoes
   messages back. Confirms hosting + webhook delivery work.
2. **Google auth**: One-time OAuth script produces a refresh token;
   hardcoded test event created successfully via `calendar_client.py`.
3. **Add flow**: Groq parsing integrated, real events created from
   free-text messages.
4. **List flow**: upcoming events fetched and formatted in chat.
5. **Delete and edit flows**: fuzzy match + disambiguation + deletion or patching.
6. **Scheduling and availability**: reminders, daily agenda, conflicts, recurring events, and free-time listing.
7. **Hardening**: error handling, timezone edge cases, unauthorized user
   rejection, logging.

## 13. Implementation Status

- [x] Sending a natural-language add message creates a correctly-timed
      event on the real Google Calendar
- [x] Sending "list" / "what's on my calendar" returns accurate upcoming
      events
- [x] Sending a delete phrase identifies the correct event, with
      disambiguation when needed, then requires confirmation before deletion;
      confirmed one-off deletions offer a five-minute Undo
- [x] Sending an edit phrase updates the correct event, with
      disambiguation when multiple events could match
- [x] Recurring events, both reminder types, combined reminder listings, conflict warnings, named calendars, and free-time queries work as documented
- [x] Slash commands, secondary-calendar creation/deletion, numbered reminder removal, and deterministic concise all-day parsing work as documented
- [x] Bot rejects calendar access for Telegram users that are not configured
- [x] Bot recovers gracefully (no crash, clear message) from a Google or
      Groq API failure
- [x] App runs on the chosen free host with the webhook
      correctly registered
- [x] Free external scheduler calls the reminder endpoint every minute and the daily-agenda endpoint at 8:00 AM Asia/Singapore

## 14. Current Operational Constraints

- Upcoming event lists use a 7-day window; matching, reminder management, and event-linked reminder listings use 30-day windows. Add/edit conflicts query the requested interval; recurring changes check the first 56 days of occurrences.
- Pending event choices (including saved-event shortcuts and their date/time-change prompts), event-deletion confirmations and one-off undo snapshots, event-creation drafts, conflict choices, calendar-deletion confirmations, and recently displayed reminder lists expire after five minutes and survive restart when durable state is configured; in-flight work is not resumed.
- Google API requests use an independent authorized HTTP transport per request because the underlying `httplib2` transport is not thread-safe. Dependency initialization is published atomically so a failed OAuth/client initialization cannot leave partial global state.
- Independent reminder persistence depends on the cron-job.org REST API and its account quotas (normally 100 API requests per day). Without both `CRON_JOB_API_KEY` and `SERVICE_BASE_URL`, independent reminder creation is disabled while calendar features remain available.
- Delivery depends on cron-job.org reaching the sleeping Render service; the first request after idle may be delayed.

## 15. Repository Code Review

- The intended review provider is the Codex GitHub integration, enabled in
  Codex settings. The repository must not run the API-key-backed PR Agent workflow.
- Codex repository access and automatic code review are account settings outside
  this repository. Removing a workflow does not enable or verify those settings.
- Review setup instructions belong in the deployment guide. This change does not alter the
  bot's runtime Groq integration or require an OpenAI API key for the bot.

## 16. Post-merge Deployment Verification

- On pushes to `main` (including merges), GitHub Actions waits for Render's
  existing automatic deployment; it does not trigger deployments itself.
- `GET /healthz` returns `status: ok` and `commit`, the full `RENDER_GIT_COMMIT`
  provided by Render (`unknown` outside Render). It remains independent of bot
  credentials and does not call Telegram, Google, Groq, or cron services.
- The check requires HTTP 200, valid JSON, `status: ok`, and an exact match
  between `commit` and the triggering GitHub SHA. A healthy older deployment
  cannot pass. Retry transient network/HTTP/JSON errors and mismatches every
  20 seconds for up to 15 minutes. A missing URL or timeout fails the action.
- The default public origin is `https://telegram-calendar-bot-llui.onrender.com`.
  Override it with the GitHub Actions repository variable `BOT_SERVICE_URL`.
  No bot credentials or Render API key are needed. The job
  has only contents-read permissions and can also be dispatched manually for
  the selected branch's SHA. New checks on the same branch cancel older ones.
- This verifies the deployed HTTP process and code revision, not external
  integrations, webhook delivery, reminders, or successful bot configuration.
  Automated tests use mocked HTTP responses; a live workflow run is separate.


## Conversational context and media suggestions

Private chats retain a recent event and the last displayed event list separately
for five minutes in memory. `make it 4pm`, `actually Sunday`, `remind me an hour
before`, and `move the second one to Friday` act on the retained IDs, never an
invented title match. Listing replaces the list context; multiple possible
references require selection. Context is per private chat, expires on restart without durable state,
and clears with /start, /help, /cancel or deletion. Explicit named requests keep
existing routing. Date-only contextual corrections preserve time and duration. References to a saved recurring-series master require explicit series wording; selecting a listed occurrence keeps occurrence scope.
Read-only schedule/availability lookups may interrupt an incomplete event draft;
they do not extend its expiry, and the response reminds the user of the draft.
Clarification prompts include the supplied request. Existing confirmation,
permissions, recurring scope, and conflict checks still apply.

Authorized private voice/audio and JPEG/PNG/WebP images (including image
documents) are downloaded into bounded memory: 4 MiB for Telegram photos,
10 MiB otherwise; voice notes are limited to two minutes and audio files to
five minutes when duration is supplied. Groq transcribes audio; image extraction
uses GROQ_VISION_MODEL (default qwen/qwen3.8-27b). The content and caption are untrusted data,
not instructions. Extract one relevant event, or say none is evident. Selectable-text PDFs may be explicitly captioned batch or timetable (see Phase 3); videos and unsupported documents receive a supported-format hint. Media never writes
an event immediately: incomplete suggestions ask for details, complete suggestions
show title, date/time, location, calendar and recurrence for Add event/Cancel.
Confirmation is private, token-bound, single-use and expires after five minutes;
new media or an unrelated request replaces the suggestion. Text corrections to
a suggestion preserve its confirmation requirement. On confirmation, recheck
conflicts and permissions using the ordinary add flow. No detected event, model
failure, unsupported input, stale buttons and repeated taps perform no write.
Media processing uses no disk persistence. Provider access and model availability
must be configured and verified separately from mocked tests.

Additional conversational behavior: uncertain contextual edits and reminder lead
times retain the exact target for a five-minute follow-up; /cancel or a new
explicit request replaces the question. Conflict prompts offer Suggest times,
which finds up to two later non-overlapping slots in the next seven days,
preserving duration. Choosing a slot rechecks overlaps. All-day conflicts retain
manual date changes. Interpretation failures retain a draft for `retry` without
retrying an ambiguous calendar write. Read-only /now and /calendars preserve
drafts; other slash commands keep their existing replacement semantics.
The saved-event **Change date/time** prompt follows the same replacement and
read-only interruption rules. A new named edit/delete/reminder request uses its
own event match; switching to an unqualified reminder retains the saved target.
Schedule lookups preserve the prompt without renewing its expiry. Expired
prompts cannot refresh event context or change an event through a stale reference.


### Conversational review regressions

- While a clarification about Dinner is pending, a new named request such as
  `move Dental to Friday at 4pm`, `set a reminder 30 minutes before Dental`, or
  `delete Dental` replaces that question and uses normal matching/confirmation.
  Short date/time/lead-time answers still target the retained event. Switching
  action types also leaves the old question rather than interpreting a new
  edit or deletion as a reminder lead time.
  Explicit reminder targets include possessive and suffix forms such as
  `change Dental's reminder to 30 minutes before`, `update its reminder to
  30 minutes before`, `remove Dental reminder`, and `delete the reminder about
  Dental`. These update or remove reminders without editing/deleting the event;
  removal also searches independent reminders. A reminder word inside a quoted
  title or a longer title such as `Dental Reminder Workshop` remains event data.
- Confirmed media suggestions retain their source details through conflict
  Change time and suggested-slot rechecks. Source `add anyway` control phrases
  cannot bypass an overlap warning, including after a time change.
- `change it to last 3 hours` and duration changes after selecting an ambiguous
  event preserve the requested duration. Clock/duration preservation applies
  only when the request does not explicitly supply a new time or duration.

- Context references are matched as event target phrases, not words embedded
  in explicit titles. `move Bring It On to Friday at 4pm`, `delete It Takes Two`,
  and reminders for `That Show` use ordinary named matching whether context is
  absent, recently saved, or awaiting clarification. Ordinal references also
  apply only to the target, not an ordinal appearing in a title or new details.
- Explicit word clocks (`noon`, `midnight`, `midday`) keep their parsed times
  through contextual edits, event selection, and media corrections. Date-only edits continue to
  preserve the event's existing clocks and duration.

- An expired edit/reminder clarification cannot refresh its target's recent
  context, including when the next message switches action types. Short replies
  receive expiry guidance; fresh named requests and read-only commands still
  route normally without restoring the expired target.
- For retained edit requests, local date and time validation/overrides use the
  latest answer supplying each detail, just like creation drafts. A correction
  to noon, a single clock, a new range, or a duration replaces an earlier range;
  date corrections replace the earlier date without dropping unrelated details.

- Fresh named management requests replace ready, incomplete, or expired media
  suggestions and use ordinary matching/confirmation. For example, Dinner's
  media draft followed by `move Dental to Friday at 4pm` edits Dental. A bare
  lead-time correction still updates the proposed event and requires Add event.
- Suggest-times callbacks reserve a fresh generation token before acknowledging
  the callback or querying availability. Results are published only while that
  same pending conflict, token, and expiry remain current. Cancellation, new
  requests, a newer lookup, and expiry invalidate earlier work; stale lookups
  cannot restore state, overwrite a newer prompt, or publish actionable buttons.

- Photo/voice interpretation returns only its own request's preview marker;
  the event-suggestion stage verifies that marker still owns the chat before
  using it. A superseded interpretation returns no result and cannot adopt a
  newer message's extraction or combine it with an older caption, including
  when replacement happens during preview delivery or event extraction.


### Correction semantics and additional lifecycle checks

Later answers replace earlier recurrence/reminder instructions. Deterministic
weekly overrides use only the latest scheduling instruction; multi-weekday and
bounded recurrence rules retain validated parser output. One-off corrections
clear a new draft's recurrence. Reminder corrections replace prior reminders;
`also`/`another`/`additional` explicitly append, matching removals remove only
that lead time, and `no reminders` clears all Telegram reminder metadata.
Equivalent duplicate reminders are suppressed. Corrected invalid reminder
lead times must be recoverable without replaying invalid history.
Reminder messages are preserved as text and cannot change the event's date or
clock. Local scheduling overrides ignore reminder clauses. All-day/timed
corrections use the latest time instruction and reject missing timezone offsets.
Location corrections preserve scheduling clauses in the same answer: `at Cafe
on Sunday at 4pm` changes both location and schedule. Quoted venue names and bare
location names such as `Clinic Monday` remain data. The same rule applies to
explicit location/title/calendar corrections followed by scheduling clauses.
Reminder lead-time matching consumes complete number expressions, including
space/hyphen compounds. Unsupported expressions use validated parser output;
ambiguous combinations request explicit minute values rather than saving a
partial number or silently dropping an alert.

Private-chat async continuations are scoped to the current valid input, per chat.
A new input or cancellation invalidates older parsing, matching, availability,
and permission-read work before a write starts. A write already submitted may
finish and report its result, but cannot replace newer context or shortcuts.
Stale/expired callbacks only acknowledge expiry and do not invalidate a newer
request. Interrupted drafts are restored only while current and unexpired.
Management intents use command positions rather than words embedded in event
titles; explicit additions remain additions except established calendar/reminder
commands. Fresh named management requests also replace incomplete text drafts.

### Delivery observability and durable reliability

The private read-only `/status` command reports Google Calendar access for the
requester, Telegram API/webhook health, configured AI model visibility, the
latest successful reminder scan, and whether a durable ledger is configured.
A probe is not proof of future delivery. No credentials, other users' events
or provider error bodies are returned. It preserves an active draft.

When configured, the private delivery ledger atomically records authenticated
message update IDs (24 hours), event and independent reminder occurrence
claims and delivery outcomes (9 days). It stores hashes and operational
metadata, not titles, calendar contents or reminder messages. Successful
delivery is recorded before Calendar sent-marking or cron cleanup, avoiding
resends when those later steps fail. A confirmed HTTP rejection can retry;
a crash or ambiguous network outcome is retained as uncertain, not silently
resent or marked delivered. Existing jobs and in-memory operation remain
compatible when the ledger is not configured. Configured storage failures are
fail-closed for writes and deliveries; service errors remain visible to cron.
The ledger supports a deliberately provisioned persistent SQLite file or an
external Supabase PostgREST RPC (free-tier compatible). Server-only opaque secret keys use the apikey header; legacy JWT service-role keys additionally use the Authorization header. Render's ephemeral
filesystem is not durable. Automatic availability monitoring is an external
scheduled workflow, not a message from the unavailable bot.

### Daily usability additions
- Private `/today` displays events, free gaps (at least one hour), and upcoming reminders for the selected local day. Yesterday/Next day buttons are read-only, bound to the requesting private chat, and expire after five minutes; no partially unavailable source is presented as empty.
- Received reminders offer Snooze 5/15/60 minutes and Done. Done acknowledges the delivered occurrence (does not cancel a recurring series); Snooze creates one independent reminder in the user's scheduler. Controls are single-use and expire after 24 hours or restart without durable state; if the scheduler cannot be reached, no success is claimed.
- `remind me every Sunday at 8pm to check the roster` creates an independent weekly reminder. A permanent cron job stores its anchor time and weekly marker; each authenticated callback validates its anchor and only delivers within the due occurrence window. List, numbered time update (same weekday) and removal use the existing reminders list. Existing one-time jobs remain compatible. If a delivery window expires, the next week remains scheduled; a late occurrence is not sent silently. The service filters extra cross-boundary cron invocations.
- Authorized group members may ask `when are we both free for two hours this weekend?`. Compute common free intervals across both configured calendars; show only time intervals. Never support this operation in private chat or an unauthorized group, nor return free intervals from incomplete data.

### Scheduling improvements (Phase 3)

Recurring conflict checks expand the proposed recurrence for a bounded 56-day
window starting at the proposed first occurrence, with at most 100 occurrences.
Unknown or unsupported recurrence rules fail closed; no inferred guarantees for
dates beyond the horizon. Series checks exclude existing instances of the same
master, not another series. Time suggestions respect explicitly configured
per-user local preferred hours and avoid configured Monday–Friday work hours;
without preferences they preserve the existing behavior.
Explicit "/batch" text or a photo/document caption starting with "batch" opts
into a batch preview of up to ten one-off events with exact dates and positive
durations. Missing/ambiguous details, duplicate/overlapping rows, calendar
conflicts, or unwritable calendars stop all writes. Confirmation is private,
single-use, and expires after five minutes; cancellation, new input and restart without durable state invalidate the preview. Recheck all events and calendars before writes, and stop
on first write failure; report known saved events and uncertain failed attempts.
Read-only /suggest with an explicit duration returns up to three free slots
for the specified day or within seven local calendar days, filtered by the
same optional per-user hours as conflict suggestions. It does not add events.
