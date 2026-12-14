"""Use a copied package and disposable fake homes. Do not access personal settings."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class DevProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "dev"
        self.root.mkdir()
        source = Path(__file__).resolve().parents[1]
        shutil.copytree(source / "aggregate_search", self.root / "aggregate_search",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(source / "pyproject.toml", self.root / "pyproject.toml")
        self.prod = self.root.parent / "other"
        self.prod.mkdir()
        (self.prod / ".env").write_text("TAVILY_API_KEY=other-secret\n", encoding="utf8")
        (self.root / ".aggregate-search-dev").touch()
        self.home = self.root / ".aggregate-search"
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"
        }}
        self.env.update(AGGREGATE_SEARCH_HOME=str(self.prod), SEARCH_NO_ACCOUNT_KEYS="false",
                        TINYFISH_API_KEY="inherited-secret", USAGE_LOG_FILE=str(self.prod / "log"),
                        MCP_HTTP_TOKEN="inherited-http-secret")

    def child(self, code, *args):
        return subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c",
                               "import sys;sys.path.insert(0,sys.argv.pop(1));" + code, str(self.root), *args],
                              cwd=self.root, env=self.env, encoding="utf8", capture_output=True, timeout=30)

    def test_development_home_rejects_inherited_settings_and_legacy_keys(self):
        (self.root / "keys.json").write_text('{"exa":["legacy-secret"]}', encoding="utf8")
        (self.home / ".env").write_text("SEARCH_NO_ACCOUNT_KEYS=false\nEXA_API_KEY=dev-secret\n"
                                       "TOTAL_RESULTS=6\nUSAGE_LOG_FILE=../outside\n", encoding="utf8")
        result = self.child("from aggregate_search import config as c, store;"
                            "s=c.get_settings();import json;"
                            "print(json.dumps([str(c.CONFIG_DIR),str(c.USAGE_LOG_FILE),str(store.DB_FILE),"
                            "c.force_anonymous(),any(s.API_KEYS.values()),bool(c.MCP_HTTP_TOKEN),"
                            "s.TOTAL_RESULTS, c.legacy_file('keys.json') is None]))")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            str(self.home), str(self.home / "usage.jsonl"), str(self.home / "state.db"),
            True, False, False, 6, True,
        ])

    def test_importing_a_real_profile_is_refused(self):
        result = self.child("from aggregate_search.cli import main;main()", "init", "--from", str(self.prod / ".env"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / ".env").exists())

    def test_unmarked_install_keeps_existing_profile_behavior(self):
        (self.root / ".aggregate-search-dev").unlink()
        result = self.child("from aggregate_search import config as c; print(c.CONFIG_DIR)")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()), self.prod)

    def test_isolated_test_profile_cannot_fall_back_to_home(self):
        self.env["AGGREGATE_SEARCH_PROFILE"] = "isolated"
        self.env.pop("AGGREGATE_SEARCH_HOME")
        result = self.child("from aggregate_search import config")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGGREGATE_SEARCH_HOME", result.stderr)

    def test_test_profile_cannot_inherit_an_unrelated_home(self):
        self.env["AGGREGATE_SEARCH_PROFILE"] = "isolated"
        result = self.child("from aggregate_search import config")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGGREGATE_SEARCH_HOME", result.stderr)

    def test_shared_config_or_state_is_refused(self):
        for name in (".env", "state.db", "usage.jsonl"):
            with self.subTest(name=name):
                link = self.home / name
                os.link(self.prod / ".env", link)
                result = self.child("from aggregate_search import config")
                link.unlink()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("other-secret", result.stderr)

    def test_bad_marker_never_falls_back_to_default_profile(self):
        marker = self.root / ".aggregate-search-dev"
        marker.unlink()
        marker.mkdir()
        self.assertNotEqual(self.child("from aggregate_search import config").returncode, 0)

    def test_marked_source_cannot_launch_normal_wheel(self):
        result = self.child("from aggregate_search.cli import main;main()", "managed", "run")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("开发副本", result.stderr)
        self.assertEqual(result.stdout, "")
