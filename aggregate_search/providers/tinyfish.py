"""TinyFish 的 TinySearch 与 TinyFetch，使用无版本号的 REST 端点。

https://docs.tinyfish.ai/tinysearch/api/search
https://docs.tinyfish.ai/tinyfetch/api/fetch
"""
from __future__ import annotations

import time

import httpx

from ..config import get_settings
from .base import (
    NETWORK_ERROR,
    FetchResult,
    ProviderError,
    SearchResult,
    _parse_retry_after,
    as_dict,
    as_items,
    expect_dict,
    fetch_error,
    strict_items,
    text_of,
    wants_domains,
    wants_excluded_domains,
    wants_time,
)

SEARCH_URL = "https://api.search.tinyfish.ai"
FETCH_URL = "https://api.fetch.tinyfish.ai"

_PAGE_ERRORS = {
    "target_http_error", "page_not_found", "target_unreachable", "timeout", "bot_blocked",
    "empty_content", "login_required", "content_too_large", "invalid_url", "invalid_redirect_url",
    "proxy_error", "conditional_unsupported", "selector_not_matched", "selector_unsupported",
}


async def _request(client: httpx.AsyncClient, key: str, method: str, url: str, **kwargs) -> dict:
    try:
        response = await client.request(
            method, url, headers={"X-API-Key": key}, timeout=get_settings().SEARCH_TIMEOUT, **kwargs
        )
    except httpx.HTTPError as exc:
        raise ProviderError(f"{NETWORK_ERROR}: {type(exc).__name__}") from exc
    status = response.status_code
    try:
        data = response.json()
    except ValueError as exc:
        if status == 200:
            raise ProviderError("tinyfish 响应不是 JSON") from exc
        data = {}
    if status != 200:
        error = as_dict(as_dict(data).get("error"))
        reason = as_dict(error.get("details")).get("reason")
        if status == 402 or (status == 429 and reason == "free_allowance_exhausted"):
            # 账户或组织共用每日额度，UTC 00:00 重置。短期重试或换 key 无益。
            raise ProviderError(
                f"tinyfish HTTP {status}：免费额度已用完，UTC 00:00 重置",
                status=status, retry_after=86400 - time.time() % 86400, retryable=False,
            )
        raise ProviderError(
            f"tinyfish HTTP {status}", status=status,
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
    return expect_dict(data, "tinyfish")


def validate_query(query: str) -> None:
    if len(query) > 2000:
        raise ProviderError("tinyfish 搜索词最多 2000 个字符", sent=False)


async def search(client: httpx.AsyncClient, key: str, query: str, max_results: int) -> list[SearchResult]:
    validate_query(query)
    params: dict[str, str | int] = {"query": query}
    # 两个过滤参数合计最多 1000 字符。放不下的列表交给本地完整校验，不截断域名。
    domains = ",".join(wants_domains())
    excluded = ",".join(wants_excluded_domains())
    if domains and len(domains) <= 1000:
        params["include_domains"] = domains
    if excluded and len(domains) + len(excluded) <= 1000:
        params["exclude_domains"] = excluded
    if minutes := wants_time("tinyfish"):
        params["recency_minutes"] = minutes
    data = await _request(client, key, "GET", SEARCH_URL, params=params)
    # TinySearch 只有页号，没有条数参数。只取首页，不为凑齐结果额外请求。
    return [
        SearchResult(
            source="tinyfish",
            url=text_of(item.get("url")),
            title=text_of(item.get("title")),
            snippet=text_of(item.get("snippet")),
            rank=i,
            published=text_of(item.get("date")),
        )
        for i, item in enumerate(strict_items(data, "tinyfish", "results")[:max_results])
    ]


async def fetch(client: httpx.AsyncClient, key: str, url: str) -> FetchResult:
    # 本地已有抓取缓存；发出请求时优先取实时内容。
    payload = {"urls": [url], "format": "markdown", "ttl": 0}
    data = await _request(client, key, "POST", FETCH_URL, json=payload)
    # HTTP 200 内的 errors[].status 属于目标页面，不能据此给账号换 key 或设冷却。
    if errors := as_items(data, "errors"):
        code = text_of(errors[0].get("error"))
        status = errors[0].get("status")
        detail = code if code in _PAGE_ERRORS else "未知错误"
        if isinstance(status, int) and 100 <= status <= 599:
            detail += f"（目标 HTTP {status}）"
        raise fetch_error(f"tinyfish 抓取失败：{detail}")
    items = strict_items(data, "tinyfish", "results")
    item = items[0] if items else {}
    markdown = item.get("text")
    if not isinstance(markdown, str) or not markdown.strip():
        raise fetch_error("tinyfish 抓取未返回 Markdown 正文")
    return FetchResult(provider="tinyfish", url=url, title=text_of(item.get("title")), content=markdown)
