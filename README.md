# Telegram → Google Calendar bot

A private, webhook-based FastAPI service that combines deterministic command routing with Groq-backed natural-language parsing to manage Google Calendar events, calendars, Telegram reminders, recurring schedules, and availability. It supports one or two preconfigured Telegram users; each is isolated to their own Google account and accessible calendars.

Include a location naturally when creating an event, for example: `Dinner at La Pasta Saturday 7–9pm`. Locations are shown in upcoming lists when provided.

Send a photo or voice note in private chat for a formatted AI preview and a
relevant event suggestion. Review the event details and tap **Add event**;
`use media` also confirms a complete suggestion. Missing details are clarified
before confirmation. See Conversational follow-ups and media below for formats,
limits and examples. Media never directly executes edit or delete commands.

Weekday names and abbreviations (`Mon` through `Sun`) work with AM/PM or 24-hour ranges: `Add Drills at TSA@JK on Mon 8-10pm` and `Add Drills at TSA@JK on Mon 20:00–22:00` both use the next matching Monday (including today), 8–10 PM. Saying `next Monday` on Monday means one week later. For overnight ranges, make both endpoints explicit, such as `11pm-1am` or `23:00-01:00`.

If a weekday and date disagree, the bot asks which date to use before adding the event. For example, `Mon 10 October 2026 8-10pm` asks for clarification because that date is Saturday; reply `Mon` or `12 October 2026` to correct it. The draft retains the other details for five minutes; `/cancel` discards it. Numeric dates use day/month order (`12/10/2026`), while ISO dates (`2026-10-12`) also work. An ambiguous range such as `11-1am` asks you to specify both AM/PM markers.

## Conversational follow-ups and media

For five minutes after adding or updating an event, say `make it 4pm`,
`actually Sunday`, or `remind me an hour before`. Date-only corrections keep
its time and duration. After listing your schedule, say `move the second one
to Friday` or `delete the first event`; deletions still require confirmation.
If `it` could refer to several listed events, the bot asks you to choose.
`/cancel`, `/help`, `/start`, expiry and restart clear recent conversation context.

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
calendar write. PDFs, videos and other documents are currently unsupported.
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

When adding an event in private chat, the bot remembers incomplete requests and asks for the missing date, time, or duration. For example, `Dentist tomorrow` → `What time?` → `2pm` → `How long?` → `1 hour` creates a 2–3pm appointment. You can answer with several details at once or say `all day` to skip time and duration. Timed events no longer default to one hour. Reply within five minutes of each question; `cancel` or `/cancel` discards the draft. A new explicit `add`/`create`/`put` request or slash command starts fresh, except read-only `/now` and `/calendars`, which preserve the draft. Drafts are lost when the bot restarts.

New-event conflict checks cover the event's requested interval across accessible calendars, even months ahead, including all-day and overnight events. A calendar read failure prevents creation. Recurring additions and time edits check the first 56 days of occurrences, not indefinitely.

After adding an event, the success reply names the actual calendar and offers **Change date/time**, **Change calendar** and **Delete this event** for five minutes. Change date/time asks for a new date/time, then edits that saved event without creating another or searching by title; `4pm` keeps its duration, while `Tue 20:00-22:00` changes its day and range. The same button accepts a date such as `Tue`, `Tues` or `13 October 2030`; a date-only reply keeps the event's time, duration, overnight span and all-day status. You can include a new time range to change both. Overlaps offer Apply anyway/Cancel. Delete this event asks for confirmation; after a successful one-off deletion, tap **Undo** within five minutes to restore it. Recurring additions instead offer **Change series date/time**, **Change series calendar** and **Delete series**, which affect the whole series; series deletion also requires confirmation and cannot be undone by the bot.

Change calendar shows your other writable calendars and Cancel. Choose within five minutes to move the saved event (or whole series), keeping its dates, details and reminders. The moved reply names the destination and offers fresh shortcuts. Permissions are checked again before moving; if a move or reminder restoration fails, inspect your calendars before retrying.

Send corrections as new messages: editing a previously sent Telegram message does not update an event or pending choice.

