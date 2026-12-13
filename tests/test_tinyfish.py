"""TinySearch and TinyFetch with isolated settings and a mock HTTP transport."""
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, providers, server, store
    from aggregate_search.providers import tinyfish
    from aggregate_search.providers.base import ProviderError, SearchResult


def mock_client(body, status=200, headers=None):
    return httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(status, json=body, headers=headers)
    ))


class TinyFishAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_one_search_page_respects_result_budget_and_encodes_query(self):
        requests = []
        query = "C++ & 编码 #1"

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"results": [
                {"position": 1, "url": "https://example.org/1", "title": "Guide",
                 "snippet": "Examples", "date": "2026-05-01"},
                {"position": 2, "url": "https://example.org/2", "title": "Extra"},
            ]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            results = await tinyfish.search(client, "offline-test", query, 1)
        self.assertEqual(len(requests), 1)
        req = requests[0]
        self.assertEqual((req.method, req.url.scheme, req.url.host, req.url.path),
                         ("GET", "https", "api.search.tinyfish.ai", "/"))
        self.assertEqual(dict(req.url.params), {"query": query})
        self.assertEqual(req.headers["X-API-Key"], "offline-test")
        self.assertEqual(results, [
            SearchResult("tinyfish", "https://example.org/1", "Guide", "Examples", 0, "2026-05-01"),
        ])

    async def test_target_error_does_not_rotate_keys_or_expose_url_parameters(self):
        url = "https://example.org/path?token=private"
        payload = {"results": [], "errors": [
            {"url": url, "error": "target_http_error", "status": 403, "message": "do not echo"},
        ]}
        async with mock_client(payload) as client:
            with self.assertRaisesRegex(ProviderError, "target_http_error.*403") as failed:
                await tinyfish.fetch(client, "offline-test", url)
        self.assertFalse(failed.exception.retryable_with_other_key)
        self.assertEqual(failed.exception.status, 0)
        self.assertNotIn("private", str(failed.exception))
        self.assertNotIn("do not echo", str(failed.exception))

    async def test_missing_or_non_markdown_content_is_rejected(self):
        for results in ([], [{}], [{"text": {"detail": "private"}}], [{"text": "  "}], [{"text": 9}]):
            with self.subTest(results=results):
                async with mock_client({"results": results}) as client:
                    with self.assertRaisesRegex(ProviderError, "未返回 Markdown 正文") as failed:
                        await tinyfish.fetch(client, "offline-test", "https://example.org")
                self.assertNotIn("private", str(failed.exception))

    async def test_exhausted_allowance_stops_retries_until_utc_midnight(self):
        error = {"code": "RATE_LIMIT_EXCEEDED", "message": "do not echo " * 30,
                 "details": {"reason": "free_allowance_exhausted", "window_seconds": 86400}}
        noon = datetime(2026, 5, 1, 12, tzinfo=timezone.utc)
        for status, body in [(429, {"error": error}), (402, {"error": {"code": "INSUFFICIENT_CREDITS"}})]:
            with self.subTest(status=status), patch("time.time", return_value=noon.timestamp()):
                async with mock_client(body, status, {"Retry-After": "2"}) as client:
                    with self.assertRaises(ProviderError) as failed:
                        await tinyfish.search(client, "offline-test", "example", 1)
                exc = failed.exception
                self.assertEqual(exc.status, status)
                self.assertFalse(exc.retryable_with_other_key)
                self.assertNotIn("do not echo", str(exc))
                self.assertEqual(exc.retry_after, 43200)

    async def test_http_errors_preserve_status_and_retry_after_without_echoing_payload(self):
        for status in (401, 429, 503):
            with self.subTest(status=status):
                body = {"error": {"message": "do not echo"}}
                async with mock_client(body, status, {"Retry-After": "15"}) as client:
                    with self.assertRaises(ProviderError) as failed:
                        await tinyfish.fetch(client, "offline-test", "https://example.org")
                self.assertEqual(failed.exception.status, status)
                self.assertEqual(failed.exception.retry_after, 15)
                self.assertNotIn("do not echo", str(failed.exception))

    async def test_non_json_body_preserves_http_failure_but_never_echoes_html(self):
        for status, expected in [(200, 0), (503, 503)]:
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda _: httpx.Response(status, text="<html>private</html>"))
                async with httpx.AsyncClient(transport=transport) as client:
                    with self.assertRaises(ProviderError) as failed:
                        await tinyfish.search(client, "offline-test", "example", 1)
                self.assertEqual(failed.exception.status, expected)
                self.assertNotIn("private", str(failed.exception))

    async def test_network_failure_is_recognized_without_echoing_request_details(self):
        def timeout(request):
            raise httpx.ReadTimeout("private", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            with self.assertRaisesRegex(ProviderError, "^网络错误.*ReadTimeout") as failed:
                await tinyfish.search(client, "offline-test", "example", 1)
        self.assertNotIn("private", str(failed.exception))


@contextmanager
def tinyfish_response(body, *, locked=False):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    settings = replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=locked,
                       API_KEYS={"tinyfish": ("offline-test",)}, FETCH_CACHE_TTL=0,
                       ADAPTIVE_ROUTING=False, USAGE_LOG=False)
    with (
        patch.object(config, "_SETTINGS", settings),
        patch.object(providers, "client_for", side_effect=lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        )),
        patch.dict(providers._POOLS, clear=True),
        patch.dict(server._RECENT, clear=True),
        patch.object(store, "reserve_key", side_effect=lambda _, keys, limits: next(iter(keys), None)),
    ):
        yield requests


