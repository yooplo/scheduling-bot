"""Bounded, JSON-only snapshots for a single-process Telegram conversation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import math
import time

from pydantic import TypeAdapter, ValidationError

from . import user_state

_locks: dict[int, asyncio.Lock] = {}
_in_flight: dict[int, int] = {}
NAMESPACE = "conversation"
KEY = "pending"
MAX_AGE = 300


def serialize(owner, stores, expiry_stores=()):
    result = {}
    mono, wall = time.monotonic(), time.time()
    for name, (store, cls) in stores.items():
        item = store.get(owner)
        if item is None or item.expires_at <= mono:
            continue
        data = TypeAdapter(cls).dump_python(item, mode="json")
        data["expires_at"] = wall + min(item.expires_at - mono, MAX_AGE)
        result[name] = data
    for name, store in expiry_stores:
        expiry = store.get(owner, 0)
        if expiry > mono:
            result[name] = wall + min(expiry - mono, MAX_AGE)
    return result


def restore(owner, snapshot, stores, expiry_stores=()):
    mono, wall = time.monotonic(), time.time()
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    for name, (store, cls) in stores.items():
        store.pop(owner, None)
        raw = snapshot.get(name)
        if not isinstance(raw, dict):
            continue
        try:
            remaining = float(raw["expires_at"]) - wall
            if not math.isfinite(remaining) or not 0 < remaining <= MAX_AGE:
                continue
            data = dict(raw, expires_at=mono + remaining)
            item = TypeAdapter(cls).validate_python(data)
            store[owner] = item
        except (KeyError, TypeError, ValueError, ValidationError):
            continue
    for name, store in expiry_stores:
        store.pop(owner, None)
        try:
            remaining = float(snapshot.get(name, 0)) - wall
            if math.isfinite(remaining) and 0 < remaining <= MAX_AGE:
                store[owner] = mono + remaining
        except (TypeError, ValueError):
            pass


@asynccontextmanager
async def transaction(owner, stores, expiry_stores=()):
    """Claim completed snapshot before doing anything; preserve existing local async turns.

    New arrivals can supersede slow operations as before. The first arrival consumes
    the old durable snapshot, the last finishing request saves the current state.
    A hard crash during an ambiguous operation deliberately loses pending choices.
    """
    lock = _locks.setdefault(owner, asyncio.Lock())
    async with lock:
        if not _in_flight.get(owner):
            snapshot = await user_state.consume(owner, NAMESPACE, KEY)
            restore(owner, snapshot, stores, expiry_stores)
        _in_flight[owner] = _in_flight.get(owner, 0) + 1
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        async with lock:
            _in_flight[owner] -= 1
            if not _in_flight[owner]:
                _in_flight.pop(owner, None)
                if failed:
                    restore(owner, None, stores, expiry_stores)
                else:
                    snapshot = serialize(owner, stores, expiry_stores)
                    if snapshot:
                        try:
                            await user_state.write(owner, NAMESPACE, KEY, snapshot, ttl=MAX_AGE)
                        except Exception:
                            # A calendar operation may already have succeeded. No replay.
                            restore(owner, None, stores, expiry_stores)
                            raise SnapshotSaveError from None


class SnapshotSaveError(RuntimeError):
    """Processing has finished, but follow-up state could not be saved."""
