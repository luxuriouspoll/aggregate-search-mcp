"""Linkup integration through the MCP tools, with all HTTP requests mocked."""
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, providers, server, store


@contextmanager
def linkup_response(body, *, locked=False):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    settings = replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=locked,
                       API_KEYS={"linkup": ("offline-test",)}, FETCH_CACHE_TTL=0,
                       ADAPTIVE_ROUTING=False, USAGE_LOG=False, MAX_RESULTS_CAP=30)
    with (
        patch.object(config, "_SETTINGS", settings),
        patch.object(providers, "client_for", side_effect=lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        )),
        patch.dict(providers._POOLS, clear=True),
        patch.dict(server._RECENT, clear=True),
        patch.object(store, "reserve_key", side_effect=lambda _, keys, limits: keys[0]),
    ):
        yield requests


class LinkupTools(unittest.IsolatedAsyncioTestCase):
    async def test_lock_blocks_both_endpoints_without_a_request(self):
        with linkup_response({}, locked=True) as requests:
            search = await server.web_search("Linkup", providers=["linkup"], search_mode="all")
            fetch = await server.web_fetch("https://example.org", provider="linkup")
        self.assertEqual(requests, [])
        self.assertIn("没有可用的搜索提供商", search)
        self.assertIn("必须带 key", fetch)

    async def test_search_bearer_raw_results_filters_and_dates(self):
        today = datetime.now(timezone.utc).date()
        item = {"type": "text", "url": "https://docs.example.org/guide", "name": "Tool guide",
                "content": "Linkup evidence", "publishedAt": today.isoformat()}
        with linkup_response({"results": [
            item, dict(item, type="image", url="https://docs.example.org/picture"),
            dict(item, publishedAt=None, url="https://docs.example.org/no-date"),
            dict(item, url="https://ads.example.org/ignored"),
        ]}) as requests:
            answer = await server.web_search("Linkup", providers=["linkup"], max_results=30,
                                             time_range="week", domains=["example.org"],
                                             exclude_domains=["ads.example.org"])
        self.assertEqual(len(requests), 1)
        req = requests[0]
        self.assertEqual((req.method, str(req.url)), ("POST", "https://api.linkup.so/v1/search"))
        self.assertEqual(req.headers["Authorization"], "Bearer offline-test")
        self.assertEqual(json.loads(req.content), {
            "q": "Linkup", "depth": "fast", "outputType": "searchResults", "maxResults": 20,
            "fromDate": (today - timedelta(days=7)).isoformat(),
            "includeDomains": ["example.org"], "excludeDomains": ["ads.example.org"],
        })
        for expected in (item["url"], item["name"], item["content"], today.isoformat()):
            self.assertIn(expected, answer)
        for unwanted in ("/picture", "/no-date", "/ignored", "offline-test"):
            self.assertNotIn(unwanted, answer)

    async def test_standard_fetch_uses_clean_markdown(self):
        url = "https://docs.example.org/guide"
        with linkup_response({"markdown": "# Linkup guide", "rawContent": "<html>noise</html>"}) as requests:
            answer = await server.web_fetch(url, provider="linkup")
        self.assertEqual(len(requests), 1)
        req = requests[0]
        self.assertEqual((req.method, str(req.url)), ("POST", "https://api.linkup.so/v1/fetch"))
        self.assertEqual(req.headers["Authorization"], "Bearer offline-test")
        self.assertEqual(json.loads(req.content), {"url": url, "mode": "standard"})
        self.assertIn("# Linkup guide", answer)
        self.assertNotIn("noise", answer)
        self.assertNotIn("offline-test", answer)

    async def test_missing_or_invalid_content_is_reported_without_raw_payload(self):
        with linkup_response({"markdown": {"detail": "do not echo"}}) as requests:
            search = await server.web_search("Linkup", providers=["linkup"])
            fetch = await server.web_fetch("https://example.org", provider="linkup")
        self.assertEqual(len(requests), 2)
        self.assertIn("缺少 results", search)
        self.assertIn("未返回 Markdown 正文", fetch)
        self.assertNotIn("do not echo", search + fetch)
