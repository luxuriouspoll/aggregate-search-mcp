"""Opt-in, side-by-side wheel deployments. No imports of application settings."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from email.parser import BytesHeaderParser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

_RELEASES = "https://github.com/luxuriouspoll/aggregate-search-mcp/releases/download"
_VERSION = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", re.ASCII)
_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_MAX_WHEEL = 16 * 1024 * 1024
_SYSTEM = {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
           "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR",
           "LANG", "LC_ALL"}


class UpgradeError(Exception):
    """Safe to print. Never include arbitrary input, auth data or subprocess logs."""


def _version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise UpgradeError("版本号必须为三段数字，例如 0.6.2。")
    return tuple(map(int, value.split(".")))


def _download(url, limit):
    with urlopen(url, timeout=30) as response:
        if not response.geturl().startswith("https://"):
            raise UpgradeError("拒绝非 HTTPS 下载。")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise UpgradeError("发行文件超过大小限制。")
    return data


def _validate_wheel(data, version):
    info = f"aggregate_search_mcp-{version}.dist-info/"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set()
        total = 0
        for member in archive.infolist():
            name = member.filename
            total += member.file_size
            is_package_file = name.startswith("aggregate_search/") and (
                name.endswith(".py") or name in {"aggregate_search/templates/env.example",
                                                  "aggregate_search/templates/keys.example.json"})
            if (not (is_package_file or name.startswith(info)) or "\\" in name or ":" in name
                    or any(not p or p.startswith(".") or p.endswith((".", " ")) for p in name.split("/"))
                    or name.lower() in names or total > 64 * 1024 * 1024):
                raise UpgradeError("wheel 内有异常路径、重复成员或内容过大。")
            names.add(name.lower())
        meta = BytesHeaderParser().parsebytes(archive.read(info + "METADATA"))
        if (meta.get_all("Name") != ["aggregate-search-mcp"] or meta.get_all("Version") != [version]
                or not {"aggregate_search/__init__.py", "aggregate_search/__main__.py"} <= names):
            raise UpgradeError("wheel 项目、入口或版本不匹配。")


def _asset(args):
    _version(args.version)
    filename = f"aggregate_search_mcp-{args.version}-py3-none-any.whl"
    url = f"{_RELEASES}/v{args.version}/"
    digest = args.sha256
    if args.wheel:
        if not digest:
            raise UpgradeError("本地 wheel 必须同时提供可信的 --sha256。")
        with args.wheel.open("rb") as stream:
            data = stream.read(_MAX_WHEEL + 1)
    else:
        if args.offline:
            raise UpgradeError("--offline 需要本地 wheel 和 SHA-256。")
        if not digest:
            manifest = _download(url + "SHA256SUMS.txt", 65536).decode("utf-8-sig")
            matches = re.findall(r"^([A-Fa-f0-9]{64})[ \t]+\*?" + re.escape(filename) + r"\r?$",
                                 manifest, re.MULTILINE)
            if len(matches) != 1:
                raise UpgradeError("校验清单缺少对应 wheel 或存在重复记录。")
            digest = matches[0]
        data = _download(url + filename, _MAX_WHEEL)
    if (len(data) > _MAX_WHEEL or not _SHA256.fullmatch(digest)
            or hashlib.sha256(data).hexdigest() != digest.lower()):
        raise UpgradeError("wheel 大小或 SHA-256 校验失败。")
    try:
        _validate_wheel(data, args.version)
    except (KeyError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise UpgradeError("无法解析 wheel。") from exc
    return filename, data


def _state(root):
    path = root / "active.json"
    if root.is_symlink() or root.resolve() != root or path.is_symlink():
        raise UpgradeError("版本目录或状态文件不能是链接。")
    if not path.exists():
        return {"active": None, "previous": None}
    if not path.is_file() or path.stat().st_size > 4096:
        raise UpgradeError("版本记录异常。")
    state = json.loads(path.read_text("utf8"))
    if not isinstance(state, dict) or set(state) != {"active", "previous"} or not state["active"]:
        raise UpgradeError("版本记录不完整。")
    for item in state.values():
        if item is None:
            continue
        if (not isinstance(item, dict) or set(item) != {"slot", "version", "tokens"}
                or not isinstance(item["tokens"], bool) or not isinstance(item["slot"], str)
                or not re.fullmatch(r"env-[a-z0-9_]{8,32}", item["slot"])):
            raise UpgradeError("版本记录字段不合法。")
        _version(item["version"])
        slot = root / item["slot"]
        if slot.is_symlink() or slot.resolve() != slot:
            raise UpgradeError("拒绝使用链接的环境目录。")
    return state


@contextmanager
def locked(root):
    """The OS releases the advisory lock even after a process crash."""
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / "switch.lock"
    if path.is_symlink():
        raise UpgradeError("锁文件不能是链接。")
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UpgradeError("无法取得切换锁，请检查是否已有升级或回滚正在运行。") from exc
        yield


def _publish(root, current, previous):
    stream = tempfile.NamedTemporaryFile("w", dir=root, delete=False, encoding="utf8")
    path = Path(stream.name)
    try:
        with stream:
            json.dump({"active": current, "previous": previous}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(path, root / "active.json")
    finally:
        path.unlink(missing_ok=True)


def _python(slot):
    return slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _command(command, *, env, cwd, stage):
    try:
        result = subprocess.run(command, env=env, cwd=cwd, timeout=300, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise UpgradeError(f"{stage}超时。") from exc
    if result.returncode:
        raise UpgradeError(f"{stage}失败（退出码 {result.returncode}）。")


def _verify(uv, slot, version, cwd, env):
    python = str(_python(slot))
    _command([*uv, "--offline", "pip", "check", "--python", python], cwd=cwd, env=env, stage="依赖核对")
    # This also catches a missing venv or a stale editable import from another location.
    check = ("import sys, pathlib, importlib.metadata as m, aggregate_search as a; "
             "sys.exit(0 if a.__version__ == sys.argv[1] == m.version('aggregate-search-mcp') "
             "and pathlib.Path(a.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[2])) else 1)")
    _command([python, "-I", "-B", "-c", check, version, str(slot)], cwd=cwd, env=env, stage="安装版本与来源检查")
    _command([python, "-I", "-B", "-m", "aggregate_search", "selftest"], cwd=cwd, env=env, stage="离线自测")


def _prepare(args, uv, root, active, cwd, env, asset):
    filename, data = asset
    wheel = cwd / filename
    wheel.write_bytes(data)
    # Never rename a venv: generated launchers contain absolute paths.
    slot = Path(tempfile.mkdtemp(dir=root, prefix="env-"))
    tokens = args.tokens or bool(active and active["tokens"])
    offline = ["--offline"] if args.offline else []
    _command([*uv, "venv", "--offline", "--python", sys.executable, str(slot)],
             cwd=cwd, env=env, stage="创建独立环境")
    install_env = env.copy()
    if not args.offline:
        install_env.update({k: v for k, v in os.environ.items()
                            if k.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}})
    requirement = f"aggregate-search-mcp[tokens] @ {wheel.as_uri()}" if tokens else str(wheel)
    # A loaded .pyd can lock hard links in other environments and the uv cache on Windows.
    _command([*uv, *offline, "pip", "install", "--no-build", "--link-mode=copy",
              "--python", str(_python(slot)), requirement],
             cwd=cwd, env=install_env, stage="安装 wheel 和依赖")
    return {"slot": slot.name, "version": args.version, "tokens": tokens}


def _launch(root, active, action):
    if not active:
        raise UpgradeError("暂无托管版本，请先执行 managed upgrade。")
    slot = root / active["slot"]
    python = _python(slot)
    if not python.is_file() or not (slot / "pyvenv.cfg").is_file():
        raise UpgradeError("托管环境不完整，请检查版本目录或执行回滚。")
    cmd = [str(python), "-I", "-B", "-m", "aggregate_search"]
    if action == "instances":
        cmd.append("instances")
    if os.name != "nt":
        os.execv(cmd[0], cmd)
    return subprocess.call(cmd)


def _newer(args, active):
    target = _version(args.version)
    if active and target <= _version(active["version"]):
        raise UpgradeError("目标版本不高于当前托管版本，退回上一版请使用 rollback。")


def execute(args, root):
    state = _state(root)
    active = state["active"]
    if args.action in ("run", "instances"):
        return _launch(root, active, args.action)
    print("托管版本", active["version"] if active else "未安装",
          "，上一版", state["previous"]["version"] if state["previous"] else "无")
    if args.action == "status":
        return 0

    program = shutil.which("uv")
    if not program:
        raise UpgradeError("需要先安装 uv 并加入 PATH。")
    uv = [program, "--no-config", "--no-python-downloads"]
    env = {k: v for k, v in os.environ.items() if k.upper() in _SYSTEM}
    with tempfile.TemporaryDirectory(prefix="aggregate-verify-") as temp:
        cwd = Path(temp).resolve()
        env.update(AGGREGATE_SEARCH_HOME=str(cwd), SEARCH_NO_ACCOUNT_KEYS="true",
                   USE_SYSTEM_PROXY="false", USAGE_LOG="false", PYTHONUTF8="1")
        _command([*uv, "--version"], cwd=cwd, env=env, stage="uv 检查")
        if args.action != "rollback":
            _newer(args, active)
            if not os.access(root if root.exists() else root.parent, os.W_OK):
                raise UpgradeError("版本目录不可写。")
            asset = _asset(args)
            print(f"预检通过，目标 {args.version}，SHA-256 {hashlib.sha256(asset[1]).hexdigest()}")
            if args.action == "check":
                return 0
        elif not state["previous"]:
            raise UpgradeError("没有可供回滚的上一版。")

        with locked(root):
            if state != _state(root):
                raise UpgradeError("预检期间托管版本发生变化，请重新执行。")
            target = state["previous"] if args.action == "rollback" else _prepare(
                args, uv, root, active, cwd, env, asset)
            _verify(uv, root / target["slot"], target["version"], cwd, env)
            _publish(root, target, active)
    print(f"已切换至 {target['version']}。仅对下次 managed run 生效，请按需重连客户端。")
    return 0


def parser():
    cli = argparse.ArgumentParser(prog="aggregate-search managed", description="独立版本管理，保留原安装。")
    commands = cli.add_subparsers(dest="action", required=True)
    for action, help_text in (("check", "仅预检，不安装"), ("upgrade", "验证后切换到更高版本")):
        sub = commands.add_parser(action, help=help_text, allow_abbrev=False)
        sub.add_argument("version", help="三段版本号，例如 0.6.2")
        sub.add_argument("--wheel", type=Path, help="使用本地可信 wheel，须指定 --sha256")
        sub.add_argument("--sha256", help="指定预期摘要，默认读取对应 GitHub Release 的清单")
        sub.add_argument("--offline", action="store_true", help="只用本地 wheel 和 uv 缓存")
        if action == "upgrade":
            sub.add_argument("--tokens", action="store_true", help="安装可选 token 计数依赖，后续升级保留")
    commands.add_parser("status", help="显示当前和上一个托管版本")
    commands.add_parser("rollback", help="重新验证并切回上一个托管环境")
    commands.add_parser("run", help="以 stdio 启动当前托管版本")
    commands.add_parser("instances", help="用托管版本检查实例（需 0.6.1 及以上）")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        # Never let a marked source checkout start a normal wheel with the user's credentials.
        marker = Path(__file__).resolve().parents[1] / ".aggregate-search-dev"
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        else:
            raise UpgradeError("开发副本禁用托管入口。请在独立的普通安装中运行。")
        return execute(args, Path.home().resolve() / ".aggregate-search-versions")
    except UpgradeError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"版本管理失败（{type(exc).__name__}），请核对发行版、网络和目录权限。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