Successful Updated replies also renew these three buttons for five minutes, including after Apply anyway. They use the latest event details; recurring-series updates keep the series labels. For an individual recurring occurrence, Change calendar asks for an explicit series request rather than moving the whole series.

Only the latest successful addition, update or calendar move's buttons remain active. A new message dismisses unused buttons. After tapping Change date/time, reply within five minutes; `/cancel` keeps the event unchanged, and a new slash command or explicit add/create/put request replaces the prompt. Buttons and prompts are lost on restart. Invalid answers or failed operations consume the shortcut; inspect your calendar and send a fresh full edit/delete request. Calendar and attached reminder metadata are preserved by these edits.

Free-time checks read across all your visible calendars, including events that carry over from another day. Ask `when am I free today?` or `when am I free Friday for 30 minutes?`. Without a date, the bot checks the next seven calendar days including today. Results show up to eight gaps within local days, from midnight to midnight. The default minimum gap is one hour; add `for 30 minutes` or `for 2 hours` to change it.

New events go to the configured default calendar unless a writable named calendar is explicitly specified.

Messages that explicitly say `all day` or `whole day` create native Google Calendar all-day events using date-only boundaries, rather than timed events from 12:00 AM to 11:59 PM. Concise forms such as `add Friday whole day with Ames` are parsed deterministically. Multi-day all-day events use Google's exclusive end-date convention.

Calendar deletion requires confirmation within five minutes. The bot refuses to delete the primary Google Calendar or a shared calendar the user does not own.

To expose the slash-command menu in Telegram, send `/setcommands` to BotFather and enter:

```text
reminders - Shows all upcoming reminders
calendars - Shows the list of calendars
now - Tells you the date and time now
```

Reminder wording determines whether a notification is independent or event-linked. A new independent reminder dismisses an unfinished event-creation or Change date/time prompt; it never needs an event duration:

- `remind me tmr at around 12pm to collect shopee parcel at j9` schedules an independent reminder for tomorrow at noon in the home timezone. `set a reminder tmr at 12pm to ...` works too. Past reminder times are rejected; send a future date and time.

- `remind me to Bring Darren’s Paddle on Friday 8pm` schedules Friday at 8 PM in the home timezone. `remind me on Friday at 8pm to Bring Darren’s Paddle` also works.
- `remind me on Tuesday 7pm that i have an interview on Wednesday at 3pm` schedules Tuesday at 7 PM; Wednesday at 3 PM stays in the notification text. Simple schedule-first weekday forms use local parsing too, including `Tuesday7pm`.
- Simple message-first weekday requests such as `remind me to reply PF1101A Tutorial session 5 discussion thread on Wednesday 10am` are parsed locally without Groq, preserving the course code and message.
- A due time or delay creates an independent reminder: `tonight at 11.50pm`, `tomorrow at 9am`, or `in 15 minutes`.
- A lead time before a named event links the reminder to that event: `15 minutes before Dental` or `one day before IPPT`.
- `reminders` lists both types chronologically. Independent reminders are labelled `🔔 Independent reminder`; attached reminders are labelled `🔗 Event reminder` and show the calendar event.
- The displayed reminder list remains selectable for five minutes. `remove 2`, `delete 2`, or `cancel 2` removes that reminder rather than a calendar event; removing one attached reminder preserves the others on the same event.
- After `reminders`, use `update 1 to 11.30am` to change an independent reminder's time on its existing date. Its message is preserved. Only future times are accepted; numbered time edits of event-linked reminders are not supported. A successful edit consumes the list; list again before another edit or after a failure, expiry, or restart. `cancel` dismisses the list, as does an unrelated message.
- If a reminder is currently being delivered or updated, retry the edit shortly. Successful rescheduling clears its previous delivery status. Callbacks verify the current cron job before sending or deleting it, so callbacks for an old time cannot act on a rescheduled reminder, including after restart. This adds a cron API read per eligible callback; an API outage blocks that attempt. Coordination remains local to one running process.
- In `set a reminder at 11.55pm to book a court for 7 September`, the unqualified clock time controls delivery and `7 September` remains message text. Put an explicit date before `to`—for example `at 11.55pm on 7 September to ...`—to schedule delivery on that date.

## Current limitations

