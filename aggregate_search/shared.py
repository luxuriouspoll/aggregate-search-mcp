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
import sys
from threading import Lock
import time
import uuid
from urllib.parse import unquote
from urllib.request import getproxies_environment

from . import config, __version__

_INFLIGHT = {}
_WRITERS = {"shared-cache.sqlite3": Lock(), "github-budget.sqlite3": Lock()}
_MAX_PAYLOAD = 512_000
_CLOUD_SIGNATURE = re.compile(r"x-(?:amz|goog)-signature\s*=", re.I)
_DISK_FIELDS = (
    "SEARCH_PROXY", "SEARCH_PROXY_ALL", "PROXY_PROVIDERS", "USE_SYSTEM_PROXY",
    "SEARXNG_BASE_URL", "FIRECRAWL_BASE_URL", "FREE_PROVIDERS", "ENABLE_KEYLESS",
    "NEAR_DEDUP", "SEARCH_TIMEOUT", "FETCH_CACHE_MAX_CHARS", "FETCH_ATTEMPT_TIMEOUT",
    "FETCH_PREFERRED", "FETCH_MIN_CHARS",
)
_TTL_FIELDS = {
    "round": ("SEARCH_CACHE_TTL",),
    "page": ("FETCH_CACHE_TTL",),
    "github": ("FETCH_CACHE_TTL", "GITHUB_BRANCH_TTL", "GITHUB_TAG_TTL", "GITHUB_COMMIT_TTL"),
}
_SENSITIVE = re.compile(r"(?:[?&#]|\\u0026)(?:access_token|token|signature|sig|api[_-]?key|"
                        r"x-amz-signature|x-goog-signature|auth|password)=", re.I)


def _allowed():
    current = config.get_settings()
    live = config.get_live_settings()
    return current.SHARED_CACHE and current.revision == live.revision


def _safe_value(value, *, prose=False):
    if isinstance(value, dict):
        if value.get("auth") == "key":
            return False
        return all(not config.contains_credential(k) and
                   _safe_value(v, prose=k in {"content", "snippet", "title"})
                   for k, v in value.items())
    if isinstance(value, list):
        return all(_safe_value(v) for v in value)
    if not isinstance(value, str):
        return True
    decoded = unquote(value) if "%" in value else value
    if _CLOUD_SIGNATURE.search(decoded) or config.contains_credential(value):
        return False
    # Only known text fields may include generic query parameter examples.
    return prose or not _SENSITIVE.search(decoded)


def _safe(payload):
    if (not isinstance(payload, str) or len(payload.encode("utf8")) > _MAX_PAYLOAD
            or config.contains_credential(payload) or _CLOUD_SIGNATURE.search(payload)):
        return False
    try:
        return _safe_value(json.loads(payload))
    except (ValueError, RecursionError):
        return False


def _proxy_scope():
    # Match HTTPX's environment precedence, including a lowercase override on POSIX.
    # Proxy addresses and bypass rule contents must otherwise remain byte-for-byte distinct.
    env = getproxies_environment()
    scope = [(name, env[name]) for name in ("http", "https", "all") if name in env]
    rules = {rule.strip() for rule in env.get("no", "").split(",") if rule.strip()}
    if rules:
        scope.append(("no", tuple(sorted(rules))))
    elif not scope and env and sys.platform in ("win32", "darwin"):
        # Even a nonempty string of separators can suppress OS proxy fallback
        # when no proxy address was supplied. Keep that case distinct.
        scope.append(("env_only", True))
    return tuple(scope)


def _identity(kind, args, names):
    s = config.get_settings()
    values = [(name, sorted(v) if isinstance(v, frozenset) else v)
              for name in names for v in (getattr(s, name),)]
    proxies = _proxy_scope() if s.USE_SYSTEM_PROXY else ()
    raw = repr((__version__, kind, config.CONFIG_DIR, config.force_anonymous(), proxies, values, args))
    return sha256(raw.encode("utf8", "surrogatepass")).hexdigest()


def identity(kind, *args):
    """In-flight work includes revision, credentials, request policy and rendering."""
    s = config.get_settings()
    # Without a usable Token a free batch and a single GitHub read may share
    # anonymous work. Keep different modes apart whenever REST could use auth.
    anonymous = config.force_anonymous()
    same_mode = ((kind == "github" and (anonymous or not s.GITHUB_TOKEN))
                 or (kind == "page" and (anonymous or s.SEARCH_MODE == "free")))
    names = (f.name for f in fields(s) if not same_mode or f.name != "SEARCH_MODE")
    return _identity(kind, args, names)


def disk_identity(kind, *args):
    """Only anonymous source data is eligible. Local revision and display settings can vary."""
    return _identity(kind, args, _DISK_FIELDS + _TTL_FIELDS.get(kind, ()))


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


def _published(key):
    """A backend-specific read must never evict, claim or refresh a generic entry."""
    path = config.checked_database("shared-cache.sqlite3")
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute("SELECT payload, expires FROM entries WHERE id=? AND owner IS NULL "
                          "AND expires>? AND payload IS NOT NULL", (key, time.time())).fetchone()


async def lookup(key, decode):
    """Read an already published anonymous result without acquiring a lease."""
    if not _allowed():
        return None
    try:
        row = await asyncio.to_thread(_published, key)
        if row and row[1] > time.time() and _allowed() and _safe(row[0]):
            return decode(json.loads(row[0]))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError,
            RuntimeError, OverflowError, RecursionError):
        pass
    return None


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
