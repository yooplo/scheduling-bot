# 🤖 SchedulingBot
**Your personal Google Calendar assistant, right inside Telegram.**

Create events, find free time, manage reminders and plan ahead using ordinary
language or simple buttons. Built for a private one- or two-person setup.

![Python](https://img.shields.io/badge/Python-FastAPI-3776AB?logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?logo=telegram&logoColor=white)
![Google Calendar](https://img.shields.io/badge/Google-Calendar-4285F4?logo=googlecalendar&logoColor=white)
![Supabase](https://img.shields.io/badge/State-Supabase-3ECF8E?logo=supabase&logoColor=white)

## Get started

| You want to… | Send this in Telegram |
|---|---|
| Open the dashboard | `/menu` |
| See your day or week | whats my plans for tomorrow? or `/week` |
| Add an appointment | Dentist tomorrow 2–3pm |
| Find a free slot | am I free at 4pm tomorrow? |
| Set a reminder | Remind me to pay the bill tomorrow at 9am |
| See reminders or tasks | `/reminders` or `/tasks` |
| Change preferences | `/settings` |
| Get help | `/help` |

## Your Telegram dashboard

```text
┌────────────────────────────────┐
│ SchedulingBot                  │
│  Today        │ Week           │
│  Add event    │ Reminders      │
│  Tasks        │ Settings       │
│  Manage events│ Help           │
└────────────────────────────────┘
```

Type naturally or tap a button. Changes that need confirmation
show a preview first.

## How it works

```mermaid
flowchart LR
  A[💬 Telegram] --> B[SchedulingBot]
  B <--> C[📅 Google Calendar]
  B <--> D[Private state]
  B --> E[AI interpretation]
  F[Scheduled reminders] --> B
  B --> A
```

## Features
- **Calendar:** natural-language create/edit/delete, recurring events, calendar selection, overlap checks.
- **Availability:** Free/Busy-aware gaps, custom-duration suggestions and shared availability.
- **Reminders:** independent or event-linked, multiple alerts, weekly recurrence, Snooze/Done, bounded missed-reminder recovery and delivery history.
- **Planning:** task priorities/deadlines, suggested slots, optional weekly agenda and clash alerts.
- **Import:** photos, voice notes, selectable-text PDFs and finite weekly timetables.
- **Preferences:** working hours, preferred hours, default calendar and default reminder, in chat.
- **Reliability:** restart-safe drafts and actions, delivery protection, health checks and private user isolation.

## Guides

| 📚 Guide | What's inside |
|---|---|
| [User guide](docs/user-guide.md) | Commands, examples, controls and troubleshooting |
| [Deployment and operations](docs/deployment.md) | Setup, hosting, secrets, database, scheduled jobs and tests |
| [Product specification](spec/telegram-calendar-bot-spec.md) | Behavior contracts and acceptance criteria |

> Private bot: only configured users can use it. In the authorized group, scheduling operations are read-only. No public signup.

**Tech stack:** Python · FastAPI · Telegram Bot API · Google Calendar · Groq · Render · cron-job.org · Supabase / SQLite
