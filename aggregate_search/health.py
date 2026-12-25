"""进程内的上游网络故障暂停。按厂商和操作区分，独立于账号限流与用量。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import ceil
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

import httpx

from . import config
from .providers.base import NETWORK_ERROR, ProviderError

if TYPE_CHECKING:
    from .providers import CallRecord


@dataclass
class _State:
    revision: int
    failures: int = 0
    until: float | None = None
    probing: bool = False
    backoff: int = 0


_states: dict[tuple[str, str], _State] = {}
_lock = Lock()


def reset() -> None:
    """离线自测用，避免同一进程里的不同用例影响彼此。"""
    with _lock:
        _states.clear()


def _reason(state: _State) -> str:
    if state.probing:
        return "上游恢复探测中，暂不重复请求"
    if state.until is None:
        return ""
    left = ceil(state.until - monotonic())
    return f"连续网络故障，已暂停，约 {left} 秒后重试" if left > 0 else ""


def pause_reason(name: str, operation: str = "search") -> str:
    """只读，不占用恢复探测机会。"""
    settings = config.get_settings()
    if not settings.SOURCE_FAILURE_THRESHOLD or not settings.SOURCE_PAUSE_SECONDS:
        return ""
    with _lock:
        state = _states.get((name, operation))
        return _reason(state) if state and state.revision == settings.revision else ""


def is_network_failure(exc: Exception) -> bool:
    """本次补搜与跨请求暂停共用的故障判据，不包括限流、账号错误和本地拒绝。"""
    if isinstance(exc, ProviderError):
        return exc.sent and (exc.status == 408 or 500 <= exc.status < 600
                             or str(exc).startswith(NETWORK_ERROR))
    return isinstance(exc, (httpx.TransportError, TimeoutError, asyncio.TimeoutError))


def _state(key, settings):
    state = _states.get(key)
    if not state or state.revision != settings.revision:
        state = _State(settings.revision)
        if settings.revision == config.get_live_settings().revision:
            if len(_states) >= 512 and key[1].startswith("fetch:"):
                victim = next((k for k, v in _states.items()
                               if k[1].startswith("fetch:") and not v.probing), None)
                if victim:
                    _states.pop(victim)
            _states[key] = state
    return state


def _finish(key, state, failure, settings):
    # Ignore completions from before a pause, a successful probe or a config reload.
    if _states.get(key) is not state:
        return
    state.probing = False
    if failure is None:
        return
    if not failure:
        if state.until is not None:
            _states[key] = _State(state.revision)
        else:
            state.failures = 0
        return
    state.failures += 1
    if state.failures >= settings.SOURCE_FAILURE_THRESHOLD:
        delay = settings.SOURCE_PAUSE_SECONDS
        if key[1].startswith("fetch:"):
            delay = min(delay, 15)
        until = monotonic() + delay * 2 ** state.backoff
        _states[key] = _State(state.revision, state.failures, until, backoff=min(2, state.backoff + 1))


@asynccontextmanager
async def protect(name: str, operation: str, record: CallRecord | None = None, *, site: str = ""):
    """Separate slow destination sites from failures reaching the fetch provider itself."""
    settings = config.get_settings()
    if not settings.SOURCE_FAILURE_THRESHOLD or not settings.SOURCE_PAUSE_SECONDS:
        yield
        return
    key = (name, operation)
    local = (name, "fetch:" + site) if site and operation == "fetch" else None
    with _lock:
        state = _state(key, settings)
        scoped = _state(local, settings) if local else None
        for candidate in (state, scoped):
            if candidate and (reason := _reason(candidate)):
                raise ProviderError(reason, sent=False)
        for candidate in (state, scoped):
            if candidate:
                candidate.probing = candidate.until is not None

    failed = site_failed = None
    try:
        yield
        failed = site_failed = False
    except Exception as exc:
        if is_network_failure(exc):
            if scoped and (isinstance(exc, (asyncio.TimeoutError, httpx.ReadTimeout))
                           or "ReadTimeout" in str(exc)):
                site_failed = True
            else:
                failed = True
        elif isinstance(exc, ProviderError) and exc.sent:
            failed = site_failed = False
        raise
    except asyncio.CancelledError:
        if record is not None and record.timed_out and record.sent:
            failed = True
        raise
    finally:
        with _lock:
            _finish(key, state, failed, settings)
            if scoped:
                _finish(local, scoped, site_failed, settings)
