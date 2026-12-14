"""Use temporary version stores and small in-memory wheel fixtures only."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from aggregate_search import upgrade as manager


def wheel(version, extra=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(f"aggregate_search_mcp-{version}.dist-info/METADATA",
                         f"Name: aggregate-search-mcp\nVersion: {version}\n")
        archive.writestr("aggregate_search/__init__.py", f'__version__ = "{version}"\n')
        archive.writestr("aggregate_search/__main__.py", "# fixture")
        if extra:
            archive.writestr(extra, "test")
    return data.getvalue()


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.root = self.parent / "versions"
        self.state = self.root / "active.json"
        self.local = self.parent / "release.whl"
        runner = patch.object(manager, "_command", return_value=None)
        self.command = runner.start()
        self.addCleanup(runner.stop)
        uv = patch.object(manager.shutil, "which", return_value="uv")
        uv.start()
        self.addCleanup(uv.stop)

    def request(self, action, *args):
        with redirect_stdout(io.StringIO()) as output:
            manager.execute(manager.parser().parse_args([action, *args]), self.root)
        return output.getvalue()

    def install(self, version, *args, action="upgrade", payload=None):
        data = payload or wheel(version)
        self.local.write_bytes(data)
        return self.request(action, version, "--wheel", str(self.local), "--sha256",
                            hashlib.sha256(data).hexdigest(), "--offline", *args)

    def test_check_never_installs_or_writes_state(self):
        with patch.object(manager, "_download", side_effect=AssertionError):
            self.assertIn("0.6.1", self.install("0.6.1", action="check"))
        self.assertFalse(self.root.exists())
        self.assertFalse(any("install" in call.args[0] for call in self.command.call_args_list))

    def test_pinned_github_asset_and_manifest(self):
        data = wheel("0.6.1")
        name = "aggregate_search_mcp-0.6.1-py3-none-any.whl"
        digest = hashlib.sha256(data).hexdigest()
        manifest = f"{digest}  {name}\n".encode()
        with patch.object(manager, "_download", side_effect=[manifest, data]) as download:
            self.request("check", "0.6.1")
            self.assertTrue(download.call_args_list[0].args[0].endswith("/v0.6.1/SHA256SUMS.txt"))
            self.assertTrue(download.call_args_list[1].args[0].endswith("/v0.6.1/" + name))
        with patch.object(manager, "_download", return_value=manifest * 2):
            with self.assertRaises(manager.UpgradeError):
                self.request("check", "0.6.1")

    def test_invalid_input_never_creates_store(self):
        self.local.write_bytes(wheel("0.6.1"))
        with patch.object(manager, "_download", side_effect=AssertionError):
            for args in [("../file",), ("0.6.1", "--offline"), ("0.6.1", "--wheel", str(self.local)),
                         ("0.6.1", "--wheel", str(self.local), "--sha256", "0" * 64)]:
                with self.subTest(args=args), self.assertRaises(manager.UpgradeError):
                    self.request("upgrade", *args)
            for data in [b"invalid", wheel("0.6.0"), wheel("0.6.1", "../outside.py"),
                         wheel("0.6.1", "aggregate_search/.env"),
                         wheel("0.6.1", "aggregate_search/keys.json")]:
                with self.assertRaises(manager.UpgradeError):
                    self.install("0.6.1", payload=data)
        self.assertFalse(self.root.exists())

    def test_two_upgrades_and_rollback_preserve_environments(self):
        self.install("0.6.1", "--tokens")
        first = json.loads(self.state.read_text())["active"]
        with self.assertRaises(manager.UpgradeError):
            self.request("rollback")
        self.install("0.6.2")
        current = json.loads(self.state.read_text())
        self.assertEqual(current["active"]["version"], "0.6.2")
        self.assertTrue(current["active"]["tokens"])
        self.assertEqual(current["previous"], first)
        self.assertTrue((self.root / first["slot"]).is_dir())
        self.request("rollback")
        self.assertEqual(json.loads(self.state.read_text())["active"], first)
        self.assertIn("0.6.1", self.request("status"))

    def test_failure_and_lock_contention_leave_active_state_intact(self):
        self.install("0.6.1")
        self.install("0.6.2")
        state = self.state.read_bytes()
        with self.assertRaises(manager.UpgradeError):
            self.install("0.6.0")
        with manager.locked(self.root):
            with self.assertRaises(manager.UpgradeError):
                self.request("rollback")
        with patch.object(manager, "_verify", side_effect=manager.UpgradeError("failed")):
            with self.assertRaises(manager.UpgradeError):
                self.install("0.6.3")
            with self.assertRaises(manager.UpgradeError):
                self.request("rollback")
        self.assertEqual(self.state.read_bytes(), state)
        with patch.object(manager.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.install("0.6.3")
        self.assertEqual(self.state.read_bytes(), state)

    def test_unsafe_state_cannot_launch_external_target(self):
        self.install("0.6.1")
        state = json.loads(self.state.read_text())
        state["active"]["slot"] = "../other"
        self.state.write_text(json.dumps(state))
        with self.assertRaises(manager.UpgradeError):
            self.request("run")

    def test_no_fallback_to_system_python_if_environment_is_broken(self):
        self.install("0.6.1")
        slot = self.root / json.loads(self.state.read_text())["active"]["slot"]
        python = manager._python(slot)
        python.parent.mkdir()
        python.touch()
        with patch.object(manager.os, "execv") as execute, patch.object(manager.subprocess, "call") as call:
            with self.assertRaises(manager.UpgradeError):
                self.request("run")
            execute.assert_not_called()
            call.assert_not_called()

    def test_changed_selection_during_preflight_aborts_switch(self):
        self.install("0.6.1")
        current = json.loads(self.state.read_text())
        with patch.object(manager, "_state", side_effect=[current, {"active": None, "previous": None}]):
            with self.assertRaises(manager.UpgradeError):
                self.install("0.6.2")
        self.assertEqual(current, json.loads(self.state.read_text()))

    def test_clean_verification_environment(self):
        with patch.dict(os.environ, {"EXA_API_KEY": "fixture", "PYTHONPATH": "fixture",
                                     "AGGREGATE_SEARCH_HOME": "unexpected", "MCP_HTTP_TOKEN": "fixture"}):
            self.install("0.6.1")
        checks = [call for call in self.command.call_args_list if "selftest" in call.args[0]]
        self.assertEqual(len(checks), 1)
        env = checks[0].kwargs["env"]
        install, = [call.args[0] for call in self.command.call_args_list if "install" in call.args[0]]
        self.assertIn("--offline", install)
        self.assertIn("--link-mode=copy", install)
        self.assertFalse({"EXA_API_KEY", "PYTHONPATH", "MCP_HTTP_TOKEN"} & env.keys())
        self.assertNotEqual(env["AGGREGATE_SEARCH_HOME"], "unexpected")
        self.assertEqual(env["SEARCH_NO_ACCOUNT_KEYS"], "true")
