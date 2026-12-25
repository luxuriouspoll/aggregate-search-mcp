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
