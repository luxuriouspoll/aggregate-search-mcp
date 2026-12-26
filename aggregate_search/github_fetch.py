"""Bounded GitHub transports. All targets come from reading.github_targets."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import asdict, replace
from email.utils import parsedate_to_datetime
import json
import math
import random
import re
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from . import config, github_budget as budget, health, providers, shared
from .providers.base import FetchResult, ProviderError, redact

_RAW = "https://raw.githubusercontent.com/"
_API = "https://api.github.com/repos/"
_LIMIT = 2_000_000
_EVENTS = ContextVar("github_events", default=None)
_END = ContextVar("github_deadline", default=None)
_PAUSE = {}
_TRANSIENT = {"http_502", "http_503", "http_504", "network", "timeout", "max_conn"}
_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_VERSION = re.compile(r"v?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?")
_TERMINAL = {"oversize": "GitHub 文件超过 2 MB 上限", "binary": "GitHub 二进制文件不支持文本读取",
             "range_empty": "GitHub 所选行号范围没有可读文本",
             "token_revoked": "GitHub 认证配置已变化，已丢弃响应，未转发给第三方",
             "token_failed": "GitHub 认证请求未成功，未转发给第三方"}


def _terminal_code(attempts):
    if not attempts:
        return None
    last = attempts[-1]
    if last.get("code") in _TERMINAL:
        return last["code"]
    return "token_failed" if last.get("auth") == "key" and not last.get("ok") else None


def terminal_message(attempts):
    return _TERMINAL.get(_terminal_code(attempts))


def ttl(url):
    s = config.get_settings()
    if not s.FETCH_CACHE_TTL:
        return 0
    parts = urlsplit(url)
    tail = parts.path.strip("/").split("/")[2:]
    if parts.hostname == "github.com":
        if not tail:
            return s.GITHUB_BRANCH_TTL
        if tail[0] != "blob":
            return s.FETCH_CACHE_TTL
        tail = tail[1:]
    if not tail:
        return s.FETCH_CACHE_TTL
    if _COMMIT.fullmatch(tail[0]):
        return s.GITHUB_COMMIT_TTL
    if tail[:2] == ["refs", "tags"] or _VERSION.fullmatch(tail[0]):
        return s.GITHUB_TAG_TTL
    return s.GITHUB_BRANCH_TTL


def _rescue(targets):
    """Use an explicit ref. Never silently fall back to the default branch for a file."""
    parts = targets[0].removeprefix(_RAW).split("/")
    base = _API + "/".join(parts[:2])
    if len(targets) > 1:
        return base + "/readme"
    ref, path = parts[2], parts[3:]
    if ref == "refs" and path[0] in ("heads", "tags"):
        if len(path) < 3:
            return None
        ref, path = "/".join([ref, *path[:2]]), path[2:]
    # Raw handles slash-containing refs itself. Contents needs a boundary.
    # For nested paths only accept canonical default refs, revisions or version tags.
    short = ref.rsplit("/", 1)[-1]
    if (len(path) > 1 and short not in ("HEAD", "main", "master")
            and not _COMMIT.fullmatch(short) and not _VERSION.fullmatch(short)):
        return None
    return base + "/contents/" + "/".join(path) + "?ref=" + quote(unquote(ref), safe="")


def _wait(headers):
    raw = headers.get("retry-after", "")
    if not raw:
        return 0
    try:
        seconds = float(raw) if raw.isdigit() else parsedate_to_datetime(raw).timestamp() - time.time()
        return max(0, seconds) if math.isfinite(seconds) else 60
    except (ValueError, TypeError, OSError, OverflowError):
        return 60


def _event(channel, reason, *, auth="anon", **fields):
    events = _EVENTS.get()
    row = dict(p="github", channel=channel, auth=auth, ok=reason == "ok", code=reason, **fields)
    if reason != "ok":
        row["err"] = "GitHub " + reason
    if events is not None:
        events.append(row)


async def _request(client, target, channel):
    """REST only. Raw never takes a credential or a REST reservation."""
    if channel not in ("metadata", "contents") or not target.startswith(_API):
        raise ValueError("invalid GitHub REST endpoint")
    token = config.github_token()
    auth = "key" if token else "anon"
    end = _END.get() or time.monotonic() + config.get_settings().SEARCH_TIMEOUT
    ticket = budget.Ticket(end)
    if channel == "contents" and not budget.claim_rescue(ticket):
        _event(channel, "batch_limit", sent=False, auth=auth)
        return None, auth
    if token:
        try:
            if not providers.reserve_github_token():
                _event(channel, "batch_limit", sent=False, auth=auth)
                return None, auth
            text, _, _ = await _send(client, target, channel, token=token)
        except ProviderError:
            _event(channel, "token_failed", sent=False, auth=auth)
            return None, auth
        if text and token != config.github_token():
            _discard_revoked(_EVENTS.get())
            return None, auth
        return text, auth
    try:
        reason = await budget.acquire(ticket)
        if reason:
            _event(channel, reason, sent=False)
            return None, auth
        text, _, _ = await _send(client, target, channel)
        return text, auth
    finally:
        if ticket.probe:
            await asyncio.to_thread(budget.finish, ticket)


def _discard_revoked(attempts):
    """Keep the actual dispatch count, but never publish a stale authenticated reply."""
    if attempts is None:
        return
    if attempts and attempts[-1].get("auth") == "key":
        attempts[-1].update(ok=False, code="token_revoked", err="GitHub token_revoked")
    else:
        attempts.append(dict(p="github", channel="file", auth="key", ok=False, sent=False,
                             code="token_revoked", merged=True))


async def _send(client, target, channel, *, retry=False, token=""):
    is_api = channel != "raw"
    headers = {"Accept": "application/vnd.github.raw+json"} if channel == "contents" else {}
    options = {}
    if token:
        if not is_api or not target.startswith(_API) or token != config.github_token():
            raise ProviderError("GitHub 认证请求已取消", sent=False)
        headers["Authorization"] = "Bearer " + token
        options["extensions"] = {"aggregate_github_token": True}
    started = time.monotonic()
    sent = True
    reason, status, wait = "timeout", 0, 0
    data = bytearray()
    try:
        async with client.stream("GET", target, headers=headers, follow_redirects=False,
                                 timeout=config.get_settings().SEARCH_TIMEOUT, **options) as response:
            status = response.status_code
            wait = _wait(response.headers)
            if status != 200:
                reason = f"http_{status}"
                if status in (403, 503):
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk[:4096-len(data)])
                        if len(data) >= 4096:
                            break
                    if status == 503 and b"backend.max_conn reached" in data.lower():
                        reason = "max_conn"
                    if status == 403 and (response.headers.get("x-ratelimit-remaining") == "0"
                                          or wait or b"rate limit" in data.lower()):
                        wait = wait or 60
                        reason = "rate_limit"
            if is_api and not token:
                await asyncio.to_thread(budget.observe, response.headers, status, wait)
            if status == 200:
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > _LIMIT:
                        reason = "oversize"
                        break
                    if b"\x00" in chunk:
                        reason = "binary"
                        break
                    data.extend(chunk)
                else:
                    text = data.decode("utf-8-sig")
                    if channel == "metadata":
                        item = json.loads(text)
                        if not isinstance(item, dict):
                            raise ValueError()
                        title = item.get("title") or item.get("name") or item.get("tag_name")
                        if not isinstance(title, str) or not title.strip() or "body" not in item:
                            raise ValueError()
                        body = item["body"]
                        if body is not None and not isinstance(body, str):
                            raise ValueError()
                        text = f"# {title}" + (f"\n\n{body}" if body else "")
                    if text.strip():
                        reason = "ok"
                        return text, reason, wait
                    reason = "empty"
    except httpx.TimeoutException:
        reason = "timeout"
    except httpx.HTTPError:
        reason = "network"
    except ProviderError as exc:
        sent = exc.sent
        reason = "oversize" if "字节上限" in str(exc) else "network"
    except (ValueError, RecursionError):
        reason = "invalid_text"
    finally:
        _event(channel, reason, auth="key" if token else "anon", status=status, retry=retry,
               sent=sent, ms=int((time.monotonic()-started)*1000))
    return None, reason, wait


async def _raw(client, targets):
    settings = config.get_settings()
    scope = (config.CONFIG_DIR, settings.revision)
    def paused():
        if time.monotonic() < _PAUSE.get(scope, 0):
            _event("raw", "cooldown", sent=False)
            return True
        return False

    if paused():
        return None, True
    try:
        async with health.protect("github", "raw"):
            for target in targets:
                if paused():
                    return None, True
                text, reason, wait = await _send(client, target, "raw")
                if reason in {"http_502", "http_503", "http_504"} and not wait:
                    await asyncio.sleep(random.uniform(.15, .35))
                    if paused():
                        return None, True
                    text, reason, wait = await _send(client, target, "raw", retry=True)
                if text is not None:
                    return text, False
                if reason == "http_404":
                    continue
                if reason in ("http_429", "max_conn") or wait:
                    until = time.monotonic() + (wait or (10 if reason == "max_conn" else 60))
                    if settings.revision == config.get_live_settings().revision:
                        _PAUSE[scope] = max(_PAUSE.get(scope, 0), until)
                        for old in list(_PAUSE):
                            if old != scope and _PAUSE[old] < time.monotonic():
                                _PAUSE.pop(old, None)
                if reason in _TRANSIENT:
                    raise ProviderError("GitHub Raw", status=503)
                return None, reason in ("http_429", "rate_limit")
    except ProviderError as exc:
        if not exc.sent:
            _event("raw", "cooldown", sent=False)
        return None, True
    return None, len(targets) > 1


async def read(url, plan):
    targets, title, lines, metadata = plan
    auth = "anon"
    async with providers.client_for("github") as client:
        if metadata:
            text, auth = await _request(client, targets[0], "metadata")
            if text:
                title = text.partition("\n")[0].removeprefix("# ")
        else:
            # A stalled Raw request must leave time for REST within the shared deadline.
            deadline = _END.get()
            try:
                if deadline is None:
                    text, rescue = await _raw(client, targets)
                else:
                    text, rescue = await asyncio.wait_for(_raw(client, targets),
                                                         max(0, deadline-time.monotonic()) * .6)
            except asyncio.TimeoutError:
                text, rescue = None, True
            if rescue and (deadline is None or deadline-time.monotonic() > .1):
                endpoint = _rescue(targets)
                if not endpoint:
                    _event("contents", "ambiguous_ref", sent=False)
                else:
                    text, auth = await _request(client, endpoint, "contents")
    if not text:
        return None
    result = FetchResult("github", url, redact(title), redact(text), auth)
    return result if _EVENTS.get() is not None else select(result, url, lines)


def select(result, url, lines):
    content = result.content
    if lines:
        # Source lines end with LF. Keep CRLF and don't split on form feeds.
        start, stop = lines
        rows = content.split("\n")
        content = "\n".join(rows[start:stop])
        if start < stop < len(rows):
            content += "\n"
    if not content.strip():
        return None
    cap = config.get_settings().FETCH_CACHE_MAX_CHARS
    return replace(result, url=url, content=content[:cap], truncated=len(content) > cap)


async def obtain(url, plan, deadline, reader, attempts, get_memory, put_memory):
    """Cache a verified complete file once and slice only at the caller boundary."""
    targets, _, lines, _ = plan
    base = url.partition("#")[0]
    lifetime = ttl(url)
    key = shared.identity("github", targets)
    doc = get_memory(key, lifetime) if lifetime else None

    async def download():
        events = _EVENTS.set(attempts)
        end = _END.set(deadline)
        try:
            result = await reader(base)
            if result and result.auth == "key" and not config.github_token():
                _discard_revoked(attempts)
                return None
            if result and (result.url != base or result.provider != "github" or result.truncated
                           or result.auth not in ("anon", "key")):
                raise ProviderError("GitHub 文件来源或完整性无法核实")
            return result
        finally:
            _END.reset(end)
            _EVENTS.reset(events)

    def encode(result):
        if (result and result.auth == "anon" and result.provider == "github"
                and not result.truncated and result.content):
            return asdict(result)
        return None

    def decode(data):
        from .reading import github_targets

        result = FetchResult(**data)
        if (not isinstance(result.title, str) or not isinstance(result.content, str)
                or not isinstance(result.url, str) or encode(result) is None):
            raise ValueError()
        cached = github_targets(result.url)
        if not cached or cached[0] != targets or cached[2] or len(result.content.encode("utf8")) > _LIMIT:
            raise ValueError("cached GitHub file does not match request")
        return result

    async def resolve():
        if config.github_token() and plan[3]:
            value, disk = await download(), False
        else:
            disk_key = shared.disk_identity("github", targets)
            value, disk = await shared.cached(disk_key, download, deadline, lifetime, encode, decode)
        # The owner's attempts list is local to its task. Propagate hard stops
        # without duplicating its HTTP statistics for every waiting line range.
        code = _terminal_code(attempts) if value is None else None
        return value, disk, code or "joined"

    if doc is not None:
        source = "内存"
    elif lifetime:
        (doc, disk, code), joined = await shared.once(key, resolve, deadline)
        if joined and doc is None:
            attempts.append(dict(p="github", channel="file", auth="anon", ok=False,
                                 sent=False, code=code, merged=True))
        source = "共享" if disk else "合并" if joined else ""
        if doc and doc.auth == "anon" and not source:
            put_memory(key, doc)
    else:
        doc, source = await download(), ""
    if not doc:
        return None, "", ""
    if doc.auth == "key" and not config.github_token():
        _discard_revoked(attempts)
        return None, "", ""
    selected = select(doc, url, lines)
    notice = ""
    if selected and lines:
        count = doc.content.count("\n") + int(not doc.content.endswith("\n"))
        if lines[1] > count:
            notice = f"请求范围超出文件末尾，文件共 {count} 行，仅展示实际存在的行。"
    if not selected:
        attempts.append({"p": "github", "channel": "file", "auth": "anon", "ok": False,
                         "sent": False, "code": "range_empty", "err": "GitHub 行号超出内容范围"})
    return selected, source, notice
