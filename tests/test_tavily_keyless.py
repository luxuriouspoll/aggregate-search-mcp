"""Exercise Tavily through MCP handlers with an offline HTTP transport."""
import unittest
from dataclasses import replace
from unittest.mock import patch

import httpx
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, providers, server, store, usage


class TavilyKeyless(unittest.IsolatedAsyncioTestCase):
    def test_anonymous_tavily_is_opt_in(self):
        with config.use_settings(API_KEYS={}, ENABLE_KEYLESS=False, FETCH_PREFERRED=()):
            self.assertEqual(config.get_settings().FREE_PROVIDERS, ("keenable", "parallel", "anysearch"))
            self.assertEqual(server.fetch_chain(), [("parallel", True), ("keenable", True)])
            self.assertFalse(providers.provider_enabled("tavily"))
            self.assertTrue(providers.provider_enabled("tavily", explicit=True))
            with config.use_settings(ENABLE_KEYLESS=True):
                self.assertTrue(providers.provider_enabled("tavily"))

    async def test_free_rate_limit_does_not_retry_with_an_account(self):
        requests = []

        def limited(request):
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "60"})

        with (
            config.use_settings(API_KEYS={"tavily": ("offline-tavily-key",)}, USAGE_LOG=False),
            patch.object(providers, "client_for", side_effect=lambda _: httpx.AsyncClient(
                transport=httpx.MockTransport(limited)
            )),
            patch.dict(providers._ANON_COOLDOWN, clear=True),
            patch.dict(server._RECENT, clear=True),
            patch.object(usage, "count_call"),
            patch.object(store, "reserve_key", return_value=None) as reserve,
        ):
            await server.web_search("Rate limited", providers=["tavily"], search_mode="free")
            self.assertGreater(providers.anon_cooling("tavily"), 0)
            await server.web_search("Still limited", providers=["tavily"], search_mode="free")
            self.assertEqual(len(requests), 1)
            self.assertNotIn("Authorization", requests[0].headers)
            reserve.assert_not_called()

    async def test_explicit_search_and_fetch_use_only_the_selected_auth(self):
        key = "offline-tavily-key"
        url = "https://example.org/read"
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"results": [{
                "url": url, "title": "Test page", "content": "Test excerpt", "raw_content": "Test document",
            }]})

        def client_for(name):
            self.assertEqual(name, "tavily")
            return httpx.AsyncClient(transport=httpx.MockTransport(respond))

        for mode, locked, configured, anonymous in (
            ("free", False, True, True),
            ("auto", True, True, True),
            ("auto", False, False, True),
            ("auto", False, True, False),
        ):
            requests.clear()
            settings = replace(
                config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=locked, SEARCH_MODE=mode,
                API_KEYS={"tavily": (key,)} if configured else {}, FETCH_CACHE_TTL=0,
                ADAPTIVE_ROUTING=False, USAGE_LOG=False,
            )
            with (
                self.subTest(mode=mode, locked=locked, configured=configured),
                patch.object(config, "_SETTINGS", settings),
                patch.object(providers, "client_for", client_for),
                patch.dict(providers._POOLS, clear=True),
                patch.dict(server._RECENT, clear=True),
                patch.object(usage, "count_call") as count,
                patch.object(store, "reserve_key", side_effect=lambda _, keys, limits: keys[0]) as reserve,
            ):
                result = await server.web_search("Test page", search_mode=mode, providers=["tavily"])
                self.assertIn(url, result)
                document = await server.web_fetch(url, provider="tavily")
                self.assertIn("Test document", document)
                self.assertEqual([req.url.path for req in requests], ["/search", "/extract"])
                self.assertEqual(count.call_count, 2 if anonymous else 0)
                self.assertEqual(reserve.call_count, 0 if anonymous else 2)
                for req in requests:
                    self.assertEqual(req.headers.get("X-Tavily-Access-Mode"), "keyless" if anonymous else None)
                    self.assertEqual(req.headers.get("Authorization"), None if anonymous else f"Bearer {key}")
                    self.assertNotIn(key.encode(), req.content)
                    self.assertNotIn(key, str(req.url))