class TinyFishTools(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_returns_markdown_for_the_requested_url(self):
        url = "https://docs.example.org/guide"
        item = {"url": url, "final_url": url + "/", "title": "Guide", "text": "# Intro"}
        with tinyfish_response({"results": [item], "errors": []}) as requests:
            answer = await server.web_fetch(url, provider="tinyfish")
        self.assertEqual(len(requests), 1)
        req = requests[0]
        self.assertEqual((req.method, str(req.url)), ("POST", "https://api.fetch.tinyfish.ai"))
        self.assertEqual(req.headers["X-API-Key"], "offline-test")
        self.assertEqual(json.loads(req.content), {"urls": [url], "format": "markdown", "ttl": 0})
        for expected in (url, item["title"], item["text"]):
            self.assertIn(expected, answer)
        self.assertNotIn("offline-test", answer)

    async def test_account_lock_blocks_both_endpoints_without_a_request(self):
        with tinyfish_response({}, locked=True) as requests:
            search = await server.web_search("TinyFish", providers=["tinyfish"], search_mode="all")
            fetch = await server.web_fetch("https://example.org", provider="tinyfish")
        self.assertEqual(requests, [])
        self.assertIn("没有可用的搜索提供商", search)
        self.assertIn("必须带 key", fetch)

    async def test_oversized_query_does_not_reserve_quota_or_send_a_request(self):
        with tinyfish_response({"results": []}) as requests:
            answer = await server.web_search("x" * 2001, providers=["tinyfish"])
            self.assertEqual(requests, [])
            self.assertIn("2000", answer)
            store.reserve_key.assert_not_called()
            await server.web_search("x" * 2000, providers=["tinyfish"])
        self.assertEqual(len(requests), 1)

    async def test_domain_lists_over_the_api_limit_are_still_enforced_locally(self):
        excluded = [str(i) + "a" * 50 + ".example.org" for i in range(20)]
        with tinyfish_response({"results": [
            {"url": "https://example.org/guide", "title": "Guide"},
            {"url": f"https://{excluded[-1]}/banned", "title": "Banned"},
        ]}) as requests:
            answer = await server.web_search("TinyFish", providers=["tinyfish"],
                                             domains=["example.org"], exclude_domains=excluded)
        self.assertEqual(len(requests), 1)
        self.assertNotIn("exclude_domains", requests[0].url.params)
        self.assertIn("/guide", answer)
        self.assertNotIn("/banned", answer)

    async def test_native_filters_and_local_evidence_validation(self):
        today = datetime.now(timezone.utc).date().isoformat()
        item = {"url": "https://docs.example.org/guide", "title": "Guide", "snippet": "Evidence", "date": today}
        with tinyfish_response({"results": [
            item,
            dict(item, url="https://example.org/no-date", date=None),
            dict(item, url="https://example.org/old", date="2019-01-01"),
            dict(item, url="https://ads.example.org/excluded"),
            dict(item, url="https://example.net/outside"),
        ]}) as requests:
            answer = await server.web_search("TinyFish", providers=["tinyfish"], time_range="week",
                                             domains=["example.org", "example.com"],
                                             exclude_domains=["ads.example.org"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(dict(requests[0].url.params), {
            "query": "TinyFish", "recency_minutes": "10080",
            "include_domains": "example.com,example.org", "exclude_domains": "ads.example.org",
        })
        for expected in (item["url"], item["title"], item["snippet"], today):
            self.assertIn(expected, answer)
        for unwanted in ("/no-date", "/old", "/excluded", "/outside", "offline-test"):
            self.assertNotIn(unwanted, answer)
