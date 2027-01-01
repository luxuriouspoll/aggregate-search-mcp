"""Concurrent cache users use disposable profiles and synthetic results."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, server, shared
    from aggregate_search.providers.base import FetchResult


class SharedTests(unittest.IsolatedAsyncioTestCase):
    def test_disk_key_is_stable_across_client_only_settings(self):
        def keys():
            return (shared.identity("round", "query"), shared.disk_identity("round", "query"),
                    shared.disk_identity("page", "url"), shared.disk_identity("github", "file"))
        before = keys()
        with config.use_settings(revision=99, USAGE_LOG=True, USAGE_LOG_DETAILS=True,
                                 API_KEYS={"exa": ("dummy-demo",)}, DAILY_LIMITS={"exa":2},
                                 MONTHLY_LIMITS={"exa":3}, SEARCH_RESPONSE_MAX_BYTES=4000,
                                 SEARCH_RESPONSE_MAX_TOKENS=600, FETCH_MAX_CHARS=1200, EARLY_RETURN_MS=12):
            after = keys()
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(before[1:], after[1:])
        for option in (dict(FREE_PROVIDERS=("parallel",)), dict(NEAR_DEDUP=False),
                       dict(SEARCH_TIMEOUT=71), dict(FETCH_CACHE_MAX_CHARS=2222)):
            with self.subTest(option=option), config.use_settings(**option):
                self.assertNotEqual(before[1], keys()[1])
        with config.use_settings(USE_SYSTEM_PROXY=True):
            with patch.dict(os.environ, HTTPS_PROXY="http://127.0.0.1:8001"):
                first = keys()
            with patch.dict(os.environ, HTTPS_PROXY="http://127.0.0.1:8002"):
                self.assertTrue(all(a != b for a,b in zip(first, keys())))
        with config.use_settings(SEARCH_CACHE_TTL=17):
            self.assertNotEqual(before[1], keys()[1])
            self.assertEqual(before[2:], keys()[2:])
        with config.use_settings(GITHUB_TAG_TTL=29):
            self.assertNotEqual(before[3], keys()[3])
            self.assertEqual(before[1:3], keys()[1:3])

    async def test_document_examples_reuse_without_persisting_signed_or_secret_values(self):
        with config.use_settings(SHARED_CACHE=True, API_KEYS={"exa": ("fixture-sensitive-value",)}):
            async def check(key, value, expect):
                async def work():
                    return value
                for step in range(2):
                    actual, hit = await shared.cached(key, work, time.monotonic()+3, 45,
                                                      lambda v:v, lambda v:v)
                    self.assertEqual(actual, value)
                    self.assertEqual(hit, expect and step==1, key)
            await check("code", {"content":"Examples: ?token=demo, ?api_key=YOUR_KEY, ?auth=example"}, True)
            await check("snippet", {"demo":[{"snippet":"Docs show ?token=demo"}]}, True)
            await check("url", {"url":"https://example.org/?token=demo"}, False)
            await check("url2", {"items":[{"url":"https://example.org/?%74oken=example"}]}, False)
            await check("signed", {"content":"curl https://example.org/?X-Amz-Signature=signed-test"}, False)
            await check("signed2", {"content":"X-Goog-Signature=signed-test"}, False)
            await check("secret", {"content":"?token=fixture-sensitive-value"}, False)
            await check("private", {"content":"private", "auth":"key"}, False)
            await check("huge", {"content":"z" * shared._MAX_PAYLOAD}, False)
            payload = (self.home / "shared-cache.sqlite3").read_bytes()
            self.assertNotIn(b"fixture-sensitive-value", payload)
            self.assertNotIn(b"signed-test", payload)

    async def test_semantic_change_is_not_reused_but_revision_reload_is(self):
        fetches = []

        async def fetch(name, url, anonymous):
            fetches.append(name)
            return FetchResult(name, url, content="Public ?token=demo\n" * 50, auth="anon")

        url = "https://example.org/documentation"
        first = replace(config.get_settings(), SHARED_CACHE=True, USAGE_LOG=False, SEARCH_MODE="free")
        with patch.object(server, "run_fetch", fetch):
            for settings in (first, replace(first, revision=1, FETCH_MAX_CHARS=1001),
                             replace(first, revision=2, FETCH_CACHE_MAX_CHARS=2000)):
                with patch.object(config, "_SETTINGS", settings):
                    server._fetch_cache_clear()
                    self.assertIn("Public ?token=demo", await server.web_fetch(url))
        self.assertEqual(len(fetches), 2)

    async def test_anonymous_github_memory_reuse_preserves_revision_and_mode_boundaries(self):
        url = "https://github.com/example/repo/blob/main/doc.txt"
        result = FetchResult("github", url, content="line1\nline2\n", auth="anon")
        with (config.use_settings(SHARED_CACHE=False, SEARCH_MODE="auto", USAGE_LOG=False),
              patch.object(server, "github_readme", return_value=result) as read):
            await server.web_fetch_batch([url+"#L1"], free_only=True)
            self.assertIn("缓存命中", await server.web_fetch(url+"#L2"))
            self.assertEqual(read.await_count, 1)
            with config.use_settings(revision=91):
                await server.web_fetch(url+"#L1")
            self.assertEqual(read.await_count, 2)

    async def test_ordinary_pages_cross_free_auto_without_hard_lock(self):
        from aggregate_search import usage
        calls = []

        async def fetch(name, url, anonymous):
            calls.append((url, anonymous))
            return FetchResult(name, url, content="Public data " * 50, auth="anon")

        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              patch.object(server, "run_fetch", fetch),
              patch.object(usage, "log_event") as logger):
            for index, modes in enumerate((("free", "auto"), ("auto", "free"))):
                url = f"https://example.org/doc-{index}"
                for phase, mode in enumerate(modes):
                    current = replace(config.get_settings(), SHARED_CACHE=True, SEARCH_MODE=mode,
                                      revision=phase, USAGE_LOG=bool(phase))
                    with patch.object(config, "_SETTINGS", current):
                        server._fetch_cache_clear()
                        result = await server.web_fetch_batch([url], free_only=mode == "free")
                        self.assertEqual("共享缓存命中" in result, phase == 1)
                        self.assertFalse(config.force_anonymous())
                self.assertEqual(len(calls), index + 1)
            self.assertTrue(all(anon for _, anon in calls))
            self.assertTrue(any(c.args[0].get("cache_hit") for c in logger.call_args_list))

    async def test_page_cache_does_not_cross_lock_or_network_changes(self):
        async def fetch(name, url, anonymous):
            return FetchResult(name, url, content="anonymous " * 50, auth="anon")

        base = replace(config.get_settings(), SEARCH_MODE="free", SHARED_CACHE=True,
                       SEARCH_NO_ACCOUNT_KEYS=True, USAGE_LOG=False)
        variants = [base, replace(base, SEARCH_NO_ACCOUNT_KEYS=False),
                    replace(base, SEARCH_PROXY="http://localhost:8000", SEARCH_PROXY_ALL=True)]
        with patch.object(server, "run_fetch", side_effect=fetch) as backend:
            for settings in variants + [base]:
                with patch.object(config, "_SETTINGS", settings):
                    server._fetch_cache_clear()
                    reply = await server.web_fetch("https://example.org/isolated")
            self.assertEqual(backend.await_count, 3)
            self.assertIn("共享缓存命中", reply)

    async def test_free_auto_reuse_does_not_extend_entry_expiry(self):
        url = "https://example.org/expiring"

        async def fetch(name, address, anonymous):
            return FetchResult(name, address, content="anonymous " * 50, auth="anon")

        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              config.use_settings(SHARED_CACHE=True, USAGE_LOG=False, SEARCH_MODE="auto"),
              patch.object(server, "run_fetch", side_effect=fetch) as backend):
            await server.web_fetch_batch([url], free_only=True)
            server._fetch_cache_clear()
            db = sqlite3.connect(self.home / "shared-cache.sqlite3")
            self.addCleanup(db.close)
            expiry, = db.execute("SELECT expires FROM entries").fetchone()
            self.assertIn("共享缓存命中", await server.web_fetch(url))
            self.assertEqual(db.execute("SELECT expires FROM entries").fetchone(), (expiry,))
            with db:
                db.execute("UPDATE entries SET expires=0")
            server._fetch_cache_clear()
            self.assertNotIn("共享缓存命中", await server.web_fetch(url))
            self.assertEqual(backend.await_count, 2)

    async def test_concurrent_modes_only_share_completed_anonymous_data(self):
        started, finish = asyncio.Event(), asyncio.Event()
        waiting = asyncio.Event()
        original_claim = shared._claim
        calls = []

        async def observe_claim(*args):
            result = await original_claim(*args)
            if result[0] == "wait":
                waiting.set()
            return result

        async def fetch(name, url, anonymous):
            calls.append(name)
            started.set()
            await finish.wait()
            return FetchResult(name, url, content="anonymous " * 50, auth="anon")

        url = "https://example.org/reuse"
        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              config.use_settings(SHARED_CACHE=True, USAGE_LOG=False, SEARCH_MODE="auto"),
              patch.object(shared, "_claim", observe_claim),
              patch.object(server, "run_fetch", fetch)):
            leader = asyncio.create_task(server.web_fetch(url))
            try:
                await asyncio.wait_for(started.wait(), 3)
                follow = asyncio.create_task(server.web_fetch_batch([url], free_only=True))
                await asyncio.wait_for(waiting.wait(), 3)
            finally:
                finish.set()
            await leader
            self.assertIn("共享缓存命中", await follow)
            self.assertEqual(len(calls), 1)

    async def test_keyed_page_never_crosses_modes_when_disk_keys_match(self):
        async def fetch(name, url, anonymous):
            return FetchResult(name, url, content=("public " if anonymous else "private ") * 50,
                               auth="anon" if anonymous else "key")

        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              patch.object(server, "run_fetch", fetch),
              patch.object(server, "fetch_chain", side_effect=lambda: [
                  ("parallel", config.get_settings().SEARCH_MODE == "free")]),
              config.use_settings(SHARED_CACHE=True, USAGE_LOG=False, SEARCH_MODE="auto")):
            url = "https://example.org/account-document"
            self.assertIn("private", await server.web_fetch(url))
            server._fetch_cache_clear()
            batch = await server.web_fetch_batch([url], free_only=True)
            self.assertIn("public", batch)
            self.assertNotIn("private", batch)
            self.assertNotIn(b"private", (self.home / "shared-cache.sqlite3").read_bytes())

    def test_environment_proxy_is_part_of_the_cache_scope(self):
        with config.use_settings(USE_SYSTEM_PROXY=True):
            with patch.dict(os.environ, HTTPS_PROXY="http://127.0.0.1:8001"):
                first = shared.identity("page", "https://example.org", True)
            with patch.dict(os.environ, HTTPS_PROXY="http://127.0.0.1:8002"):
                self.assertNotEqual(first, shared.identity("page", "https://example.org", True))

    async def test_cache_disabled_during_download_does_not_publish(self):
        with config.use_settings(SHARED_CACHE=True) as current, patch.object(config, "_SETTINGS", current):
            async def download():
                config._SETTINGS = replace(current, revision=current.revision + 1, SHARED_CACHE=False)
                return "old page content"
            value, hit = await shared.cached("page", download, time.monotonic()+3, 60, str, str)
            self.assertEqual((value, hit), ("old page content", False))
            path = self.home / "shared-cache.sqlite3"
            if path.exists():
                self.assertNotIn(b"old page content", path.read_bytes())

    async def test_sensitive_fragment_is_not_written(self):
        async def fetch(name, url, anonymous):
            return FetchResult(name, url, content="body " * 50, auth="anon")
        with (config.use_settings(SHARED_CACHE=True, USAGE_LOG=False),
              patch.object(server, "run_fetch", fetch)):
            await server.web_fetch("https://example.org/#access_token=private-test")
            path = self.home / "shared-cache.sqlite3"
            if path.exists():
                self.assertNotIn(b"private-test", path.read_bytes())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        cfg = patch.object(config, "CONFIG_DIR", self.home)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.addCleanup(server._fetch_cache_clear)
        server._fetch_cache_clear()

    def test_journal_removed_after_stat_does_not_bypass_cache(self):
        journal = self.home / "shared-cache.sqlite3-journal"
        journal.touch()
        original = Path.lstat

        def during_commit(path):
            info = original(path)
            if path == journal:
                journal.unlink()
            return info

        with patch.object(Path, "lstat", during_commit):
            self.assertEqual(shared._transaction("item", "reader", 5), ("owner", None))

    def test_linked_cache_is_still_refused(self):
        other = self.home / "unrelated"
        other.touch()
        os.link(other, self.home / "shared-cache.sqlite3")
        with self.assertRaises(OSError):
            shared._transaction("item", "reader", 5)
        self.assertEqual(other.stat().st_size, 0)

    async def test_page_policy_memory_and_profile_disk(self):
        hits = []

        async def fetch(name, url, anonymous):
            hits.append(url)
            await asyncio.sleep(.03)
            return FetchResult(name, url, content="public " * 100, auth="anon")

        url = "https://example.org/p"
        with (config.use_settings(SHARED_CACHE=True, SEARCH_MODE="free", USAGE_LOG=False),
              patch.object(server, "run_fetch", fetch)):
            await asyncio.gather(server.web_fetch(url), server.web_fetch(url))
            self.assertEqual(len(hits), 1)
            server._fetch_cache_clear()
            self.assertIn("共享缓存命中", await server.web_fetch(url))
            self.assertEqual(len(hits), 1)
            for _ in range(2):
                server._fetch_cache_clear()
                await server.web_fetch(url + "?signature=private")
            self.assertEqual(len(hits), 3)
            self.assertNotIn(b"signature", (self.home / "shared-cache.sqlite3").read_bytes())
            with config.use_settings(FETCH_CACHE_TTL=0):
                await server.web_fetch(url)
            self.assertEqual(len(hits), 4)

    async def test_no_account_result_or_secret_on_disk(self):
        async def fetch(name, url, anonymous):
            return FetchResult(name, url, content="private " * 100, auth="key")
        with (config.use_settings(SHARED_CACHE=True, USAGE_LOG=False),
              patch.object(server, "run_fetch", fetch)):
            await server.web_fetch("https://example.org/keyed")
            self.assertNotIn(b"private", (self.home / "shared-cache.sqlite3").read_bytes())

    async def test_cancelled_waiter_does_not_cancel_owner(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def work():
            started.set()
            await finish.wait()
            return "done"

        deadline = time.monotonic() + 3
        owner = asyncio.create_task(shared.once("one", work, deadline))
        await started.wait()
        waiter = asyncio.create_task(shared.once("one", work, deadline))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        finish.set()
        self.assertEqual(await owner, ("done", False))
        self.assertFalse(shared._INFLIGHT)

    async def test_cancel_during_sqlite_claim_immediately_frees_slot(self):
        claimed, release = threading.Event(), threading.Event()
        transaction = shared._transaction

        def delayed(*args, **kwargs):
            result = transaction(*args, **kwargs)
            if result and result[0] == "owner":
                claimed.set()
                release.wait(3)
            return result

        async def work():
            return "answer"

        def request():
            return shared.cached("race", work, time.monotonic() + 5, 60, str, str)

        with config.use_settings(SHARED_CACHE=True):
            with patch.object(shared, "_transaction", side_effect=delayed):
                task = asyncio.create_task(request())
                try:
                    self.assertTrue(await asyncio.to_thread(claimed.wait, 3))
                    task.cancel()
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(await asyncio.wait_for(request(), 1), ("answer", False))

    async def test_signed_results_never_reused(self):
        async def work():
            return "https://example.org/doc?X-Amz-Signature=demo"

        with config.use_settings(SHARED_CACHE=True):
            for _ in range(2):
                _, hit = await shared.cached("signed", work, time.monotonic()+5, 60, str, str)
                self.assertFalse(hit)
            self.assertNotIn(b"demo", (self.home / "shared-cache.sqlite3").read_bytes())

    async def test_unverified_line_fallback_does_not_mask_direct_retry(self):
        url = "https://github.com/owner/repo/blob/main/app.py#L2-L3"
        base = url.partition("#")[0]
        direct = FetchResult("github", base, "app.py", "one\ntwo\nthree\n", "anon")
        whole = FetchResult("parallel", url, content="whole page " * 40, auth="anon")
        with (config.use_settings(SHARED_CACHE=True, USAGE_LOG=True, SEARCH_MODE="free"),
              patch.object(server, "github_readme", side_effect=[None, direct]) as read,
              patch.object(server, "run_fetch", return_value=whole),
              patch.object(server.usage, "log_event") as log):
            self.assertIn("行号范围未核实", await server.web_fetch(url))
            attempts = log.call_args.args[0]["attempts"]
            self.assertEqual([(a["p"], a["ok"]) for a in attempts], [("github", False), ("parallel", True)])
            self.assertIn("two\nthree", await server.web_fetch(url))
            self.assertEqual(read.await_count, 2)
            read.assert_awaited_with(base)
            server._fetch_cache_clear()
            self.assertIn("共享缓存命中", await server.web_fetch(url))
            self.assertNotIn(b"whole page", (self.home / "shared-cache.sqlite3").read_bytes())

    async def test_free_page_cannot_join_a_keyed_download(self):
        async def fetch(name, url, anonymous):
            await asyncio.sleep(.01)
            return FetchResult(name, url, content=("public " if anonymous else "paid ") * 50,
                               auth="anon" if anonymous else "key")

        url = "https://example.org/document"
        with (patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False)),
              config.use_settings(SHARED_CACHE=True, SEARCH_MODE="auto", USAGE_LOG=False),
              patch.object(server, "fetch_chain", side_effect=lambda: [
                  ("parallel", config.get_settings().SEARCH_MODE == "free")]),
              patch.object(server, "run_fetch", fetch)):
            single, batch = await asyncio.gather(server.web_fetch(url), server.web_fetch_batch([url], free_only=True))
            self.assertIn("paid", single)
            self.assertNotIn("paid", batch)
            self.assertIn("public", batch)
            self.assertNotIn(b"paid", (self.home / "shared-cache.sqlite3").read_bytes())

    async def test_expiry_corruption_and_lock_expiry(self):
        async def work():
            return "test"

        def call():
            return shared.cached("test", work, time.monotonic() + 2, 5, str, str)

        with config.use_settings(SHARED_CACHE=True):
            self.assertEqual(await call(), ("test", False))
            self.assertEqual(await call(), ("test", True))
            db = sqlite3.connect(self.home / "shared-cache.sqlite3")
            self.addCleanup(db.close)
            with db:
                db.execute("update entries set expires=0, payload=NULL, owner='gone'")
            self.assertEqual(await call(), ("test", False))
            with db:
                db.execute("update entries set payload='invalid'")
            self.assertEqual(await call(), ("test", False))
            self.assertEqual(await call(), ("test", True))
            with db:
                db.execute("update entries set payload=NULL")
            self.assertEqual(await call(), ("test", False))

    def test_two_real_processes_share_one_search(self):
        root = Path(__file__).resolve().parents[1]
        code = """
