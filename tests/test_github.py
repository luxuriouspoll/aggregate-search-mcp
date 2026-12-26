"""Synthetic GitHub endpoints only. Each test owns a private cache and budget."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, github_budget as budget, github_fetch as gh
    from aggregate_search import providers, reading, server, usage


class GitHubTests(unittest.IsolatedAsyncioTestCase):
    url = "https://github.com/example/demo/blob/v1.0.0/lib/example.py"
    body = "one\n  two\nthree\nfour\n"

    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.root = Path(ctx.enter_context(tempfile.TemporaryDirectory())).resolve()
        ctx.enter_context(patch.object(config, "CONFIG_DIR", self.root))
        ctx.enter_context(patch.object(usage, "USAGE_LOG_FILE", self.root / "usage.jsonl"))
        # Python 3.10 creates the async test task before synchronous setUp runs.
        # Patch the fixture snapshot rather than setting a ContextVar in the parent.
        settings = replace(config.get_settings(), USAGE_LOG=True, SHARED_CACHE=True,
                           SEARCH_MODE="free", SEARCH_NO_ACCOUNT_KEYS=True, FETCH_CACHE_TTL=300)
        ctx.enter_context(patch.object(config, "_SETTINGS", settings))
        self.calls = []
        self.responses = []
        self.addCleanup(server._fetch_cache_clear)
        ctx.enter_context(patch.dict(gh._PAUSE, clear=True))
        ctx.enter_context(patch.dict(gh.health._states, clear=True))
        server._fetch_cache_clear()
        ctx.enter_context(patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(self.reply), trust_env=False)))
        ctx.enter_context(patch.object(server, "run_fetch", side_effect=AssertionError("unexpected fallback")))

    def reply(self, request):
        self.calls.append(request)
        return self.responses.pop(0)

    async def test_joined_terminal_failures_never_go_to_a_third_party(self):
        fallback = server.run_fetch
        for data, message in ((b"a\0b", "二进制"), (b"x"*2_000_001, "2 MB")):
            async def slow(request):
                self.calls.append(request)
                await asyncio.sleep(.04)
                return httpx.Response(200, content=data)

            with self.subTest(message=message), patch.object(self, "reply", slow):
                self.calls.clear()
                fallback.reset_mock()
                batch = await server.web_fetch_batch([self.url+"#L1", self.url+"#L2"])
                fallback.assert_not_awaited()
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(batch.count(message), 2)
        self.assertEqual(usage.report(1)["github"]["raw_requests"], 2)

    async def test_ambiguous_ref_must_not_fetch_an_unrelated_contents_path(self):
        for ref in ("feature/x", "refs/heads/feature/x", "refs/tags/experiment/x"):
            with self.subTest(ref=ref):
                gh._PAUSE.clear()
                self.responses = [httpx.Response(503, text="Backend.max_conn reached"),
                                  httpx.Response(200, text="wrong branch")]
                self.assertIsNone(await reading.github_readme(self.url.replace("v1.0.0", ref)))
        self.assertFalse(any(req.url.host == "api.github.com" for req in self.calls))

    async def test_wrong_document_in_shared_cache_is_discarded(self):
        url = self.url + "#L2"
        self.responses = [httpx.Response(200, text=self.body), httpx.Response(200, text=self.body)]
        await server.web_fetch(url)
        server._fetch_cache_clear()
        db = sqlite3.connect(self.root / "shared-cache.sqlite3")
        try:
            doc = json.loads(db.execute("SELECT payload FROM entries").fetchone()[0])
            doc.update(url=self.url.replace("demo", "other"), content="first\nwrong file")
            with db:
                db.execute("UPDATE entries SET payload=?", (json.dumps(doc),))
        finally:
            db.close()
        reply = await server.web_fetch(url)
        self.assertNotIn("wrong file", reply)
        self.assertIn("two", reply)
        self.assertEqual(len(self.calls), 2)

    async def test_source_line_numbers_and_clipped_end(self):
        self.responses = [httpx.Response(200, text="one\ntwo\fnot-a-new-line\nlast\n")]
        reply = await server.web_fetch(self.url+"#L3-L999")
        self.assertIn("last", reply)
        self.assertNotIn("not-a-new-line", reply)
        self.assertIn("文件共 3 行", reply)

    async def test_compact_output_retains_unverified_line_notice(self):
        from aggregate_search.providers.base import FetchResult
        url = self.url + "#L2"
        page = FetchResult("parallel", url, content="sample " * 3000, auth="anon")
        with (config.use_settings(SEARCH_RESPONSE_MAX_BYTES=1024),
              patch.object(server, "github_readme", return_value=None),
              patch.object(server, "run_fetch", return_value=page)):
            single = await server.web_fetch(url)
            self.assertIn("sample", single)
            self.assertIn("行号范围未核实", single)
            batch = await server.web_fetch_batch([self.url+"#L"+str(n) for n in range(1,9)])
            self.assertLessEqual(len(batch.encode()),1024)
            if "sample" in batch:
                self.assertIn("行号范围未核实", batch)

    async def test_queued_reservation_respects_cancellation_and_live_limit(self):
        from threading import Event
        from contextlib import contextmanager
        write = budget._write
        for cancel in (True, False):
            arrived, resume = Event(), Event()

            @contextmanager
            def delayed():
                arrived.set()
                resume.wait(3)
                with write() as transaction:
                    yield transaction

            with (self.subTest(cancel=cancel), patch.object(budget, "_write", delayed),
                  config.use_settings() as initial, patch.object(config, "_SETTINGS", initial)):
                self.responses = [httpx.Response(200, json={"title":"issue", "body":"body"})]
                job = asyncio.create_task(reading.github_readme("https://github.com/a/b/issues/3"))
                try:
                    self.assertTrue(await asyncio.to_thread(arrived.wait, 2))
                    if cancel:
                        job.cancel()
                        await asyncio.sleep(0)
                    else:
                        config._SETTINGS = replace(initial, revision=initial.revision+1, GITHUB_API_HOURLY_LIMIT=0)
                finally:
                    resume.set()
                if cancel:
                    with self.assertRaises(asyncio.CancelledError):
                        await job
                else:
                    self.assertIsNone(await job)
                await asyncio.sleep(.06)
                self.assertEqual(budget.snapshot()["used_hour"], 0)
                self.assertFalse(self.calls)

    async def test_late_raw_retry_honours_other_request_cooldown(self):
        async def backoff(_seconds):
            gh._PAUSE[(config.CONFIG_DIR, config.get_settings().revision)] = time.monotonic()+30
        self.responses = [httpx.Response(502), httpx.Response(200, text=self.body)]
        with patch.object(gh.asyncio, "sleep", backoff):
            await reading.github_readme(self.url)
        self.assertEqual([r.url.host for r in self.calls], ["raw.githubusercontent.com","api.github.com"])

    async def test_cold_start_waits_for_remaining_before_parallel_requests(self):
        async def upstream(request):
            self.calls.append(request)
            await asyncio.sleep(.08)
            return httpx.Response(200, json={"title":"example", "body":"test"},
                                  headers={"X-RateLimit-Remaining":"10"})

        with patch.object(self, "reply", upstream):
            await asyncio.gather(*(reading.github_readme(f"https://github.com/a/b/issues/{i}") for i in range(5)))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(budget.snapshot()["used_hour"], 1)

    async def test_deadline_prevents_rest_reservation(self):
        ticket = budget.Ticket(time.monotonic()-1)
        self.assertEqual(await budget.acquire(ticket), "deadline")
        self.assertEqual(budget.snapshot()["used_hour"], 0)

    async def test_cancelled_probe_cannot_leave_anonymous_api_blocked(self):
        dispatched = asyncio.Event()
        async def stall(request):
            dispatched.set()
            await asyncio.Event().wait()

        url = "https://github.com/a/b/issues/1"
        with patch.object(self, "reply", stall):
            pending = asyncio.create_task(reading.github_readme(url))
            try:
                await asyncio.wait_for(dispatched.wait(), 2)
            finally:
                pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.responses = [httpx.Response(200, json={"title":"example", "body":"test"})]
        self.assertIsNotNone(await asyncio.wait_for(reading.github_readme(url), 2))
        self.assertEqual(budget.snapshot()["used_hour"], 2)

    async def test_rescue_still_available_for_version_and_root_file(self):
        for ref, filename in [("main", "lib/demo.py"), ("a"*40, "lib/demo.py"),
                              ("v1.2.3", "lib/demo.py"), ("testing", "demo.py")]:
            url = f"https://github.com/a/b/blob/{ref}/{filename}"
            targets = reading.github_targets(url)[0]
            self.assertEqual(gh._rescue(targets), f"https://api.github.com/repos/a/b/contents/{filename}?ref={ref}")

    async def test_max_conn_goes_to_contents_then_shares_lines(self):
        self.responses = [httpx.Response(503, text="Backend.max_conn reached"),
                          httpx.Response(200, text=self.body)]
        first = await server.web_fetch(self.url + "#L2-L3")
        second = await server.web_fetch(self.url + "#L4")
        self.assertIn("  two\nthree", first)
        self.assertIn("four", second)
        self.assertNotIn("three", second)
        self.assertIn("缓存命中", second)
        server._fetch_cache_clear()
        raw = "https://raw.githubusercontent.com/example/demo/v1.0.0/lib/example.py#L1"
        third = await server.web_fetch(raw)
        self.assertIn("共享缓存命中", third)
        self.assertIn(raw, third)
        self.assertEqual(len(self.calls), 2)
        req = self.calls[1]
        self.assertEqual(str(req.url), "https://api.github.com/repos/example/demo/contents/lib/example.py?ref=v1.0.0")
        self.assertEqual(req.headers["accept"], "application/vnd.github.raw+json")
        self.assertFalse(any("authorization" in r.headers or "cookie" in r.headers for r in self.calls))
        report = usage.report(1)["github"]
        self.assertEqual(report["http_503"], 1)
        self.assertEqual(report["contents_ok"], 1)
        self.assertEqual(report["cache_hits"], 2)
        self.assertNotIn("example.py", usage.USAGE_LOG_FILE.read_text("utf8"))

    async def test_transient_retry_and_no_retry_for_terminal_errors(self):
        self.responses = [httpx.Response(502), httpx.Response(200, text=self.body)]
        self.assertIn("three", await server.web_fetch(self.url))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0].url, self.calls[1].url)
        self.assertEqual(usage.report(1)["github"]["retries"], 1)
        for error in (httpx.Response(404), httpx.Response(302, headers={"Location": "https://example.org"}),
                      httpx.Response(200, content=b"file\0"), httpx.Response(200, content=b"x"*2_000_001)):
            self.responses = [error]
            before = len(self.calls)
            self.assertIsNone(await reading.github_readme(self.url))
            self.assertEqual(len(self.calls), before + 1)

    async def test_retry_after_and_reserve(self):
        self.responses = [httpx.Response(429, headers={"Retry-After":"45"}),
                          httpx.Response(200, text=self.body, headers={"X-RateLimit-Remaining":"10",
                              "X-RateLimit-Reset":str(int(time.time())+600)})]
        self.assertIn("one", await server.web_fetch(self.url))
        self.assertIsNone(await reading.github_readme(self.url+"x"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(budget.snapshot()["remaining"], 10)

    async def test_rest_retry_after_pauses_rest_and_does_not_retry_raw_404(self):
        self.responses = [httpx.Response(429, headers={"Retry-After": "50"})]
        self.assertIsNone(await reading.github_readme("https://github.com/a/b/issues/1"))
        self.assertIsNone(await reading.github_readme("https://github.com/a/b/releases/latest"))
        self.assertEqual(budget.reserve(), "api_cooling")
        self.assertEqual(len(self.calls), 1)
        self.assertGreater(budget.snapshot()["pause_seconds"], 0)
        self.responses = [httpx.Response(404)]
        self.assertIsNone(await reading.github_readme(self.url))
        self.assertEqual(len(self.calls), 2)

    async def test_forbidden_is_not_automatically_a_global_rate_limit(self):
        self.responses = [httpx.Response(403, text="Forbidden"),
                          httpx.Response(403, text="Secondary rate limit")]
        for number in (1, 2, 3):
            self.assertIsNone(await reading.github_readme(f"https://github.com/a/b/issues/{number}"))
        self.assertEqual(len(self.calls), 2)
        self.assertGreater(budget.snapshot()["pause_seconds"], 0)

    async def test_readme_api_and_line_cache_no_content_leaks(self):
        self.responses = [httpx.Response(503, text="Backend.max_conn reached"),
                          httpx.Response(200, text="private fixture text")]
        self.assertIn("private fixture text", await server.web_fetch("https://github.com/a/b"))
        self.assertEqual(str(self.calls[-1].url), "https://api.github.com/repos/a/b/readme")
        self.assertNotIn("private fixture text", usage.USAGE_LOG_FILE.read_text("utf8"))
        self.assertNotIn("private fixture text", json.dumps(usage.report(1)))
        self.assertNotIn(b"private fixture text", (self.root/"github-budget.sqlite3").read_bytes())

    async def test_disabled_or_broken_ledger_does_not_spend_anonymous_quota(self):
        with config.use_settings(GITHUB_API_HOURLY_LIMIT=0):
            self.assertIsNone(await reading.github_readme("https://github.com/a/b/issues/1"))
        ledger = self.root/"github-budget.sqlite3"
        ledger.write_bytes(b"not SQLite")
        self.assertIsNone(await reading.github_readme("https://github.com/a/b/issues/1"))
        self.assertEqual(self.calls, [])
        self.assertEqual(budget.snapshot()["used_hour"], None)

    async def test_terminal_failures_never_use_third_party(self):
        for payload, message in ((b"text\0", "二进制"), (b"x"*2_000_001, "2 MB")):
            self.responses = [httpx.Response(200, content=payload)]
            self.assertIn(message, await server.web_fetch(self.url))
        self.assertEqual(len(self.calls), 2)
        report = usage.report(1)["github"]
        self.assertEqual(report["oversize"], 1)
        self.assertEqual(report["binary"], 1)

    async def test_two_transient_errors_then_one_api_and_no_auth(self):
        self.responses = [httpx.Response(503), httpx.Response(504), httpx.Response(200, text=self.body)]
        self.assertIn("four", await server.web_fetch(self.url))
        self.assertEqual([r.url.host for r in self.calls],
                         ["raw.githubusercontent.com", "raw.githubusercontent.com", "api.github.com"])
        self.assertEqual(budget.snapshot()["used_hour"], 1)

    async def test_timeout_keeps_rescue_budget(self):
        async def stall(request):
            if request.url.host == "raw.githubusercontent.com":
                await asyncio.sleep(5)
            return httpx.Response(200, text=self.body)
        with patch.object(self, "reply", stall), config.use_settings(FETCH_ATTEMPT_TIMEOUT=1):
            reply = await asyncio.wait_for(server.web_fetch(self.url), 2)
            self.assertIn("four", reply)
            self.assertEqual(usage.report(1)["github"]["timeout"], 1)

    async def test_lines_never_use_wrong_revision_or_a_truncated_prefix(self):
        self.responses = [httpx.Response(200, text="first line\nsecond line\nthird line"),
                          httpx.Response(200, text="other revision")]
        with config.use_settings(FETCH_CACHE_MAX_CHARS=12):
            await server.web_fetch(self.url)
            self.assertIn("third line", await server.web_fetch(self.url+"#L3"))
            self.assertIn("other revis", await server.web_fetch(self.url.replace("v1.0.0", "main")))
        self.assertEqual(len(self.calls), 2)

    def test_older_response_cannot_restore_remaining_allowance(self):
        reset = str(int(time.time()) + 180)
        for remaining in ("11","58"):
            budget.observe({"x-ratelimit-remaining":remaining,"x-ratelimit-reset":reset}, 200, 0)
        self.assertIsNone(budget.reserve())
        self.assertEqual(budget.reserve(),"reserve")
        with patch.object(budget.time, "time", return_value=time.time()+181):
            self.assertIsNone(budget.reserve())

    async def test_persistent_cache_opt_out(self):
        with config.use_settings(SHARED_CACHE=False):
            self.responses = [httpx.Response(200, text=self.body)]
            await server.web_fetch(self.url+"#L1")
            self.assertIn("内存缓存命中", await server.web_fetch(self.url+"#L2"))
        self.assertFalse((self.root / "shared-cache.sqlite3").exists())

    async def test_batch_rescue_limit_keeps_explicit_metadata_usable(self):
        self.responses = [httpx.Response(503, text="Backend.max_conn reached"),
                          httpx.Response(200, json={"title": "issue", "body": "test"})]
        with config.use_settings(GITHUB_BATCH_RESCUES=0), budget.batch():
            self.assertIsNone(await reading.github_readme(self.url))
            self.assertIsNotNone(await reading.github_readme("https://github.com/a/b/issues/1"))
        self.assertEqual(len(self.calls), 2)

    async def test_three_api_rescues_per_batch(self):
        def answer(req):
            self.calls.append(req)
            if req.url.host == "api.github.com":
                return httpx.Response(200, text=self.body)
            return httpx.Response(503, text="Backend.max_conn reached")

        from aggregate_search.providers.base import FetchResult
        with patch.object(self, "reply", answer), patch.object(server, "run_fetch",
                return_value=FetchResult("parallel", self.url, content="other "*100, auth="anon")):
            await server.web_fetch_batch([self.url+str(i) for i in range(8)], free_only=True)
        self.assertEqual(sum(req.url.host=="api.github.com" for req in self.calls), 3)
        self.assertEqual(budget.snapshot()["used_hour"], 3)

    def test_journal_removed_after_stat_does_not_block_reservation(self):
        journal = self.root / "github-budget.sqlite3-journal"
        journal.touch()
        original = Path.lstat

        def during_commit(path):
            info = original(path)
            if path == journal:
                journal.unlink()
            return info

        with patch.object(Path, "lstat", during_commit):
            self.assertIsNone(budget.reserve())
        self.assertEqual(budget.snapshot()["used_hour"], 1)

    def test_linked_ledger_is_still_refused(self):
        other = self.root / "unrelated"
        other.touch()
        os.link(other, self.root / "github-budget.sqlite3")
        self.assertEqual(budget.reserve(), "ledger_error")
        self.assertEqual(other.stat().st_size, 0)

    def test_journal_with_zero_links_is_rechecked(self):
        # On Windows a journal can have zero links during the final unlink.
        from types import SimpleNamespace
        journal = self.root / "github-budget.sqlite3-journal"
        journal.touch()
        info = journal.lstat()
        gone = SimpleNamespace(st_mode=info.st_mode, st_nlink=0, st_file_attributes=0)
        journal.unlink()
        original = Path.lstat
        observations = []

        def retiring(path):
            if path == journal:
                observations.append(path)
                if len(observations) == 1:
                    return gone
            return original(path)

        with patch.object(Path, "lstat", retiring):
            self.assertIsNone(budget.reserve())
        self.assertGreaterEqual(len(observations), 2)

        # A path still reporting zero links must never be treated as a safe file.
        with patch.object(Path, "lstat", lambda p: gone if p == journal else original(p)):
            self.assertEqual(budget.reserve(), "ledger_error")
        self.assertEqual(budget.snapshot()["used_hour"], 1)

    async def test_concurrent_different_ranges_only_load_once(self):
        self.responses = [httpx.Response(200, text=self.body)]
        await server.web_fetch_batch([self.url+"#L1", self.url+"#L3"], free_only=True)
        self.assertEqual(len(self.calls), 1)

    async def test_anonymous_batch_then_default_single_shares_only_verified_file(self):
        self.responses = [httpx.Response(200, text=self.body)]
        with config.use_settings(SEARCH_MODE="auto"):
            await server.web_fetch_batch([self.url+"#L1"], free_only=True)
            server._fetch_cache_clear()
            raw = "https://raw.githubusercontent.com/example/demo/v1.0.0/lib/example.py#L3"
            result = await server.web_fetch(raw)
        self.assertIn("共享缓存命中", result)
        self.assertIn("three", result)
        self.assertEqual(len(self.calls), 1)

    def test_ttl_and_disable(self):
        for ref, seconds in (("main",600),("HEAD",600),("v1.2.0",3600),("a"*40,86400)):
            self.assertEqual(gh.ttl(self.url.replace("v1.0.0",ref)), seconds)
        self.assertEqual(gh.ttl("https://github.com/example/demo/issues/42"), 300)
        self.assertEqual(gh.ttl("https://github.com/example/demo"), 600)
        with config.use_settings(FETCH_CACHE_TTL=0):
            self.assertEqual(gh.ttl(self.url), 0)

    def test_cross_process_limit(self):
        code = """import sys
