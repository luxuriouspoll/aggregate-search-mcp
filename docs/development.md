# 开发环境与实例检查

从 0.6.1 起可选用独立开发环境。默认仍为 stdio。每个客户端继续管理自己的服务进程，原来的四个 MCP 工具和调用参数不变。新增的 `instances` 是本机 CLI 命令，不向远程 MCP 客户端开放进程列表。

## 初次设置

只在独立的开发副本中执行。请先核对当前目录，再运行开发初始化。不要对正在被生产可编辑安装引用的目录执行这个步骤。

### Windows PowerShell

```powershell
python scripts/init_dev.py
uv venv .venv                 # 已有项目专用虚拟环境时跳过
uv pip install --python .venv -e .
.\.venv\Scripts\aggregate-search.exe init
.\.venv\Scripts\aggregate-search.exe path
.\.venv\Scripts\aggregate-search.exe status
.\.venv\Scripts\aggregate-search.exe instances
```

### macOS 和 Linux

```sh
python3 scripts/init_dev.py
uv venv .venv                 # 已有项目专用虚拟环境时跳过
uv pip install --python .venv -e .
.venv/bin/aggregate-search init
.venv/bin/aggregate-search path
.venv/bin/aggregate-search status
.venv/bin/aggregate-search instances
```

使用上述路径能明确选择开发环境。不带路径的 `aggregate-search` 可能仍指向全局安装。调试 MCP 时只给测试客户端指定开发目录里可执行文件的绝对路径，参数留空。生产客户端保留原命令，无需重新注册或连接 HTTP。

## 隔离范围

| 项目 | 有开发标记的源码树 | 常规安装 |
|---|---|---|
| 解释器 | 项目独立 `.venv` | 原有全局工具或其它环境 |
| 配置 | 开发根目录下的 `.aggregate-search/` | `AGGREGATE_SEARCH_HOME` 或用户目录下的 `.aggregate-search/` |
| 厂商账户 | 不加载账号池，禁止发出账号请求 | 沿用配置的账号及限制 |
| 状态 | 开发目录内的独立 SQLite、用量记录和实例登记 | 各实例按配置目录共享本地计数、账号冷却和实例登记 |

`scripts/init_dev.py` 创建本地标记 `.aggregate-search-dev`。有标记时，项目会忽略继承的应用配置、Key、日志路径及配置目录覆盖，不迁移旧配置，也拒绝 `init --from`。测试用的匿名硬锁不可通过工具参数或开发目录的 `.env` 解除。网络代理仍由操作系统和客户端网络环境决定。开发隔离不能阻止匿名请求联网，请只用公开材料进行实搜。

初始化后的 `path` 必须指向当前开发副本下的 `.aggregate-search`。在 `status` 中检查“开发隔离模式”及账号硬锁。不要把真实凭据复制进开发目录。不要将开发目录、单个配置文件或数据库链接到生产位置。

标记、运行目录和 `.venv` 都已忽略，不随 Git 或发行包分发。换电脑或重新克隆后请重新初始化。普通 wheel 安装也不会继承源码树的开发标记。自动化测试另用 `AGGREGATE_SEARCH_PROFILE=isolated` 配合新建的临时目录（工作目录和配置目录均指向该绝对路径）及经过清理的环境，仅用于模拟配置，不要在日常客户端设置它。

## 实例检查

下表的命令请使用目标环境的可执行文件运行。

| 命令 | 作用 |
|---|---|
| `aggregate-search status` | 新进程读取当前磁盘代码和安装记录，不能代表旧客户端 |
| `aggregate-search instances` | 当前配置目录登记的服务，加上同一用户可见、按启动器名称识别的未登记候选 |
| `aggregate-search instances --registered-only` | 仅查看当前配置目录的已登记服务 |
| `aggregate-search instances --json` | 输出结构化结果，可与 `--registered-only` 组合 |
| 客户端调用 `web_status` | 查看该客户端当前连接的进程、启动时间、传输方式、运行版本、磁盘版本、安装记录和变化模块 |

状态栏中的“运行版本”来自内存，“磁盘版本”由 AST 读取版本字面量，检查时不会执行磁盘上的新代码。“安装版本”来自当前解释器的已安装发行包元数据。服务启动时对包内 Python 源文件建立 SHA-256 快照，再在查看状态或检查实例时比较。源码变更包括新增、删除和内容修改。只修改时间戳、文档、配置、日志或测试文件不会触发代码告警。

| JSON 状态 | 处理方式 |
|---|---|
| `current` | 运行版本和启动快照与当前磁盘一致 |
| `version_changed` | 磁盘版本已变化。完成当前任务后在对应客户端重连 |
| `code_changed` | 同版本源码有变动。通过该客户端的 `web_status` 查看变动模块，按需重连 |
| `metadata_changed` | 安装记录与运行版本或导入来源存在差异。核对当前解释器和可编辑安装指向 |
| `other_source` | 同一配置目录下的另一份安装。未拿本目录的源码替它判断 |
| `unknown` | 无法核实。旧版本未登记，或源文件读取异常。请在对应客户端确认 |

登记文件位于配置目录的 `instances/`。只保存 PID、创建时间、宿主类别、传输方式、版本、安装方式和摘要。0.6.6 起使用白名单类别，未知宿主记为 `other`。不会保存完整命令行、源码绝对路径、Key、账号、查询或代理地址。进程正常退出时移除自身记录。检查命令会清理已经退出或 PID 被复用的记录；无权限、无法解析或身份无法确定时跳过。不会终止、重启或重载其它进程。

已登记的 PID 指实际运行 Python 服务的进程。未登记时可能只能看到同名启动器，早期用 `python -m` 启动的服务也可能无法自动发现。不同配置目录之间不读取对方的登记文件。宿主类别来自父进程链，经过中间启动器时仅供参考。用量统计优先识别握手中的客户端名称，无法识别时使用启动时的宿主类别。启动指纹反映启动时磁盘文件的内容，无法还原更早的内存快照。

## 离线验证与升级

```powershell
.\.venv\Scripts\python.exe -B -m aggregate_search selftest
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -I -B -m unittest discover -s scripts -p test_check_dist.py
.\.venv\Scripts\python.exe scripts/eval_search.py --output eval-run.tmp --compare evals/result-0.5.4.json
.\.venv\Scripts\python.exe scripts/eval_ranking.py --check
```

开发完成后，先在隔离环境验证源码和发行包。发布并验证新版本后，再单独升级生产入口和依赖。0.6.2 的[独立升级与回滚](upgrade.md)需要使用没有开发标记的普通安装作为入口。带标记的开发副本禁用托管命令，避免启动会读取用户配置的普通 wheel。代码或依赖升级需要重连相应的 MCP 进程。日常可热加载的运行配置仍按原规则生效。无需在进程内执行模块热重载。
