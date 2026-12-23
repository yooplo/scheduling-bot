# Deployment and operations

[Back to README](../README.md) · [User guide](user-guide.md)

## What you need before deployment

1. **Telegram bot token and user IDs**
   - In Telegram, open [@BotFather](https://t.me/BotFather), run `/newbot`, and save its API token as `TELEGRAM_BOT_TOKEN`.
   - Each permitted person messages [@userinfobot](https://t.me/userinfobot) to obtain their numeric ID. Store the first person's ID as `TELEGRAM_USER_1_ID` and, if using a second person, the other as `TELEGRAM_USER_2_ID`.
   - For shared schedule lookup, also set each person's username in `TELEGRAM_USER_n_USERNAME` (without `@`) and the private group or supergroup ID in `TELEGRAM_GROUP_ID`.
   - Generate `TELEGRAM_WEBHOOK_SECRET` locally with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Do not use the sample value from `.env.example`.

2. **Groq key**
   - Create an account and API key in the [Groq Console](https://console.groq.com/keys).
   - Store it as `GROQ_API_KEY`. Groq's free tier is sufficient for a personal calendar bot, subject to its rate limits.
   - `GROQ_MODEL` defaults to `openai/gpt-oss-20b`. Optional `GROQ_INTENT_MODEL` selects a separate text model for unfamiliar requests (e.g. `openai/gpt-oss-120b`); unset uses the existing model. Verify project model access and quotas before switching. Common read-only routing is local.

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
Google Calendar, Groq, reminders, or credential validity. A successful health check verifies the version, not all integrations.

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

In the cron-job.org Console, open **Settings → API keys**, generate an API key, and store it in Render as `CRON_JOB_API_KEY`. Set `SERVICE_BASE_URL=https://YOUR-SERVICE.onrender.com`. The bot creates an expiring job for every independent reminder, enabling it only after the secured callback body is complete. The requested minute and following five minutes provide immediate delivery opportunities. With durable delivery tracking, a bounded background sweep can also catch up eligible late reminders. The `/scheduled/standalone-reminder` callback checks the absolute due time, sends Telegram, and deletes its job. New one-time jobs use the `SchedulingBot reminder v3:` title prefix; existing v2 jobs are recognized.

The fixed minute-by-minute scan must be working for outage recovery. With a
durable ledger, late event reminders are eligible for bounded 24-hour catch-up
while their event is still ongoing or upcoming; disabled/deleted or uncertain
independent jobs are not resent. Independent recovery sweeps at most once every
two hours, taking a bounded number of eligible jobs per sweep to conserve API
quota. This is best-effort, not guaranteed. No uncertain Telegram result is
automatically resent. Use /reminder_status and manually reschedule a missed
reminder if appropriate. Older expired jobs may be unavailable for recovery.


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

### Verify the live bot
The production release is checked against the exact Git commit by the GitHub
Actions deployment workflow. The fixed reminder scan and daily agenda must
also show successful cron-job.org HTTP 204 runs. A 204 is not evidence that a
specific notification reached Telegram. Run a user-authorized end-to-end
reminder separately and check `/status` and `/reminder_status`.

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
a dedicated Supabase project, run `scripts/scheduler_ledger.sql` and `scripts/scheduler_user_state.sql` once in its
SQL editor **before deploying**, then set `SCHEDULER_LEDGER_SUPABASE_URL` (the HTTPS Project URL) and
`SCHEDULER_LEDGER_SUPABASE_KEY` (server-only Supabase secret key (recommended) or legacy service_role JWT; not a publishable/anon key; never paste in chat) in Render; redeploy
only after setting both. No credentials are needed in GitHub. Alternatively
set `SCHEDULER_LEDGER_SQLITE` to a file on a genuinely persistent volume
(not a free Render instance's ephemeral disk). Existing cron jobs continue
to work without either option. There is no historical backfill: only subsequent authenticated updates and reminder deliveries are recorded. The **delivery ledger** stores hashes, user IDs, operational timestamps and status, not message text or event titles. The **separate private state** table stores preferences, tasks, pending drafts and control payloads necessary for restart-safe features (which can include user-entered titles, times and reminder text). It does not store media bytes or credentials. RLS is enabled and only the server role can call its RPC or read/write entries. It is fail-closed if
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


## Telegram command menu

The bot's interactive `/menu` and `/help` are available without changing BotFather.
For an optional native Telegram slash menu, use BotFather's `/setcommands` and paste:

```text
menu - Open the dashboard
today - Today and day navigation
week - Next seven days and deadlines
tasks - List tasks
reminders - Upcoming reminders
suggest - Find time for a duration
batch - Preview multiple events
timetable - Preview a weekly schedule
settings - Personal preferences
calendars - Your calendars
alerts - Clash alert settings
weekly - Weekly agenda settings
status - Service health
reminder_status - Delivery history
now - Current local time
help - Examples and features
cancel - Cancel pending conversation
```

## Private state and rollout

The second upgrade adds the server-only state table. For existing deployments,
apply [scheduler_user_state.sql](../scripts/scheduler_user_state.sql) to the same
dedicated database as the ledger **before** deploying the new commit. This is an
additive migration; the original ledger and cron jobs remain intact. No new
credentials are needed. Verify RLS and that anon/authenticated have neither
table access nor execute privilege; service_role needs execute and table DML.

SQLite is also supported using the same persistent filesystem path as the ledger.
Without configured storage, preferences and tasks are process-memory only.
When configured storage fails, do not silently fall back; inspect the service
and never repeat ambiguous calendar writes. Conversation snapshots and most
controls retain their original five-minute lifetime. Task and preference records
persist until changed/removed, transient state expires. Use the dedicated project
and restrict database administrator access. No separate jobs are needed for opt-in
weekly agenda/clash warnings; they reuse the existing reminders scan.

Run the full test suite before publishing. Verify the deployed commit via
`/healthz` and the GitHub deployment workflow, check the latest cron results,
then test `/menu`, `/settings`, safe read-only `/week` and `/status` in Telegram.
Real calendar writes/reminders should be tested only when explicitly intended.
