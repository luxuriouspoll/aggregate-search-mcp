"""本地调用日志与用量上限，均位于本机配置目录。

- usage.jsonl：每次 web_search / web_fetch 一行（各家用量、耗时与条数）
- state.db：各 key 的当日 / 当月用量；带 key 的调用在发送前预占

上限是本机的保守保护，不能替代厂商控制台的额度告警。
"""
from __future__ import annotations

import json
import os
import threading
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from . import config, store
from .config import USAGE_LOG_FILE, ensure_home, log
from .runtime_info import CLIENTS as _CLIENTS

# 匿名调用没有 key，统一记在这个桶里：只统计，不设上限
ANON = "anon"
ACCOUNTING_UNAVAILABLE = "本地用量暂无法确认"

_LOCK = threading.RLock()
_WARNED: set[str] = set()


def _warn_once(tag: str, message: str) -> None:
    if tag not in _WARNED:
        _WARNED.add(tag)
        log(message)


# ---- 计数器 ----


def count_call(provider: str, fp: str) -> None:
    """尽力记录一次调用。匿名调用传 ANON；key 池在返回 key 前已经预占，不再调用此函数。"""
    day, month = store.periods()
    store.increment_counters([("day", day, provider, fp, 1), ("month", month, provider, fp, 1)])


def used(provider: str, fp: str) -> tuple[int, int]:
    """（今日已用，本月已用）。展示用的容错值，不用于预占。"""
    day, month = store.read_provider_state(provider, cooldowns=False).used(fp)
    return day or 0, month or 0


def limits_for(provider: str, *, reservation: bool = False) -> tuple[int, int]:
    """（每日上限，每月上限），0 表示不限。预占时兼顾热加载后收紧的额度。"""
    settings = config.get_settings()
    daily = settings.DAILY_LIMITS.get(provider, 0)
    monthly = settings.MONTHLY_LIMITS.get(provider, 0)
    if reservation:
        live = config.get_live_settings()
        if live.revision > settings.revision:
            live_daily = live.DAILY_LIMITS.get(provider, 0)
            live_monthly = live.MONTHLY_LIMITS.get(provider, 0)
            daily = min(daily, live_daily) if daily and live_daily else daily or live_daily
            monthly = min(monthly, live_monthly) if monthly and live_monthly else monthly or live_monthly
    return daily, monthly


def limit_reason(counts: tuple[int | None, int | None], limits: tuple[int, int]) -> str:
    daily, monthly = limits
    today, month = counts
    if not (daily or monthly):
        return ""
    if daily and today is not None and today >= daily:
        return f"今日已用 {today}/{daily}"
    if monthly and month is not None and month >= monthly:
        return f"本月已用 {month}/{monthly}"
    if today is None or month is None:
        return ACCOUNTING_UNAVAILABLE
    return ""


def limit_reached(provider: str, fp: str) -> str:
    """到量或无法可靠记账时返回原因；匿名调用不受上限限制。"""
    limits = limits_for(provider)
    if fp == ANON or not any(limits):
        return ""
    state = store.read_provider_state(provider, cooldowns=False)
    return limit_reason(state.used(fp), limits)


def today_counts(provider: str) -> tuple[int, int]:
    """（今日匿名请求数，今日带 key 请求数）。"""
    state = store.read_provider_state(provider, cooldowns=False)
    anon = state.daily.get(ANON) or 0
    return anon, sum(value or 0 for value in state.daily.values()) - anon


# ---- 使用记录 ----

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


_BATCH = ContextVar("batch_info", default=None)


def _client():
    from . import runtime_info
    if runtime_info.TRANSPORT == "cli":
        return "cli"
    try:
        from .server import mcp
        name = mcp.get_context().request_context.session.client_params.clientInfo.name.lower()
    except (LookupError, RuntimeError, ValueError, AttributeError, TypeError):
        name = ""
    # Never record raw client names, executable paths, or host-supplied identifiers.
    fallback = runtime_info.client_host(runtime_info.HOST)
    return next((c for c in _CLIENTS if c in name), fallback)


@contextmanager
def batch_item(identifier, queue_ms):
    item = {"batch_id": identifier, "queue_ms": queue_ms}
    token = _BATCH.set(item)
    try:
        yield item
    finally:
        _BATCH.reset(token)