import asyncio,json,sys,os,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from aggregate_search import config,providers,server,usage
from aggregate_search.providers.base import SearchResult
from unittest.mock import patch
async def source(names,*args,**kwargs):
    with open('count','a') as f:f.write('call'+chr(10))
    await asyncio.sleep(.35)
    rows={k:[SearchResult(k,f'https://example.org/{k}/{n}', 'Python') for n in range(3)] for k in names}
    return rows,{},[providers.CallRecord(k,ok=True,anon_sent=True,results=v,count=len(v)) for k,v in rows.items()]
async def main():
    with patch.object(server,'run_search',source):
        if sys.argv[2]=='two':
            from dataclasses import replace
            config._SETTINGS=replace(config.get_settings(),revision=3,USAGE_LOG=True,
                                      EARLY_RETURN_MS=77, SEARCH_MODE='auto')
        Path(sys.argv[2]).touch()
        for _ in range(150):
            if Path('one').exists() and Path('two').exists():break
            await asyncio.sleep(.04)
        options = (dict(search_mode="auto",region="global") if sys.argv[2]=='two'
                   else dict(search_mode="free",region="domestic"))
        text=await server.web_search('Python',**options)
        assert 'example.org' in text
        print('hit' if '共享缓存' in text else 'miss')
asyncio.run(main())
"""
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
        env.update(AGGREGATE_SEARCH_PROFILE="isolated", AGGREGATE_SEARCH_HOME=str(self.home),
                   SHARED_CACHE="true", SEARCH_NO_ACCOUNT_KEYS="true", USAGE_LOG="false")
        env.update(SEARCH_MODE="free", USE_SYSTEM_PROXY="true")
        rules = {"one": "example.org,localhost", "two": " localhost , ,example.org,localhost "}
        processes = [subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(root), tag],
                                      env={**env, "NO_PROXY": rules[tag]}, cwd=self.home,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for tag in ("one", "two")]
        try:
            results = []
            for proc in processes:
                out, err = proc.communicate(timeout=40)
                self.assertEqual(proc.returncode, 0, err)
                results.append(out.strip())
            self.assertEqual(sorted(results), [b"hit", b"miss"])
            self.assertEqual((self.home / "count").read_text().splitlines(), ["call"])
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_proxy_scope_preserves_rules_and_proxy_credentials(self):
        def keys(env):
            # Using a plain dict also exercises POSIX case collisions on Windows.
            with patch.object(os, "environ", env), config.use_settings(USE_SYSTEM_PROXY=True):
                return (shared.identity("page", "doc"),
                        *(shared.disk_identity(kind, "doc") for kind in ("page", "round", "github")))

        base = {"HTTPS_PROXY": "http://user-a@proxy.invalid:8001",
                "ALL_PROXY": "socks5://proxy.invalid:9000",
                "NO_PROXY": "localhost, .example.org,example.net:8443,::1"}
        equivalent = {name.lower(): value for name, value in base.items()}
        equivalent["no_proxy"] = " ::1,,example.net:8443 ,localhost,localhost,.example.org, "
        original = keys(base)
        self.assertEqual(keys(equivalent), original)
        self.assertEqual(keys({**base, "NO_PROXY": " , , "}), keys({**base, "NO_PROXY": ""}))
        for updates in ({"NO_PROXY": "localhost,example.org,example.net:8443,::1"},
                        {"NO_PROXY": "localhost,.example.org,example.net:8444,::1"},
                        {"NO_PROXY": "*"}, {"NO_PROXY": "localhost,::1"},
                        {"HTTPS_PROXY": "http://user-b@proxy.invalid:8001"},
                        {"ALL_PROXY": "socks5://proxy.invalid:9001"}):
            with self.subTest(fields=list(updates)):
                self.assertTrue(all(a != b for a, b in zip(original, keys({**base, **updates}))))
        # Lowercase overrides uppercase when both exist. Sorting a bag of values
        # without preserving which proxy wins would share two different routes.
        self.assertNotEqual(keys({"https_proxy": "a", "HTTPS_PROXY": "b"}),
                            keys({"https_proxy": "b", "HTTPS_PROXY": "a"}))
        self.assertNotEqual(keys({"HTTP_PROXY": "a"}), keys({"HTTP_PROXY": "a", "REQUEST_METHOD": "GET"}))

    async def test_equivalent_no_proxy_shares_disk_but_different_rules_miss(self):
        url = "https://example.org/anon"
        calls = []

        async def download(name, target, anonymous):
            calls.append(name)
            return FetchResult(name, target, content="public document " * 50, auth="anon")

        with (config.use_settings(SHARED_CACHE=True, USE_SYSTEM_PROXY=True, USAGE_LOG=False),
              patch.object(server, "run_fetch", download)):
            for value, hit in (("a.example,b.example", False),
                               (" b.example ,a.example, ,b.example ", True),
                               (".a.example,b.example", False)):
                with patch.dict(os.environ, NO_PROXY=value):
                    server._fetch_cache_clear()
                    reply = await server.web_fetch(url, free_only=True)
                    self.assertEqual("共享缓存命中" in reply, hit)
            self.assertEqual(calls, ["parallel", "parallel"])
