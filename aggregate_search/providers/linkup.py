"""Linkup 原始文本搜索与 Markdown 抓取。

https://docs.linkup.so/pages/documentation/endpoints/search/reference
https://docs.linkup.so/pages/documentation/endpoints/fetch/reference
"""
from __future__ import annotations

import httpx

from .base import (
    FetchResult,
    ProviderError,
    SearchResult,
    post_json,
    strict_items,
    text_of,
    wants_domains,
    wants_excluded_domains,
    wants_time,
)

SEARCH_URL = "https://api.linkup.so/v1/search"
FETCH_URL = "https://api.linkup.so/v1/fetch"


async def search(client: httpx.AsyncClient, key: str, query: str, max_results: int) -> list[SearchResult]:
    limit = min(max_results, 20)
    payload = {"q": query, "depth": "fast", "outputType": "searchResults", "maxResults": limit}
    if domains := wants_domains():
        payload["includeDomains"] = list(domains)
    if excluded := wants_excluded_domains():
        payload["excludeDomains"] = list(excluded)
    if start := wants_time("linkup"):
        payload["fromDate"] = start

    data = await post_json(client, SEARCH_URL, key=key, payload=payload)
    return [
        SearchResult(
            source="linkup",
            url=text_of(item.get("url")),
            title=text_of(item.get("name")),
            snippet=text_of(item.get("content")),
            rank=i,
            published=text_of(item.get("publishedAt")),
        )
        for i, item in enumerate(strict_items(data, "linkup", "results")[:limit])
        if item.get("type", "text") == "text"
    ]


async def fetch(client: httpx.AsyncClient, key: str, url: str) -> FetchResult:
    data = await post_json(client, FETCH_URL, key=key, payload={"url": url, "mode": "standard"})
    markdown = data.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise ProviderError("linkup 抓取未返回 Markdown 正文")
    return FetchResult(provider="linkup", url=url, content=markdown)
