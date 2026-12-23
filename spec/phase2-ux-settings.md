# Phase 2 – Private Telegram interface and preferences

Extension to the scheduling bot contract; implemented alongside the
existing controls without changing the authorized group's read-only scope.

- REQ-UX-01: `/menu` renders Today, Week, Add event, Reminders, Tasks and
  Settings. Buttons dispatch existing private commands; Add event explains the
  expected message and does not create an appointment. `/help` and `/start`
  advertise the dashboard and cover the new features with usage examples.
- REQ-UX-02: Private schedule listings show numbered events and controls for
  editing/deleting a displayed event. Controls use opaque tokens, expire after
  five minutes, and identify the exact calendar and event. The newest listing
  replaces the old listing. A selected event must still exist, be writable,
  and match the displayed snapshot; otherwise ask for a fresh listing. Editing
  prompts for the new time, checks conflicts, and preserves existing date-only
  correction semantics; deletion uses the existing explicit confirmation.
  Recurring occurrences are not implicitly treated as entire series.
- REQ-UX-03: `/settings` shows effective values and commands. Work and preferred
  hours use local HH:MM-HH:MM with end strictly after start; 'off' removes a
  restriction and 'reset' restores deployment defaults. Work hours apply
  weekdays, preferred hours daily. Settings apply to both independent time
  suggestions and conflict suggestions. A default calendar is selected by
  uniquely matching a writable name and stored by ID; writes revalidate current
  permissions, never silently fall back if it is no longer writable. Explicit
  calendar names override the preference. 'reset' restores deployed default.
  A default lead time (`/settings reminder 15`, 1–10080 minutes, or 'off')
  applies to newly created events with no explicit reminder request, not to
  existing events or independent reminders. Explicit 'no reminders' takes
  precedence. Settings are owner scoped and persisted by the configured state
  backend; failures must not claim a successful preference change. Without a
  durable backend preferences last only until restart.
- REQ-UX-04: After a confirmed ordinary one-off time/title/location edit, offer
  Undo for five minutes if the provider gives a post-edit revision. Undo is
  single-use, checks the current event revision and permissions, and rechecks
  availability before restoring the former interval. Conditional update
  prevents overwriting concurrent provider edits. No recurring-series or calendar
  move undo. Do not offer undo when provider confirmation is uncertain.
- REQ-UX-05: After removal via a numbered reminder listing, support Undo for
  future one-off/weekly independent reminders and future event-linked reminders.
  Recreate independent reminders as a new job only if no equivalent is now
  scheduled and original due time is still safely in future. Event-linked Undo
  requires the same event start/due, absent reminder ID, and provider revision;
  append rather than replace other reminders; preserve original reminder ID.
  Legacy standalone Google reminder restoration is not supported by this flow.
  Other previously unsupported removals remain documented; display clear
  limitations. Never automatically retry an uncertain external mutation or undo.
- AC: Test authenticated private callback routing, authorization for foreign
  groups/users, expiry/replay and replaced list, preference validation and
  isolation, explicit reminder opt-out, default calendar access changes,
  notification write safety, stale/conflicting undo and cancellation.
