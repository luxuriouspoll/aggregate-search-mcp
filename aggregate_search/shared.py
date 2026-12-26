"""Concurrent request coalescing and optional profile-local anonymous cache."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from dataclasses import fields
from hashlib import sha256
import json
import os
import re
import sqlite3
from threading import Lock
import time
import uuid

from . import config, __version__

_INFLIGHT = {}
_WRITERS = {"shared-cache.sqlite3": Lock(), "github-budget.sqlite3": Lock()}
_MAX_PAYLOAD = 512_000
_SENSITIVE = re.compile(r"(?:[?&#]|\\u0026)(?:access_token|token|signature|sig|api[_-]?key|"
                        r"x-amz-signature|x-goog-signature|auth|password)=", re.I)


def _allowed():
    current = config.get_settings()
    live = config.get_live_settings()
    return current.SHARED_CACHE and current.revision == live.revision


def _safe(payload):
    return (isinstance(payload, str) and len(payload.encode("utf8")) <= _MAX_PAYLOAD
            and not _SENSITIVE.search(payload) and not config.contains_credential(payload))


def identity(kind, *args):
    s = config.get_settings()
    # Include routing, hard lock and config revision. Only the digest reaches SQLite.
    values = [(f.name, sorted(v) if isinstance(v, frozenset) else v)
              for f in fields(s) for v in (getattr(s, f.name),)]
    # GitHub direct reads are always anonymous, including REST. The regular page
    # cache still distinguishes modes when a keyed request would be possible.
    if kind == "github" or (kind == "page" and (s.SEARCH_MODE == "free" or config.force_anonymous())):
        values = [(name, val) for name, val in values if name != "SEARCH_MODE"]
    proxies = ()
    if s.USE_SYSTEM_PROXY:
        proxies = sorted((k, v) for k, v in os.environ.items()
                         if k.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"})
    raw = repr((__version__, kind, config.CONFIG_DIR, config.force_anonymous(), proxies, values, args))
    return sha256(raw.encode("utf8", "surrogatepass")).hexdigest()


async def once(key, work, deadline):
    """Waiter cancellation cannot abort the owner's network work. Owner cancellation releases waiters."""
    loop = asyncio.get_running_loop()
    slot = (loop, key)
    while slot in _INFLIGHT:
        future = _INFLIGHT[slot]
        left = deadline - time.monotonic()
        if left <= 0:
            raise asyncio.TimeoutError
        ok, value = await asyncio.wait_for(asyncio.shield(future), left)
        if ok:
            return value, True
    future = _INFLIGHT[slot] = loop.create_future()
    try:
        value = await work()
        future.set_result((True, value))
        return value, False
    finally:
        _INFLIGHT.pop(slot, None)
        if not future.done():
            future.set_result((False, None))


@contextmanager
def database_writer(name, timeout):
    """Queue local workers before opening SQLite. Other processes use SQLite locking."""
    lock = _WRITERS[name]
    end = time.monotonic() + timeout
    if not lock.acquire(timeout=timeout):
        raise sqlite3.OperationalError("local database writer busy")
    try:
        config.ensure_home()
        path = config.checked_database(name)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(path, timeout=max(0, end - time.monotonic()))) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        lock.release()


def _transaction(key, owner, lease, value=None, publish=False, invalid=None):
    """Short transactions only. Never hold a DB lock across HTTP or an await."""
    with database_writer("shared-cache.sqlite3", .2) as db:
        db.execute("CREATE TABLE IF NOT EXISTS entries "
                   "(id TEXT PRIMARY KEY, owner TEXT, expires REAL, payload TEXT)")
        now = time.time()
        db.execute("DELETE FROM entries WHERE expires<=?", (now,))
        if publish:
            if value is None:
                db.execute("DELETE FROM entries WHERE id=? AND owner=?", (key, owner))
            else:
                db.execute("UPDATE entries SET expires=?,payload=?,owner=NULL WHERE id=? AND owner=?",
                           (now + lease, value, key, owner))
                db.execute("DELETE FROM entries WHERE id IN (SELECT id FROM entries WHERE owner IS NULL "
                           "ORDER BY expires DESC LIMIT -1 OFFSET 64)")
            return
        if invalid is not None:
            # Only invalidate the exact corrupt value we inspected, never a newer owner's work.
            db.execute("DELETE FROM entries WHERE id=? AND owner IS NULL AND payload=?", (key, invalid))
        db.execute("DELETE FROM entries WHERE id=? AND payload IS NULL AND owner IS NULL", (key,))
        row = db.execute("SELECT payload FROM entries WHERE id=?", (key,)).fetchone()
        if row:
            return ("wait", None) if row[0] is None else ("hit", row[0])
        db.execute("INSERT INTO entries VALUES (?,?,?,NULL)", (key, owner, now + lease))
        return "owner", None


async def _claim(key, owner, lease, invalid):
    # Cancelling to_thread cannot stop a running SQLite transaction. Wait for its
    # outcome and release only our own reservation before propagating cancellation.
    task = asyncio.create_task(asyncio.to_thread(_transaction, key, owner, lease, invalid=invalid))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            state, _ = await task
            if state == "owner":
                await asyncio.to_thread(_transaction, key, owner, 0, None, True)
        except (OSError, sqlite3.Error, RuntimeError):
            pass
        raise


async def cached(key, work, deadline, ttl, encode, decode):
    """Only explicitly enabled, successful anonymous payloads may be persisted."""
    if not _allowed() or ttl <= 0:
        return await work(), False
    owner = uuid.uuid4().hex
    invalid = None
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise asyncio.TimeoutError
        try:
            state, payload = await _claim(key, owner, left + 1, invalid)
            if state == "hit":
                if not _allowed():
                    break
                try:
                    if _safe(payload):
                        return decode(json.loads(payload)), True
                except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError):
                    pass
                invalid = payload
                continue
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError):
            break
        if state == "wait":
            if not _allowed():
                break
            await asyncio.sleep(min(left, .08))
            continue
        output = None
        try:
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            value = await work()
            try:
                body = encode(value)
                if body is not None and _allowed():
                    text = json.dumps(body, ensure_ascii=False, allow_nan=False)
                    if _safe(text):
                        output = text
            except (TypeError, ValueError, RecursionError):
                pass
            return value, False
        finally:
            try:
                await asyncio.to_thread(_transaction, key, owner, ttl, output, True)
            except (OSError, sqlite3.Error, RuntimeError):
                pass
    # A read-only directory or damaged cache must not disable the service.
    if time.monotonic() >= deadline:
        raise asyncio.TimeoutError
    return await work(), False
