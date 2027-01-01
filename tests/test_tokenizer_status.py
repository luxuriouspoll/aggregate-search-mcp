"""The current process must recover without downloads or a config reload."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import budget, config, server


class TokenStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.file = self.directory / hashlib.sha1(budget._O200K_URL, usedforsecurity=False).hexdigest()
        self.content = b"vocabulary" * 361392 + b"ok"
        self.assertEqual(len(self.content), 3_613_922)
        self.encoder = SimpleNamespace(encode_ordinary=lambda text: range(len(text) // 4))
        self.load = Mock(return_value=self.encoder)
        self.library = SimpleNamespace(__version__="0.99.2", get_encoding=self.load)
        stack.enter_context(patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(self.directory)))
        stack.enter_context(patch.dict(sys.modules, tiktoken=self.library))
        stack.enter_context(patch.object(budget, "_O200K_HASH", hashlib.sha256(self.content).hexdigest()))
        stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("offline only")))
        stack.enter_context(patch.object(server, "pool_status", return_value={}))
        stack.enter_context(patch.object(server.usage, "today_counts", return_value=(0, 0)))
        stack.enter_context(config.use_settings(ADAPTIVE_ROUTING=False, USAGE_LOG=False))
        self.limits = budget.ResponseBudget(32768, 8192)

    def test_missing_then_installed_in_same_directory(self):
        self.assertFalse(self.limits.fits("a" * 8193))
        self.load.assert_not_called()
        self.file.write_bytes(self.content)
        self.assertTrue(self.limits.fits("a" * 8193))
        self.assertTrue(self.limits.fits("a" * 32768))
        self.assertFalse(self.limits.fits("a" * 32769))
        self.file.unlink()
        self.assertTrue(self.limits.fits("a" * 8193))
        self.load.assert_called_once_with("o200k_base")

    def test_integrity_failure_recovers_without_downloading(self):
        self.file.write_bytes(self.content[:-1])
        self.assertFalse(self.limits.fits("a" * 9000))
        self.file.write_bytes(b"x" * len(self.content))
        self.assertIn("校验", budget.tokenizer_status(32768, 8192))
        self.load.assert_not_called()
        self.assertEqual(self.file.read_bytes()[:3], b"xxx")
        self.file.write_bytes(self.content)
        self.assertTrue(self.limits.fits("a" * 9000))

    def test_import_failure_then_retry_and_new_directory(self):
        self.file.write_bytes(self.content)
        with patch.dict(sys.modules, tiktoken=None):
            message = budget.tokenizer_status(32768, 8192)
            self.assertIn("tiktoken", message)
            self.assertIn("降级", message)
            self.assertFalse(self.limits.fits("a" * 9000))
        self.assertTrue(self.limits.fits("a" * 9000))
        with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(self.directory / "missing")):
            self.assertFalse(self.limits.fits("a" * 9000))
        self.assertTrue(self.limits.fits("a" * 9000))
        self.load.assert_called_once()

    def test_transient_load_error_does_not_leak_details_or_poison_cache(self):
        self.file.write_bytes(self.content)
        self.load.side_effect = [RuntimeError("secret-file-name"), self.encoder]
        message = budget.tokenizer_status(32768, 8192)
        self.assertIn("降级", message)
        self.assertNotIn("secret-file-name", message)
        self.assertTrue(self.limits.fits("a" * 9000))

    def test_concurrent_start_loads_valid_vocabulary_once(self):
        self.file.write_bytes(self.content)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.limits.fits, ["a" * 10000] * 8))
        self.assertTrue(all(results))
        self.load.assert_called_once_with("o200k_base")

    async def test_full_status_and_mcp_report_real_limits_and_readiness(self):
        with config.use_settings(SEARCH_RESPONSE_MAX_BYTES=32768, SEARCH_RESPONSE_MAX_TOKENS=8192):
            for message in (server.status_text(), await server.web_status()):
                self.assertIn("降级", message)
                self.assertIn("UTF-8", message)
                self.assertIn("实际上限 8192 字节", message)
                self.assertNotIn(str(self.directory), message)
            self.file.write_bytes(self.content)
            for message in (server.status_text(), await server.web_status()):
                for part in ("tiktoken 0.99.2", "o200k_base 已就绪", "精确", "32768 字节", "8192 tokens"):
                    self.assertIn(part, message)
                self.assertNotIn("降级", message)

    async def test_short_status_keeps_warning_and_smaller_byte_limit(self):
        for size, tokens, effective in ((1024, 512, 512), (1024, 8192, 1024)):
            with config.use_settings(SEARCH_RESPONSE_MAX_BYTES=size, SEARCH_RESPONSE_MAX_TOKENS=tokens):
                message = await server.web_status()
            for part in ("降级", "UTF-8", "SEARCH_NO_ACCOUNT_KEYS", "GITHUB_TOKEN",
                         f"实际上限 {effective} 字节"):
                self.assertIn(part, message)
            self.assertLessEqual(len(message.encode()), effective)

    async def test_zero_tokens_has_no_warning_and_performs_no_probe(self):
        self.file.write_bytes(self.content)
        with config.use_settings(SEARCH_RESPONSE_MAX_BYTES=32768, SEARCH_RESPONSE_MAX_TOKENS=0):
            for message in (server.status_text(), await server.web_status()):
                self.assertNotIn("降级", message)
                self.assertIn("32768 字节", message)
                self.assertNotIn("o200k_base", message)
        self.load.assert_not_called()
