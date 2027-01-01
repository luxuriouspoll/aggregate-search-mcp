"""Service lifetime, discovery and isolation using only synthetic configuration."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import psutil

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import __version__, config, instances, runtime_info


class InstanceTests(unittest.TestCase):
    @contextmanager
    def profile(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "CONFIG_DIR", Path(tmp)):
            yield Path(tmp) / "instances"

    def test_register_compare_and_cleanup(self):
        with self.profile() as directory, instances.registered("stdio"):
            files = list(directory.glob("*.json"))
            self.assertEqual(len(files), 1)
            contents = files[0].read_text("utf8")
            for private in (str(directory), str(Path.home()), "API_KEY", "cmdline", "query", "proxy"):
                self.assertNotIn(private, contents)
            row, = instances.inspect_instances(registered_only=True)["instances"]
            self.assertEqual(row["pid"], os.getpid())
            self.assertEqual(row["transport"], "stdio")
            self.assertIn(row["state"], ("current", "metadata_changed"))
            with patch.object(runtime_info, "ROOT", directory):
                (directory / "__init__.py").write_text(f'__version__ = "{__version__}"', encoding="utf8")
                row, = instances.inspect_instances(registered_only=True)["instances"]
                self.assertEqual(row["state"], "code_changed")
                (directory / "__init__.py").write_text('__version__ = "9.8.7"', encoding="utf8")
                row, = instances.inspect_instances(registered_only=True)["instances"]
                self.assertEqual(row["state"], "version_changed")

    def test_exit_unregisters_even_when_the_service_raises(self):
        with self.profile() as directory:
            with self.assertRaisesRegex(RuntimeError, "test exit"), instances.registered("streamable-http"):
                self.assertEqual(len(list(directory.glob("*.json"))), 1)
                raise RuntimeError("test exit")
            self.assertEqual(list(directory.iterdir()), [])

    def test_malformed_or_foreign_records_are_not_used_as_paths(self):
        with self.profile() as directory, instances.registered("stdio"):
            path, = directory.glob("*.json")
            record = json.loads(path.read_text("utf8"))
            record["source_id"] = "a" * 64
            record["private"] = "never-display-this"
            path.write_text(json.dumps(record), encoding="utf8")
            report = instances.inspect_instances(registered_only=True)
            self.assertEqual(report["instances"][0]["state"], "other_source")
            self.assertNotIn("never-display-this", json.dumps(report))
            path.write_text("broken", encoding="utf8")
            report = instances.inspect_instances(registered_only=True)
            self.assertEqual(report["skipped"], 1)
            self.assertEqual(report["instances"], [])
            self.assertTrue(path.exists())

    def test_stale_pid_reuse_and_wrong_files(self):
        with self.profile() as directory, instances.registered("stdio"):
            path, = directory.glob("*.json")
            other = directory / "keep.json"
            other.write_text("invalid", encoding="utf8")
            old = json.loads(path.read_text("utf8"))
            old["created_us"] -= 10000000
            stale = directory / f"{old['pid']}-{old['created_us']}.json"
            stale.write_text(json.dumps(old), encoding="utf8")
            report = instances.inspect_instances(registered_only=True)
            self.assertEqual(len(report["instances"]), 1)
            self.assertEqual(report["cleaned"], 1)
            self.assertFalse(stale.exists())
            self.assertTrue(path.exists() and other.exists())

    def test_registration_failure_does_not_break_the_service(self):
        with self.profile() as directory, patch.object(config, "log"):
            directory.touch()
            with instances.registered("stdio"):
                self.assertEqual(runtime_info.TRANSPORT, "stdio")
                self.assertFalse(instances.inspect_instances(registered_only=True)["instances"])
            self.assertEqual(runtime_info.TRANSPORT, "cli")

    def test_unverifiable_identity_is_not_removed_or_trusted(self):
        with self.profile() as directory, instances.registered("stdio"):
            path, = directory.glob("*.json")
            with patch.object(psutil, "Process", side_effect=psutil.AccessDenied(1)):
                report = instances.inspect_instances(registered_only=True)
            self.assertTrue(path.exists())
            self.assertFalse(report["instances"])
            self.assertEqual(report["skipped"], 1)

    def test_discovery_errors_keep_registered_results(self):
        with self.profile(), instances.registered("stdio"):
            with patch.object(psutil, "process_iter", side_effect=psutil.AccessDenied(1)):
                report = instances.inspect_instances()
            self.assertEqual(len(report["instances"]), 1)
            self.assertEqual(report["skipped"], 1)

    def seed(self, directory, amount):
        with instances.registered("stdio"):
            current, = directory.glob("*.json")
            data = json.loads(current.read_text("utf8"))
        paths = []
        for i in range(amount):
            # Valid record for an old process whose PID has since been reused.
            old = dict(data, created_us=data["created_us"] - 10_000_000 - i)
            path = directory / f'{old["pid"]}-{old["created_us"]}.json'
            path.write_text(json.dumps(old), encoding="utf8")
            paths.append(path)
        return paths

    @contextmanager
    def publish_and_wait(self):
        # Wait in the test only. The service must not join its maintenance thread.
        finished = threading.Event()
        clean = instances._clean_stale

        def observed(paths):
            try:
                clean(paths)
            finally:
                finished.set()

        with patch.object(instances, "_clean_stale", observed), instances.registered("stdio"):
            self.assertTrue(finished.wait(4))
            yield

    @patch.object(instances, "_host", return_value="codex")
    def test_publish_cleans_dead_and_reused_pids_only_above_threshold(self, _host):
        with self.profile() as directory:
            old = self.seed(directory, 15)
            with instances.registered("stdio"):
                self.assertEqual(len(list(directory.glob("*.json"))), 16)
            stale = json.loads(old[0].read_text("utf8"))
            stale["pid"] = 123456789
            missing = directory / f'{stale["pid"]}-{stale["created_us"]}.json'
            missing.write_text(json.dumps(stale), encoding="utf8")
            real_process = psutil.Process

            def lookup(pid=None):
                if pid == stale["pid"]:
                    raise psutil.NoSuchProcess(pid)
                return real_process(pid)

            with patch.object(psutil, "Process", side_effect=lookup), self.publish_and_wait():
                self.assertFalse(any(p.exists() for p in [*old, missing]))
                live, = directory.glob("*.json")
                self.assertEqual(json.loads(live.read_text("utf8"))["pid"], os.getpid())

    @patch.object(instances, "_host", return_value="codex")
    def test_cleanup_skips_invalid_unverifiable_and_linked_records(self, _host):
        with self.profile() as directory:
            old = self.seed(directory, 18)
            malformed, linked, denied, mismatch, *expired = old
            malformed.write_text("bad json", encoding="utf8")
            os.link(linked, directory / "protected-copy")
            data = json.loads(mismatch.read_text("utf8"))
            mismatch.write_text(json.dumps(dict(data, pid=data["pid"] + 1)), encoding="utf8")
            invalid = directory / "unrelated.json"
            invalid.write_text("unrelated", encoding="utf8")
            denied_info = json.loads(denied.read_text("utf8"))
            denied.unlink()
            denied = directory / f'123456788-{denied_info["created_us"]}.json'
            denied.write_text(json.dumps(dict(denied_info, pid=123456788)), encoding="utf8")
            real_process = psutil.Process

            def lookup(pid=None):
                if pid == 123456788:
                    raise psutil.AccessDenied(pid)
                return real_process(pid)

            with patch.object(psutil, "Process", side_effect=lookup), self.publish_and_wait():
                self.assertFalse(any(p.exists() for p in expired))
                for path in (invalid, malformed, linked, denied, mismatch):
                    self.assertTrue(path.exists(), path.name)

    def test_cleanup_errors_do_not_prevent_registration(self):
        with self.profile() as directory:
            self.seed(directory, 17)
            with patch.object(instances.threading.Thread, "start", side_effect=RuntimeError("cannot start")):
                with instances.registered("stdio"):
                    self.assertEqual(len(list(directory.glob("*.json"))), 18)
                    self.assertEqual(runtime_info.TRANSPORT, "stdio")
            self.assertEqual(len(list(directory.glob("*.json"))), 17)

    def test_replaced_registration_is_not_deleted(self):
        with self.profile() as directory:
            stale, = self.seed(directory, 1)
            match = instances._NAME.fullmatch(stale.name)
            data = json.loads(stale.read_text("utf8"))

            def replace_during_lookup(pid):
                replacement = directory / "registration.tmp"
                replacement.write_text(json.dumps(dict(data, note="updated")), encoding="utf8")
                os.replace(replacement, stale)
                raise psutil.NoSuchProcess(pid)

            with patch.object(psutil, "Process", side_effect=replace_during_lookup):
                with self.assertRaises(OSError):
                    instances._check_record(stale, match)
            self.assertEqual(json.loads(stale.read_text("utf8"))["note"], "updated")

    def test_large_directory_limits_work_and_preserves_running_peer(self):
        with self.profile() as directory:
            stale = self.seed(directory, 88)
            parent = psutil.Process().parent()
            self.assertIsNotNone(parent)
            row = json.loads(stale[0].read_text("utf8"))
            row.update(pid=parent.pid, created_us=instances._created(parent))
            peer = directory / f'{row["pid"]}-{row["created_us"]}.json'
            peer.write_text(json.dumps(row), encoding="utf8")
            with self.publish_and_wait():
                self.assertTrue(peer.is_file())
                removed = sum(not p.exists() for p in stale)
                self.assertGreater(removed, 0)
                self.assertLessEqual(removed, 64)