def _reason(call):
    if call.get("p") == "github":
        code = call.get("code")
        if code in ("cooldown", "api_cooling"):
            return "paused"
        if code in ("hour_limit", "batch_limit", "reserve", "ledger_error"):
            return "quota"
        if code in ("max_conn", "network"):
            return "network"
        if code == "rate_limit":
            return "rate_limit"
    text = str(call.get("err", "")).lower()
    for category, patterns in (
        ("paused", ("暂停", "探测中")), ("rate_limit", ("429", "限流", "rate limit")),
        ("timeout", ("timeout", "超时", "时限")), ("network", ("网络", "connecterror")),
        ("quota", ("预算", "上限", "额度")), ("denied", ("401", "403")),
        ("not_found", ("404",)), ("empty", ("为空",)),
    ):
        if any(p in text for p in patterns):
            return category
    return "upstream" if call.get("sent", True) else "skipped"


_FETCH_FLAGS = ("explicit", "free_only", "continued")
_CACHE_LEVELS = ("memory", "shared", "merged")
_MISS_REASONS = (
    "not_cached", "disabled", "expired", "shared_off", "query", "fragment", "incompatible",
    "provider_mismatch", "github_direct", "rejected", "deadline", "internal",
)


def _fetch_metrics(events):
    """Count each unique batch page once. Never echo a stored diagnostic as a label."""
    flags, hits, misses = Counter(), Counter(), Counter()
    pages = 0
    for event in events:
        if event.get("tool") != "web_fetch":
            continue
        pages += 1
        for name in _FETCH_FLAGS:
            if event.get(name) is True:
                flags[name] += 1
        if event.get("cache_hit") is True:
            level = event.get("cache_level")
            hits[level if level in _CACHE_LEVELS else "unknown"] += 1
        else:
            reason = event.get("cache_miss_reason")
            misses[reason if reason in _MISS_REASONS else "unknown"] += 1
    return {"pages": pages, **{k: flags[k] for k in _FETCH_FLAGS},
            "cache_levels": dict(hits), "miss_reasons": dict(misses)}


def _fetch_summary(stats):
    def counts(entries):
        return "、".join(f"{k} {v}" for k, v in sorted(entries.items())) or "无"

    return [
        f"抓取 {stats['pages']} 页，点名后端 {stats['explicit']}，强制匿名 {stats['free_only']}，"
        f"分段续读 {stats['continued']}",
        "缓存命中层级 " + counts(stats["cache_levels"]),
        "未命中原因 " + counts(stats["miss_reasons"]),
    ]


def _event(event, details):
    event = dict(event, client=_client())
    if event.get("tool") == "web_fetch":
        for key in _FETCH_FLAGS:
            if type(event.get(key)) is not bool:
                event.pop(key, None)
        if event.get("cache_level") not in (*_CACHE_LEVELS, "none"):
            event.pop("cache_level", None)
        if event.get("cache_hit") or event.get("cache_miss_reason") not in _MISS_REASONS:
            event.pop("cache_miss_reason", None)
    if (item := _BATCH.get()) is not None:
        event.update(batch_id=item["batch_id"], queue_ms=item["queue_ms"])
        item["logged"] = True
    if not details:
        event.pop("query", None)
        event.pop("url", None)
    for field in ("calls", "attempts"):
        if field not in event:
            continue
        rows = []
        for entry in event[field]:
            row = dict(entry)
            if not row.get("ok") and not row.get("early") and not row.get("cached"):
                row["reason"] = _reason(row)
            if not details:
                row.pop("err", None)
                row.pop("k", None)
            rows.append(row)
        event[field] = rows
    return event


