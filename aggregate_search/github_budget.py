"""Anonymous GitHub REST API budget. No URLs, keys or document contents here."""
import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import sqlite3
from threading import Event
import time
import uuid

from . import config, shared


@dataclass
class _Batch:
    limit: int
    used: int = 0


_BATCH = ContextVar("github_batch", default=None)


@contextmanager
def batch():
    cap = config.get_settings().GITHUB_BATCH_RESCUES
    token = _BATCH.set(_Batch(cap))
    try:
        yield
    finally:
        _BATCH.reset(token)


def _batch():
    current = _BATCH.get()
    live = config.get_live_settings()
    if current and live.revision > config.get_settings().revision:
        current.limit = min(current.limit, live.GITHUB_BATCH_RESCUES)
    return current


def claim_rescue(ticket):
    # Assign an ordinal before yielding, so two awaiting tasks cannot both
    # charge the final REST reservation. A reload can revoke higher ordinals.
    if current := _batch():
        if current.used >= current.limit:
            return False
        current.used += 1
        ticket.slot = current.used
    return True


_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, OverflowError)


_DATABASE = "github-budget.sqlite3"


@contextmanager
def _write():
    with shared.database_writer(_DATABASE, .5) as db:
        db.execute("CREATE TABLE IF NOT EXISTS calls (stamp REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS probe (owner TEXT PRIMARY KEY, expires REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY, "
                   "remaining INTEGER, reset REAL, pause REAL NOT NULL)")
        db.execute("INSERT OR IGNORE INTO limits VALUES (1,NULL,NULL,0)")
        now = time.time()
        db.execute("DELETE FROM calls WHERE stamp<=?", (now - 3600,))
        db.execute("DELETE FROM probe WHERE expires<=?", (now,))
        db.execute("UPDATE limits SET remaining=NULL, reset=NULL WHERE reset<=?", (now,))
        yield db, now


@dataclass
class Ticket:
    deadline: float
    slot: int = 0
    owner: str = field(default_factory=lambda: uuid.uuid4().hex)
    cancelled: Event = field(default_factory=Event)
    probe: bool = False
    position: int = 0
    remaining: int | None = None


def _limits():
    settings = config.get_settings()
    live = config.get_live_settings()
    cap, floor = settings.GITHUB_API_HOURLY_LIMIT, settings.GITHUB_API_RESERVE
    if live.revision > settings.revision:
        cap = min(cap, live.GITHUB_API_HOURLY_LIMIT)
        floor = max(floor, live.GITHUB_API_RESERVE)
    return cap, floor


def _blocked(ticket):
    if ticket.cancelled.is_set() or time.monotonic() >= ticket.deadline:
        return "deadline"
    if ticket.slot and (current := _batch()) and ticket.slot > current.limit:
        return "batch_limit"
    cap, floor = _limits()
    if ticket.position > cap:
        return "hour_limit"
    if ticket.remaining is not None and ticket.remaining <= floor:
        return "reserve"
    return None


def reserve(ticket=None):
    """Serialize reservations and recheck policy after any wait for the SQLite lock."""
    if not _limits()[0]:
        return "hour_limit"
    try:
        with _write() as (db, now):
            cap, floor = _limits()
            if ticket and (reason := _blocked(ticket)):
                return reason
            remaining, pause = db.execute("SELECT remaining,pause FROM limits WHERE id=1").fetchone()
            if pause > now:
                return "api_cooling"
            if remaining is not None and remaining <= floor:
                return "reserve"
            used = db.execute("SELECT count(*) FROM calls").fetchone()[0]
            if used >= cap:
                return "hour_limit"
            if ticket:
                # Without an upstream estimate, only one process should probe the
                # shared allowance. An abandoned probe expires at its deadline.
                if remaining is None:
                    if db.execute("SELECT 1 FROM probe LIMIT 1").fetchone():
                        return "waiting"
                ticket.position, ticket.remaining = used + 1, remaining
                if reason := _blocked(ticket):
                    return reason
                if remaining is None:
                    ticket.probe = True
                    db.execute("INSERT INTO probe VALUES (?,?)",
                               (ticket.owner, now + max(.1, ticket.deadline - time.monotonic())))
            db.execute("INSERT INTO calls VALUES (?)", (now,))
            db.execute("UPDATE limits SET remaining=remaining-1 WHERE id=1")
    except _ERRORS:
        return "ledger_error"
    return None


async def acquire(ticket):
    try:
        while True:
            if reason := _blocked(ticket):
                return reason
            reason = await asyncio.to_thread(reserve, ticket)
            if reason != "waiting":
                return reason or _blocked(ticket)
            await asyncio.sleep(min(.08, max(0, ticket.deadline - time.monotonic())))
    except asyncio.CancelledError:
        ticket.cancelled.set()
        raise


def finish(ticket):
    try:
        with _write() as (db, _):
            db.execute("DELETE FROM probe WHERE owner=?", (ticket.owner,))
    except _ERRORS:
        pass  # bounded lease also covers a crashed owner


def _number(value):
    try:
        n = int(value)
        return n if 0 <= n < 2**32 else None
    except (TypeError, ValueError, OverflowError):
        return None


def observe(headers, status, wait):
    """Only lower the estimate within a window, even if responses arrive out of order."""
    remaining = _number(headers.get("x-ratelimit-remaining"))
    reset = _number(headers.get("x-ratelimit-reset"))
    try:
        with _write() as (db, now):
            if remaining is not None and (reset is None or reset > now):
                db.execute("UPDATE limits SET remaining=min(coalesce(remaining,?),?), "
                           "reset=max(coalesce(reset,0),?) WHERE id=1",
                           (remaining, remaining, reset or now+3600))
            if status == 429 or (status == 403 and remaining == 0) or wait:
                until = now + (wait or 60)
                if remaining == 0 and reset:
                    until = max(until, reset)
                db.execute("UPDATE limits SET pause=max(pause,?) WHERE id=1", (until,))
    except _ERRORS:
        config.log("GitHub 匿名额度响应未能写入，已保留本地预占。")


def snapshot():
    """Read-only, without a separate rate-limit request to GitHub."""
    s = config.get_settings()
    data = dict(token_configured=bool(s.GITHUB_TOKEN), token_enabled=bool(config.github_token()),
                used_hour=0, hourly_limit=s.GITHUB_API_HOURLY_LIMIT,
                reserve=s.GITHUB_API_RESERVE, remaining=None, reset_at=None, pause_seconds=0)
    try:
        path = config.checked_database(_DATABASE)
        if not path.exists():
            return data
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
            now = time.time()
            data["used_hour"] = db.execute("SELECT count(*) FROM calls WHERE stamp>?", (now-3600,)).fetchone()[0]
            remaining, reset, pause = db.execute("SELECT remaining,reset,pause FROM limits WHERE id=1").fetchone()
            if reset and reset > now:
                data.update(remaining=remaining, reset_at=int(reset))
            data["pause_seconds"] = max(0, int(pause-now+.999))
    except _ERRORS:
        data["used_hour"] = None
    return data


def token_status(configured, enabled):
    if not configured:
        return "GITHUB_TOKEN 未配置"
    return "GITHUB_TOKEN 已启用" if enabled else "GITHUB_TOKEN 已配置但禁用"
