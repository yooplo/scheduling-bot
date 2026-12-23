# User guide

[Back to README](../README.md) · [Deployment and operations](deployment.md)

## Start here

| Command | What it opens |
|---|---|
| `/menu` | Main dashboard with Today, Week, Add event, Reminders, Tasks, Settings, Manage events and Help |
| `/today` / `/week` | Day details, navigation / seven-day plan with deadlines and suggested free windows |
| `/help` | Eight interactive topics, with short examples and Back buttons |
| `/settings` | Your calendar, reminder and availability preferences |
| `/tasks` / `/reminders` | Manage tasks and scheduled reminders |
| `/status` / `/reminder_status` | Service checks and delivery history |

- [Events and conversation](#conversational-follow-ups-and-media)
- [Command examples](#what-the-bot-can-do)
- [Personal preferences and task planning](#personal-preferences-and-task-planning)
- [Import a timetable or PDF](#import-a-timetable-or-pdf)
- [Event selection and Undo](#event-selection)
- [Limitations](#current-limitations)

Include a location naturally when creating an event, for example: `Dinner at La Pasta Saturday 7–9pm`. Locations are shown in upcoming lists when provided.

Send a photo or voice note in private chat for a formatted AI preview and a
relevant event suggestion. Review the event details and tap **Add event**;
`use media` also confirms a complete suggestion. Missing details are clarified
before confirmation. See Conversational follow-ups and media below for formats,
limits and examples. Media never directly executes edit or delete commands.

Weekday names and abbreviations (`Mon` through `Sun`) work with AM/PM or 24-hour ranges: `Add Drills at TSA@JK on Mon 8-10pm` and `Add Drills at TSA@JK on Mon 20:00–22:00` both use the next matching Monday (including today), 8–10 PM. Saying `next Monday` on Monday means one week later. For overnight ranges, make both endpoints explicit, such as `11pm-1am` or `23:00-01:00`.

If a weekday and date disagree, the bot asks which date to use before adding the event. For example, `Mon 10 October 2026 8-10pm` asks for clarification because that date is Saturday; reply `Mon` or `12 October 2026` to correct it. The draft retains the other details for five minutes; `/cancel` discards it. Numeric dates use day/month order (`12/10/2026`), while ISO dates (`2026-10-12`) also work. An ambiguous range such as `11-1am` asks you to specify both AM/PM markers.

## Natural conversation

You do not need precise command grammar. Common questions and greetings go
directly to the right feature without asking for an event date:

- “hello” → friendly greeting
- “whats my plans for tomorrow” → tomorrow's events
- “do I have anything on Friday?” → Friday's calendar
- “am I free at 4pm tomorrow?” → availability at that time
- “when is my dentist?” → named event lookup
- “show me my tasks” → tasks

Unfamiliar phrasing uses an AI intent classifier to distinguish questions, chat
and intended changes. If the AI proposes a new calendar/reminder action from
ambiguous wording, review its interpretation and choose **Yes, continue** or
**No**. This is separate from existing conflict/deletion confirmations; the
bot never treats unsupported questions as appointments. Familiar event phrases
like “Dentist tomorrow 2–3pm” continue to work normally. If AI is unavailable,
common read-only requests still work.

## Conversational follow-ups and media

For five minutes after adding or updating an event, say `make it 4pm`,
`actually Sunday`, or `remind me an hour before`. Date-only corrections keep
its time and duration. After listing your schedule, say `move the second one
to Friday` or `delete the first event`; deletions still require confirmation.
If `it` could refer to several listed events, the bot asks you to choose.
`/cancel`, `/help`, `/start` and expiry clear recent conversation context. A configured durable backend preserves completed drafts and choices through a restart until their original expiry.

While completing a draft, you can ask `what are my plans Friday?`, check
availability, or use `/now` and `/calendars`, then return to the missing details.
The lookup does not extend the draft's five-minute expiry. Uncertain edits keep
the selected event for your next answer. Interpretation failures retain the
creation draft so you can reply `retry`; calendar write failures still require
checking your calendar before trying again.

On a timed-event conflict, tap **Suggest times** for up to two later free slots
within seven days. Suggestions preserve duration and check availability again
when selected. Optional per-user hours restrict suggestions; recurring series are checked for a bounded 56-day horizon, not indefinitely.

Send a Telegram voice note, audio file, or JPEG/PNG/WebP image of an invitation
or appointment. The bot extracts one relevant event, asks for missing details,
and shows **Add event / Cancel** before writing anything. You can correct the
suggestion, for example `actually Sunday` or `at Clinic A`, before confirming.
Captions are included. Suggestions and buttons expire after five minutes;
new media or an unrelated request replaces them. No relevant event means no
calendar write. Selectable-text PDFs are supported for explicit batch or timetable import; videos and other documents are unsupported.
Telegram photos must be at most 4 MiB; voice notes at most 10 MiB and two
minutes. Audio files and image documents must be at most 10 MiB; audio files
with a supplied duration must be at most five minutes. Media is sent to Groq for interpretation and is not saved to disk.

Voice/audio uses `GROQ_TRANSCRIPTION_MODEL` (default `whisper-large-v3-turbo`).
Images use `GROQ_VISION_MODEL` (default `qwen/qwen3.8-27b`, with instruct mode
for the default model). Both models use the existing Groq key; verify model
availability in your account before deployment.
Model availability and end-to-end Telegram/Groq behavior need deployment checks.

While reviewing a proposed event, corrections replace earlier instructions:
`actually every Tuesday` changes the weekly rule, and `actually remind me 15 minutes before` replaces prior Telegram
reminders. Say `also remind me 15 minutes before` or `add another reminder ...`
to keep earlier alerts. `no reminders` clears them; `just once` makes a proposed
series a one-off event. Dates and times inside custom reminder messages do not
reschedule the event. For a title that starts with a reserved command form,
quote it, for example `add 'Reminder Rehearsal' Friday 7–9pm`.

Cancellation and replacement discard older parsing and availability work before
it starts a write. An operation already submitted to Calendar may still finish;
its completion cannot replace a newer draft, list, or action buttons. Stale
buttons do not cancel newer media interpretation. These controls apply per chat
in the running process; deployment and live integrations still need verification.

## What the bot can do

All requests use `USER_TIMEZONE` (normally `Asia/Singapore`).

| Task | Example message |
|---|---|
| Add an event | `Dentist tomorrow 2–3pm` |
| Add a native all-day event | `SPD offer email all day on 19 Aug` or `add Friday whole day with Ames` |
| Add a location | `Dinner at La Pasta Saturday 7–9pm` |
| Add custom or multiple event reminders | `Dentist tomorrow 2pm, remind me 1 hour before to bring ID and 15 minutes before` |
| Add an independent reminder | `remind me to pay the bill tomorrow at 9am`, `remind me in an hour to call Amelia`, or `set a reminder in 15 minutes to shower` |
| Add a recurring event | `Gym every Monday at 8pm` |
| Start the bot | `/start` — receives a personalised welcome and examples |
| List reminders | `/reminders` |
| Discover features and examples | `/help` — Events, Reminders, Availability, and Calendars buttons |
| Check reminder delivery status | `/reminder_status` or `reminder status` |
| List calendars | `/calendars` |
| Show current local time | `/now` |
| Daily dashboard | `/today` |
| Service status | `/status` |
| Suggest available time | `/suggest 90 minutes tomorrow` |
| Recurring independent reminder | `remind me every Sunday at 8pm to check the roster` |
| Common free slots in the authorized group | `when are we both free for two hours this weekend?` |
| Review multiple future one-off events | `/batch` followed by dated event details, or photo caption `batch` |
| List the next 7 days | `list`, `upcoming`, or `schedule` |
| List a specific day | `what are my plans on 19 Aug?` |
| List the next named weekday | `what are my plans on Monday?` |
| Show calendar types/colours | `calendar types` or `show my calendars` (closest colour-square emoji) |
| Create a calendar | `create calendar School`, `add a calendar named School`, or `add School calendar` |
| Delete a calendar | `delete calendar School` or `remove School calendar`, then `confirm delete calendar` |
| Add to a specific calendar | `Team meeting tomorrow 2pm in Work calendar` |
| List today/tomorrow | `plans tmr`, `what are my plans tomorrow?`, or `show my schedule today` |
| Find availability | `when am I free Friday for 30 minutes?` or `find free time this week` |
| Edit an event | `move IPPT to 4pm` or `update carousel JOOLA to be at Amelia's house` |
| Edit a whole recurring series | `change the weekly gym series to Tuesdays at 7pm` or `update all gym sessions to be at Studio A` |
| Delete one event | `remove dentist tomorrow` |
| Delete a recurring series | `remove the weekly Monday gym sessions` |
| Set/change an event reminder | `set a reminder one day before IPPT`, `remind me 15 minutes before Dental`, or `change the reminder for supper to 8:50pm` |
| Add another reminder | `add another reminder for IPPT 15 minutes before to leave now` |
| Remove a reminder | `disable reminder for IPPT`, or list reminders and reply `remove 2` |
| List all reminder types | `reminders` or `show me all upcoming reminders` (shows independent and event-linked reminders together) |

The bot retains events that overlap an upcoming event and offers **Add anyway**, **Change time**, and **Cancel** buttons for five minutes. **Add anyway** creates the saved event without retyping; **Change time** asks for a new date/time, keeps the duration unless you change it, and checks conflicts again. You can also type `add anyway`, `change time`, or `cancel` while the warning is active. Other messages dismiss the warning and are handled normally. Old or already-used buttons cannot submit a newer draft. The full form `add anyway meeting tomorrow 2–3pm` still works; its control words are removed before title parsing.

When adding an event in private chat, the bot remembers incomplete requests and asks for the missing date, time, or duration. For example, `Dentist tomorrow` → `What time?` → `2pm` → `How long?` → `1 hour` creates a 2–3pm appointment. You can answer with several details at once or say `all day` to skip time and duration. Timed events no longer default to one hour. Reply within five minutes of each question; `cancel` or `/cancel` discards the draft. A new explicit `add`/`create`/`put` request or slash command starts fresh, except read-only `/now` and `/calendars`, which preserve the draft. With durable storage, completed drafts survive restarts within their original expiry. In-flight requests are not resumed.

New-event conflict checks cover the event's requested interval across accessible calendars, even months ahead, including Busy all-day and overnight events. Events marked Free in Google Calendar do not block availability or conflict checks, but remain visible and may have reminders. A calendar read failure prevents creation. Ordinary recurring additions and time edits check the first 56 days of occurrences, not indefinitely; finite timetable imports check every proposed occurrence.

After adding an event, the success reply names the actual calendar and offers **Change date/time**, **Change calendar** and **Delete this event** for five minutes. Change date/time asks for a new date/time, then edits that saved event without creating another or searching by title; `4pm` keeps its duration, while `Tue 20:00-22:00` changes its day and range. The same button accepts a date such as `Tue`, `Tues` or `13 October 2030`; a date-only reply keeps the event's time, duration, overnight span and all-day status. You can include a new time range to change both. Overlaps offer Apply anyway/Cancel. Delete this event asks for confirmation; after a successful one-off deletion, tap **Undo** within five minutes to restore it. Recurring additions instead offer **Change series date/time**, **Change series calendar** and **Delete series**, which affect the whole series; series deletion also requires confirmation and cannot be undone by the bot.

Change calendar shows your other writable calendars and Cancel. Choose within five minutes to move the saved event (or whole series), keeping its dates, details and reminders. The moved reply names the destination and offers fresh shortcuts. Permissions are checked again before moving; if a move or reminder restoration fails, inspect your calendars before retrying.

Send corrections as new messages: editing a previously sent Telegram message does not update an event or pending choice.

Successful Updated replies also renew these three buttons for five minutes, including after Apply anyway. They use the latest event details; recurring-series updates keep the series labels. For an individual recurring occurrence, Change calendar asks for an explicit series request rather than moving the whole series.

Only the latest successful addition, update or calendar move's buttons remain active. A new message dismisses unused buttons. After tapping Change date/time, reply within five minutes; `/cancel` keeps the event unchanged, and a new slash command or explicit add/create/put request replaces the prompt. Completed buttons and prompts survive restart with configured durable storage until their original expiry. Invalid answers or failed operations consume the shortcut; inspect your calendar and send a fresh full edit/delete request. Calendar and attached reminder metadata are preserved by these edits.

Free-time checks read across all your visible calendars, including events that carry over from another day. Ask `when am I free today?` or `when am I free Friday for 30 minutes?`. Without a date, the bot checks the next seven calendar days including today. Results show up to eight gaps within local days, from midnight to midnight. The default minimum gap is one hour; add `for 30 minutes` or `for 2 hours` to change it.

New events go to the default calendar chosen in /settings (or deployment default) unless a writable named calendar is explicitly specified.

Messages that explicitly say `all day` or `whole day` create native Google Calendar all-day events using date-only boundaries, rather than timed events from 12:00 AM to 11:59 PM. Concise forms such as `add Friday whole day with Ames` are parsed deterministically. Multi-day all-day events use Google's exclusive end-date convention.

Calendar deletion requires confirmation within five minutes. The bot refuses to delete the primary Google Calendar or a shared calendar the user does not own.

Reminder wording determines whether a notification is independent or event-linked. A new independent reminder dismisses an unfinished event-creation or Change date/time prompt; it never needs an event duration:

- `remind me tmr at around 12pm to collect shopee parcel at j9` schedules an independent reminder for tomorrow at noon in the home timezone. `set a reminder tmr at 12pm to ...` works too. Past reminder times are rejected; send a future date and time.

- `remind me to Bring Darren’s Paddle on Friday 8pm` schedules Friday at 8 PM in the home timezone. `remind me on Friday at 8pm to Bring Darren’s Paddle` also works.
- `remind me on Tuesday 7pm that i have an interview on Wednesday at 3pm` schedules Tuesday at 7 PM; Wednesday at 3 PM stays in the notification text. Simple schedule-first weekday forms use local parsing too, including `Tuesday7pm`.
- Simple message-first weekday requests such as `remind me to reply PF1101A Tutorial session 5 discussion thread on Wednesday 10am` are parsed locally without Groq, preserving the course code and message.
- A due time or delay creates an independent reminder: `tonight at 11.50pm`, `tomorrow at 9am`, or `in 15 minutes`.
- A lead time before a named event links the reminder to that event: `15 minutes before Dental` or `one day before IPPT`.
- `reminders` lists both types chronologically. Independent reminders are labelled `🔔 Independent reminder`; attached reminders are labelled `🔗 Event reminder` and show the calendar event.
- The displayed reminder list remains selectable for five minutes. `remove 2`, `delete 2`, or `cancel 2` removes that reminder rather than a calendar event; removing one attached reminder preserves the others on the same event.
- After `reminders`, use `update 1 to 11.30am` to change an independent reminder's time on its existing date. Its message is preserved. Only future times are accepted; numbered time edits of event-linked reminders are not supported. A successful edit consumes the list; list again before another edit or after a failure or expiry (or restart without durable storage). `cancel` dismisses the list, as does an unrelated message.
- If a reminder is currently being delivered or updated, retry the edit shortly. Successful rescheduling clears its previous delivery status. Callbacks verify the current cron job before sending or deleting it, so callbacks for an old time cannot act on a rescheduled reminder, including after restart. This adds a cron API read per eligible callback; an API outage blocks that attempt. Coordination remains local to one running process.
- In `set a reminder at 11.55pm to book a court for 7 September`, the unqualified clock time controls delivery and `7 September` remains message text. Put an explicit date before `to`—for example `at 11.55pm on 7 September to ...`—to schedule delivery on that date.

## Current limitations

- One or two preconfigured Telegram/Google accounts only. Each account can access and manage multiple calendars; adding users or changing linked accounts dynamically requires a database and web OAuth flow.
- No attendee/invitation management or arbitrary user sign-up. Undo is limited to eligible one-off deletion/edit and numbered future reminder removal; no Undo for series, recurring occurrences, calendar moves/deletions, named clear-all reminder commands or legacy standalone Google reminders.
- Only common weekly recurrence wording is supported; arbitrary recurrence schedules are not exposed as a dedicated command flow.
- Scheduler-based reminders and daily agenda require the cron-job.org setup below; confirm successful `204` job runs before relying on them.

## Help

Use `/menu` in private chat for the dashboard; `/help` has eight short, interactive categories: Events, Manage events, Reminders, Availability, Calendars, Settings, Planning & tasks and Import. Each category has a Back button. In the configured group, `/help`
shows only schedule help and person-selection buttons. Sending `/help` clears
your pending conversation choices; browsing categories does not. The welcome
message also points to `/help`. Events help includes a weekday with a compact
time range (`Monday 8-10pm`), abbreviations and 24-hour ranges, and explains how
weekdays and `next Monday` resolve and when date clarification is needed.

## Event selection

Edits accept the same weekday abbreviations and ranges: `move Drills to Tue 20:00-22:00`. A range without a new date keeps the selected event's date. If an edit's weekday/date disagree or its range is invalid, the bot asks you to resend the edit with the intended date and time.

Edits that change an event's time are checked for overlaps at the proposed
date, including dates beyond the next 30 days. A conflict offers **Apply anyway**
and **Cancel**; the original event stays unchanged until you decide. The check
excludes the event being edited. For recurring-series edits, it checks the
proposed occurrences over the first 56 days, not every future occurrence.

When an edit, deletion, or reminder request matches multiple events, tap the
intended event's button, labelled with its title, date/time, and calendar.
For example, `move Dentist to 4pm` may show two appointments; selecting one
applies that change to it. Cancel dismisses the request. Choices expire after
five minutes, and stale or repeated taps cannot execute the pending action.
Plain numbers and ordinal replies such as `2` or `second` still work.

Every event deletion asks for a second confirmation, including exact-title
matches, fuzzy matches, and selections. Tap **Confirm deletion** or reply
`confirm delete`; `cancel` also cancels it. After confirming a one-off event
deletion, use the **Undo** button within five minutes to restore its available
Google Calendar details and reminders. Recurring occurrences and whole-series
deletions require confirmation but cannot be undone by the bot. Calendar
deletion and reminder removal are unchanged. Confirmation and Undo choices
expire when replaced by a new message or their original expiry; configured storage preserves completed choices across restarts.

### Daily dashboard and reminder convenience

- `/today` shows the selected day's events, free periods of at least one hour and upcoming reminders. Tap Previous day or Next day for a new read-only view (buttons expire after five minutes). Unavailable services are identified; historical reminders are not a complete delivery archive.
- Delivered reminders include Snooze 5/15/60 min and Done. Snooze schedules a **new independent reminder**, leaving any original event or weekly series unchanged. Done only acknowledges the delivered occurrence. Actions are private, single-use, and expire after 24 hours; configured storage preserves them across restarts.
- `remind me every Sunday at 8pm to check the roster` creates a weekly independent reminder without a calendar event. The permanent cron-job.org schedule includes a five-minute recovery window each week. `reminders` shows the next weekly occurrence; `update 1 to 9pm` changes its weekly time on the same weekday, and `remove 1` cancels the weekly job. With durable delivery tracking, a missed weekly occurrence may be caught up within the bounded late recovery window if the job remains enabled and readable. Provider auto-disable and restart-safe delivery protection still depend on scheduler status and the configured reliability backend.
- In the authorized private group, `when are we both free for two hours this weekend?` intersects both configured calendars and returns only shared free intervals. Missing calendar data prevents results; private chats cannot use this operation.

## Smart scheduling

Configure optional local-hour ranges per user on Render:
`TELEGRAM_USER_1_PREFERRED_HOURS=18:00-22:00` and
`TELEGRAM_USER_1_WORK_HOURS=09:00-18:00` (same keys for user 2).
Work hours are Monday–Friday; these are examples, not defaults. Each suggested
slot stays within preferred hours and outside working hours when configured.
Unconfigured users keep the existing suggestions. Selecting a suggestion rechecks
calendar conflicts. Recurring changes check up to 56 days from the proposed new
first occurrence, at most 100 occurrences, and reject unsupported rules rather
than report false confidence. Complex series with multiple recurrence entries
(e.g. exclusion dates) should be edited directly in Calendar.

Send `/batch Dentist 12 Jan 2027 2pm-3pm; Drills 13 Jan 2027 6pm-7pm`
or caption a timetable screenshot `batch`. The dates must be explicit; recurring
or undated weekly timetables are not inferred. Review the proposed events and
tap **Add batch** to confirm all, or **Cancel**. Up to ten future, non-overlapping
one-off events are supported. No changes occur before confirmation (five minutes).
All target calendars and conflicts are checked before the first write. If a
write fails, the bot stops and reports confirmed writes; inspect Calendar before
retrying an uncertain write. Batch creation is not a transaction and cannot undo
already saved events. Explicit reminders in one-off batches are not supported; your default reminder preference may apply. Recurring timetables use /timetable below.

Use `/suggest 90 minutes tomorrow` or `suggest a time for 2 hours on Friday`
for up to three free slots without creating an event. Give a duration explicitly;
without a day this examines today and the next six days.

## Personal preferences and task planning

### Settings

| Example | Effect |
|---|---|
| `/settings work 09:00-18:00` | Exclude weekday work hours from smart time suggestions |
| `/settings preferred 18:00-22:00` | Keep smart suggestions within these daily hours |
| `/settings calendar School` | Set a writable default calendar for future events |
| `/settings reminder 15` | Default event alert 15 minutes before new events |
| `/settings work off` | Remove the work-hours restriction |
| `/settings preferred reset` | Restore deployment preference |
| `/settings calendar reset` | Restore deployment default calendar |
| `/settings reminder off` | Turn default reminder off |

Explicit event requests override preferences (including “no reminders”). Defaults do not
change existing events. Hours are local to the configured home timezone, and
restrict **smart suggestions**, not plain free-time lists.

### Tasks and weekly planning

```text
/task add Revise lecture | 2027-01-15 | high | 90
/tasks
/task suggest <id>
/task done <id>
/task remove <id>
/task confirm remove <id>
```

A task needs a title, an ISO deadline (or `-` for none), a priority
(high/normal/low), and estimated minutes (5–480). The bot offers up to three
free-time suggestions within seven days and before the deadline; it does not
create a calendar event. Copy the ID from /tasks to manage it. At most 50 tasks,
including completed tasks; remove old tasks to create room.

- `/week` — today through six days ahead, calendar items, unfinished task deadlines and up to three one-hour free windows.
- `/weekly on` — opt into a Monday 08:00–12:00 local-time digest, attempted once per week. `/weekly off` stops it.
- `/alerts on` — establish a baseline, then check for newly detected Busy overlaps in the next seven days approximately every 15 minutes. `/alerts off` stops it.

Both notifications are off by default, private, and dependent on the existing
scheduled reminder job, valid calendar access and service availability. Neither
changes your calendar automatically.

## Import a timetable or PDF

**Weekly timetable:**
```text
/timetable Class | 2027-01-04 17:00-18:00 | 2027-03-01 | School
```

The first date/time and inclusive last date must be explicit. Separate rows with semicolons;
the calendar field is optional. The bot proposes weekly series, each with at most 26
occurrences, up to ten rows total. No overnight weekly import or inferred holidays/term
breaks. It checks every proposed occurrence before writing.

**From a file:**
- Caption a timetable screenshot or selectable-text PDF
  `timetable 2027-01-04 to 2027-03-01` (replace with the actual bounds).
- Caption a photo or selectable-text PDF `batch` for dated one-off events.
- PDF limits: 5 MiB, 10 pages, 8,000 extracted characters. Image-only/scanned, encrypted, or oversized PDFs are rejected.

Review titles, first/last dates, occurrence counts, times, calendars and reminders.
Tap **Add batch** within five minutes to confirm, or Cancel. A conflict prevents
the initial write. Batch writes are not transactional; after a failure the bot
reports confirmed saved rows and asks you to check Calendar before retrying.

## Direct controls and safe Undo

Use `list` or a specific date to see numbered events, then tap **Edit** or **Delete**
for that event (up to 90 listed rows). The bot rechecks the current event and its
writable calendar; a changed event requires a fresh listing. Confirm deletions
separately. Ordinary confirmed one-off edits can show a five-minute Undo if the
calendar provider supplies a revision; Undo rechecks revision and the original
interval. Numbered future independent/weekly and linked reminder removals can
show Undo too, if restoration is safe and not a duplicate.

With configured durable storage, completed pending drafts and action buttons survive
restarts until their original expiry (generally five minutes, up to 24 hours for
Snooze/Done). In-flight operations are not resumed. Without a backend, state is
temporary. See [deployment and operations](deployment.md) for storage details.
