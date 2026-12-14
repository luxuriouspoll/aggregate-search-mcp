"""Isolate offline imports and replays, including FastMCP's cwd-relative .env."""
import os
import tempfile
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def offline_env():
    # Entry points run in their own process. Restore cwd before removing the sandbox on Windows.
    previous = os.getcwd()
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "PYTHONUTF8", "PYTHONIOENCODING"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(os.environ, env, clear=True, AGGREGATE_SEARCH_HOME=home,
                   AGGREGATE_SEARCH_PROFILE="isolated",
                   SEARCH_NO_ACCOUNT_KEYS="true", USAGE_LOG="false"),
    ):
        os.chdir(home)
        try:
            yield
        finally:
            os.chdir(previous)
