"""Public GitHub URLs, fair dispatch, bounded retries and recovery."""
import asyncio
from dataclasses import replace
import time
from collections import Counter
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, health, providers, reading, server
    from aggregate_search.providers.base import FetchResult, ProviderError


class DirectTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_hosts_start_before_a_second_page_on_a_busy_host(self):
        from aggregate_search import batching
        order = []
        async def read(url, deadline):
            order.append(url)
            return object()
        urls = ["https://a.org/one", "https://a.org/two", "https://b.org/page"]
        with config.use_settings(FETCH_BATCH_CONCURRENCY=1) as settings:
            await batching.dispatch(urls, read, time.monotonic() + 10, settings)
        self.assertEqual(order, [urls[0], urls[2], urls[1]])

    async def test_tightened_live_batch_limit_stops_next_key(self):
        pool = Mock()
        pool.keys = ["fixture"]
        pool.next_key.return_value = "fixture"
        send = AsyncMock(return_value="response")
        with (config.use_settings(SEARCH_NO_ACCOUNT_KEYS=False, FETCH_BATCH_KEYED_LIMIT=2,
                                  API_KEYS={"exa": ("fixture",)}) as current,
              providers.batch_quota(2, time.monotonic()+5) as quota):
            live = replace(current, revision=current.revision+1, FETCH_BATCH_KEYED_LIMIT=1)
            with patch.object(config, "_SETTINGS", live):
                await providers._with_keys("exa", send, pool=pool)
                with self.assertRaises(ProviderError):
                    await providers._with_keys("exa", send, pool=pool)
            self.assertEqual(quota.reserved, 1)
            send.assert_awaited_once()

    async def test_per_page_budget_binds_retries_and_is_restored(self):
        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              providers.batch_quota(2, time.monotonic()+30) as quota):
            pool = Mock()
            pool.next_key.return_value = "fixture"
            with providers.count_fetch_keys("exa", deadline=time.monotonic()-1):
                with self.assertRaises(ProviderError):
                    await providers._with_keys("exa", AsyncMock(), pool=pool)
            pool.next_key.assert_not_called()
            self.assertEqual(quota.reserved, 0)
            providers._check_deadline()

    async def test_raw_blob_and_lines(self):
        seen = []

        def reply(request):
            self.assertNotIn("authorization", request.headers)
            seen.append(str(request.url))
            return httpx.Response(200, text="line1\n  two\nthree\nfour\n")

        with patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
                transport=httpx.MockTransport(reply), trust_env=False)):
            url = "https://github.com/test/util/blob/main/src/test.py#L2-L3"
            page = await reading.github_readme(url)
            self.assertEqual(page.content, "  two\nthree\n")
            self.assertEqual(page.url, url)
            self.assertEqual(page.auth, "anon")
            raw = "https://raw.githubusercontent.com/test/util/main/src/test.py"
            self.assertIn("four", (await reading.github_readme(raw)).content)
            for bad in (raw + "?token=test", raw.replace("main", "%2e%2e"), raw + "/../a",
                        raw.replace(".com/", ".com.evil/"), url.replace("github.com", "user@github.com"),
                        raw.replace(".com/", ".com:8080/"), raw.replace("src", "%2F"),
                        url.replace("blob", "tree")):
                self.assertIsNone(await reading.github_readme(bad))
            self.assertEqual(seen, [raw, raw])

    async def test_binary_redirect_and_public_metadata(self):
        def reply(request):
            if request.url.host == "api.github.com":
                return httpx.Response(200, json={"title": "Public issue", "body": "body"})
            if request.url.path.endswith(".bin"):
                return httpx.Response(200, content=b"x\0y")
            return httpx.Response(302, headers={"Location": "https://example.org"})
        with patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
                transport=httpx.MockTransport(reply), trust_env=False)):
            url = "https://github.com/test/repo/"
            for suffix in ("blob/main/x.bin", "blob/main/x.txt"):
                self.assertIsNone(await reading.github_readme(url + suffix))
            self.assertIn("Public issue", (await reading.github_readme(url + "issues/12")).content)

    async def test_fair_dispatch_and_dedup(self):
        started, live = [], Counter()

        async def fetch(name, url, anonymous):
            host = url.split("/")[2]
            live[host] += 1
            started.append((url, live[host]))
            await asyncio.sleep(.02)
            live[host] -= 1
            return FetchResult(name, url, content=url, auth="anon")

        urls = ["https://one.org/a", "https://one.org/b", "https://two.org/c"]
        with (config.use_settings(FETCH_BATCH_CONCURRENCY=2, FETCH_HOST_LIMIT=1, FETCH_CACHE_TTL=0),
              patch.object(server, "run_fetch", fetch)):
            await server.web_fetch_batch(urls + urls[:1], free_only=True, provider="parallel")
        self.assertEqual(started, [(urls[0], 1), (urls[2], 1), (urls[1], 1)])

    async def test_slow_first_backend_leaves_time_for_second(self):
        async def fetch(name, url, anonymous):
            if name == "parallel":
                await asyncio.sleep(2)
            return FetchResult(name, url, content=name * 100, auth="anon")
        with (config.use_settings(FETCH_ATTEMPT_TIMEOUT=.05, FETCH_CACHE_TTL=0, TOTAL_TIMEOUT=3),
              patch.object(server, "run_fetch", fetch)):
            result = await asyncio.wait_for(server.web_fetch_batch(["https://one.org/a"], free_only=True), 1)
        self.assertIn("keenable", result)

    async def test_two_slow_destinations_do_not_starve_remaining_pages(self):
        sent = []
        async def fetch(name, url, anonymous):
            sent.append(url)
            if "slow.org" in url:
                await asyncio.sleep(1)
            return FetchResult(name, url, content="ok " * 100, auth="anon")

        urls = ["https://slow.org/a", "https://slow.org/b"] + [
            f"https://site{i}.org/a" for i in range(6)]
        with (config.use_settings(FETCH_ATTEMPT_TIMEOUT=.08, FETCH_CACHE_TTL=0, TOTAL_TIMEOUT=.75),
              patch.object(server, "run_fetch", fetch)):
            result = await asyncio.wait_for(server.web_fetch_batch(urls, free_only=True), .95)
        self.assertEqual(set(sent), set(urls))
        self.assertEqual(result.count("抓取后端: parallel"), 6)
        self.assertEqual(result.count("抓取失败，已尝试"), 2)

    async def test_slow_site_cannot_pause_another_site(self):
        health.reset()
        self.addCleanup(health.reset)
        with config.use_settings(SOURCE_FAILURE_THRESHOLD=1):
            with self.assertRaises(asyncio.TimeoutError):
                async with health.protect("parallel", "fetch", site="a.org"):
                    raise asyncio.TimeoutError
            async with health.protect("parallel", "fetch", site="b.org"):
                pass
            with self.assertRaises(ProviderError):
                async with health.protect("parallel", "fetch", site="a.org"):
                    self.fail()

    async def test_failed_probe_backs_off_and_success_resets(self):
        health.reset()
        self.addCleanup(health.reset)

        async def timeout():
            with self.assertRaises(asyncio.TimeoutError):
                async with health.protect("parallel", "fetch", site="a.org"):
                    raise asyncio.TimeoutError

        with config.use_settings(SOURCE_FAILURE_THRESHOLD=1), patch.object(health, "monotonic", return_value=0) as now:
            await timeout()
            now.return_value = 16
            await timeout()
            now.return_value = 35
            with self.assertRaises(ProviderError):
                async with health.protect("parallel", "fetch", site="a.org"):
                    self.fail()
            now.return_value = 47
            async with health.protect("parallel", "fetch", site="a.org"):
                pass
            await timeout()
            now.return_value = 63
            async with health.protect("parallel", "fetch", site="a.org"):
                pass
