"""Private per-user state, separate from the content-free delivery ledger."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time

import httpx

_memory: dict[tuple[str, str, str], tuple[object, float]] = {}
MAX_PAYLOAD = 131072


def enabled() -> bool:
    return bool(os.getenv("SCHEDULER_LEDGER_SQLITE") or
                os.getenv("SCHEDULER_LEDGER_SUPABASE_URL") or
                os.getenv("SCHEDULER_LEDGER_SUPABASE_KEY"))


def _json(value):
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD:
        raise ValueError("User state exceeds storage limit")
    return encoded


def _call(op, owner, namespace, key="", value=None, ttl=0):
    owner = str(owner)
    if not owner.isdigit() or int(owner) <= 0 or not 1 <= len(namespace) <= 64 or len(key) > 128:
        raise ValueError("Invalid private state key")
    if not isinstance(ttl, int) or not 0 <= ttl <= 86400 * 30:
        raise ValueError("Invalid state expiry")
    if op == "write":
        encoded = _json(value)
    else:
        encoded = "null"
    url, secret = os.getenv("SCHEDULER_LEDGER_SUPABASE_URL"), os.getenv("SCHEDULER_LEDGER_SUPABASE_KEY")
    if url or secret:
        if not (url and url.startswith("https://") and secret):
            raise ValueError("Incomplete private state configuration")
        headers = {"apikey": secret}
        if not secret.startswith("sb_secret_"):
            headers["Authorization"] = "Bearer " + secret
        try:
            with httpx.Client(timeout=8) as client:
                response = client.post(url.rstrip("/") + "/rest/v1/rpc/scheduler_user_state",
                    headers=headers, json={"p_op": op, "p_owner": owner, "p_namespace": namespace,
                                          "p_key": key, "p_value": json.loads(encoded), "p_ttl": ttl})
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError):
            raise RuntimeError("Private state service unavailable") from None
    path = os.getenv("SCHEDULER_LEDGER_SQLITE")
    now = time.time()
    expires = now + ttl if ttl else 0
    if path:
        with sqlite3.connect(path, timeout=10) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scheduler_user_state
                (owner TEXT, namespace TEXT, key TEXT, value TEXT NOT NULL,
                 expires REAL NOT NULL, PRIMARY KEY(owner,namespace,key))""")
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM scheduler_user_state WHERE expires>0 AND expires<=?", (now,))
            args = (owner, namespace, key)
            if op == "write":
                db.execute("INSERT OR REPLACE INTO scheduler_user_state VALUES (?,?,?,?,?)", (*args, encoded, expires))
                return True
            if op == "scan":
                return {k: json.loads(v) for k,v in db.execute("SELECT key,value FROM scheduler_user_state WHERE owner=? AND namespace=?", args[:2])}
            if op == "delete":
                db.execute("DELETE FROM scheduler_user_state WHERE owner=? AND namespace=? AND key=?", args)
                return True
            row = db.execute("SELECT value FROM scheduler_user_state WHERE owner=? AND namespace=? AND key=?", args).fetchone()
            if row and op == "consume":
                db.execute("DELETE FROM scheduler_user_state WHERE owner=? AND namespace=? AND key=?", args)
            return json.loads(row[0]) if row else None
    # Pure process memory; called on the event loop, not worker threads.
    for k, (_, e) in list(_memory.items()):
        if e and e <= now:
            _memory.pop(k, None)
    k = (owner, namespace, key)
    if op == "write":
        _memory[k] = (json.loads(encoded), expires)
        return True
    if op == "scan":
        return {x[2]: json.loads(_json(v)) for x, (v, _) in _memory.items() if x[:2] == k[:2]}
    if op == "delete":
        _memory.pop(k, None)
        return True
    entry = _memory.pop(k, None) if op == "consume" else _memory.get(k)
    return json.loads(_json(entry[0])) if entry else None


async def _dispatch(op, owner, namespace, key="", value=None, ttl=0):
    if enabled():
        return await asyncio.to_thread(_call, op, owner, namespace, key, value, ttl)
    return _call(op, owner, namespace, key, value, ttl)


async def read(owner, namespace, key):
    return await _dispatch("read", owner, namespace, key)


async def write(owner, namespace, key, value, ttl=0):
    return await _dispatch("write", owner, namespace, key, value, ttl)


async def delete(owner, namespace, key):
    return await _dispatch("delete", owner, namespace, key)


async def scan(owner, namespace):
    return await _dispatch("scan", owner, namespace)


async def consume(owner, namespace, key):
    return await _dispatch("consume", owner, namespace, key)
