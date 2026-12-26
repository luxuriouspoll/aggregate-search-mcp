"""Lifecycle tests with disposable SQLite state and synthetic client names."""
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, instances, runtime_info, server, store, usage


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(config, "CONFIG_DIR", self.root))
        stack.enter_context(patch.object(store, "DB_FILE", self.root/"state.db"))
        stack.enter_context(patch.object(store, "_CONN", None))
        stack.enter_context(patch.object(store, "_LEGACY_READY", set()))
        self.addCleanup(store.reset_connection)

    def test_wal_auto_and_passive_exit(self):
        conn = store._connect()
        self.assertEqual(conn.execute("PRAGMA wal_autocheckpoint").fetchone(), (100,))
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone(), (2,))
        trace = []
        conn.set_trace_callback(trace.append)
        store._shutdown()
        self.assertTrue(any("wal_checkpoint(passive)" in stmt.lower() for stmt in trace))
        self.assertIsNone(store._CONN)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        store._shutdown()

    def test_failed_checkpoint_still_closes(self):
        conn = Mock()
        conn.execute.side_effect = sqlite3.OperationalError("busy")
        conn.close.side_effect = sqlite3.ProgrammingError("already closed")
        store._CONN = conn
        store._shutdown()
        conn.close.assert_called_once()
        self.assertIsNone(store._CONN)

    def test_exit_checkpoint_preserves_data_with_an_active_reader(self):
        conn = store._connect()
        with conn:
            conn.execute("CREATE TABLE checks (n INTEGER)")
            conn.execute("INSERT INTO checks VALUES (1)")
        reader = sqlite3.connect(store.DB_FILE)
        try:
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("SELECT sum(n) FROM checks").fetchone(), (1,))
            with conn:
                conn.execute("INSERT INTO checks VALUES (2)")
            store._shutdown()
            self.assertEqual(reader.execute("SELECT sum(n) FROM checks").fetchone(), (1,))
            reader.rollback()
            self.assertEqual(reader.execute("SELECT sum(n) FROM checks").fetchone(), (3,))
            self.assertEqual(reader.execute("pragma quick_check").fetchone(), ("ok",))
        finally:
            reader.close()

    def test_shutdown_never_opens_a_database_or_waits_on_the_lock(self):
        store._shutdown()
        self.assertFalse(store.DB_FILE.exists())
        lock = Mock()
        lock.acquire.return_value = False
        with patch.object(store, "_LOCK", lock):
            store._shutdown()
        lock.acquire.assert_called_once_with(blocking=False)

    def test_handshake_then_cached_allowlisted_host(self):
        with (patch.object(instances, "_host", return_value="antigravity") as host,
              patch.object(server.mcp, "get_context") as ctx, instances.registered("stdio")):
            name = ctx.return_value.request_context.session.client_params.clientInfo
            name.name = "custom-process"
            self.assertEqual(usage._client(), "antigravity")
            ctx.side_effect = LookupError()
            self.assertEqual(usage._client(), "antigravity")
            ctx.side_effect = None
            name.name = "Codex CLI"
            self.assertEqual(usage._client(), "codex")
            host.assert_called_once()
        self.assertEqual(runtime_info.TRANSPORT, "cli")
        self.assertEqual(usage._client(), "cli")

    def test_private_host_name_never_reaches_usage_log(self):
        path = self.root/"usage.jsonl"
        with (patch.object(instances, "_host", return_value="private-host-codex-user"),
              patch.object(server.mcp, "get_context", side_effect=LookupError()),
              patch.object(usage, "USAGE_LOG_FILE", path),
              config.use_settings(USAGE_LOG=True), instances.registered("stdio")):
            self.assertEqual(usage._client(), "other")
            usage.log_event({"tool":"web_search", "calls":[]})
            self.assertNotIn("private-host", path.read_text("utf8"))
            record, = (self.root / "instances").glob("*.json")
            self.assertNotIn("private-host", record.read_text("utf8"))
