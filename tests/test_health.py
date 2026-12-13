"""Provider pauses through the public search and fetch tools, without live HTTP."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import unittest
from unittest.mock import patch

import httpx

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, health, providers, server, store, usage


class SourceHealthTests(unittest.IsolatedAsyncioTestCase):
    url = "https://example.org/doc"

    def setUp(self):
        health.reset()
        self.addCleanup(health.reset)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.requests = []
        self.status = 200
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        stack.enter_context(patch.dict(providers._ANON_COOLDOWN, clear=True))
        stack.enter_context(patch.dict(providers._POOLS, clear=True))
        stack.enter_context(patch.dict(server._RECENT, clear=True))
        stack.enter_context(patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(self.reply), trust_env=False
        )))
        self.count = stack.enter_context(patch.object(usage, "count_call"))
        self.reserve = stack.enter_context(patch.object(store, "reserve_key", side_effect=lambda _, keys, limits: keys[0]))
        stack.enter_context(patch.object(config, "_SETTINGS", replace(
            config.get_settings(), SEARCH_MODE="free", FETCH_CACHE_TTL=0, ADAPTIVE_ROUTING=False,
            USAGE_LOG=False, API_KEYS={}, AUTO_ESCALATE_MAX=0,
        )))

    async def reply(self, request):
        self.requests.append(request)
        self.started.set()
        await self.release.wait()
        if self.status == "timeout":
            raise httpx.ReadTimeout("mock timeout")
        return httpx.Response(self.status, json={"results": [{
            "url": self.url, "title": "MCP", "content": "A result", "raw_content": "A document",
        }]})

    async def search(self):
        return await server.web_search("MCP", providers=["tavily"], search_mode="free")

    async def fetch(self):
        return await server.web_fetch(self.url, provider="tavily")

    async def test_streak_is_per_operation_and_does_not_charge_skipped_calls(self):
        for self.status in ("timeout", 503, 504):
            await self.search()
        self.status = 200
        skipped = await self.search()
        self.assertEqual(len(self.requests), 3)
        self.assertIn("已暂停", skipped)
        self.assertIn("没有发出请求", skipped)
        self.assertIn("A document", await self.fetch())
        self.assertEqual(self.count.call_count, 4)
        self.reserve.assert_not_called()

    async def test_half_open_allows_one_probe_and_ignores_stale_completions(self):
        with config.use_settings(SOURCE_FAILURE_THRESHOLD=1), patch.object(health, "monotonic", return_value=10) as now:
            self.release.clear()
            stale = asyncio.create_task(self.search())
            await asyncio.wait_for(self.started.wait(), 2)
            # Allow the next request to fail while the earlier one is still running.
            previous = self.release
            self.release = asyncio.Event()
            self.release.set()
            self.status = 503
            await self.search()
            self.status = 200
            previous.set()
            await stale
            self.assertIn("已暂停", await self.search())

            now.return_value += 61
            self.started.clear()
            self.release.clear()
            probe = asyncio.create_task(self.search())
            try:
                await asyncio.wait_for(self.started.wait(), 2)
                result = await asyncio.wait_for(self.search(), 1)
                self.assertIn("探测中", result)
                self.assertEqual(len(self.requests), 3)
            finally:
                self.release.set()
                await probe
            self.assertIn(self.url, await self.search())
            self.assertEqual(len(self.requests), 4)

    async def test_expired_probe_cancellation_releases_the_slot_without_penalty(self):
        with config.use_settings(SOURCE_FAILURE_THRESHOLD=1), patch.object(health, "monotonic", return_value=1) as now:
            self.status = 503
            await self.fetch()
            now.return_value += 61
            self.started.clear()
            self.release.clear()
            pending = asyncio.create_task(self.fetch())
            await asyncio.wait_for(self.started.wait(), 2)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.release.set()
            self.status = 200
            self.assertIn("A document", await self.fetch())
            self.assertEqual(len(self.requests), 3)

    async def test_search_and_fetch_deadlines_are_counted_independently(self):
        with config.use_settings(SOURCE_FAILURE_THRESHOLD=1, TOTAL_TIMEOUT=0.12):
            self.release.clear()
            await self.search()
            self.release.set()
            self.assertIn("已暂停", await self.search())
            self.assertEqual(len(self.requests), 1)
            self.assertIn("A document", await self.fetch())
            self.release.clear()
            await self.fetch()
            self.release.set()
            self.assertIn("已暂停", await self.fetch())
            self.assertEqual(len(self.requests), 3)

    async def test_only_consecutive_failures_trip_and_a_failed_probe_pauses_again(self):
        with config.use_settings(SOURCE_FAILURE_THRESHOLD=2), patch.object(health, "monotonic", return_value=10) as now:
            for self.status in (503, 400, 502, 200, 500, 408):
                await self.search()
            self.assertEqual(len(self.requests), 6)
            self.assertIn("已暂停", await self.search())
            now.return_value += 61
            self.status = "timeout"
            await self.search()
            self.assertIn("已暂停", await self.search())
            self.assertEqual(len(self.requests), 7)

    async def test_reload_discards_pauses_and_stale_requests_cannot_reset_new_state(self):
        old = config.get_settings()
        new = replace(old, revision=old.revision + 1, SOURCE_FAILURE_THRESHOLD=1)
        self.status = 503
        for _ in range(3):
            await self.search()
        self.assertIn("已暂停", await self.search())
        with patch.object(config, "_SETTINGS", new):
            await self.search()
            self.assertEqual(len(self.requests), 4)
            self.status = 200
            with config.use_settings(revision=old.revision):
                await self.search()
            self.assertIn("已暂停", await self.search())
            for override in ({"SOURCE_FAILURE_THRESHOLD": 0}, {"SOURCE_PAUSE_SECONDS": 0}):
                with config.use_settings(**override):
                    self.assertIn(self.url, await self.search())

    async def test_transient_failures_do_not_call_keys_or_mark_them_bad(self):
        allowed = replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False, SEARCH_MODE="auto",
                          FREE_PROVIDERS=("tavily",), API_KEYS={"tavily": ("offline-key",)},
                          SOURCE_FAILURE_THRESHOLD=1)
        with patch.object(config, "_SETTINGS", allowed):
            self.status = 502
            await server.web_search("MCP")
            self.assertIn("已暂停", await server.web_search("MCP", providers=["tavily"]))
            self.assertFalse(providers.anon_cooling("tavily"))
            self.assertEqual(len(self.requests), 1)
            self.assertNotIn("Authorization", self.requests[0].headers)
            self.reserve.assert_not_called()

    async def test_auto_skips_a_failed_anonymous_source_without_blocking_manual_escalation(self):
        allowed = replace(
            config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False, SEARCH_MODE="auto",
            FREE_PROVIDERS=("tavily",), PAID_PROVIDERS=("tavily", "exa"),
            API_KEYS={"tavily": ("offline-tavily",), "exa": ("offline-exa",)},
            ESCALATE_EXCLUDE=frozenset({"parallel", "keenable", "anysearch"}),
            AUTO_ESCALATE_MAX=1, ESCALATE_COUNT=1,
        )
        for failure in (502, 408, "timeout"):
            with self.subTest(failure=failure), patch.object(config, "_SETTINGS", allowed):
                health.reset()
                self.requests.clear()
                self.status = failure
                query = f"MCP {failure}"
                await server.web_search(query)
                self.assertEqual([r.url.host for r in self.requests], ["api.tavily.com", "api.exa.ai"])
                self.assertNotIn("Authorization", self.requests[0].headers)
                self.status = 200
                await server.web_search(query, search_mode="escalate")
                self.assertEqual(self.requests[-1].url.host, "api.tavily.com")
                self.assertIn("Authorization", self.requests[-1].headers)

    async def test_keyed_timeout_does_not_rotate_or_disable_account_keys(self):
        allowed = replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False, SEARCH_MODE="auto",
                          API_KEYS={"tavily": ("first-test-key", "second-test-key")}, SOURCE_FAILURE_THRESHOLD=1)
        with (patch.object(config, "_SETTINGS", allowed),
              patch.object(store, "upsert_key_state") as save_cooldown):
            self.status = "timeout"
            await server.web_search("MCP", providers=["tavily"])
            self.assertIn("已暂停", await self.search())
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(self.reserve.call_count, 1)
            self.assertIn("Authorization", self.requests[0].headers)
            save_cooldown.assert_not_called()
