"""Per-profile MCP registration plus best-effort discovery of older launchers."""
from __future__ import annotations

from contextlib import contextmanager
from itertools import islice
import json
import os
from pathlib import Path
import re
import tempfile
import threading

import psutil

from . import __version__, config, runtime_info

_LAUNCHERS = {"aggregate-search", "aggregate-search-mcp"}
_NAME = re.compile(r"(\d{1,10})-(\d{1,19})\.json")
_HASH = re.compile(r"[0-9a-f]{64}")
_HOST = re.compile(r"[\w .+-]{1,64}")
_STATES = {
    "current": "一致", "version_changed": "版本变化，请重连",
    "code_changed": "代码变化，请重连", "unknown": "版本未知",
    "other_source": "其他安装，未比较", "metadata_changed": "请检查安装记录",
}


def _name(process) -> str:
    return process.name().lower().removesuffix(".exe")


def _created(process) -> int:
    return round(process.create_time() * 1_000_000)


def _host(process) -> str:
    # Windows console scripts can have both a launcher and a venv interpreter.
    try:
        for parent in process.parents()[:8]:
            name = _name(parent)
            if name in _LAUNCHERS or re.fullmatch(r"pythonw?[\d.]*|uvx?|py", name):
                continue
            if name == "language_server":
                try:
                    if "antigravity" in parent.exe().lower():
                        return "antigravity"
                except (OSError, psutil.Error):
                    pass
            return name if _HOST.fullmatch(name) and not config.contains_credential(name) else "unknown"
    except (psutil.Error, OSError):
        pass
    return "unknown"


def _directory() -> Path:
    directory = config.CONFIG_DIR / "instances"
    if directory.is_symlink() or directory.resolve() != config.CONFIG_DIR.resolve() / "instances":
        raise OSError("invalid instance directory")
    return directory


def _publish(transport: str) -> Path:
    process = psutil.Process()
    created = _created(process)
    runtime_info.HOST = runtime_info.client_host(_host(process))
    installed, kind = runtime_info.installation()
    data = {
        "schema": 1, "pid": process.pid, "created_us": created, "host": runtime_info.HOST,
        "transport": transport, "version": __version__, "installed": installed,
        "installation": kind, "source_id": runtime_info.SOURCE_ID,
        "fingerprint": runtime_info.START.fingerprint,
    }
    directory = _directory()
    config.ensure_home()
    directory.mkdir(mode=0o700, exist_ok=True)
    dest = directory / f"{process.pid}-{created}.json"
    stream = tempfile.NamedTemporaryFile("w", encoding="utf8", dir=directory, suffix=".tmp", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    _schedule_cleanup(dest)
    return dest


@contextmanager
def registered(transport: str):
    """The registry is advisory. Failure never stops stdio or writes to stdout."""
    previous = runtime_info.TRANSPORT, runtime_info.HOST
    runtime_info.TRANSPORT, runtime_info.HOST = transport, "unknown"
    path = None
    try:
        try:
            path = _publish(transport)
        except (OSError, psutil.Error, ValueError, RuntimeError):
            config.log("无法登记本机 MCP 实例，服务继续运行。")
        yield
    finally:
        runtime_info.TRANSPORT, runtime_info.HOST = previous
        if path is not None:
            try:
                if path.parent == _directory():
                    path.unlink(missing_ok=True)
            except (OSError, RuntimeError):
                config.log("无法移除实例记录，稍后可用 instances 检查。")


def _read(path, match):
    # Never echo arbitrary fields, filenames, paths or unvalidated text from a record.
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        return None
    data = json.loads(path.read_text(encoding="utf8"))
    pid, created = map(int, match.groups())
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or type(data.get("pid")) is not int or type(data.get("created_us")) is not int
            or pid <= 0 or created <= 0
            or data.get("pid") != pid or data.get("created_us") != created
            or data.get("transport") not in ("stdio", "streamable-http")
            or data.get("installation") not in ("editable", "installed", "source", "other", "unknown")
            or not _HOST.fullmatch(data.get("host", ""))
            or not _HASH.fullmatch(data.get("source_id", ""))
            or not runtime_info.VERSION_PATTERN.fullmatch(data.get("version", ""))
            or data.get("installed") is not None and not runtime_info.VERSION_PATTERN.fullmatch(data["installed"])
            or data.get("fingerprint") is not None and not _HASH.fullmatch(data["fingerprint"])):
        return None
    return data


_RECORD_ERRORS = (OSError, ValueError, TypeError, OverflowError, RecursionError, RuntimeError, psutil.Error)
_CLEANUP_THRESHOLD = 16
_CLEANUP_LIMIT = 64


