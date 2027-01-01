"""Regression cases for a free batch followed by a single-page read."""
import asyncio
from collections import OrderedDict
from contextlib import ExitStack, closing, redirect_stdout
from io import StringIO
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import cli, config, providers, server, usage
    from aggregate_search.providers.base import FetchResult, ProviderError


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    url = "https://example.org/path"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        settings = replace(config.get_settings(), SEARCH_MODE="auto", SEARCH_NO_ACCOUNT_KEYS=False,
                           API_KEYS={"parallel": ("fixture-parallel",)}, FETCH_PREFERRED=(),
                           GITHUB_TOKEN="fixture-github", SHARED_CACHE=True, FETCH_CACHE_TTL=300,
                           USAGE_LOG=True, USAGE_LOG_DETAILS=False)
        stack.enter_context(patch.object(config, "_SETTINGS", settings))
        stack.enter_context(patch.object(config, "CONFIG_DIR", self.root))
        stack.enter_context(patch.object(usage, "USAGE_LOG_FILE", self.root / "usage.jsonl"))
        self.calls = []

        async def fetch(name, url, anonymous):
            auth = providers.auth_for(name, anonymous)
            self.calls.append((name, auth))
            return FetchResult(name, url, content=("abc\npublic page\n" if auth == "anon"
                                                   else "private page\n") * 100, auth=auth)
        stack.enter_context(patch.object(server, "run_fetch", fetch))
        stack.enter_context(patch.object(server, "_FETCH_CACHE", OrderedDict()))

    def ledger(self):
        path = self.root / "shared-cache.sqlite3"
        if not path.exists():
            return []
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT id, expires, payload FROM entries ORDER BY id").fetchall()

    async def test_mcp_validates_free_only_before_dispatch(self):
        from mcp.server.fastmcp.exceptions import ToolError

        for invalid in (0, 1, "true", "false", None):
            with self.subTest(value=invalid), self.assertRaises(ToolError):
                await server.mcp.call_tool("web_fetch", {"url": self.url, "free_only": invalid})
        self.assertEqual(self.calls, [])
        await server.mcp.call_tool("web_fetch", {"url": self.url, "provider": "parallel", "free_only": True})
        self.assertEqual(self.calls, [("parallel", "anon")])

    async def test_matching_provider_reuses_batch_memory_without_writing_query_urls(self):
        urls = [self.url] + [self.url + "?part=" + str(i) for i in range(4)]
        await server.web_fetch_batch(urls, free_only=True)
        self.assertEqual(self.calls, [("parallel", "anon")] * 5)
        before = self.ledger()
        self.assertEqual(len(before), 1)
        for url in urls:
            reply = await server.web_fetch(url, "parallel", start_index=4)
            self.assertIn("缓存命中", reply)
            self.assertIn("public page", reply)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(before, self.ledger())
        last = json.loads((self.root / "usage.jsonl").read_text("utf8").splitlines()[-1])
        self.assertTrue(last["cache_hit"])
        self.assertEqual(last["attempts"], [])
        self.assertNotIn("url", last)

    async def test_explicit_lookup_leaves_in_progress_generic_lease_untouched(self):
        await server.web_fetch_batch([self.url], free_only=True)
        server._fetch_cache_clear()
        with closing(sqlite3.connect(self.root / "shared-cache.sqlite3")) as db, db:
            db.execute("UPDATE entries SET owner=?,payload=NULL", ("pending-test-owner",))
            token = db.execute("SELECT id, owner, expires FROM entries").fetchone()
        reply = await server.web_fetch(self.url, "parallel")
        self.assertIn("private page", reply)
        self.assertEqual(self.calls, [("parallel", "anon"), ("parallel", "key")])
        with closing(sqlite3.connect(self.root / "shared-cache.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT id, owner, expires FROM entries").fetchone(), token)
            self.assertIsNone(db.execute("SELECT payload FROM entries").fetchone()[0])

    async def test_explicit_shared_read_rechecks_policy_after_wait(self):
        await server.web_fetch_batch([self.url], free_only=True)
        server._fetch_cache_clear()
        original = server.shared._published

        def change_settings(key):
            row = original(key)
            cfg = config.get_live_settings()
            config._SETTINGS = replace(cfg, SHARED_CACHE=False, revision=cfg.revision + 1)
            return row

        with patch.object(server.shared, "_published", change_settings):
            reply = await server.web_fetch(self.url, "parallel", free_only=True)
        self.assertNotIn("缓存命中", reply)
        self.assertEqual(self.calls, [("parallel", "anon"), ("parallel", "anon")])

    async def test_exact_backend_on_disk_no_replacement_or_ttl_extension(self):
        await server.web_fetch_batch([self.url], free_only=True)
        server._fetch_cache_clear()
        before = self.ledger()
        self.assertIn("keenable", await server.web_fetch(self.url, "keenable"))
        self.assertEqual(self.ledger(), before)
        text = await server.web_fetch(self.url, "parallel")
        self.assertIn("共享缓存命中", text)
        self.assertEqual(self.ledger(), before)
        self.assertEqual(self.calls, [("parallel", "anon"), ("keenable", "anon")])

    async def test_cold_query_url_single_free_read_does_not_use_account(self):
        url = self.url + "?page=3"
        await server.web_fetch_batch([url], free_only=True)
        server._fetch_cache_clear()
        text = await server.web_fetch(url, "parallel", start_index=4, focus="page", free_only=True)
        self.assertIn("public page", text)
        self.assertEqual(self.calls, [("parallel", "anon")] * 2)
        self.assertEqual(self.ledger(), [])
        self.assertEqual(config.get_settings().SEARCH_MODE, "auto")

    async def test_free_read_cannot_use_existing_private_page_or_keyed_only_adapter(self):
        self.assertIn("private", await server.web_fetch(self.url, "parallel"))
        again = await server.web_fetch(self.url, "parallel", free_only=True)
        self.assertIn("public", again)
        self.assertNotIn("private", again)
        self.assertIn("匿名", await server.web_fetch(self.url, "exa", free_only=True))
        for invalid in (0, 1, None, "false", "true"):
            self.assertIn("布尔", await server.web_fetch(self.url, free_only=invalid))
        self.assertEqual(self.calls, [("parallel", "key"), ("parallel", "anon")])

    async def test_read_respects_expiry_policy_and_cached_backend(self):
        await server.web_fetch_batch([self.url], free_only=True)
        server._fetch_cache_clear()
        for options in (dict(SHARED_CACHE=False), dict(FETCH_CACHE_TTL=0),
                        dict(SEARCH_PROXY="https://proxy.invalid")):
            with config.use_settings(**options):
                await server.web_fetch(self.url, "parallel", free_only=True)
            server._fetch_cache_clear()
        with closing(sqlite3.connect(self.root / "shared-cache.sqlite3")) as db, db:
            db.execute("UPDATE entries SET expires=?", (time.time()-10,))
        self.assertNotIn("缓存命中", await server.web_fetch(self.url, "parallel", free_only=True))
        self.assertEqual(self.calls, [("parallel", "anon")] * 5)

    async def test_single_free_github_has_no_token_and_propagates_request_policy(self):
        url = "https://github.com/example/project/pull/5"
        seen = []

        async def fake(target):
            seen.append((config.get_settings().SEARCH_MODE, bool(config.github_token())))
            return FetchResult("github", target, content="pull content", auth="anon")

        with patch.object(server, "github_readme", fake):
            self.assertIn("pull content", await server.web_fetch(url, free_only=True))
        self.assertEqual(seen, [("free", False)])
        self.assertEqual(self.calls, [])

    async def test_free_and_auto_parallel_calls_stay_isolated(self):
        seen = []

        async def fake(name, url, anonymous):
            await asyncio.sleep(0)
            auth = providers.auth_for(name, anonymous)
            seen.append(auth)
            return FetchResult(name, url, content="answer-"+auth, auth=auth)

        with patch.object(server, "run_fetch", fake):
            normal, free = await asyncio.gather(server.web_fetch(self.url, "parallel"),
                                               server.web_fetch(self.url, "parallel", free_only=True))
        self.assertIn("answer-key", normal)
        self.assertIn("answer-anon", free)
        self.assertCountEqual(seen, ["key", "anon"])

    async def test_explicit_rejects_wrong_url_and_credentials_in_generic_cache(self):
        settings = config.get_settings()
        key = (settings.revision, "", self.url)
        for candidate in (FetchResult("parallel", self.url+"-other", content="wrong", auth="anon"),
                          FetchResult("parallel", self.url, content="wrong", auth="key"),
                          FetchResult("keenable", self.url, content="wrong", auth="anon")):
            server._fetch_cache_clear()
            server._fetch_cache_put(key, candidate)
            reply = await server.web_fetch(self.url, "parallel", free_only=True)
            self.assertNotIn("wrong", reply)
        self.assertEqual(len(self.calls), 3)

    async def test_single_free_anonymous_failures_stop_before_account(self):
        async def fail(name, url, anonymous):
            self.calls.append((name, anonymous))
            raise ProviderError("fake upstream unavailable")
        with patch.object(server, "run_fetch", fail):
            reply = await server.web_fetch(self.url, free_only=True)
        self.assertIn("抓取失败", reply)
        self.assertEqual(self.calls, [("parallel", True), ("keenable", True)])

    async def test_continuation_hint_does_not_require_naming_the_backend(self):
        with config.use_settings(FETCH_MAX_CHARS=1000):
            text = await server.web_fetch_batch([self.url], free_only=True)
        self.assertIn("继续阅读请传 start_index=1000", text)
        self.assertIn("free_only=true", text)
        self.assertIn("web_fetch(url)", text)
        self.assertIn("省略 provider", text)

    async def test_invalid_disk_record_is_never_used_or_replaced_by_explicit_reader(self):
        await server.web_fetch_batch([self.url], free_only=True)
        server._fetch_cache_clear()
        with closing(sqlite3.connect(self.root / "shared-cache.sqlite3")) as db, db:
            db.execute("UPDATE entries SET payload=?", ("not-json",))
        before = self.ledger()
        text = await server.web_fetch(self.url, "parallel", free_only=True)
        self.assertNotIn("缓存命中", text)
        self.assertEqual(before, self.ledger())
        self.assertEqual(self.calls, [("parallel", "anon")] * 2)

    async def test_explicit_on_cold_profile_does_not_create_shared_database(self):
        await server.web_fetch(self.url, "parallel", free_only=True)
        self.assertFalse((self.root / "shared-cache.sqlite3").exists())
        self.assertEqual(self.calls, [("parallel", "anon")])

    async def test_corrupt_keyed_or_mismatched_shared_result_never_replayed(self):
        await server.web_fetch_batch([self.url], free_only=True)
        original = json.loads(self.ledger()[0][2])
        for overrides in ({"auth": "key"}, {"provider": "keenable"}, {"url": self.url + "/elsewhere"}):
            server._fetch_cache_clear()
            payload = json.dumps(dict(original, content="do not share", **overrides))
            with closing(sqlite3.connect(self.root / "shared-cache.sqlite3")) as db, db:
                db.execute("UPDATE entries SET payload=?", (payload,))
            reply = await server.web_fetch(self.url, "parallel", free_only=True)
            self.assertNotIn("do not share", reply)
            self.assertIn("public page", reply)
            self.assertEqual(self.ledger()[0][2], payload)
        self.assertEqual(self.calls, [("parallel", "anon")] * 4)

    async def test_generic_lookup_excludes_fragment_query_and_github(self):
        for url in (self.url + "?q=1", self.url + "#part",
                    "https://github.com/example/demo/blob/main/path.py"):
            with self.subTest(url=url), patch.object(server.shared, "lookup") as read:
                await server.web_fetch(url, "parallel", free_only=True)
                read.assert_not_called()
        self.assertEqual(self.ledger(), [])

    async def test_expired_memory_and_changed_revision_have_distinct_diagnostics(self):
        current = config.get_settings()
        def last_reason():
            return json.loads((self.root / "usage.jsonl").read_text("utf8").splitlines()[-1])["cache_miss_reason"]

        with config.use_settings(SHARED_CACHE=False):
            await server.web_fetch_batch([self.url], free_only=True)
            slot = (current.revision, "", self.url)
            page, stamp = server._FETCH_CACHE[slot]
            server._FETCH_CACHE[slot] = (page, stamp - current.FETCH_CACHE_TTL - 1)
            await server.web_fetch(self.url, "parallel", free_only=True)
            self.assertEqual(last_reason(), "expired")
        updated = replace(current, revision=current.revision + 1, SHARED_CACHE=False)
        with patch.object(config, "_SETTINGS", updated):
            await server.web_fetch(self.url, "parallel", free_only=True)
        self.assertEqual(last_reason(), "incompatible")
        self.assertEqual(len(self.calls), 3)

    async def test_github_cache_levels_show_direct_shared_and_memory(self):
        url = "https://github.com/example/project/blob/main/test.txt"
        result = FetchResult("github", url, content="abc\ndef\n", auth="anon")
        with patch.object(server, "github_readme", return_value=result) as reader:
            await server.web_fetch(url + "#L1", free_only=True)
            await server.web_fetch(url + "#L2", free_only=True)
            server._fetch_cache_clear()
            await server.web_fetch(url + "#L1", free_only=True)
            self.assertEqual(reader.await_count, 1)
        events = usage.read_events(1)
        self.assertEqual([e["cache_level"] for e in events], ["none", "memory", "shared"])
        self.assertEqual(events[0]["cache_miss_reason"], "not_cached")
        self.assertTrue(all(e["free_only"] and not e["explicit"] for e in events))
        self.assertEqual(usage.report()["github"]["cache_hits"], 2)

    async def test_auto_does_not_borrow_different_backend_for_an_explicit_miss(self):
        with config.use_settings(FETCH_PREFERRED=("keenable",)):
            await server.web_fetch_batch([self.url], free_only=True)
            text = await server.web_fetch(self.url, "parallel")
        self.assertIn("private page", text)
        self.assertEqual(self.calls, [("keenable", "anon"), ("parallel", "key")])

    async def test_account_owner_does_not_serve_anonymous_continuation(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(name, url, anonymous):
            auth = providers.auth_for(name, anonymous)
            self.calls.append((name, auth))
            if auth == "key":
                started.set()
                await release.wait()
            return FetchResult(name, url, content=("private" if auth == "key" else "public") * 100, auth=auth)

        with (patch.object(server, "run_fetch", fetch),
              config.use_settings(FETCH_PREFERRED=("parallel",), SHARED_CACHE=False)):
            owner = asyncio.create_task(server.web_fetch(self.url))
            try:
                await asyncio.wait_for(started.wait(), 2)
                free = await asyncio.wait_for(server.web_fetch(self.url, free_only=True), 2)
            finally:
                release.set()
                result = await owner
        self.assertIn("private", result)
        self.assertIn("public", free)
        self.assertNotIn("private", free)
        self.assertCountEqual(self.calls, [("parallel", "key"), ("parallel", "anon")])


class SingleFetchCliTests(unittest.TestCase):
    def test_free_only_cli_defaults_and_explicit_value(self):
        for flags, enabled in (([], False), (["--free-only"], True)):
            with (self.subTest(enabled=enabled), redirect_stdout(StringIO()),
                  patch.object(server, "web_fetch", new=AsyncMock(return_value="text")) as fetch,
                  self.assertRaises(SystemExit) as done):
                cli.main(["fetch", "https://example.org/doc", "parallel", "--start-index", "80",
                          "--focus", "thread", *flags])
            self.assertEqual(done.exception.code, 0)
            fetch.assert_awaited_once_with("https://example.org/doc", "parallel", start_index=80,
                                           focus="thread", free_only=enabled)
