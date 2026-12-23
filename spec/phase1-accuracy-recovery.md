# Availability accuracy and missed reminder recovery

## Availability and conflict checks

- Google Calendar events with `transparency=transparent` (Free) remain visible in
  all schedule and reminder views, but do not occupy any interval. Missing or
  unknown transparency is interpreted conservatively as Busy.
- The same rule applies to individual/group free-time listings, suggestions,
  creation/edit/series conflicts, and batch preflight. A newly created event is
  Busy by default. Moving an existing Free event does not reserve time or
  produce Busy conflict warnings; the edit preserves Google's transparency.
- Cancellation, genuine Busy all-day events, overnight events, and recurrence
  occurrence boundaries remain unchanged. Display Free events with an explicit
  `Free (does not block time)` label.

## Missed reminder recovery

- Existing immediate delivery remains active, including the direct five-minute
  standalone callback window. With the durable delivery ledger configured,
  recover reminders due up to 24 hours ago; never automatically resend a
  claimed/uncertain occurrence. Definitively rejected sends remain retryable.
- Calendar catch-up verifies that overdue reminders still exist, are unsent,
  have the same due time and content, and have not moved. Ended ordinary
  calendar events and reminders older than 24 hours are not recovered.
  Legacy calendar-backed independent reminders are not excluded by event end.
  Notifications delayed more than five minutes explicitly display their
  original due time; ordinary reminders retain their original format.
- Newly created one-off independent jobs use a v3 title marker and remain
  eligible for catch-up for 24 hours, retaining the same six direct callback
  attempts. Existing v2 and weekly schedules remain readable and updateable.
  A durable-ledger-backed sweep uses the existing fixed reminder endpoint at
  most once per two-hour UTC bucket and processes at most three oldest eligible
  independent jobs per sweep (limits cron provider API usage). Catch-up reads
  the complete current authenticated callback payload from the existing job,
  validates its configured owner/URL/enabled state/occurrence and reuses the
  direct callback's durable occurrence key. Rescheduled, deleted, disabled,
  unknown legacy timestamp, malformed, or already uncertain jobs are not sent.
  Weekly jobs remain recurring; confirmed one-time delivery removes the job.
- Failed catch-up listings or individual operations do not prevent the other
  calendar/standalone reminders from being checked. Recovery status is shown
  in /status and /reminder_status; these read only. The historical ledger still
  stores operational status and hashed keys, not reminder text/calendar data.
- The 24-hour horizon is an upper bound, not a delivery promise: the fixed
  schedule must be enabled, the service and providers reachable, cron API
  quota available, and old job details still accessible. Deliberately disabled
  jobs are never recovered; v2 jobs may disappear/disable upon expiration.
  Without a durable ledger, no automatic independent catch-up sweep runs;
  existing direct callbacks continue with their documented in-process behavior.

## Acceptance examples

1. A multi-day NUS deadline set to Free appears in /today and weekly listings
   but leaves timed gaps available even for the combined group schedule.
2. A real Busy event crossing midnight occupies both local dates; creating a
   new overlapping appointment prompts before any calendar write. A recurrent
   Free event does not prevent a new recurring schedule.
3. A 10:00 independent reminder missed by a bot outage is rediscovered on the
   next eligible sweep after recovery, labeled with the original time, sent at
   most once after restarts, and deleted after confirmed one-off delivery.
4. A reminder changed or removed since the sweep's candidate list is ignored.
   A callback arriving simultaneously with a sweep cannot claim the same
   occurrence twice. A weekly occurrence can recover without deleting its
   series; later occurrences are still independent.
5. A lost Telegram response is labeled uncertain rather than causing another
   send. A definite API rejection may retry while the recovery window remains
   open; a delivered occurrence can reconcile source sent/deleted state without
   sending again. An ended event or reminder older than 24h is not delivered.