def _file_id(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_record(path, match):
    """Return a live registration, or remove a confirmed stale record. Fail closed on uncertainty."""
    config.require_private_file(path)
    before = _file_id(path)
    data = _read(path, match)
    if data is None:
        raise ValueError("invalid instance record")
    try:
        proc = psutil.Process(data["pid"])
        created = _created(proc)
        if created <= 0:
            raise ValueError("unknown process creation time")
        if created == data["created_us"] and proc.status() != psutil.STATUS_ZOMBIE:
            return data, proc
    except psutil.NoSuchProcess:
        pass
    # The PID is gone or has been reused. Don't unlink a replacement or a linked file.
    if path.parent != _directory() or before != _file_id(path):
        raise OSError("registration changed during inspection")
    config.require_private_file(path)
    path.unlink()
    return None


def _clean_stale(paths):
    for path in paths:
        if match := _NAME.fullmatch(path.name):
            try:
                _check_record(path, match)
            except _RECORD_ERRORS:
                continue


def _schedule_cleanup(current):
    """Bound the startup scan. Never wait for other processes or their permissions."""
    try:
        with os.scandir(current.parent) as entries:
            names = (entry.name for entry in entries if entry.name.endswith(".json"))
            paths = [current.parent / name for name in islice(names, _CLEANUP_LIMIT + 1)
                     if name != current.name]
        if len(paths) >= _CLEANUP_THRESHOLD:
            threading.Thread(target=_clean_stale, args=(paths[:_CLEANUP_LIMIT],),
                             name="mcp-instance-cleanup", daemon=True).start()
    except (OSError, RuntimeError):
        pass


def _registered_rows(report, disk):
    processes = []
    try:
        paths = list(_directory().glob("*.json"))
    except (OSError, RuntimeError):
        report["skipped"] += 1
        return processes
    for path in paths:
        match = _NAME.fullmatch(path.name)
        if not match:
            continue
        try:
            checked = _check_record(path, match)
            if checked is None:
                report["cleaned"] += 1
                continue
            data, proc = checked
            state = "other_source"
            if data["source_id"] == runtime_info.SOURCE_ID:
                state = runtime_info.code_state(data["version"], data["fingerprint"], disk)
                if state == "current" and (data["installation"] == "other" or
                                           data["installed"] and data["installed"] != data["version"]):
                    state = "metadata_changed"
            row = {key: data[key] for key in ("pid", "host", "transport", "version", "installed", "installation")}
            row["host"] = runtime_info.client_host(row["host"])
            row.update(state=state, registered=True, started=runtime_info.started_at(proc.create_time()))
            report["instances"].append(row)
            processes.append(proc)
        except _RECORD_ERRORS:
            report["skipped"] += 1
    return processes


def _add_unregistered(report, processes):
    """Only look at process names and ancestry. Never read command lines or environments."""
    own = psutil.Process()
    excluded = {own.pid}
    for proc in [own, *processes]:
        excluded.add(proc.pid)
        try:
            excluded.update(p.pid for p in proc.parents() if _name(p) in _LAUNCHERS)
        except (OSError, psutil.Error):
            continue
    for proc in psutil.process_iter(["name"]):
        try:
            if proc.pid in excluded or (proc.info["name"] or "").lower().removesuffix(".exe") not in _LAUNCHERS:
                continue
            if proc.username() != own.username() or proc.status() == psutil.STATUS_ZOMBIE:
                continue
            report["instances"].append({
                "pid": proc.pid, "host": runtime_info.client_host(_host(proc)), "transport": None, "version": None,
                "installed": None, "installation": "unknown", "registered": False, "state": "unknown",
                "started": runtime_info.started_at(proc.create_time()),
            })
        except (psutil.Error, OSError, ValueError, OverflowError):
            continue


def inspect_instances(*, registered_only=False) -> dict:
    disk = runtime_info.snapshot(runtime_info.ROOT)
    report = {"disk_version": disk.version, "development": config.DEVELOPMENT, "instances": [],
              "cleaned": 0, "skipped": 0}
    processes = _registered_rows(report, disk)
    if not registered_only:
        try:
            _add_unregistered(report, processes)
        except (OSError, psutil.Error):
            report["skipped"] += 1
    report["instances"].sort(key=lambda row: row["pid"])
    return report


def print_instances(*, as_json=False, registered_only=False) -> int:
    report = inspect_instances(registered_only=registered_only)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    scope = "开发隔离" if report["development"] else "当前配置"
    print(f"本机 MCP 实例（{scope}，磁盘版本 {report['disk_version'] or '未知'}）")
    rows = report["instances"]
    print("PID      宿主                传输              运行版本    启动时间                  状态")
    for row in rows:
        print(f"{row['pid']:<8} {row['host']:<19} {row['transport'] or '-':<17} "
              f"{row['version'] or '-':<11} {row['started']:<25} {_STATES[row['state']]}")
    registered_count = sum(row["registered"] for row in rows)
    stale = sum(row["state"] in ("version_changed", "code_changed") for row in rows)
    print(f"已登记 {registered_count}，需要重连 {stale}，未登记候选 {len(rows) - registered_count}，"
          f"清理失效记录 {report['cleaned']}，无法核验 {report['skipped']}。")
    if len(rows) > registered_count:
        print("未登记候选按启动器名称识别，可能是旧版、其它配置目录或临时 CLI，请在对应客户端调用 web_status 核实。")
    return 0
