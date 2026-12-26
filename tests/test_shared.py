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
        Path(sys.argv[2]).touch()
        for _ in range(150):
            if Path('one').exists() and Path('two').exists():break
            await asyncio.sleep(.04)
        text=await server.web_search('Python',search_mode='free')
        assert 'example.org' in text
        print('hit' if '共享缓存' in text else 'miss')
asyncio.run(main())
"""
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
        env.update(AGGREGATE_SEARCH_PROFILE="isolated", AGGREGATE_SEARCH_HOME=str(self.home),
                   SHARED_CACHE="true", SEARCH_NO_ACCOUNT_KEYS="true", USAGE_LOG="false")
        processes = [subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(root), tag],
                                      env=env, cwd=self.home, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
