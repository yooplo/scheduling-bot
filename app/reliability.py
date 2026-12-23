"""Minimal atomic delivery ledger. Never store message or event content."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx


def ledger_key(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), default=str).encode()).hexdigest()


class SQLiteLedger:
    def __init__(self, path: str):
        self.path = str(Path(path))
        with self.connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS ledger (key TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, updated INTEGER NOT NULL, expires INTEGER NOT NULL)")

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def call(self, op, key="", owner="", kind="", state="", ttl=86400):
        now = int(time.time())
        with self.connect() as conn:
            if op == "claim":
                conn.execute("DELETE FROM ledger WHERE expires <= ?", (now,))
                cursor = conn.execute("""INSERT INTO ledger VALUES (?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET state=excluded.state, updated=excluded.updated, expires=excluded.expires
                    WHERE ledger.state='retry'""", (key, owner, kind, "claimed", now, now + ttl))
                return cursor.rowcount == 1
            if op == "set":
                conn.execute("""INSERT INTO ledger VALUES (?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET state=excluded.state, updated=excluded.updated, expires=excluded.expires""",
                    (key, owner, kind, state, now, now + ttl))
                return True
            if op == "get":
                row = conn.execute("SELECT state FROM ledger WHERE key=? AND expires>?", (key, now)).fetchone()
                return row[0] if row else None
            if op == "list":
                return [{"kind": k, "state": s, "updated": t} for k,s,t in conn.execute(
                    "SELECT kind,state,updated FROM ledger WHERE owner=? AND expires>? AND kind IN ('event','standalone','scan') ORDER BY updated DESC LIMIT 25", (owner, now))]
            raise ValueError("Unsupported ledger operation")


class SupabaseLedger:
    def __init__(self, url, key):
        if not url.startswith("https://") or not key:
            raise ValueError("Ledger needs HTTPS and a service credential")
        self.url = url.rstrip("/") + "/rest/v1/rpc/scheduler_ledger"
        self.headers = {"apikey": key}
        # Opaque secret keys are API credentials, not user JWTs.
        if not key.startswith("sb_secret_"):
            self.headers["Authorization"] = "Bearer " + key

    def call(self, op, key="", owner="", kind="", state="", ttl=86400):
        with httpx.Client(timeout=8) as client:
            response = client.post(self.url, headers=self.headers, json=dict(
                p_op=op, p_key=key, p_owner=owner, p_kind=kind, p_state=state, p_ttl=ttl))
            response.raise_for_status()
            return response.json()


def get_ledger():
    path = os.getenv("SCHEDULER_LEDGER_SQLITE")
    url = os.getenv("SCHEDULER_LEDGER_SUPABASE_URL")
    key = os.getenv("SCHEDULER_LEDGER_SUPABASE_KEY")
    if url or key:
        return SupabaseLedger(url or "", key or "")
    if path:
        return SQLiteLedger(path)
    return None


def is_definite_rejection(exc: Exception) -> bool:
    # A visible non-success response establishes rejection for retryable classes.
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 401, 403, 429)


def timestamp_text(value):
    if not value:
        return "Unknown"
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
