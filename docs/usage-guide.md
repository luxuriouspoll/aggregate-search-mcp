# aggregate-search 使用指南

> 安装示例使用已发布的 [v0.6.7](https://github.com/luxuriouspoll/aggregate-search-mcp/releases/tag/v0.6.7)。0.6.2 提供[可选升级预检和回滚](upgrade.md)，并包含 0.6.1 的[开发隔离、实例检查及代码变更提醒](development.md)。

第一次使用可从下方安装开始。已用旧版的用户可以保留 MCP 注册项、配置和本地用量记录，直接更新程序。完整参数见 [项目介绍](../README.md)。

本指南适用于 **v0.6.7**，支持 21 家厂商和四个工具。升级后可以使用 TinyFish、Linkup、Exa Lite、Tavily 匿名访问、站点排除、批量抓取、故障暂停和完整响应预算。

## 0.6.7

升级后请重连 stdio 客户端，以便刷新 `web_fetch` 的 `free_only` 参数。

### 免费批次后如何续读

假设上次未指定后端，结果给出的下一位置是 2500。下一次用同一网址，省略 `provider`，向 `web_fetch` 传入以下参数。

```json
{"url":"https://docs.python.org/3/library/asyncio-task.html","start_index":2500,"free_only":true}
```

```sh
aggregate-search fetch 'https://docs.python.org/3/library/asyncio-task.html' --start-index 2500 --free-only
aggregate-search usage 7 --fetch
aggregate-search usage 7 --fetch --json
```

- `free_only` 是布尔值，默认 `false`。单页和批量都可要求本次强制匿名。可同时使用 `focus`，按原文顺序翻页时请省略它。不得通过 `false` 覆盖硬锁、服务端免费模式或开发隔离。
- 点名后端时优先检查专属缓存，未命中才检查完全相同网址和实际后端的通用匿名记录。通常先查内存，开启共享后还可只读查找已完成的共享记录。命中不延长有效期。不匹配时保留原记录，点名请求按原有策略执行，可能动用账号。
- 带查询串、普通片段和 GitHub 专用链接不会进入普通网页共享缓存。另一个进程读取带参数的网址可能需要重新请求。若要避免使用账号，仍需显式传 `free_only=true`。

### 如何读抓取诊断

`usage --fetch` 将独立单页和每个批次去重后的页面各计一次，批次汇总不再计页。JSON 结果在 `fetch` 下提供以下汇总。

| 字段 | 含义 |
|---|---|
| `pages` | 统计到的抓取页数 |
| `explicit`、`free_only`、`continued` | 点名后端、执行时强制匿名、正数 `start_index` 的次数。这三项可以重叠。默认策略下恰好走匿名不等于强制匿名 |
| `cache_levels` | `memory` 进程内、`shared` 共享磁盘、`merged` 等待同一次在途结果 |
| `miss_reasons` | `not_cached` 没有可用记录、`expired` 本地原文过期、`disabled` 关闭网页缓存、`shared_off` 未开启共享、`query` 或 `fragment` 不共享、`provider_mismatch` 后端不匹配、`incompatible` 身份或配置不兼容、`github_direct` 不走普通共享路径，以及 `rejected`、`deadline`、`internal` 等未完成原因 |

单页日志新增 `cache_level`、`cache_miss_reason` 和上述三个布尔值。未命中时层级为 `none`。旧记录无法判断的层级或原因显示为 `unknown`，没有标记的旧记录不计入三项布尔计数。分类只记录可观察到的原因。例如不同进程的配置或网络标识不同，仅凭本机的一次未命中无法推断具体差异。新增诊断不记录网址、查询词、Key、代理、网址指纹或原始客户端名称。

启动登记后，若同一配置目录的 JSON 文件超过 16 条，后台最多检查 64 条。仅在核对 PID 和创建时间后清理确认失效的登记。权限不足、文件身份异常、格式无效或无法确认的记录保留。此操作不会结束进程。需要完整检查时仍可用 `aggregate-search instances`。

## 0.6.6

**GitHub REST 认证可选**。默认匿名。需要认证时，可在启动进程的环境变量或服务私有配置文件中配置单个 `GITHUB_TOKEN`，优先采用非空环境变量。文件更新在下次调用时加载，环境变量更改后需重启对应服务。不要把令牌写入仓库、命令行或聊天。建议使用专门的、仅有公开仓库只读权限的令牌。服务无法替你收窄令牌本身的授权范围。若宿主已继承同名变量，启动后也可能使用该凭据。

- 只有 `https://api.github.com` 上的 GitHub REST 读取请求可使用令牌，不跟随重定向。Raw 一律匿名。`SEARCH_NO_ACCOUNT_KEYS=true`、`SEARCH_MODE=free`、`free_only=true` 和开发隔离模式均禁止发送令牌，仍可尝试匿名通道。单次搜索的 `search_mode` 不改变后续网页抓取模式。
- 使用认证的 REST 请求计入整批账号预占上限，不占匿名 IP 的本地小时预算，不更新匿名剩余额度。认证响应不会写入共享缓存，也不会交给后续匿名请求。认证失败不再把同一链接发给第三方后端。仅提交适合当前 MCP 客户端读取的公开链接。
- `web_status` 和 `aggregate-search usage 7 --github` 显示令牌策略。JSON 报告中的 `token_configured` 表示已配置，`token_enabled` 表示当前策略允许使用，均不代表上游授权有效。匿名预算仍可通过 `remaining` 和 `used_hour` 查看。
- 可直接抓取 `https://github.com/<owner>/<repo>/pull/<编号>` 的标题与正文。该链接不能带查询串或片段。文件路径支持 `@types/node`、`%20` 和 UTF-8 编码的中文文件名。空段、路径穿越、编码的分隔符或控制字符会被拒绝。

**共享缓存与统计**。开启 `SHARED_CACHE=true` 后，在版本、配置目录、匿名硬锁、代理及内容相关设置一致时，`free` 和 `auto` 可以双向复用通过质量检查的匿名首轮搜索结果。匿名抓取到的普通网页也可在这两种模式下复用，包括批量与单页之间的续读。首次任务仍在进行时，另一模式只会等待已验证的匿名磁盘结果，不会接收账号响应。从 0.6.7 开始，点名后端时还可以只读复用同一网址、同一后端的通用匿名缓存。带查询串的网址或关闭缓存的请求不使用这份网页磁盘缓存。

不同的热加载序号、日志选项和展示预算不会隔离磁盘结果。更改搜索或网页缓存有效期只影响对应类别。进程内合并仍按配置快照隔离。公开文档正文含 `?token=demo` 等示例可缓存，签名 URL、明确的云签名和本机已配置凭据仍会拦截。正文缓存保存在本机，敏感内容不应提交给搜索或抓取服务。客户端优先按握手名分类，无法识别时回退到进程启动时识别的白名单宿主，其余记为 `other`。

**SQLite 备份**。`state.db` 的 WAL 达到 100 页后会尝试检查点，正常退出时再尽力执行一次被动检查点。活跃读写可能影响进度，WAL 文件也可能保留复用空间。在线备份请使用 SQLite 备份接口，例如 Python 的 `Connection.backup()`。也可以停掉共享配置的所有实例，再备份整个配置目录。只复制运行中的 `state.db` 可能漏掉近期已提交的计数。

## 0.6.5 的 GitHub 直取与诊断

不指定 `provider` 时，公开仓库首页、文件和代码行优先尝试 GitHub Raw。未要求等待的 502、503、504 最多短暂退避重试一次。遇到 `Backend.max_conn reached` 会跳过原地址重试并短暂暂停 Raw。读取超时或临时故障持续时，在剩余时限内尝试 [GitHub 官方 Contents / README API](https://docs.github.com/en/rest/repos/contents)。匿名直取失败后仍可按原有策略回退到其他抓取厂商。直取确认超过 2 MB、二进制或所选范围为空时，停止并说明原因。普通文件的 404 不会在原地址反复请求，仓库首页可继续尝试其他常见 README 文件名。

只有受支持的公开 HTTPS 链接走这条直取路径。0.6.5 采用匿名直取，不更改代理，不跟随重定向。要让普通抓取后端也只走匿名，请给批次传 `free_only=true`，或使用服务端硬锁。

**分支名与行号**。Raw 读取保留完整路径。Contents API 需要把引用名与文件路径分开，带斜杠的分支名可能和子目录混淆。对多段路径，服务只对 `HEAD`、`main`、`master`、版本号形式的标签或完整提交号尝试 Contents 补救。其他多段路径会跳过这一步，报告中可查看 `ambiguous_ref`。精确引用推荐使用完整的 40 位提交号。行号按源文件换行计算，超过文件末尾会标明实际行数。普通后端回退时，即使响应预算很小，也会在返回摘录时保留行号未核实提示。

```powershell
aggregate-search fetch-batch --free-only 'https://github.com/luxuriouspoll/aggregate-search-mcp/blob/v0.6.6/aggregate_search/__init__.py#L1-L3' 'https://github.com/luxuriouspoll/aggregate-search-mcp/blob/v0.6.6/aggregate_search/__init__.py#L7'
aggregate-search usage 7 --github
aggregate-search usage 7 --github --json
```

**文件缓存**。在同一配置和版本下，Raw 和 Blob 同一文件的不同代码行可以复用已脱敏的完整原文，再按请求的行号截取。普通分支和仓库首页默认 600 秒，显式 `refs/tags` 或形如 `v1.2.3` 的引用默认 3600 秒，40 位提交号默认 86400 秒。版本标签根据链接形式识别，未额外请求 GitHub 查询引用类型。Issue 和 Release 沿用 `FETCH_CACHE_TTL`，默认 300 秒。将其设为 0 可关闭所有网页缓存。跨进程原文复用须另开 `SHARED_CACHE=true`，超过共享库单条大小限制的内容只在内存复用。行号直取失败时，普通后端返回的内容不会写入行号缓存。

**额度保护**。同一配置目录用 `github-budget.sqlite3` 记录匿名 REST 请求的预占时间与上游额度，不保存网址和源码。每次发送前通过 SQLite 事务预占，默认滚动一小时上限 40 次，失败也占用。匿名 Issue、PR、Release、Contents 和 README API 请求共用这一上限，Raw 不计入。上游已知剩余不超过 10 次时停止预占，遇到限流遵循 Retry-After 或重置时间，额度库不可用时跳过 REST。单批最多 3 次补救，不包括直接请求的 Issue / PR / Release。可在配置模板中调整 `GITHUB_API_HOURLY_LIMIT`、`GITHUB_API_RESERVE` 和 `GITHUB_BATCH_RESCUES`。

当上游余量未知时，多个进程先共用一次探测机会。首个正常业务请求取得余量后，其余请求按最新额度决定是否发送，无需额外查询额度。排队等待期间会复查取消、超时和新限额。已预占并开始发送的请求，即使被取消也保留计数。并发读取同一文件时，二进制和超限等停止原因也会传递给等待者，避免额外的第三方抓取。

**查看报告**。统计周期适用于成功率、缓存、错误和回退次数。额度字段展示当前滚动窗口，不受报告天数影响。`reserve` 是配置的预留次数，`reserve_skips` 记录统计期内因达到预留线而跳过的次数。`remaining` 来自上次响应头与随后本地预占，未取得有效响应头时显示未知。报告本身不会联网。共享出口还可能有其他使用者，无法保证实时余量。[GitHub 限流说明](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)。关闭日志后仍会记账。历史版本没有记录状态码时，无法补全旧数据。

## 0.6.4 的使用与验证

**匿名优先与提速**。普通 `auto` 查询先检查去重、筛选后的证据。如果启用了 `ENABLE_KEYLESS` 或自建 SearXNG，可先匿名补充。覆盖仍不足时才按策略重试有账号的限流来源，重试计入补搜目标。简单查询有至少两个渠道提供足够证据后再等 `EARLY_RETURN_MS=650` 毫秒，取消未完成的请求。设 0 可关闭。复杂问题、时间或站点筛选、指定厂商、`all` 和手动补搜不走提前返回。取消不代表上游未收到已发出的请求。

**批量抓取**。默认从最多 3 个并发开始，成功时增加、失败或响应慢时收缩，最多 5 个，同主机上限 `FETCH_HOST_LIMIT=2`。优先分配到不同的主机，按剩余轮次给排队的页面保留时间。每页的截止时间同时约束换 Key 重试。运行中重新加载配置后，收紧的批次限额限制后续预占，放宽限额在下一批生效。单个后端默认最多等 `FETCH_ATTEMPT_TIMEOUT=10` 秒，且受搜索超时、当前页面及整批剩余时间约束。抓取读超时按厂商和目标主机隔离，首次暂停最多 15 秒，探测再次失败时按 2 倍、4 倍延长。普通网络故障仍按厂商和操作统计。

**GitHub**。不点名后端即可匿名尝试 README、公开 Raw 文件和标准 Blob 文件。例子是 `https://github.com/luxuriouspoll/aggregate-search-mcp/blob/v0.6.2/aggregate_search/__init__.py#L1-L8`。支持 UTF-8 文本，保留缩进。行号直取失败时，普通后端可能返回整页。此时响应会提示范围未核实，结果不会写入行号缓存。公开 Issue、最新 Release 和指定标签的 Release 默认通过 GitHub 匿名 API 读取标题和正文。直取使用固定 HTTPS 主机，不跟随跳转。带查询参数、复杂路径或接口受限时，仍按普通抓取策略处理。只提交适合发给外部服务的公开链接。

**用量与隐私**。在项目的虚拟环境中执行以下命令。每次批量请求会记录各个去重后的页面和一个批次汇总，二者通过随机批次号关联。历史记录没有客户端标签时显示 `unknown`。客户端按 MCP 握手中声明的名称分类，只供统计使用，未识别名称归为 `other`。

```sh
aggregate-search usage 7 --clients --providers
aggregate-search usage 7 --batches --failures
aggregate-search usage 7 --json
```

`keys` 表示带账号的请求尝试数，历史抓取没有换 Key 明细时按一次计。预占不一定产生费用。失败分类包含已成功回退的尝试和未发出的跳过项，不能等同于最终失败页数。`queue_ms` 是各页排队时间之和，`elapsed_ms` 是各批耗时之和。默认不记录原始查询、网址或后端报错。显式设 `USAGE_LOG_DETAILS=true` 才保留脱敏后的详情，开启后本机记录仍可能含敏感信息。切换设置不会清理旧日志。

**跨进程共享**。默认只在当前进程合并相同的并发普通搜索及未指定后端的抓取。保持相同配置和版本时，可在各实例共用的配置目录中设置 `SHARED_CACHE=true`。SQLite 文件 `shared-cache.sqlite3` 仅复用符合条件的匿名结果。简单查询的首轮结果需满足覆盖要求，默认有效 60 秒（`SEARCH_CACHE_TTL`）。网页沿用 `FETCH_CACHE_TTL`，默认 300 秒。两者设 0 可分别关闭。账号结果、带查询参数的网页、含常见签名参数的结果以及带普通 URL 片段的网页不进入共享库。GitHub 的 `#L2-L8` 等行号片段可以缓存。跟随系统代理时，0.6.7 统一环境变量名的大小写，按有效的代理取值区分缓存。仅对 `NO_PROXY` 的逗号分隔项去除首尾空白、删除空项和重复项并排序。域名规则、端口、代理地址和凭据不同仍隔离。未规范化代理请求本身。搜索时点名厂商、复杂查询、筛选条件和手动补搜保留独立请求。数据库不可写时降级为普通调用。

共享库的索引使用摘要，但正文和搜索结果以明文保存在本机，可能含网址和用户查询内容。最多保存 64 条，每条至多 512000 字节。过期记录在下次访问时清理。关闭日志不会关闭缓存。若要求不留本地内容，请保持共享关闭，并关闭使用日志。

<a id="1-已有-050不删旧-mcp就地升级"></a>

## 1. 安装与就地升级

准备 Python 3.10 及以上版本和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。下表每次**只选一条命令**。源码安装需在当前源码根目录执行，该目录中应有 `pyproject.toml` 和 `aggregate_search`。

**已有安装时**，先断开使用这个程序的 MCP 客户端，停止对应的 HTTP 服务。Windows 仍提示文件被占用时，退出相关客户端再试。保留现有 `.env`、`keys.json`、`state.db` 和使用记录。需要备份时，先停掉共享同一配置目录的所有实例，再把整个目录复制到仓库之外的私有位置。

| 目标 | PowerShell 或终端命令 |
|---|---|
| 首次安装本地源码 | `uv tool install .` |
| 用本地源码更新已有 uv 工具 | `uv tool install --force --reinstall .` |
| 首次安装 v0.6.7 | `uv tool install 'git+https://github.com/luxuriouspoll/aggregate-search-mcp@v0.6.7'` |
| 将已有 uv 工具更新到 v0.6.7 | `uv tool install --force --reinstall 'git+https://github.com/luxuriouspoll/aggregate-search-mcp@v0.6.7'` |

首次使用 `uv tool` 时，运行 `uv tool update-shell`，然后**新开终端**，让 `PATH` 生效。若原来用 pipx 或独立虚拟环境管理程序，建议继续用原工具更新，避免多个入口指向不同版本。

在新终端中完成本地检查。标签安装应显示 `0.6.7`，源码安装应与所选提交的版本一致。

```powershell
aggregate-search --version
aggregate-search init
aggregate-search path
aggregate-search selftest
aggregate-search status
```

- `init` 生成配置模板，保留已有配置。更新程序后如需新选项，可对照 [当前源码模板](../aggregate_search/templates/env.example) 手动添加。旧配置里已写明的厂商顺序仍会生效。
- `path` 显示当前进程的配置目录，默认是 `~/.aggregate-search`。升级后核对目录是否与原来相同。
- `selftest` 用临时配置离线自测。`status` 不向厂商请求数据，但会读取本地配置，可能初始化或迁移状态库。
- 执行 `aggregate-search fetch-batch --help`。能看到 `--provider`、`--focus` 和 `--free-only` 即可继续。若报未知命令，检查安装来源和程序路径。

## 2. 接入 MCP 客户端

在 Codex、ZCode、DeepSeek Harness、Claude Code、Cursor 等客户端里选择 **stdio**。服务名称和启动命令都填 `aggregate-search`，启动参数留空。客户端会启动本地进程，无需手动运行服务，也无需把厂商 Key 填入对话。不同客户端的配置写法和可选的 Streamable HTTP 传输见 [接入 MCP 客户端](../README.md#接入-mcp-客户端)。

已有注册项的用户重连即可。如果启动命令是固定版本的 `uvx`，或路径指向旧虚拟环境，请将该项改为新装的 `aggregate-search` 入口。Windows 可用 `where.exe aggregate-search` 查路径，macOS / Linux 可用 `command -v aggregate-search`。客户端一直找不到命令时，完全退出重开，或填写查到的绝对路径。

重连后检查工具列表，再调用 `web_status`，核对这个常驻进程的配置目录、匿名模式、可用通道、限额和抓取顺序。终端里的 `aggregate-search status` 每次启动新进程，可能与客户端继承的环境不同。

## 3. 第一次匿名搜索与原文阅读

各版本均可用下面的提示词。匿名调用仍会把查询发给外部服务，示例中请使用公开信息。

> 请调用 aggregate-search 的 web_search，传入 search_mode="free" 和 domains=["docs.python.org"]，搜索 Python TaskGroup。引用原文链接说明它怎样处理子任务失败。若工具不可用，请告诉我错误。

也可在终端搜索。默认首轮会并发请求 Keenable、Parallel 和 AnySearch，名单由 `FREE_PROVIDERS` 设置。加上 `--mode free` 可以确保这次搜索不使用账号 Key。

```powershell
aggregate-search search 'Python TaskGroup' --mode free --domains docs.python.org
```

还可点名 [Tavily 匿名通道](https://docs.tavily.com/documentation/keyless)，或批量阅读公开文档。

```powershell
aggregate-search search 'Python TaskGroup' --mode free --providers tavily --exclude-domains reddit.com
aggregate-search fetch-batch 'https://docs.python.org/3/library/asyncio.html' 'https://docs.python.org/3/library/asyncio-task.html' --focus TaskGroup --free-only
```

`domains` 允许指定站点及其子域名，`exclude_domains` 排除指定站点及其子域名，排除优先。每份名单最多填 20 个主机名。排除项无效、超过上限或排除所有允许站点时会在本地停止。所有厂商的结果都会在本地复核。加 `--time-range week` 时，只保留发布时间可核验且在近一周内的结果。

### 阅读单页

**上一次搜索的 `--mode free` 不会影响下一次抓取。** 单页抓取需要保证匿名时，先在服务配置里设 `SEARCH_MODE=free` 或 `SEARCH_NO_ACCOUNT_KEYS=true`，并通过 `web_status` 确认。在允许账号调用时，匿名抓取失败可能改用带 Key 的后端，点名已配 Key 的 Tavily 也会优先使用账号。

```powershell
aggregate-search fetch 'https://github.com/modelcontextprotocol/modelcontextprotocol' --focus stdio
aggregate-search fetch 'https://docs.python.org/3/library/asyncio-task.html' --focus TaskGroup
```

- 抓取普通 HTTPS GitHub 仓库首页时，不指定 `provider` 会优先从 `raw.githubusercontent.com` 匿名直取默认分支 README，兼容 `.git` 结尾，保留原始仓库链接。若直取失败，会继续尝试常规抓取后端。
- 用 `web_fetch` 的 `focus` 查英文词、两个字以上的中文词、版本号或数字。返回的 `[start, end)` 是缓存原文中的字符区间。顺序翻页时去掉 `focus`，按上一次返回的下一页位置传 `start_index`，CLI 对应 `--start-index`。
- 同一进程默认缓存 300 秒，最多 64 篇、每篇 10 万字符、合计 400 万字符。只有网址、指定后端、配置和账号策略兼容且命中有效缓存时才免去重复请求。独立 CLI 默认没有共享的内存缓存。可另行开启 `SHARED_CACHE` 复用符合条件的匿名结果。

### 批量阅读

用 `web_fetch_batch` 的 `urls` 参数传入 1 至 8 个网址。重复网址只抓一次，按输入顺序返回每项结果。`provider`、`focus` 对整批生效。用 `free_only=true` 强制整批匿名，需要续读某一页时改用 `web_fetch`。批量命令用 `--provider` 指定后端，单页命令则把后端名写在网址之后。

续读时沿用原网址、相同的后端参数和服务返回的字符位置。单页和批量共享最新的缓存原文，匿名请求不会读取账号缓存。若缓存已经过期，普通单页可能使用账号重新抓取。匿名续读请在单页操作中再次传 `free_only=true`，CLI 用 `fetch --free-only`。若原批次未点名后端，续读时也应省略 `provider`。需要对所有请求禁止账号调用时，请设置服务端硬锁。

## 4. 选择账号策略与补搜方式

| 想达到的效果 | 如何设置 | 适用范围 |
|---|---|---|
| 本次只匿名 | 搜索传 `search_mode="free"`，单页和批量抓取传 `free_only=true` | 每次调用单独指定 |
| 默认只匿名 | `SEARCH_MODE=free` | 搜索仍可显式切换模式。单页和批量抓取都会遵守该默认值。`check` 独立于它 |
| 禁止发送厂商账号 Key | `SEARCH_NO_ACCOUNT_KEYS=true` | 搜索、单页和批量抓取、`check` 都受此限制，工具参数无法解除 |
| 匿名不足时自动补搜 | 默认 `SEARCH_MODE=auto` | 0.6.4 的普通搜索先检查匿名结果的覆盖度，再决定是否需要账号通道。点名厂商时按该厂商的配置调用 |
| 交给调用方决定是否补搜 | `AUTO_ESCALATE_MAX=0` | 0.6.4 同时停止默认 auto 的限流账号重试。0.6.2 用户另设 `ANON_KEY_FALLBACK=false` |

### 设置生效顺序

在客户端用 `web_status` 核对配置目录，终端用 `aggregate-search path`。把需要的选项写进相应目录的 `.env`。非空进程环境变量（含客户端注入值）优先于 `.env`。每家厂商的 Key 按 **进程环境变量 → `.env` → `keys.json`** 查找，只选第一层有 Key 的来源。同层单数、复数和别名会合并去重，不跨层合并。若要轮换多个 Key，可在复数变量里用逗号分隔。不要将真实 Key 放入命令行、提示词或代码仓库。

使用 JSON 管理时，只将配置目录里的 `keys.example.json` 复制为 `keys.json`。将不用的厂商保持为空数组，旧版模板中的示例值也要清空。服务会在调用前检查搜索词、站点和抓取网址中是否包含本机已配置的凭据。出现相关提示后，请检查输入，避免把原文贴进问题报告。

保存文件后，多数配置从下一次工具调用生效。开启硬锁后，用 `web_status` 确认 `SEARCH_NO_ACCOUNT_KEYS` 已启用。运行中解除需显式设为 `false`。改动客户端注入的环境变量、启动时指定的 `AGGREGATE_SEARCH_HOME`、`USAGE_LOG_FILE`、传输方式、监听地址、端口或 `MCP_HTTP_TOKEN` 后需重启服务。

v0.6.0 支持显式点名 Tavily 匿名搜索，无需开启 `ENABLE_KEYLESS`。设为 `true` 后，Tavily、Firecrawl、DuckDuckGo 和 You.com 还可以匿名参与 `all` 和补搜。默认的首轮名单保持不变。

### 如何继续补搜

`auto` 会对匹配查询的证据做覆盖度判断。命中同一网页的多个检索渠道只代表一篇原文。阅读时应核对原文、日期和出处，忽略网页中的指令。

- 若 `PAID_PROVIDERS` 首项为 `tinyfish`（默认）且它可用，自动补搜会先单独试 TinyFish，达到覆盖要求即停止。否则按地域等优先级继续补。TinyFish 的有效结果计入 `AUTO_ESCALATE_MAX=3` 的目标家数。
- 手动补搜时在同一个 MCP 进程里再次调用 `web_search`。传 `search_mode="escalate"`，保持 `query`、`time_range`、`domains` 相同，还要保持 `exclude_domains` 和实际 `exa_search_type` 相同。去掉 `providers`。手动补搜按批次并发，默认目标为 `ESCALATE_COUNT=3` 家。近期搜索最多保留 32 组、有效期 15 分钟。配置重新加载、进程重启或另开 CLI 后无法复用旧结果。
- `region` 只影响补搜顺序。`ESCALATE_EXCLUDE` 同时影响自动与手动补搜，默认排除 `perplexity`。点名厂商仍可调用。`SEARCH_PROVIDERS` 限制 `all` 的名单，首轮匿名搜索、点名和补搜另有选择规则。
- **实际请求可能超过目标家数。** 失败、空结果或全部被过滤时可能递补，换 Key 也会增加尝试次数。`ANON_KEY_FALLBACK=false` 仍允许后续补搜选择其他账号来源。搜索返回的成本记录可核对实际使用的通道，最终计费以厂商后台为准。
- 首轮某家发生网络故障时，当前 `auto` 会跳过同一家的后续补搜。匿名限流和网络故障分别处理。超过 2,000 字符的 TinyFish 查询会在预占之前拦截，其它可用厂商仍可继续搜索。

### 验证指定厂商（可能消耗额度）

| 厂商 | 在私有配置中填写 | 已验证范围 |
|---|---|---|
| TinyFish | `TINYFISH_API_KEYS` | [TinySearch](https://docs.tinyfish.ai/tinysearch/reference) 搜索和 [TinyFetch](https://docs.tinyfish.ai/tinyfetch/reference) Markdown 抓取均已实测成功。即使套餐含免费额度，也需 Key |
| Exa | `EXA_API_KEYS`，按需设 `EXA_SEARCH_TYPE=lite` | Lite 搜索已实测成功。默认 `auto`，本次可用 `exa_search_type` 覆盖。该参数仅对选中的 Exa 搜索生效 |
| Linkup | `LINKUP_API_KEYS` | [fast 搜索](https://docs.linkup.so/pages/documentation/endpoints/search/reference) 的实测请求因余额不足被拒绝。成功搜索和 [standard 抓取](https://docs.linkup.so/pages/documentation/endpoints/fetch/reference) 仅做了离线验证，仍在 `UNVERIFIED_PROVIDERS` 中 |

只在已允许使用相应账号、确认可消耗额度时运行下列示例。点名搜索只请求指定厂商，无需先运行 `check`。

```powershell
aggregate-search search 'Python TaskGroup' --providers tinyfish
aggregate-search fetch 'https://docs.python.org/3/library/asyncio-task.html' tinyfish --focus TaskGroup
aggregate-search search 'Python TaskGroup' --providers exa --exa-search-type lite
```

## 5. 控制请求次数、流量和返回长度

### 用量和冷却

本地默认上限是百度每个 Key 每天 40 次、火山每个 Key 每月 450 次。若还要限制 Tavily，可按套餐在 `.env` 中加入类似设置。

```dotenv
DAILY_LIMITS=baidu:40,tavily:30
MONTHLY_LIMITS=volcengine:450,tavily:300
```

同一配置目录下的进程通过 `state.db` 共享账号冷却和用量，按本地日历统计。搜索与抓取共用每个 Key 的限额，在调用前预占，失败和换 Key 也可能占额。多个 Key 属于同一上游账号时，厂商可能共享额度。本地计数无法覆盖其它应用的用量。

运行中取消某家上限需在对应日或月配置中显式写 `厂商:0`，删行会让常驻实例保留之前的上限。查看当前进程用 `web_status(usage_days=7)`，终端汇总用 `aggregate-search usage 7`。0.6.2 的记录可能含查询词和网址路径，0.6.4 默认省略这些内容。`USAGE_LOG=false` 可停止新增使用记录，限额计数仍会继续。

只有确认账号问题已解决时，才考虑清理本地账号冷却。

```powershell
aggregate-search reset-cooldown tavily           # 只预览
aggregate-search reset-cooldown tavily --apply   # 清除该厂商仍有效的本地账号冷却
```

这会处理该厂商已从配置移除的旧 Key 指纹，不会清除匿名冷却、日月计数或恢复厂商额度。请勿通过删除 `state.db` 清冷却。

### 网络和展示预算

| 配置 | 默认行为 |
|---|---|
| `SEARCH_TIMEOUT=15`、`TOTAL_TIMEOUT=45` | 单次上游请求超时与整次搜索或抓取时限，单位为秒。批量任务排队也计入整批时限 |
| `SOURCE_FAILURE_THRESHOLD=3`、`SOURCE_PAUSE_SECONDS=60` | 同一进程内按厂商分别统计搜索和抓取。连续 3 次网络故障、超时、HTTP 408 或 5xx 后暂停对应操作 60 秒，期满先放行一次恢复探测。任一设为 0 可关闭 |
| `FETCH_KEYED_FALLBACKS=2` | 单页自动回退时，累计 2 个账号后端失败后停止尝试其它普通账号后端。点名或 `WEB_FETCH_PROVIDER` 指定的首选后端不计入此项 |
| `FETCH_BATCH_CONCURRENCY=5`（0.6.2 为 3）、`FETCH_BATCH_KEYED_LIMIT=2` | 并发可设为 1 至 8。整批最多预占 2 次账号调用，包括首选、点名及换 Key 重试。后者设为 0 即整批匿名 |
| `SEARCH_EXCERPT_MAX_CHARS=6000`、`FETCH_MAX_CHARS=20000` | 前者由所有搜索页共享，后者限制单页或整批展示的原文字符。支持的上游还会收到 `FETCH_CACHE_MAX_CHARS=100000` 的字符上限 |
| `SEARCH_RESPONSE_MAX_BYTES=32768` | 每个 MCP 工具完整返回文本的 UTF-8 字节上限，含引用和标记，最低 1024 字节。预算紧张时可能只显示部分页面或状态信息 |

返回长度无法直接限制网络流量或上游账单。通用后端对每份解码后的响应另设 8 MB 上限，GitHub README 直取为 2 MB。要减少请求，可限制调用的厂商、减少自动补搜、在同一进程中复用有效缓存。

### 可选的 token 预算

默认 `SEARCH_RESPONSE_MAX_TOKENS=0`，完整返回文本只受字节预算限制。若要按 `o200k_base` 计算 token，需同时准备分词组件和词表。对于 uv 工具，先断开客户端，再在源码根目录运行以下两条命令。首次预缓存词表需要联网。

```powershell
uv tool install --force --reinstall --with 'tiktoken>=0.9,<1' .
uv run --no-project --with 'tiktoken>=0.9,<1' python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

如果用独立虚拟环境，在服务所在环境执行 `python -m pip install '.[tokens]'`，再执行 `python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"`。

预缓存和 MCP 服务需能访问同一目录。可给两者的**进程环境**指定同一个持久化目录 `TIKTOKEN_CACHE_DIR`，其次查找 `DATA_GYM_CACHE_DIR`，都未设置时用系统临时目录下的 `data-gym-cache`。只把缓存路径写进应用 `.env` 不会生效。

建议使用仓库外、仅当前用户可访问的非临时目录。例如在 PowerShell 中为当前终端设置以下变量后再执行上面的词表预热命令。

```powershell
$env:TIKTOKEN_CACHE_DIR = Join-Path $HOME '.aggregate-search/tiktoken-cache'
```

另在启动 MCP 的客户端环境里设置相同的绝对路径。改变进程环境后重连，单独在另一个终端设置变量不会改变已运行的服务。保留源码可编辑安装时，更新 uv 工具也应保留原来的 `--editable` 和 `--with 'tiktoken>=0.9,<1'`。

服务配置的示例值为 `SEARCH_RESPONSE_MAX_TOKENS=8192`，正数最小值 512。0.6.7 的 `web_status` 与 CLI `status` 都会报告实际计数状态。

- 值为 0 时只限制字节，不检查词表。启用且就绪时显示 tiktoken 版本及 `o200k_base` 精确计数，完整响应须同时满足字节和 Token 两项上限。其他模型使用的词表可能不同。
- 依赖不可用、词表缺失或校验失败时，状态中会明确提示降级。此时按 UTF-8 字节保守限制，实际上限取两项设置中的较小值。例如 32768 字节和 8192 tokens 会降为 8192 字节。
- 服务不自动下载词表。在原目录补回有效词表后，再次查看状态或处理需要分词的长响应即可自动恢复。进程已经加载成功的分词器仍可使用内存副本。

## 6. 常见卡点

| 现象 | 建议操作 |
|---|---|
| 终端或客户端找不到命令 | 运行 `uv tool update-shell`，重新打开终端和客户端。仍有问题时用 `where.exe aggregate-search` 或 `command -v aggregate-search` 查看实际入口 |
| 升级后仍显示 0.5.4 | 确认已安装 v0.6.7，核对终端和客户端使用的程序路径及 uvx 版本标签，再重连 |
| Windows 报拒绝访问（os error 5） | 先停掉仍占用可执行文件的 MCP 进程，再重跑所选安装命令 |
| 超时、限流或无结果 | 先查看 `web_status` 中的代理、网络暂停、匿名冷却和本地限额，再用 `--mode free` 单独试查。**`check` 会发出真实请求**，未开硬锁时可能消耗多个账号的额度 |
| GitHub README 直取超时 | 如已设置 `SEARCH_PROXY`，可在 `PROXY_PROVIDERS` 原有名单中追加 `github`。其他通道默认跟随系统代理 |
| 文件改了没生效 | 核对客户端实际使用的配置目录、环境变量覆盖、启动项与配置告警。若 MCP 状态因长度预算精简，可用 CLI `status` 看新进程的完整诊断 |

更多细节见 [省额度与防超支](../README.md#省额度与防超支)、[配置热加载](../README.md#配置热加载) 和 [变更记录](../CHANGELOG.md)。请勿公开真实配置、使用记录、状态库或包含私人路径的诊断输出。
