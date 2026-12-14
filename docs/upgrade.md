# 可选的升级预检、独立安装与回滚

如果你只用一个客户端，按[常规安装与就地升级](usage-guide.md)即可。多个 stdio 客户端同时使用时，可以给它们指定同一个稳定的启动入口。以后只需执行一条升级命令，各客户端在下一次重连时使用新版本。正在处理请求的进程继续使用原环境。

## 一次性设置

需要 Python 3.10 或更高版本、uv 和 **0.6.2 或更高版本的启动入口**。0.6.0 的全局工具没有 `managed` 命令。已有程序、可编辑安装和 MCP 注册项都可以保留。请用可信的、未运行过 `scripts/init_dev.py` 的独立源码副本，或已校验的正式 wheel 安装启动入口。带开发标记的副本会拒绝托管命令。

在普通源码副本中执行以下命令。示例将启动入口装在用户目录的全新虚拟环境中。请选择尚未使用的目录，后续保留这个环境及其基础 Python。

### Windows PowerShell

```powershell
$launcher = Join-Path $HOME 'aggregate-launcher'
uv venv $launcher
uv pip install --python $launcher .
$entry = Join-Path $launcher 'Scripts\aggregate-search.exe'
& $entry --version
& $entry managed status
& $entry managed check 0.6.0
```

### macOS 和 Linux

```sh
launcher="$HOME/aggregate-launcher"
uv venv "$launcher"
uv pip install --python "$launcher" .
entry="$launcher/bin/aggregate-search"
"$entry" --version
"$entry" managed status
"$entry" managed check 0.6.0
```

下文的 `aggregate-search` 代表这个**启动入口的绝对路径**，PowerShell 中可用 `& $entry`，其他终端用 `"$entry"`。上例只预检已有正式发行包的 0.6.0，便于验证下载和校验流程。无需先装旧版。首次安装直接选择所需版本。

## 预检与一键切换

| 命令 | 行为 |
|---|---|
| `aggregate-search managed status` | 查看当前和上一个托管版本。入口自身的 `--version` 只说明启动器版本 |
| `aggregate-search managed check X.Y.Z` | 检查 uv、目录、版本顺序、发行包内容及摘要。下载至内存，不安装也不改版本记录 |
| `aggregate-search managed upgrade X.Y.Z` | 自动预检，在新虚拟环境安装，通过依赖、安装来源、版本检查和离线自测后切换 |
| `aggregate-search managed run` | 以 stdio 启动当前托管版本。只给选择托管的客户端使用 |
| `aggregate-search managed instances` | 用选定版本查看本地进程，要求目标版本至少为 0.6.1 |
| `aggregate-search managed rollback` | 离线检查上一环境并自测，通过后交换当前与上一版本 |

将 `X.Y.Z` 替换成三段版本号，不带 `v`。默认只从[本项目 GitHub Releases](https://github.com/luxuriouspoll/aggregate-search-mcp/releases)按版本获取 wheel 和 `SHA256SUMS.txt`。**只推送源码或标签不会生成这些附件。** 同源校验能发现文件损坏，无法独立证明发布者身份。可以用 `--sha256` 固定通过其他可信渠道核对过的摘要。

尚未上传发行附件时，使用可信构建的本地 wheel，必须提供预期的 64 位十六进制 SHA-256。例如在 PowerShell 中给 `$wheel` 和 `$digest` 赋值后执行以下命令。

```powershell
& $entry managed check 0.6.2 --wheel $wheel --sha256 $digest
& $entry managed upgrade 0.6.2 --wheel $wheel --sha256 $digest
```

可在 `upgrade` 时加 `--tokens` 安装可选的 tiktoken，后续升级会保留该选择。首次托管不会从全局工具自动推断额外依赖。uv 默认从包索引获取依赖的预编译 wheel。各版本复制依赖文件，避免 Windows 上已加载的扩展模块占用其它环境的硬链接，代价是每个环境需要独立的磁盘空间。已有完整 uv 缓存时，本地 wheel 模式可加 `--offline`。预检不解析所有依赖，网络、可用空间或依赖问题仍可能在实际安装时失败。

## 让客户端跟随切换

首次安装通过后，仅对准备启用托管的客户端修改启动项。保留原来设置的环境变量，尤其是 `AGGREGATE_SEARCH_HOME`。下面是一个 stdio 注册示例，使用时替换可执行文件路径。

```json
{
  "mcpServers": {
    "aggregate-search": {
      "command": "/absolute/path/to/aggregate-search",
      "args": ["managed", "run"]
    }
  }
}
```

重连后在该客户端调用 `web_status` 核对实际版本。不同环境的已登记服务会显示 `other_source`，因为它们使用各自的源码目录。早期版本没有登记功能，需分别检查客户端。普通的无参数启动、HTTP 服务或原有 uv 工具仍使用各自的安装。

## 回滚与失败处理

- 第一次托管安装没有上一版。若要恢复原有入口，改回先前的可执行文件路径和参数。后续升级只接受更高版本。
- 执行 `aggregate-search managed rollback` 后按需重连。再次回滚可切回刚才的版本。该操作需要 uv 和完好的旧环境，无需重新下载发行包。
- 版本保存在 `~/.aggregate-search-versions/`。写入者使用系统文件锁，最后原子替换 `active.json`。下载、摘要、安装、依赖或自测失败时保留原选择。预检和升级不调用搜索厂商，也不导入应用配置。只有正式启动服务或查看实例时使用正常配置。
- 不自动终止服务或删除历史环境。安装中断后可能留下未选中的目录。清理前请核对版本记录，确保没有进程仍在使用它，保留当前和上一个环境。
- **回滚范围是应用程序和依赖**。配置、Key、SQLite 数据和用量计数不会随程序回退。跨越包含数据迁移的版本时，先阅读变更记录，并在停用共享该配置的所有实例后单独备份数据。不要把备份、版本目录或配置放进 Git。
