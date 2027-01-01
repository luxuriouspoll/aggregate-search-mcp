import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, usage, server
    from aggregate_search.providers.base import FetchResult


class PrivateStats(unittest.IsolatedAsyncioTestCase):
    def test_logging_disabled_during_a_request(self):
        with (config.use_settings(USAGE_LOG=True) as current,
              patch.object(config, "_SETTINGS", replace(current, revision=current.revision+1, USAGE_LOG=False)),
              patch.object(usage, "ensure_home") as ensure):
            usage.log_event({"tool": "web_search", "calls": []})
            ensure.assert_not_called()

    async def test_default_report_omits_content_and_counts_unique_batch_pages(self):
        async def fetch(name, url, anonymous):
            return FetchResult(name, url, content="private text" * 50, auth="anon")

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(usage, "USAGE_LOG_FILE", Path(tmp) / "usage.jsonl"),
              patch.object(config, "ensure_home"),
              config.use_settings(USAGE_LOG=True, USAGE_LOG_DETAILS=False, FETCH_CACHE_TTL=0),
              patch.object(server, "run_fetch", fetch)):
            usage.log_event({"tool": "web_search", "query": "private query", "calls": [
                {"p": "parallel", "auth": "key", "keys": 2, "ok": False, "err": "private HTTP 429"},
                {"p": "parallel", "auth": "key", "ok": False, "sent": False, "err": "private"},
            ]})
            url = "https://example.org/private"
            await server.web_fetch_batch([url, url, "ftp://example.org/private"], free_only=True)
            text = usage.USAGE_LOG_FILE.read_text("utf8")
            self.assertNotIn("private", text)
            self.assertNotIn("example.org", text)
            report = usage.report(1)
            self.assertEqual(report["batches"]["total"], 1)
            self.assertEqual(report["batches"]["unique"], 2)
            self.assertEqual(report["batches"]["failed"], 1)
            self.assertEqual(report["providers"]["parallel"]["keys"], 2)
            self.assertEqual(report["failures"]["rate_limit"], 1)
            self.assertNotIn("private", json.dumps(report))
            self.assertIn("cli", report["clients"])
            events = usage.read_events(1)
            self.assertEqual(len({e["batch_id"] for e in events if e.get("batch_id")}), 1)

    async def test_recent_legacy_query_hidden_by_default(self):
        event = {"tool": "web_search", "query": "private", "calls": []}
        with config.use_settings(USAGE_LOG_DETAILS=False), patch.object(usage, "read_events", return_value=[event]):
            self.assertNotIn("private", usage.summarize(7))
            self.assertNotIn("private", json.dumps(usage.report(7)))

    async def test_fetch_diagnostics_for_batch_memory_disk_and_merged_are_private(self):
        from aggregate_search import shared
        import asyncio

        async def fetch(name, url, anonymous):
            await asyncio.sleep(.025)
            return FetchResult(name, url, content="hidden-body " * 50, auth="anon")

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "CONFIG_DIR", Path(tmp).resolve()),
              patch.object(usage, "USAGE_LOG_FILE", Path(tmp) / "usage.jsonl"),
              patch.object(usage, "ensure_home"), patch.dict(server._FETCH_CACHE, clear=True),
              config.use_settings(USAGE_LOG=True, USAGE_LOG_DETAILS=False, SHARED_CACHE=True,
                                  SEARCH_MODE="auto", SEARCH_NO_ACCOUNT_KEYS=False, FETCH_CACHE_TTL=300,
                                  SEARCH_PROXY="https://proxy-do-not-log.invalid",
                                  API_KEYS={"parallel": ("fixture-account-secret",)}) as current,
              patch.object(config, "_SETTINGS", current), patch.object(server, "run_fetch", fetch)):
            url = "https://private.example/hidden-path"
            await server.web_fetch_batch([url, url, url + "?term=hidden-query"], free_only=True)
            await server.web_fetch(url, provider="parallel", free_only=True, start_index=5, focus="hidden-focus")
            server._fetch_cache_clear()
            await server.web_fetch(url, provider="parallel")
            await asyncio.gather(server.web_fetch(url + "/concurrent", free_only=True),
                                 server.web_fetch(url + "/concurrent", free_only=True))
            await server.web_fetch(url + "#hidden-fragment")
            events = [e for e in usage.read_events(1) if e["tool"] == "web_fetch"]
            self.assertEqual(len(events), 7)
            for e in events:
                for k in ("explicit", "free_only", "continued"):
                    self.assertIs(type(e[k]), bool)
                self.assertEqual(e["cache_hit"], e["cache_level"] != "none")
                if e["cache_hit"]:
                    self.assertIsNone(e.get("cache_miss_reason"))
                    self.assertEqual(e["attempts"], [])
            self.assertTrue(all(e["free_only"] and not e["explicit"] for e in events[:2]))
            self.assertEqual(events[2]["cache_level"], "memory")
            self.assertTrue(events[2]["explicit"] and events[2]["free_only"] and events[2]["continued"])
            self.assertEqual(events[3]["cache_level"], "shared")
            self.assertFalse(events[3]["free_only"])
            self.assertFalse(events[3]["continued"])
            self.assertIn("merged", {e["cache_level"] for e in events})
            self.assertEqual(events[-1]["cache_miss_reason"], "fragment")
            report = usage.report(1)
            stats = report["fetch"]
            self.assertEqual(stats["pages"], 7)
            self.assertEqual((stats["explicit"], stats["free_only"], stats["continued"]), (2, 5, 1))
            self.assertEqual(stats["cache_levels"], {"memory": 1, "shared": 1, "merged": 1})
            self.assertEqual(stats["miss_reasons"], {"not_cached": 2, "query": 1, "fragment": 1})
            self.assertEqual(report["totals"]["cache_hits"], 3)
            self.assertEqual(report["totals"]["merged"], 1)
            self.assertEqual(report["providers"]["parallel"]["attempts"], 4)
            self.assertEqual(report["providers"]["parallel"]["keys"], 0)
            formatted = usage.format_report(report, ["fetch"])
            for label in ("续读", "匿名", "点名", "memory", "shared", "merged", "query"):
                self.assertIn(label, formatted)
            all_data = json.dumps(report) + formatted + usage.USAGE_LOG_FILE.read_text("utf8")
            for secret in ("hidden-", "private.example", "proxy-do-not-log", "fixture-account-secret",
                           shared.disk_identity("page", "", url), "https://"):
                self.assertNotIn(secret, all_data)

    async def test_policy_mismatch_disabled_ttl_and_batch_rejection(self):
        url = "https://example.org/diagnostic"
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "CONFIG_DIR", Path(tmp).resolve()),
              patch.object(usage, "USAGE_LOG_FILE", Path(tmp) / "usage.jsonl"),
              patch.object(usage, "ensure_home"), patch.dict(server._FETCH_CACHE, clear=True),
              config.use_settings(USAGE_LOG=True, USAGE_LOG_DETAILS=False, SHARED_CACHE=True) as current,
              patch.object(config, "_SETTINGS", current),
              patch.object(server, "run_fetch", return_value=FetchResult(
                  "parallel", url, content="public text " * 80, auth="anon"))):
            server._fetch_cache_put((current.revision, "", url),
                                    FetchResult("parallel", url, content="confidential", auth="key"))
            await server.web_fetch(url, free_only=True)
            with config.use_settings(FETCH_CACHE_TTL=0):
                await server.web_fetch(url, free_only=True)
            await server.web_fetch_batch(["ftp://private.invalid/test"], provider="parallel", free_only=True)
            stats = usage.report(1)["fetch"]
            self.assertEqual(stats["miss_reasons"], {"incompatible": 1, "disabled": 1, "rejected": 1})
            self.assertEqual(stats["pages"], 3)
            self.assertEqual(stats["free_only"], 3)
            self.assertEqual(stats["explicit"], 1)
            self.assertNotIn("private", usage.USAGE_LOG_FILE.read_text("utf8"))

    def test_diagnostics_reject_untrusted_values_and_handle_old_records(self):
        hostile = {"tool": "web_fetch", "client": "spoofed", "backend": "parallel", "attempts": [],
                   "explicit": "private", "continued": ["private"], "free_only": 2, "cache_hit": False,
                   "cache_level": "private", "cache_miss_reason": {"private": "private"}}
        old = {"tool": "web_fetch", "client": "cli", "backend": "parallel", "cache_hit": True}
        with (patch.object(usage, "read_events", return_value=[old, hostile, dict(hostile, cache_hit=True)]),
              patch("aggregate_search.github_budget.snapshot", return_value={})):
            report = usage.report(1)
            self.assertNotIn("private", json.dumps(report))
            self.assertNotIn("private", usage.format_report(report, ["fetch"]))
            self.assertEqual(report["fetch"]["cache_levels"], {"unknown": 2})
            self.assertEqual(report["fetch"]["miss_reasons"], {"unknown": 1})
            self.assertEqual(report["fetch"]["continued"], 0)
        for details in (False, True):
            self.assertNotIn("private", json.dumps(usage._event(hostile, details)))
