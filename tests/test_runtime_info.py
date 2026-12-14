"""Version checks use a disposable source tree, never the working checkout."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import __version__, config, runtime_info as runtime, server


class RuntimeVersionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="runtime snapshot ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.module = self.root / "providers" / "example.py"
        self.module.parent.mkdir()
        self.module.write_text("value = 1", encoding="utf8")
        self.init = self.root / "__init__.py"
        self.init.write_text(f'__version__ = "{__version__}"', encoding="utf8")
        self.baseline = runtime.snapshot(self.root)

    def test_same_version_same_size_and_mtime_edit(self):
        old = self.module.stat()
        self.module.write_text("value = 2", encoding="utf8")
        os.utime(self.module, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(runtime.changed_modules(self.baseline, runtime.snapshot(self.root)),
                         ["providers/example.py"])

    def test_alias_for_the_same_root_does_not_hide_code(self):
        # Windows temporary directories may be returned with a short (8.3) parent name.
        alias = self.module.parent / ".."
        self.assertTrue(alias.samefile(self.root))
        self.assertEqual(runtime.snapshot(alias).version, __version__)
        self.assertEqual(runtime.snapshot(alias), self.baseline)
        if os.name == "nt":
            import ctypes
            buffer = ctypes.create_unicode_buffer(32768)
            size = ctypes.windll.kernel32.GetShortPathNameW(str(self.root), buffer, len(buffer))
            if 0 < size < len(buffer):
                self.assertEqual(runtime.snapshot(Path(buffer.value)), self.baseline)

    def test_only_runtime_code_affects_fingerprint(self):
        self.module.touch()
        for name in ("notes.md", "keys.json", ".env", "state.db", "usage.jsonl"):
            (self.root / name).write_text("fixture", encoding="utf8")
        self.assertEqual(runtime.snapshot(self.root), self.baseline)
        self.module.unlink()
        (self.root / "other.py").write_text("# new", encoding="utf8")
        self.assertEqual(runtime.changed_modules(self.baseline, runtime.snapshot(self.root)),
                         ["other.py", "providers/example.py"])

    def test_disk_version_never_executes_source(self):
        self.init.write_text('raise RuntimeError("must not execute")\n__version__ = "0.6.2"', encoding="utf8")
        self.assertEqual(runtime.snapshot(self.root).version, "0.6.2")
        self.init.write_text("incomplete =", encoding="utf8")
        self.assertIsNone(runtime.snapshot(self.root).version)
        self.init.unlink()
        self.assertIsNone(runtime.snapshot(self.root).version)

    def test_different_checkout_does_not_claim_the_installed_editable(self):
        dist = unittest.mock.Mock()
        dist.version = "0.6.1"
        dist.read_text.return_value = '{"dir_info":{"editable":true},"url":"file:///different-source"}'
        with patch.object(runtime.metadata, "distributions", return_value=iter([dist])):
            self.assertEqual(runtime.installation(), ("0.6.1", "other"))

    async def test_warning_survives_compact_status(self):
        self.init.write_text('__version__ = "9.8.7"', encoding="utf8")
        with (patch.object(runtime, "ROOT", self.root), patch.object(runtime, "START", self.baseline),
              patch.object(runtime, "installation", return_value=("0.6.0", "editable")),
              patch.object(server, "pool_status", return_value={}),
              patch.object(server.usage, "today_counts", return_value=(0, 0)),
              config.use_settings(SEARCH_RESPONSE_MAX_BYTES=1024, SEARCH_RESPONSE_MAX_TOKENS=512,
                                  ADAPTIVE_ROUTING=False, API_KEYS={})):
            text = await server.web_status()
            self.assertIn("重连", text)
            self.assertIn("9.8.7", text)
            self.assertIn("0.6.0", text)
            self.assertIn("SEARCH_NO_ACCOUNT_KEYS", text)
            self.assertLessEqual(len(text.encode()), 1024)
