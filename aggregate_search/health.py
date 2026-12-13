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


@asynccontextmanager
async def protect(name: str, operation: str, record: CallRecord | None = None):
    """在匿名计数和账号预占之前判断，网络失败不会回退到同一家的其它 key。"""
    settings = config.get_settings()
    if not settings.SOURCE_FAILURE_THRESHOLD or not settings.SOURCE_PAUSE_SECONDS:
        yield
        return
    key = (name, operation)
    with _lock:
        state = _states.get(key)
        if not state or state.revision != settings.revision:
            state = _State(settings.revision)
            # 热加载前启动的请求可能此时才排到调用，不得覆盖新配置的状态。
            if settings.revision == config.get_live_settings().revision:
                _states[key] = state
        if reason := _reason(state):
            raise ProviderError(reason, sent=False)
        state.probing = state.until is not None

    failed = None
    try:
        yield
        failed = False
    except Exception as exc:
        if is_network_failure(exc):
            failed = True
        elif isinstance(exc, ProviderError) and exc.sent:
            failed = False  # 已收到非网络错误的响应，打断连续故障计数。
        raise
    except asyncio.CancelledError:
        # 搜索调度器在总时限到达时显式标记，避免依据事件循环的定时误差猜测。
        # 抓取在 wait_for 外层拦截 TimeoutError。主动取消只释放探测资格。
        if record is not None and record.timed_out and record.sent:
            failed = True
        raise
    finally:
        with _lock:
            if _states.get(key) is state:
                state.probing = False
                if failed:
                    state.failures += 1
                    if state.failures >= settings.SOURCE_FAILURE_THRESHOLD:
                        # 换掉状态对象，旧请求的迟到结果不能解除或延长这次暂停。
                        until = monotonic() + settings.SOURCE_PAUSE_SECONDS
                        _states[key] = _State(state.revision, state.failures, until)
                elif failed is False:
                    state.failures = 0
                    state.until = None
