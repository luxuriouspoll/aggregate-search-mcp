"""Read-only diagnostics. Never import the on-disk source again in a running server."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import sysconfig
from urllib.parse import urlsplit
from urllib.request import url2pathname

import psutil

from . import __version__

ROOT = Path(__file__).resolve().parent
VERSION_PATTERN = re.compile(r"(?=.{1,48}$)[0-9]+(?:\.[0-9]+){1,3}[a-zA-Z0-9.+-]*")


@dataclass(frozen=True)
class Snapshot:
    version: str | None
    files: dict[str, str]
    fingerprint: str | None


def _literal_version(data: bytes) -> str | None:
    try:
        for node in ast.parse(data).body:
            if (isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
                    and isinstance(node.value, ast.Constant)):
                value = node.value.value
                if isinstance(value, str) and VERSION_PATTERN.fullmatch(value):
                    return value
    except (SyntaxError, ValueError, RecursionError, UnicodeError):
        pass
    return None


def snapshot(root: Path) -> Snapshot:
    """Hash package .py files only. Neither timestamp changes nor user settings count."""
    files = {}
    version = None
    try:
        # Expand Windows 8.3 aliases and relative components once. Otherwise every
        # resolved child appears to escape a directory spelled with its short name.
        if root.is_symlink():
            return Snapshot(None, {}, None)
        root = root.resolve(strict=True)
        for directory, children, names in os.walk(root, onerror=_unreadable, followlinks=False):
            children[:] = [p for p in children if p.isidentifier() and p != "__pycache__"]
            for name in names:
                if not name.endswith(".py"):
                    continue
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file() or path.resolve() != path:
                    return Snapshot(None, {}, None)
                key = path.relative_to(root).as_posix()
                data = path.read_bytes()
                files[key] = hashlib.sha256(data).hexdigest()
                if key == "__init__.py":
                    version = _literal_version(data)
    except (OSError, RuntimeError):
        return Snapshot(None, {}, None)
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return Snapshot(version, files, digest if "__init__.py" in files else None)


def _unreadable(error: OSError) -> None:
    raise error


def changed_modules(before: Snapshot, after: Snapshot) -> list[str]:
    return sorted(name for name in before.files.keys() | after.files.keys()
                  if before.files.get(name) != after.files.get(name))


def installation() -> tuple[str | None, str]:
    """Read the installed distribution, avoiding stale .egg-info in the checkout."""
    try:
        paths = {sysconfig.get_path(k) for k in ("purelib", "platlib")}
        dist = next(metadata.distributions(name="aggregate-search-mcp", path=sorted(paths)), None)
        if dist is None:
            return None, "source"
        origin = json.loads(dist.read_text("direct_url.json") or "{}")
        version = dist.version
        if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
            return None, "unknown"
        if origin.get("dir_info", {}).get("editable"):
            url = urlsplit(origin.get("url", ""))
            if url.scheme == "file" and not url.netloc:
                if Path(url2pathname(url.path)).resolve() != ROOT.parent:
                    return version, "other"
            return version, "editable"
        if Path(dist.locate_file("aggregate_search")).resolve() != ROOT:
            return version, "other"
        return version, "installed"
    except (AttributeError, TypeError, ValueError, OSError, metadata.PackageNotFoundError):
        return None, "unknown"


def code_state(version: str, fingerprint: str | None, disk: Snapshot) -> str:
    if disk.version and disk.version != version:
        return "version_changed"
    if not disk.version or not disk.fingerprint or not fingerprint:
        return "unknown"
    return "current" if fingerprint == disk.fingerprint else "code_changed"


def started_at(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


START = snapshot(ROOT)
SOURCE_ID = hashlib.sha256(os.fsencode(os.path.normcase(str(ROOT)))).hexdigest()
TRANSPORT = "cli"
HOST = "unknown"
CLIENTS = ("antigravity", "codex", "claude", "cursor", "zcode", "deepseek", "cline", "vscode")


def client_host(name: str) -> str:
    if name == "code":
        return "vscode"
    return name if name in CLIENTS else "other"


def describe() -> tuple[str, list[str]]:
    """Return the always-visible line separately for very small response budgets."""
    disk = snapshot(ROOT)
    installed, kind = installation()
    state = code_state(__version__, START.fingerprint, disk)
    summary = f"运行 v{__version__} / 磁盘 {disk.version or '未知'} / 安装 {installed or '未知'} ({kind})"
    warnings = []
    if state in ("version_changed", "code_changed"):
        warnings.append("代码已变更，请重连或重启 MCP")
    elif state == "unknown":
        warnings.append("无法核验磁盘代码")
    else:
        summary += "，启动快照与磁盘一致"
    if kind == "other":
        warnings.append("解释器的安装记录指向另一份源码")
    elif installed and disk.version and installed != disk.version:
        warnings.append("安装记录与磁盘版本不同")
    if warnings:
        summary = "⚠ " + summary + "，" + "，".join(warnings)
    try:
        started = started_at(psutil.Process().create_time())
    except (psutil.Error, OSError, ValueError, OverflowError):
        started = "未知"
    details = [f"- 本进程 PID {os.getpid()}，启动于 {started}，方式 {TRANSPORT}"]
    if START.fingerprint:
        details.append(f"- 源码指纹（SHA-256 前 12 位）: {START.fingerprint[:12]}")
    if state in ("version_changed", "code_changed") and START.fingerprint and disk.fingerprint:
        names = changed_modules(START, disk)
        if names:
            safe = [n if re.fullmatch(r"[\w./-]{1,96}", n) else "（其它模块）" for n in names[:5]]
            details.append(f"- 变动模块共 {len(names)} 个: " + ", ".join(safe))
    if TRANSPORT == "cli":
        details.append("- 本次检查是新进程。查看常驻服务请用 aggregate-search instances 或客户端 web_status。")
    return summary, details
