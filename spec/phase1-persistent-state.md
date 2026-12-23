# Durable private user state

- A configured SQLite or Supabase backend persists user-owned preferences, tasks and
  bounded transient action state. Separate from the content-free operational ledger;
  the state store may contain user-entered titles, dates and reminder text necessary
  for those features. No media bytes or credentials. No group state. RLS enabled,
  server-role-only access; no browser/mobile client receives the key.
- Conversation snapshots retain only completed pending choices and recent context
  for their original five-minute expiry, never extend expiry on retrieval, and
  persist before the successful webhook finishes. Restoring claims the snapshot
  before action processing, so restarts after ambiguous writes cannot replay it.
  In-flight requests are not resumed. One running bot process; concurrent local
  turns retain the current supersession behavior. No cross-worker draft coordination.
- Durable Snooze/Done and day navigation controls retain their original expiry and
  consume the token before action. A missing/expired/foreign token never writes.
- When no backend is configured, use process memory; when configured but unavailable,
  do not silently fall back. State operations must fail visibly and avoid a
  potentially duplicated execution. Back up user state as part of database backup.
- Acceptance: cross-process SQLite recovery preserves choice and exact expiry;
  stale/other-user tokens are rejected; consume is atomic; API errors fail closed;
  existing no-backend behavior and group restrictions remain.
