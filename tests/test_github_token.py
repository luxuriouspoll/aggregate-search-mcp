"""All credentials, homes and transports below are local fixtures."""
from contextlib import ExitStack
from dataclasses import replace
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, github_budget as budget, github_fetch as gh
    from aggregate_search import providers, reading, server, usage
    from aggregate_search.providers.base import redact


class GitHubTokenTests(unittest.IsolatedAsyncioTestCase):
    token = "sample-github-credential"
    pull = "https://github.com/example/demo/pull/24"
    blob = "https://github.com/example/demo/blob/main/"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        settings = replace(config.get_settings(), GITHUB_TOKEN=self.token, SEARCH_MODE="auto",
                           SEARCH_NO_ACCOUNT_KEYS=False, USAGE_LOG=True, USAGE_LOG_DETAILS=False,
                           SHARED_CACHE=True, API_KEYS={})
        for obj, name, value in ((config, "CONFIG_DIR", self.root), (config, "_SETTINGS", settings),
                                 (usage, "USAGE_LOG_FILE", self.root / "usage.jsonl")):
            stack.enter_context(patch.object(obj, name, value))
        stack.enter_context(patch.dict(gh._PAUSE, clear=True))
        stack.enter_context(patch.dict(gh.health._states, clear=True))
        self.requests = []
        self.responses = []
        stack.enter_context(patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(self.reply), trust_env=False,
            event_hooks={"request": [providers._guard_account_request]})))
        self.fallback = stack.enter_context(patch.object(server, "run_fetch",
                                            side_effect=AssertionError("third-party request")))
        server._fetch_cache_clear()
        self.addCleanup(server._fetch_cache_clear)

    def reply(self, req):
        self.requests.append(req)
        return self.responses.pop(0)

    @staticmethod
    def meta(body):
        return httpx.Response(200, json={"title":"Example", "body":body},
                              headers={"X-RateLimit-Remaining":"4999"})

    def test_token_from_dotenv_environment_and_reload(self):
        env = self.root / ".env"
        with (patch.object(config, "_CLIENT_ENV", {}), patch.object(config, "ENV_FILE", env),
              patch.object(config, "KEYS_FILE", self.root/"keys.json"),
              patch.object(config, "_HOME_OVERRIDE", str(self.root)), ExitStack() as stack):
            for field in ("_ENV_SIGNATURE", "_KEYS_SIGNATURE", "_DOTENV", "_JSON_KEYS"):
                stack.enter_context(patch.object(config, field, getattr(config, field)))
            env.write_text("GITHUB_TOKEN=fixture-old\n", encoding="utf-8")
            self.assertTrue(config.reload_if_changed())
            self.assertEqual(config.get_settings().GITHUB_TOKEN, "fixture-old")
            env.write_text("GITHUB_TOKEN=fixture-new-value\n", encoding="utf-8")
            self.assertTrue(config.reload_if_changed())
            self.assertIn("fixture-new-value", config.get_settings().secrets)
            self.assertNotIn("fixture-new-value", repr(config.get_settings()))
            with patch.dict(config._CLIENT_ENV, GITHUB_TOKEN="env-fixture"):
                self.assertEqual(config._build_settings({"GITHUB_TOKEN":"file"}, {}, 3).GITHUB_TOKEN,
                                 "env-fixture")
            env.write_text("", encoding="utf-8")
            self.assertTrue(config.reload_if_changed())
            self.assertFalse(config.get_settings().GITHUB_TOKEN)

    async def test_credential_is_blocked_in_arguments_and_redacted(self):
        self.assertEqual(redact("Bearer "+self.token), "Bearer ***")
        self.assertTrue(config.contains_credential(self.token))
        self.assertNotIn("github", providers.REGISTRY)
        self.assertNotIn(self.token, await server.web_search(self.token))
        self.assertNotIn(self.token, await server.web_fetch(self.blob+self.token))
        self.assertEqual(self.requests, [])

    async def test_environment_override_and_compact_status(self):
        with patch.dict(config._CLIENT_ENV, GITHUB_TOKEN=self.token):
            enabled = config._build_settings({}, {}, 0)
            self.assertIn(self.token, enabled.secrets)
            with patch.object(config, "DEVELOPMENT", True):
                self.assertFalse(config._build_settings({}, {}, 0).GITHUB_TOKEN)
        with (patch.object(server, "pool_status", return_value={}),
              patch.object(server.usage, "today_counts", return_value=(0, 0)),
              config.use_settings(ADAPTIVE_ROUTING=False, SEARCH_RESPONSE_MAX_BYTES=1024)):
            reply = await server.web_status()
            self.assertIn("GITHUB_TOKEN 已启用", reply)
            self.assertLessEqual(len(reply.encode()), 1024)
            self.assertNotIn(self.token, reply)

    async def test_no_token_in_disk_cache_after_successful_contents_fallback(self):
        self.responses = [httpx.Response(503, text="Backend.max_conn reached"),
                          httpx.Response(200, text="restricted file\nsecond"),
                          httpx.Response(200, text="anonymous file\nsecond")]
        url = self.blob + "src/demo.py#L1"
        result = await server.web_fetch(url)
        self.assertIn("restricted file", result)
        self.assertEqual(usage.read_events(1)[-1]["auth"], "key")
        self.assertEqual(budget.snapshot()["used_hour"], 0)
        other = await server.web_fetch_batch([url], free_only=True)
        self.assertIn("anonymous file", other)
        self.assertNotIn("restricted file", other)
        self.assertNotIn("authorization", self.requests[-1].headers)
        for path in self.root.iterdir():
            if path.is_file():
                self.assertNotIn(b"restricted file", path.read_bytes())
                self.assertNotIn(self.token.encode(), path.read_bytes())

    async def test_pr_uses_token_but_no_anonymous_budget_or_persistent_content(self):
        self.responses = [self.meta("private text "+self.token), self.meta("public text")]
        before = budget.snapshot()
        text = await server.web_fetch(self.pull)
        self.assertIn("private text", text)
        self.assertNotIn(self.token, text)
        self.assertIn("Token", text)
        self.assertEqual(str(self.requests[0].url), "https://api.github.com/repos/example/demo/pulls/24")
        self.assertEqual(self.requests[0].headers.get("Authorization"), "Bearer "+self.token)
        self.assertEqual(usage.read_events(1)[0]["auth"], "key")
        self.assertEqual(usage.read_events(1)[0]["attempts"][0]["auth"], "key")
        self.assertFalse((self.root/"github-budget.sqlite3").exists())
        self.assertEqual(budget.snapshot()["remaining"], before["remaining"])
        self.assertEqual(budget.snapshot()["used_hour"], 0)
        batch = await server.web_fetch_batch([self.pull], free_only=True)
        self.assertIn("public text", batch)
        self.assertNotIn("private text", batch)
        self.assertNotIn("Authorization", self.requests[1].headers)
        self.assertEqual(len(self.requests), 2)
        report = usage.report(1)
        self.assertEqual(report["github"]["token_requests"], 1)
        self.assertEqual(report["totals"]["keys"], 1)
        self.assertTrue(report["github"]["token_enabled"])
        self.assertIn("GITHUB_TOKEN", usage.format_report(report, ["github"]))
        self.assertNotIn(self.token, json.dumps(report))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"private text", path.read_bytes())
                self.assertNotIn(self.token.encode(), path.read_bytes())

    async def test_auth_never_sent_to_raw_or_redirects(self):
        self.responses = [httpx.Response(503,text="Backend.max_conn reached"),
                          httpx.Response(200,text="private file\nsecond line")]
        result = await reading.github_readme(self.blob+"@types/file%20name.py#L2")
        self.assertEqual(result.auth, "key")
        self.assertEqual(result.content, "second line")
        raw, api = self.requests
        self.assertNotIn("Authorization", raw.headers)
        self.assertEqual(raw.url.host, "raw.githubusercontent.com")
        self.assertEqual(str(api.url),"https://api.github.com/repos/example/demo/contents/@types/file%20name.py?ref=main")
        self.assertEqual(api.headers.get("Authorization"), "Bearer "+self.token)
        self.responses = [httpx.Response(302, headers={"location":"https://example.org/unrelated"})]
        self.assertIsNone(await reading.github_readme(self.pull))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(budget.snapshot()["used_hour"], 0)

    async def test_free_hard_lock_development_and_unconfigured_are_anonymous(self):
        for opts in ({"SEARCH_MODE":"free"}, {"SEARCH_NO_ACCOUNT_KEYS":True},
                     {"GITHUB_TOKEN":""}, {"DEVELOPMENT":True}):
            with self.subTest(opts=opts), patch.object(config, "DEVELOPMENT", opts.get("DEVELOPMENT", False)):
                with config.use_settings(**{k:v for k,v in opts.items() if k != "DEVELOPMENT"}):
                    self.responses = [self.meta("public")]
                    result = await reading.github_readme(self.pull)
                    self.assertEqual(result.auth, "anon")
                    self.assertNotIn("Authorization", self.requests[-1].headers)
                    self.assertFalse(budget.snapshot()["token_enabled"])
        self.assertEqual(budget.snapshot()["used_hour"], 4)

    async def test_keyed_file_is_not_replayed_when_free_read_joins(self):
        raw = self.blob + "src/test.py#L1"
        started, resume = asyncio.Event(), asyncio.Event()

        async def overlap(request):
            if request.url.host == "raw.githubusercontent.com":
                self.assertNotIn("authorization", request.headers)
                return httpx.Response(503, text="Backend.max_conn reached")
            if request.headers.get("authorization"):
                started.set()
                await resume.wait()
                return httpx.Response(200, text="restricted\nthird")
            return httpx.Response(200, text="open\nsecond")

        with patch.object(self, "reply", overlap):
            task = asyncio.create_task(server.web_fetch(raw))
            try:
                await asyncio.wait_for(started.wait(), 2)
                other = asyncio.create_task(server.web_fetch_batch([raw], free_only=True))
                await asyncio.sleep(.02)
            finally:
                resume.set()
            self.assertIn("restricted", await task)
            public = await other
            self.assertIn("open", public)
            self.assertNotIn("restricted", public)
        self.assertNotIn(b"restricted", (self.root / "shared-cache.sqlite3").read_bytes())
        self.assertEqual(budget.snapshot()["used_hour"], 1)

    async def test_token_cannot_modify_an_existing_anonymous_ledger(self):
        budget.observe({"x-ratelimit-remaining":"12","x-ratelimit-reset":str(int(time.time())+600)}, 200, 0)
        before = budget.snapshot()
        self.responses = [self.meta("restricted"), httpx.Response(429, headers={"Retry-After":"900"})]
        result = await reading.github_readme(self.pull)
        self.assertEqual(result.auth, "key")
        self.assertIsNone(await reading.github_readme(self.pull+"1"))
        self.assertEqual(budget.snapshot(), before)

    async def test_http_hook_rechecks_lock_before_sending_token(self):
        async def lock(request):
            with patch.object(config, "_SETTINGS", replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=True)):
                await providers._guard_account_request(request)

        with patch.object(providers, "client_for", lambda _: httpx.AsyncClient(
                transport=httpx.MockTransport(self.reply), trust_env=False, event_hooks={"request":[lock]})):
            await server.web_fetch(self.pull)
        self.assertFalse(self.requests)
        self.fallback.assert_not_awaited()
        self.assertFalse(usage.read_events(1)[0]["attempts"][0]["sent"])

    async def test_no_external_fallback_for_invalid_file_paths(self):
        for part in ("..", "%2e%2e", "%2f", "foo%5cbar", "%00", "", "%252f", "a\tb"):
            await server.web_fetch(self.blob+part+"/secret.py")
        self.assertFalse(self.requests)
        self.fallback.assert_not_awaited()

    async def test_token_batch_cap_and_no_fallback_for_failed_private_request(self):
        self.responses = [self.meta("first"), self.meta("anonymous")]
        with config.use_settings(FETCH_BATCH_KEYED_LIMIT=1):
            text = await server.web_fetch_batch([self.pull, self.pull+"1"])
            self.assertIn("账号预占 1/1", text)
            self.assertEqual(sum("Authorization" in r.headers for r in self.requests),1)
        self.responses = [httpx.Response(404)]
        result = await server.web_fetch(self.pull+"2")
        self.assertNotIn(self.token, result)
        self.fallback.assert_not_awaited()

    async def test_status_never_prints_token(self):
        with (patch.object(server, "pool_status", return_value={}),
              patch.object(server.usage, "today_counts", return_value=(0, 0)),
              config.use_settings(ADAPTIVE_ROUTING=False)):
            text = await server.web_status()
            self.assertIn("GITHUB_TOKEN", text)
            self.assertNotIn(self.token, text)
            self.assertIn("GITHUB_TOKEN 已启用", text)
            with config.use_settings(SEARCH_MODE="free"):
                self.assertIn("GITHUB_TOKEN 已配置但禁用", await server.web_status())

    async def test_credential_rotation_does_not_authorize_a_stale_request(self):
        with config.use_settings() as old, patch.object(config, "_SETTINGS",
                replace(old, revision=old.revision+1, GITHUB_TOKEN="rotated")):
            self.responses = [self.meta("public")]
            result = await reading.github_readme(self.pull)
            self.assertEqual(result.auth, "anon")
            self.assertNotIn("Authorization", self.requests[-1].headers)

    async def test_revoked_while_waiting_discards_body_without_fallback(self):
        async def rotate(request):
            self.assertIn("authorization", request.headers)
            live = config.get_live_settings()
            config._SETTINGS = replace(live, GITHUB_TOKEN="", revision=live.revision + 1)
            return self.meta("restricted response")

        with patch.object(self, "reply", rotate):
            reply = await server.web_fetch(self.pull)
        self.assertNotIn("restricted response", reply)
        self.fallback.assert_not_awaited()
        event = usage.read_events(1)[-1]
        self.assertFalse(event["backend"])
        self.assertEqual(event["attempts"][0]["code"], "token_revoked")
        self.assertEqual(usage.report(1)["github"]["token_requests"], 1)

    async def test_same_query_concurrent_auth_and_free_batches_are_independent(self):
        async def response(request):
            self.requests.append(request)
            private = "authorization" in request.headers
            await asyncio.sleep(.04)
            return self.meta("account response" if private else "public response")

        with patch.object(self, "reply", response):
            private, public = await asyncio.gather(
                server.web_fetch_batch([self.pull]), server.web_fetch_batch([self.pull], free_only=True))
        self.assertIn("account response", private)
        self.assertNotIn("account response", public)
        self.assertIn("public response", public)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(budget.snapshot()["used_hour"], 1)
        self.assertEqual(usage.report(1)["github"]["token_requests"], 1)
        self.assertEqual(usage.report(1)["github"]["anonymous_api_requests"], 1)
        self.assertNotIn(b"account response", (self.root/"shared-cache.sqlite3").read_bytes())

    async def test_reject_unsafe_paths_and_wrong_endpoints(self):
        for part in (".", "..", "%2E.", "%2e%2e", "%2F", "%5c", "%00", "%20%0D", "%7F",
                     "%252e%252e", "%252F", "%ff", "%zz", "", "ab\\cd", "x\tz"):
            self.assertIsNone(reading.github_targets(self.blob+part+"/index.ts"), part)
        for suffix in ("?tab=files", "#discussion", "/files", "/"):
            self.assertIsNone(reading.github_targets(self.pull+suffix))
        for url in ("https://api.github.com.evil.test/repos/a/b", "http://api.github.com/repos/a/b",
                    "https://api.github.com:123/repos/a/b", "https://user@api.github.com/repos/a/b"):
            with self.assertRaises(ValueError):
                await gh._request(None, url, "metadata")
        self.assertFalse(self.requests)

    async def test_pr_without_description_returns_its_title_without_external_retry(self):
        self.responses = [httpx.Response(200, json={"title":"Small correction", "body":None})]
        reply = await server.web_fetch(self.pull)
        self.assertIn("Small correction", reply)
        self.assertNotIn("None", reply)
        self.fallback.assert_not_awaited()
        self.assertEqual(len(self.requests), 1)

    async def test_encoded_unicode_raw_and_blob_share_canonical_targets(self):
        path = "@types/node/a%20b/%E6%B5%8B%E8%AF%95.py"
        raw = "https://raw.githubusercontent.com/example/demo/main/" + path
        self.assertEqual(reading.github_targets(raw)[0], [raw])
        self.assertEqual(reading.github_targets(self.blob+path)[0], [raw])
        self.assertEqual(reading.github_targets(self.blob+"@types/node/a%20b/测试.py")[0], [raw])
        self.assertEqual(gh._rescue([raw]), "https://api.github.com/repos/example/demo/contents/"+path+"?ref=main")
        self.responses = [httpx.Response(200, text="file contents")]
        result = await reading.github_readme(raw)
        self.assertEqual(str(self.requests[0].url), raw)
        self.assertEqual(result.auth, "anon")
        self.assertNotIn("authorization", self.requests[0].headers)

    async def test_single_free_only_is_anonymous_for_pr_and_contents_rescue(self):
        self.responses = [self.meta("public PR"), httpx.Response(503, text="Backend.max_conn reached"),
                          httpx.Response(200, text="public contents")]
        self.assertIn("public PR", await server.web_fetch(self.pull, free_only=True))
        self.assertIn("public contents", await server.web_fetch(self.blob + "file.py", free_only=True))
        self.assertEqual([req.url.host for req in self.requests],
                         ["api.github.com", "raw.githubusercontent.com", "api.github.com"])
        self.assertTrue(all("Authorization" not in req.headers for req in self.requests))
        self.assertEqual(budget.snapshot()["used_hour"], 2)
        self.assertEqual(usage.report(1)["totals"].get("keys", 0), 0)
        self.fallback.assert_not_awaited()

    async def test_concurrent_free_only_single_cannot_join_authenticated_github(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def overlap(request):
            if "authorization" in request.headers:
                started.set()
                await release.wait()
                return self.meta("restricted PR")
            return self.meta("public PR")

        with patch.object(self, "reply", overlap):
            task = asyncio.create_task(server.web_fetch(self.pull))
            try:
                await asyncio.wait_for(started.wait(), 2)
                anonymous = await asyncio.wait_for(server.web_fetch(self.pull, free_only=True), 2)
            finally:
                release.set()
                account = await task
            self.assertIn("restricted PR", account)
            self.assertIn("public PR", anonymous)
            self.assertNotIn("restricted", anonymous)
        self.assertNotIn(b"restricted", (self.root / "shared-cache.sqlite3").read_bytes())