def log_event(event: dict) -> None:
    """追加一行使用记录。写失败不影响搜索。"""
    settings = config.get_settings()
    live = config.get_live_settings()
    if not settings.USAGE_LOG or (live.revision > settings.revision and not live.USAGE_LOG):
        return
    event = _event(event, settings.USAGE_LOG_DETAILS and live.USAGE_LOG_DETAILS)
    line = json.dumps({"ts": now_iso(), **event}, ensure_ascii=False)
    with _LOCK:
        try:
            ensure_home()
            USAGE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            try:
                too_big = USAGE_LOG_FILE.stat().st_size > settings.USAGE_LOG_MAX_MB * 1024 * 1024
            except OSError:
                too_big = False
            if too_big:
                # 只留一份旧文件，避免记录无限增长
                os.replace(USAGE_LOG_FILE, USAGE_LOG_FILE.with_name(USAGE_LOG_FILE.name + ".1"))
            with open(USAGE_LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            _warn_once("log", f"使用记录写入失败: {exc}")


def read_events(days: int = 7) -> list[dict]:
    now = datetime.now().astimezone()
    # 超出 Python 日期表示范围的查询也只需读取已保留的记录。
    since = now - timedelta(days=min(max(1, days), now.toordinal() - 1))
    events: list[dict] = []
    for path in (USAGE_LOG_FILE.with_name(USAGE_LOG_FILE.name + ".1"), USAGE_LOG_FILE):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                event = json.loads(line)
                stamp = datetime.fromisoformat(event["ts"])
                if stamp.tzinfo is None:
                    stamp = stamp.astimezone()  # 没带时区的按本地时间算
                recent = stamp >= since
            except (ValueError, KeyError, TypeError, OverflowError, OSError):
                continue
            if recent:
                events.append(event)
    return events


def _used_key(call: dict) -> bool:
    """这条调用记录是否真的发出过带 key 的请求。旧版记录没有 keys 字段，按用过算。"""
    return call.get("auth") == "key" and call.get("keys", 1) > 0


def summarize(days: int = 7, recent: int = 10) -> str:
    """把使用记录汇总成一段 Markdown：各家调用次数、成功率、耗时和补搜比例。"""
    events = read_events(days)
    searches = [e for e in events if e.get("tool") == "web_search"]
    fetches = [e for e in events if e.get("tool") == "web_fetch"]
    lines = [f"## 近 {days} 天使用记录", "", f"记录文件: {USAGE_LOG_FILE}", ""]
    if not events:
        lines.append("（还没有记录。搜索或抓取一次后再来看。）")
        return "\n".join(lines)

    if searches:
        for event in searches:
            calls = event.get("calls")
            event["calls"] = (
                [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []
            )
        auto_escalated = sum(1 for e in searches if e.get("mode") == "auto" and e.get("escalated"))
        asked_escalated = sum(1 for e in searches if e.get("mode") == "escalate" and e.get("escalated"))
        keyed = sum(1 for e in searches if any(_used_key(c) for c in e["calls"]))
        rated = [e for e in searches if e.get("gate") in ("pass", "fail")]
        passed = sum(1 for e in rated if e.get("gate") == "pass")
        avg_ms = sum(e.get("elapsed_ms", 0) for e in searches) / len(searches)
        modes: dict[str, int] = {}
        for event in searches:
            modes[event.get("mode", "?")] = modes.get(event.get("mode", "?"), 0) + 1
        lines += [
            "### 搜索",
            f"- 共 {len(searches)} 次；模式分布: "
            + "，".join(f"{mode} {count}" for mode, count in sorted(modes.items())),
            f"- 动用过账号 key 的搜索: {keyed} 次（{keyed * 100 // len(searches)}%）；"
            f"其中 auto 自动补搜 {auto_escalated} 次，escalate 主动补搜 {asked_escalated} 次",
            f"- 本地门禁通过: {passed} 次（{passed * 100 // max(1, len(rated))}%）；"
            f"平均耗时 {avg_ms / 1000:.1f} 秒",
            "",
            "| 厂商 | 调用 | 匿名 | 带 key | 有结果 | 空结果 | 失败 | 平均耗时 | 平均条数 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        stats: dict[str, dict] = {}
        for event in searches:
            for call in event.get("calls", []):
                if call.get("sent") is False or call.get("early"):
                    continue  # 没发出请求（key 冷却 / 到量），不计入调用次数
                row = stats.setdefault(call.get("p", "?"), {
                    "n": 0, "anon": 0, "key": 0, "hit": 0, "empty": 0, "fail": 0, "ms": 0, "items": 0,
                })
                row["n"] += 1
                row["key" if _used_key(call) else "anon"] += 1
                row["ms"] += call.get("ms", 0)
                if not call.get("ok"):
                    row["fail"] += 1
                elif call.get("n", 0):
                    row["hit"] += 1
                    row["items"] += call.get("n", 0)
                else:
                    row["empty"] += 1
        for name, row in sorted(stats.items(), key=lambda kv: -kv[1]["n"]):
            avg_items = row["items"] / row["hit"] if row["hit"] else 0
            lines.append(
                f"| {name} | {row['n']} | {row['anon']} | {row['key']} | {row['hit']} | "
                f"{row['empty']} | {row['fail']} | {row['ms'] / row['n'] / 1000:.1f}s | {avg_items:.1f} |"
            )
        lines.append("")

    if fetches:
        backends: dict[str, int] = {}
        for event in fetches:
            name = event.get("backend") or "失败"
            backends[name] = backends.get(name, 0) + 1
        lines += [
            "### 抓取",
            f"- 共 {len(fetches)} 次；最终成功的后端: "
            + "，".join(f"{name} {count}" for name, count in sorted(backends.items(), key=lambda kv: -kv[1])),
            "",
        ]

        lines.extend("- " + item for item in _fetch_summary(_fetch_metrics(fetches)))
        lines.append("")

    if searches and recent > 0 and config.get_settings().USAGE_LOG_DETAILS:
        from .providers.base import redact

        lines.append(f"### 最近 {min(recent, len(searches))} 次搜索")
        for event in searches[-recent:]:
            used_keys = [c.get("p", "?") for c in event["calls"] if _used_key(c)]
            # 旧记录写入时可能还没有配置当前凭据，展示前再脱敏一次。
            preview = " ".join(redact(str(event.get("query", ""))).split())[:60]
            lines.append(
                f"- {event.get('ts', '')[:19]} ｜ {event.get('mode', '?')} ｜ "
                f"{event.get('elapsed_ms', 0) / 1000:.1f}s ｜ "
                + ("key: " + ",".join(used_keys) if used_keys else "零 key")
                + f" ｜ {preview}"
            )
    return "\n".join(lines)


def _metric(value) -> int | float | None:
    # 排除 bool、NaN、无穷和坏日志中的离谱数值。
    return value if type(value) in (int, float) and 0 <= value < (1 << 63) else None


def _github_metrics(stats, event):
    calls = [item for item in event.get("attempts") or [] if isinstance(item, dict) and item.get("p") == "github"]
    if not calls and event.get("backend") != "github":
        return
    stats["pages"] += 1
    if event.get("cache_hit"):
        stats["cache_hits"] += 1
    if event.get("backend") == "github":
        stats["direct_pages"] += 1
    elif event.get("backend"):
        stats["fallback_ok"] += 1
    else:
        stats["failed_pages"] += 1
    if any(isinstance(item, dict) and item.get("p") != "github" and item.get("sent", True)
           for item in event.get("attempts") or []):
        stats["fallback_pages"] += 1
    for item in calls:
        if item.get("merged"):
            stats["joined_failures"] += 1
            continue
        channel = item.get("channel")
        if channel not in ("raw", "contents", "metadata"):
            channel = "other"
        if item.get("sent") is False:
            stats["skipped"] += 1
        else:
            stats[channel + "_requests"] += 1
            stats[channel + "_ok"] += int(item.get("ok") is True)
            if channel in ("contents", "metadata"):
                stats["token_requests" if item.get("auth") == "key" else "anonymous_api_requests"] += 1
        if item.get("retry"):
            stats["retries"] += 1
        status = item.get("status")
        if type(status) is int and 300 <= status <= 599:
            stats[f"http_{status}"] += 1
        reason = item.get("code")
        if reason in ("max_conn", "cooldown", "timeout", "network", "oversize", "binary", "empty",
                      "invalid_text", "hour_limit", "batch_limit", "ledger_error", "reserve",
                      "api_cooling", "range_empty", "ambiguous_ref", "deadline", "token_revoked", "token_failed"):
            # "reserve" in the ledger snapshot is a configured floor, not an event count.
            stats["reserve_skips" if reason == "reserve" else reason] += 1


def report(days=7):
    """Aggregate only. Never return historical previews, raw error messages or addresses."""
    from .providers import REGISTRY
    clients, providers = defaultdict(Counter), defaultdict(Counter)
    failures, batches, totals = Counter(), Counter(), Counter()
    from . import github_budget
    github = Counter()
    events = read_events(days)
    for event in events:
        client = event.get("client")
        client = client if client in (*_CLIENTS, "cli", "other") else "unknown"
        row = clients[client]
        tool = event.get("tool")
        if tool == "web_fetch_batch":
            batches["total"] += 1
            row["batches"] += 1
            for key in ("requested", "unique", "failed", "elapsed_ms", "reserved"):
                batches[key] += _metric(event.get(key)) or 0
            batches["peak"] = max(batches["peak"], _metric(event.get("peak")) or 0)
            continue
        if tool not in ("web_search", "web_fetch"):
            continue
        kind = "searches" if tool == "web_search" else "pages"
        if tool == "web_fetch" and isinstance(event.get("attempts", []), list):
            _github_metrics(github, event)
        row[kind] += 1
        totals[kind] += 1
        if event.get("cache_hit"):
            row["cache_hits"] += 1
            totals["cache_hits"] += 1
        if event.get("merged"):
            row["merged"] += 1
            totals["merged"] += 1
        if tool == "web_search" and event.get("delivered") == 0:
            row["empty_searches"] += 1
            totals["empty_searches"] += 1
        if event.get("batch_id"):
            batches["queue_ms"] += _metric(event.get("queue_ms")) or 0
        if tool == "web_fetch" and not event.get("backend"):
            row["failed_pages"] += 1
            totals["failed_pages"] += 1
            if not event.get("attempts"):
                reason = event.get("failure")
                failures[reason if reason in ("deadline", "rejected", "internal") else "no_attempt"] += 1
        calls = event.get("calls", event.get("attempts", []))
        for call in calls if isinstance(calls, list) else []:
            if not isinstance(call, dict):
                continue
            if call.get("cached") or call.get("merged"):
                continue
            name = call.get("p")
            if not isinstance(name, str) or name not in REGISTRY and name != "github":
                name = "other"
            stats = providers[name]
            if call.get("early"):
                stats["early"] += 1
                continue
            if not call.get("ok"):
                reason = call.get("reason") or _reason(call)
                if reason not in ("paused", "rate_limit", "timeout", "network", "quota",
                                  "denied", "not_found", "empty", "skipped"):
                    reason = "upstream"
                failures[reason] += 1
                stats[reason] += 1
            if call.get("sent") is False:
                stats["not_sent"] += 1
                continue
            keys = (_metric(call.get("keys", 1)) or 0) if call.get("auth") == "key" else 0
            stats["attempts"] += 1
            stats["ok" if call.get("ok") else "failed"] += 1
            stats["keys"] += keys
            stats["ms"] += _metric(call.get("ms")) or 0
            row["keys"] += keys
            totals["keys"] += keys
    for channel in ("raw", "contents", "metadata"):
        if github[channel + "_requests"]:
            github[channel + "_success_pct"] = round(
                100 * github[channel + "_ok"] / github[channel + "_requests"], 1)
    if github["pages"]:
        github["cache_hit_pct"] = round(100 * github["cache_hits"] / github["pages"], 1)
    return {"days": max(days, 1), "totals": dict(totals), "clients": dict(clients),
            "github": {**github, **github_budget.snapshot()}, "fetch": _fetch_metrics(events),
            "providers": dict(providers), "batches": dict(batches), "failures": dict(failures)}


def format_report(data, sections):
    lines = [f"近 {data['days']} 天 · 抓取按网址计数，失败分类包含已回退和跳过的尝试"]
    labels = {"clients": "客户端", "providers": "厂商", "failures": "失败与跳过", "batches": "批次",
              "github": "GitHub 直取与 API（匿名额度为当前估计）", "fetch": "抓取与缓存"}
    for key in sections:
        lines.append(f"\n[{labels[key]}]")
        if key == "fetch":
            lines.extend(_fetch_summary(data["fetch"]))
            continue
        if key == "github":
            from .github_budget import token_status
            g = data[key]
            lines.append(token_status(g["token_configured"], g["token_enabled"]))
            for channel, label in (("raw", "Raw"), ("contents", "Contents / README 补救"),
                                   ("metadata", "Issue / PR / Release")):
                ratio = g.get(channel + "_success_pct")
                if ratio is None:
                    lines.append(f"{label} 暂无请求")
                else:
                    lines.append(f"{label} 成功 {g[channel+'_ok']}/{g[channel+'_requests']}（{ratio}%）")
            remaining = g["remaining"] if g["remaining"] is not None else "未知"
            lines.append(f"缓存命中 {g.get('cache_hits', 0)}/{g.get('pages', 0)} 页"
                         f"（{g.get('cache_hit_pct', 0)}%），重试 {g.get('retries', 0)}，"
                         f"第三方回退 {g.get('fallback_pages', 0)}，最终失败 {g.get('failed_pages', 0)}")
            used = g["used_hour"] if g["used_hour"] is not None else "不可用"
            lines.append(f"REST 请求：匿名 {g.get('anonymous_api_requests', 0)} 次，"
                         f"Token {g.get('token_requests', 0)} 次")
            lines.append(f"匿名 API 最近一小时本地预占 {used}/{g['hourly_limit']}，"
                         f"上游剩余估计 {remaining}，预留 {g['reserve']}，暂停 {g['pause_seconds']} 秒")
            if g.get("reserve_skips"):
                lines.append(f"因预留额度跳过 {g['reserve_skips']} 次")
            if g["reset_at"]:
                lines.append(f"上游窗口重置时间 {datetime.fromtimestamp(g['reset_at']).astimezone().isoformat()}")
            for name, count in sorted(g.items()):
                if name not in ("token_configured", "token_enabled", "used_hour", "hourly_limit", "remaining", "reserve", "reset_at", "pause_seconds",
                                "pages", "direct_pages", "fallback_pages", "fallback_ok", "failed_pages",
                                "cache_hits", "retries", "reserve_skips") and not name.endswith(("_requests", "_ok", "_pct")):
                    lines.append(f"{name}  {count}")
            continue
        for name, values in sorted(data[key].items()):
            if isinstance(values, dict):
                values = "  ".join(f"{k}={v}" for k, v in values.items())
            lines.append(f"{name}  {values}")
        if not data[key]:
            lines.append("暂无记录")
    return "\n".join(lines)


def provider_stats(days: int = 7) -> dict[str, dict]:
    """只汇总已发送的搜索。真正空结果既不奖励也不惩罚，`filtered` 不改写原始 `n`。

    `calls` 包含 `empty`；`hit_rate`/`failure_rate` 只以命中和失败为分母。
    保留旧 `ok`（命中次数）、`fail`、`ms`（总耗时）、`ok_rate`；后者同 `hit_rate`。
    `avg_ms` 只使用命中且耗时合法的样本；`latency_samples` 为 0 时 `avg_ms` 为 0。
    """
    stats: dict[str, dict] = {}
    for event in read_events(days):
        if event.get("tool") != "web_search":
            continue
        calls = event.get("calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict) or call.get("sent") is False or call.get("early"):
                continue
            name = str(call.get("p") or "")
            if not name:
                continue
            row = stats.setdefault(name, {
                "calls": 0, "ok": 0, "empty": 0, "fail": 0, "ms": 0,
                "hit_ms": 0, "latency_samples": 0,
            })
            row["calls"] += 1
            elapsed = _metric(call.get("ms"))
            if elapsed is not None:
                row["ms"] += elapsed
            if call.get("ok") is not True:
                row["fail"] += 1
            elif (_metric(call.get("n")) or 0) > 0:
                row["ok"] += 1
                if elapsed is not None:
                    row["hit_ms"] += elapsed
                    row["latency_samples"] += 1
            else:
                row["empty"] += 1
    for row in stats.values():
        decisive = row["ok"] + row["fail"]
        row["ok_rate"] = row["hit_rate"] = row["ok"] / decisive if decisive else 0.0
        row["failure"] = row["fail"]
        row["failure_rate"] = row["fail"] / decisive if decisive else 0.0
        samples = row["latency_samples"]
        hit_ms = row.pop("hit_ms")
        row["avg_ms"] = hit_ms / samples if samples else 0.0
    return stats
