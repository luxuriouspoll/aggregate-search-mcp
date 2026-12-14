"""Service lifetime, discovery and isolation using only synthetic configuration."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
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
