"""Offline MCP integration: two real stdio services in a disposable checkout."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import unittest

from scripts.offline_env import offline_env
from aggregate_search import __version__


ROOT = Path(__file__).resolve().parents[1]


def command(*args):
    # Prefer the copied checkout, never an editable installation in the test runner.
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c",
            "import sys; sys.path.insert(0,sys.argv.pop(1)); from aggregate_search.cli import main; main()",
            str(Path.cwd()), *args]


def report():
    data = subprocess.check_output(command("instances", "--registered-only", "--json"), timeout=30)
    return json.loads(data)


@contextmanager
def serve():
    with subprocess.Popen(command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as child:
        responses = queue.Queue()

        def read():
            for line in child.stdout:
                responses.put(line)
            responses.put(None)

        threading.Thread(target=read, daemon=True).start()
        counter = 0

        def rpc(method, params, notification=False):
            nonlocal counter
            counter += 1
            payload = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notification:
                payload["id"] = counter
            child.stdin.write(json.dumps(payload).encode() + b"\n")
            child.stdin.flush()
            if notification:
                return
            data = responses.get(timeout=30)
            if data is None:
                raise AssertionError("MCP service exited before replying")
            message = json.loads(data)
            if message.get("id") != counter or "result" not in message:
                raise AssertionError("Invalid stdio protocol response")
            return message["result"]

        try:
            init = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "isolated-test", "version": "1"}})
            rpc("notifications/initialized", {}, notification=True)

            def status():
                return rpc("tools/call", {"name": "web_status", "arguments": {}})["content"][0]["text"]

            yield child, init["serverInfo"]["version"], status
        finally:
            if child.poll() is None:
                child.stdin.close()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


class StdioIntegration(unittest.TestCase):
    def test_live_drift_new_instance_and_cleanup(self):
        with offline_env():
            shutil.copytree(ROOT / "aggregate_search", "aggregate_search",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            os.environ["USE_SYSTEM_PROXY"] = "false"
            with serve() as (old, version, status):
                self.assertEqual(version, __version__)
                self.assertIn("启动快照与磁盘一致", status())
                Path(".env").write_text("TOTAL_RESULTS=7\n", encoding="utf8")
                self.assertIn("启动快照与磁盘一致", status())
                module = Path("aggregate_search/providers/tinyfish.py")
                with module.open("a", encoding="utf8") as stream:
                    stream.write("\n# simulate a same-version bug fix\n")
                alert = status()
                self.assertIn("重连", alert)
                self.assertIn("providers/tinyfish.py", alert)
                with serve() as (new, _, new_status):
                    self.assertIn("启动快照与磁盘一致", new_status())
                    rows = report()["instances"]
                    # A separate copied checkout can correctly report an unrelated installed package.
                    self.assertIn("code_changed", [row["state"] for row in rows])
                    self.assertTrue(any(row["state"] in ("current", "metadata_changed") for row in rows))
                    self.assertEqual(len(rows), 2)
                    self.assertTrue(all(row["transport"] == "stdio" for row in rows))
                self.assertEqual(len(report()["instances"]), 1)
                init = Path("aggregate_search/__init__.py")
                init.write_text('__version__ = "9.8.7"\n', encoding="utf8")
                alert = status()
                self.assertIn(f"运行 v{__version__}", alert)
                self.assertIn("磁盘 9.8.7", alert)
                self.assertEqual(report()["instances"][0]["state"], "version_changed")
                # End only our test process. Crash records must be reclaimed by the next inspection.
                old.kill()
                old.wait(timeout=10)
            final = report()
            self.assertEqual(final["instances"], [])
            self.assertEqual(final["cleaned"], 1)