- One or two preconfigured Telegram/Google accounts only. Each account can access and manage multiple calendars; adding users or changing linked accounts dynamically requires a database and web OAuth flow.
- No attendee/invitation management, arbitrary user sign-up, or general undo action. Event and recurring-series deletions require confirmation. A deleted one-off event can be restored using its five-minute **Undo** button; recurring occurrences, whole series, calendars, and reminder removals have no bot undo.
- Only common weekly recurrence wording is supported; arbitrary recurrence schedules are not exposed as a dedicated command flow.
- Scheduler-based reminders and daily agenda require the cron-job.org setup below; confirm successful `204` job runs before relying on them.

## What you need before deployment

1. **Telegram bot token and user IDs**
   - In Telegram, open [@BotFather](https://t.me/BotFather), run `/newbot`, and save its API token as `TELEGRAM_BOT_TOKEN`.
   - Each permitted person messages [@userinfobot](https://t.me/userinfobot) to obtain their numeric ID. Store the first person's ID as `TELEGRAM_USER_1_ID` and, if using a second person, the other as `TELEGRAM_USER_2_ID`.
   - For shared schedule lookup, also set each person's username in `TELEGRAM_USER_n_USERNAME` (without `@`) and the private group or supergroup ID in `TELEGRAM_GROUP_ID`.
   - Generate `TELEGRAM_WEBHOOK_SECRET` locally with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Do not use the sample value from `.env.example`.

2. **Groq key**
   - Create an account and API key in the [Groq Console](https://console.groq.com/keys).
   - Store it as `GROQ_API_KEY`. Groq's free tier is sufficient for a personal calendar bot, subject to its rate limits.
   - `GROQ_MODEL` defaults to `openai/gpt-oss-20b`.

3. **Google Calendar OAuth credentials**
   - In [Google Cloud Console](https://console.cloud.google.com/), create a project, enable **Google Calendar API**, and configure the OAuth consent screen. For a personal app, add your Google account as a test user while configuring it. An External app left in **Testing** receives Calendar refresh tokens that expire after seven days; move the consent screen to **In production** before relying on the deployed bot long-term.
   - Create an OAuth client: **APIs & Services → Credentials → Create credentials → OAuth client ID → Desktop app**. Download the JSON as `client_secret.json` in this project root. It is gitignored.
   - Create a virtual environment, install dependencies, and run the local authorization helper:

     ```powershell
     py -m venv .venv
     .\.venv\Scripts\Activate.ps1
     pip install -r requirements.txt
     python auth/get_refresh_token.py
     ```

     A browser opens. Sign into the first person's Google account and grant the Calendar-only scope. Copy the client ID, client secret, and `GOOGLE_USER_1_REFRESH_TOKEN` shown into your `.env`/Render secrets.

     To connect the optional second fixed user, run the helper again in a new terminal after setting `GOOGLE_USER_SLOT=2`, sign into the second person's Google account, and save the resulting `GOOGLE_USER_2_REFRESH_TOKEN`. Both people use the same client ID and client secret. Delete the downloaded JSON afterwards if you no longer need it; never commit it.

## Run locally

Copy `.env.example` to `.env`, set every value, then run:

```powershell
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --reload --port 8000
```

The webhook needs a public HTTPS URL. For local testing, use a tunnel such as Cloudflare Tunnel, then register `<public-url>/webhook` with Telegram using the call shown in the deployment section.

## GitHub

Create a new **private** GitHub repository, then from this folder run:

```powershell
git init
git add .
git commit -m "Build Telegram Google Calendar bot"
git branch -M main
git remote add origin https://github.com/YOUR-ACCOUNT/telegram-calendar-bot.git
git push -u origin main
```

Before `git add`, run `git status` and make sure `.env` and `client_secret.json` are not listed. GitHub Actions secrets are unnecessary for this project: secrets belong in Render's environment-variable panel, never in the repository.

### Codex code review

Use the Codex GitHub integration for pull request reviews. The previous PR Agent
GitHub Actions workflow has been removed; repository reviews no longer use its
`OPENAI_KEY` secret.

1. Open [Codex code review settings](https://chatgpt.com/codex/settings/code-review)
   using the ChatGPT account with your Codex subscription.
2. Ensure the connected GitHub account grants Codex access to
   `yooplo/scheduling-bot`, and enable automatic code review for this repository.
3. Open a pull request and check for a Codex review. To request a review manually,
   comment `@codex review` on the pull request after access is configured.

Codex access, automatic review preferences, plan limits, and usage are managed
in Codex settings. Removing the workflow alone does not enable the integration.
You may delete the old `OPENAI_KEY` GitHub Actions secret once you confirm no
other automation uses it. The bot continues using Groq for its runtime AI calls.

## Deploy on Render's free tier

1. Create an account at [Render](https://render.com/) and connect GitHub.
2. Click **New → Blueprint**, select this repository, and approve `render.yaml`.
3. Run `python -c "import secrets; print(secrets.token_urlsafe(32))"` twice to generate separate `TELEGRAM_WEBHOOK_SECRET` and `SCHEDULER_SECRET` values. Enter them along with the other required values marked `sync: false`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_USER_1_ID`, `GOOGLE_USER_1_REFRESH_TOKEN`, `GROQ_API_KEY`, `GOOGLE_CLIENT_ID`, and `GOOGLE_CLIENT_SECRET`. For two people, also enter `TELEGRAM_USER_2_ID`, both `TELEGRAM_USER_n_USERNAME` values, `TELEGRAM_GROUP_ID`, and `GOOGLE_USER_2_REFRESH_TOKEN`. Keep the webhook secret available for the next step; `CRON_JOB_API_KEY` and `SERVICE_BASE_URL` are configured when enabling independent reminders below.
4. Deploy. Once healthy, copy its URL, for example `https://telegram-calendar-bot.onrender.com`.
5. In Render, set `SERVICE_BASE_URL` to that origin without a trailing slash, then redeploy. Independent reminders also require `CRON_JOB_API_KEY`, configured in the scheduler section below.
6. Register the webhook from PowerShell. Replace all placeholders; do not paste the command into a shell history if it contains your token:

   ```powershell
   Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" -Body @{url="https://<YOUR-SERVICE>.onrender.com/webhook"; secret_token="<TELEGRAM_WEBHOOK_SECRET>"}
   ```

7. Send the bot a message such as `dentist tomorrow 2-3pm`, then `list`, then a delete request to verify the calendar flows.

Render currently offers free Python web services, but they sleep after 15 minutes idle and can take about a minute to wake. Telegram retries failed webhook deliveries, so the bot should recover, but the first reply after idling can be delayed. Render free services also have ephemeral disks, which is why pending delete choices are intentionally short-lived in memory. See [Render's free-service limits](https://render.com/docs/free).

### Deployment checks after merges

The **Check Render deployment** GitHub Action runs on every push to `main`,
including merged PRs. It waits for Render's existing automatic deployment and
checks `https://telegram-calendar-bot-llui.onrender.com/healthz` every 20 seconds
for up to 15 minutes. HTTP 200, `status: ok`, and a `commit` matching the pushed
GitHub SHA are all required; a healthy old version cannot pass.

The public URL is included in the workflow. To change it without editing code,
set the repository Actions variable `BOT_SERVICE_URL` to the HTTPS origin
(without a path). No Render API key or bot secrets are needed in GitHub.
Render supplies `RENDER_GIT_COMMIT` automatically; `/healthz` reports it as
`commit` and reports `unknown` in local environments without that variable.

View the result under GitHub **Actions → Check Render deployment**. A newer
push on the same branch cancels an older check. You can also use **Run workflow**
to recheck the selected branch's current commit. A failure means the expected
revision did not become healthy in time; inspect Render build/deploy logs and
confirm automatic deployments track `main`. The check does not test Telegram,
Google Calendar, Groq, reminders, or credential validity. The first live run
occurs after merging this workflow and has not yet been verified.

## Help

Use `/help` in private chat to browse feature categories and copy example
messages. Each category has a Back button. In the configured group, `/help`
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
expire on restart or when replaced by a new message.

## Duplicate message protection

Incoming Telegram messages with the same `update_id` and chat are processed
once per running process for 24 hours (up to 10,000 IDs). This includes concurrent
deliveries and attempts that report errors after a possible external write.
Send a new message to retry after checking the calendar. Without the optional durable ledger, protection is lost on restart and does not coordinate multiple worker processes. With it, authenticated message update claims survive restarts for 24 hours.

## Test

```powershell
pytest
```

## Free scheduled reminders and daily agenda

Create an account at [cron-job.org](https://cron-job.org/). Generate `SCHEDULER_SECRET` with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, add it to Render, and redeploy. Create these HTTPS POST jobs with header `Authorization: Bearer <SCHEDULER_SECRET>`:

- Every minute: `https://YOUR-SERVICE.onrender.com/scheduled/reminders`
- Daily at 08:00, timezone `Asia/Singapore`: `https://YOUR-SERVICE.onrender.com/scheduled/daily-agenda`

In the cron-job.org Console, open **Settings → API keys**, generate an API key, and store it in Render as `CRON_JOB_API_KEY`. Set `SERVICE_BASE_URL=https://YOUR-SERVICE.onrender.com`. The bot creates an expiring job for every independent reminder, enabling it only after the secured callback body is complete. The requested minute and following five minutes provide delivery opportunities. The `/scheduled/standalone-reminder` callback checks the absolute due time, sends Telegram, and deletes its job. New jobs have the `SchedulingBot reminder v2:` title prefix.

If the first scheduled minute is missed, a later attempt within the five-minute recovery window can deliver the reminder. Repeated sends are suppressed within the running process. Without configured durable tracking, restart or ambiguous network failures can still cause duplicates; the optional ledger conservatively retains uncertain outcomes instead of resending automatically. A reminder's displayed time stays at its original due time. Existing missed jobs are not updated automatically: after deploying this change, remove obsolete jobs and recreate any reminders still needed. Job expiry stops execution but does not remove an undelivered job from the cron-job.org console. Delivery still depends on the scheduler and service being available within the recovery window.

Add custom or multiple reminders in natural language, for example: `Dentist tomorrow at 2pm, remind me 1 hour before to bring ID and 15 minutes before`.
For an existing event, say: `Set a reminder one day before IPPT` or `add another reminder for IPPT 15 minutes before to leave now`.
For an independent reminder, say: `remind me to pay the bill tomorrow at 9am`, `remind me in an hour to call Amelia`, `set me a reminder tonight at 11.50pm to book the court`, or `set a reminder in 15 minutes to shower`.

Independent reminders are not associated with an existing event and create no Google Calendar entry. One-time reminders use an expiring cron-job.org job deleted after confirmed delivery; weekly reminders use a continuing schedule and are retained until removed. Event-linked reminders remain in private metadata on their corresponding Calendar events. Both types appear together under `reminders`; long lists are split across Telegram messages, and a temporary numbered list enables `remove N`.

Use `/reminder_status` to see Scheduled, Overdue/retrying, Delivered, Failed,
Expired, or Disabled status where evidence is available. For example, after
`remind me in 1 minute to sleep`, this view can show the scheduled reminder,
then its observed delivery. Expired means its delivery window ended without
confirmation; a scheduler failure is not proof that Telegram received nothing.
Independent delivered/failed observations remain visible for 24 hours in the
running process and disappear on restart; if configured, durable operational records are also shown for up to 9 days. Calendar sent flags supply event
reminder status. Source outages are labelled, and this read-only status view
does not make its numbers actionable for reminder removal.

After upgrading from the previous calendar-backed implementation, existing pending records remain deliverable and are deleted as they fire. Once no legacy reminders remain, the old `Telegram Reminders` calendar can be deleted manually from Google Calendar.

### Verified scheduler status

The fixed cron-job.org event-reminder and daily-agenda jobs have been configured and verified with successful `204 No Content` responses. The event-reminder job runs every minute; the daily agenda runs at 8:00 AM in `Asia/Singapore`.

After setting `CRON_JOB_API_KEY` and `SERVICE_BASE_URL`, verify the dynamic flow separately: create an independent reminder a few minutes ahead, confirm a new job appears in cron-job.org, receive the Telegram notification, and confirm the completed job is removed. This deployment-specific flow is not considered verified until that end-to-end check succeeds.

## Security notes

- The webhook validates Telegram's secret header before processing anything.
- Messages from any Telegram user not configured as `TELEGRAM_USER_1_ID` or `TELEGRAM_USER_2_ID` receive an access-denied reply and no calendar operation is performed.
- Private-chat operations use only the sender's paired Google account.
- One allowlisted private group may expose either configured user's full event listing to the other; group operations are read-only and every other group is silently ignored.
- In that group, `/schedule` opens inline buttons for choosing the user and date, including a forced reply for a specific date; typed forms such as `/schedule @username tomorrow` also work.
- Group schedule results include Yesterday and Tomorrow buttons to step from the displayed date, Pick date to enter another date, and Change person to view another user's schedule for the same date. Empty results also have these buttons. On upcoming-event lists, day navigation starts from the home timezone's current date when the result was sent; Change person keeps the upcoming view.
- Each Google token uses only the Calendar scope.
- Rotate any credential immediately if it is ever committed or pasted into a ticket/chat.

### Reliability and service status

`/status` performs read-only Google Calendar, Telegram webhook/API and
configured AI model checks, shows when the user's reminder scan last
completed and distinguishes configured durable delivery tracking from
in-memory operation. No user events or third-party error details are exposed.

For restart-safe duplicate protection and delivery history, optionally create
a dedicated Supabase project, run `scripts/scheduler_ledger.sql` once in its
SQL editor, then set `SCHEDULER_LEDGER_SUPABASE_URL` (the HTTPS Project URL) and
`SCHEDULER_LEDGER_SUPABASE_KEY` (server-only Supabase secret key (recommended) or legacy service_role JWT; not a publishable/anon key; never paste in chat) in Render; redeploy
only after setting both. No credentials are needed in GitHub. Alternatively
set `SCHEDULER_LEDGER_SQLITE` to a file on a genuinely persistent volume
(not a free Render instance's ephemeral disk). Existing cron jobs continue
to work without either option. There is no historical backfill: only subsequent authenticated updates and reminder deliveries are recorded. The ledger stores hashes, user IDs, operational
timestamps and status, not message text or event titles. It is fail-closed if
configured but inaccessible.

A claimed or uncertain delivery is not automatically resent: Telegram may
have accepted the send even if the response was lost. Confirmed HTTP rejection
can retry. Success is recorded before marking a calendar event sent or removing
an independent cron job, avoiding duplicates across restart in that case.
Check uncertain records with `/reminder_status`; manually recreate a reminder
only if needed. The existing unconfigured mode retains its documented
in-process retry behavior.

For independent outage alerts, enable failed-run and automatic-disable email
notifications in the cron-job.org console for both scheduled jobs (use the
owner's verified address). The repository also includes a scheduled health
workflow; enable GitHub Actions failure notifications to receive email
independent of Telegram. Free Render can sleep or exhaust quota, and GitHub
Actions scheduled runs and email are best-effort; these monitors are not
an uptime guarantee. No alert subscription or external service is configured
by deploying this code alone.

### Daily dashboard and reminder convenience

- `/today` shows the selected day's events, free periods of at least one hour and upcoming reminders. Tap Previous day or Next day for a new read-only view (buttons expire after five minutes). Unavailable services are identified; historical reminders are not a complete delivery archive.
- Delivered reminders include Snooze 5/15/60 min and Done. Snooze schedules a **new independent reminder**, leaving any original event or weekly series unchanged. Done only acknowledges the delivered occurrence. Actions are private, single-use, and expire on restart or after 24 hours.
- `remind me every Sunday at 8pm to check the roster` creates a weekly independent reminder without a calendar event. The permanent cron-job.org schedule includes a five-minute recovery window each week. `reminders` shows the next weekly occurrence; `update 1 to 9pm` changes its weekly time on the same weekday, and `remove 1` cancels the weekly job. A missed week is not sent outside its recovery window. Provider auto-disable and restart-safe delivery protection still depend on scheduler status and the configured reliability backend.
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
already saved events. Batch reminders and recurring batches are not supported.

Use `/suggest 90 minutes tomorrow` or `suggest a time for 2 hours on Friday`
for up to three free slots without creating an event. Give a duration explicitly;
without a day this examines today and the next six days.