sys.path.insert(0,sys.argv[1])
from aggregate_search import github_budget as b
print(sum(b.reserve() is None for _ in range(24)))
"""
        env = {k:v for k,v in os.environ.items() if k.upper() in {
            "PATH","SYSTEMROOT","TEMP","TMP","WINDIR","USERPROFILE","HOME","APPDATA","LOCALAPPDATA"}}
        env.update(AGGREGATE_SEARCH_PROFILE="isolated", AGGREGATE_SEARCH_HOME=str(self.root))
        args = [sys.executable,"-I","-B","-c",code,str(Path(__file__).resolve().parents[1])]
        with subprocess.Popen(args,cwd=self.root,env=env,stdout=subprocess.PIPE) as p:
            other = subprocess.check_output(args,cwd=self.root,env=env,timeout=25)
            self.assertEqual(int(other)+int(p.communicate(timeout=25)[0]),40)
        self.assertEqual(budget.reserve(),"hour_limit")
        with patch.object(budget.time,"time",return_value=time.time()+3601):
            self.assertIsNone(budget.reserve())

    async def test_reserve_skips_do_not_overwrite_configured_floor(self):
        budget.observe({"x-ratelimit-remaining": "10"}, 200, 0)
        from aggregate_search.providers.base import FetchResult
        url = "https://github.com/a/b/issues/1"
        with patch.object(server, "run_fetch", return_value=FetchResult(
                "parallel", url, content="public " * 100, auth="anon")):
            await server.web_fetch(url)
        self.assertEqual(self.calls, [])
        report = usage.report(1)
        self.assertEqual(report["github"]["reserve"], 10)
        self.assertEqual(report["github"]["reserve_skips"], 1)
        self.assertEqual(report["github"]["fallback_ok"], 1)
        self.assertIn("预留 10", usage.format_report(report, ["github"]))

    def test_two_processes_share_the_last_available_request(self):
        budget.observe({"x-ratelimit-remaining": "11"}, 200, 0)
        code = """import sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from aggregate_search import github_budget as b
Path(sys.argv[2]).touch()
for _ in range(300):
    if Path("left").exists() and Path("right").exists():break
    time.sleep(.01)
else: raise RuntimeError("workers did not start")
print(b.reserve(b.Ticket(time.monotonic()+5)) or "allowed")
"""
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH","SYSTEMROOT","TEMP","TMP","WINDIR","USERPROFILE","HOME","APPDATA","LOCALAPPDATA"}}
        env.update(AGGREGATE_SEARCH_PROFILE="isolated", AGGREGATE_SEARCH_HOME=str(self.root))
        args = [sys.executable, "-I", "-B", "-c", code, str(Path(__file__).resolve().parents[1])]
        with subprocess.Popen(args+["left"], cwd=self.root, env=env, stdout=subprocess.PIPE) as proc:
            other = subprocess.check_output(args+["right"], cwd=self.root, env=env, timeout=25)
            results = sorted([other.strip(), proc.communicate(timeout=25)[0].strip()])
        self.assertEqual(results, [b"allowed", b"reserve"])
        self.assertEqual(budget.snapshot()["remaining"], 10)
        self.assertEqual(budget.snapshot()["used_hour"], 1)
