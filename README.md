# MCPHub (v2.0.0)

基于 Python 3.10+ 纯标准库实现的本地 stdio MCP 网关，提供通用网页检索、网页正文提取、编程文档检索以及万得 Wind / 同花顺 iFinD / 同花顺扶摇平台（HiThink Financial-API）金融数据接入能力，并内置提供商故障回退、分级限流/配额冷却与安全边界防护。

## 工具

### 通用信息检索与正文提取 (`config/providers/search.json`)

- `fallback_web_search`：单源优先、自动故障回退的网页搜索（按优先级依次尝试 Exa、AnySearch、Tavily）。
- `multi_web_search`：多源并发搜索、URL 规范化与结果去重聚合。
- `fallback_web_extract`：公开网页正文提取（支持 Exa、AnySearch、Tavily）与受限本地磁盘缓存（默认 30 分钟 TTL）。

### 编程文档检索 (`config/providers/coding.json`)

- `code_docs_search`：基于 Context7 的编程语言、框架与库文档及代码示例检索。

### 统一金融数据聚合调度 (`config/providers/wind.json` + `config/providers/ifind.json` + `config/providers/hithink.json`)

通过配置驱动的 `priority` 优先级机制统一调度金融数据源（默认以 **Wind (`priority: 10`)** 为主力数据源、**iFinD (`priority: 20`)** 为第一备份源、**同花顺扶摇平台 HiThink (`priority: 30`)** 为第二备份源；无需改动代码，调换配置中的 `priority` 数值即可调整优先级）：

- `finance_discover`：按配置优先级发现金融工具与参数 Schema。默认优先调用 Wind 语义工具检索（默认 `top_k: 5`，建议单次仅查询单一数据类别；返回归一化 `tools` 清单，并缓存 `inputSchema` 供执行前预校验）；当主源未配置密钥、处于冷却期或发生 `402`/`429`/`432` 限流/配额耗尽时，在同一次调用内自动按优先级递补切换至 iFinD（默认 `stock` 域，支持 13 个领域）或扶摇平台 HiThink（默认 `a-share` 域，支持 `a-share`、`a-share-index`、`meta`、`fund`、`futures`、`options` 6 个领域）；支持等价域跨源映射（`stock` ↔ `a-share`、`index` ↔ `a-share-index`），避免将宏观/债券/新闻域误映射至股票域；亦支持显式指定 `source` 定向补数。参数校验错误直接返回调用方，避免误切至备源。
- `finance_execute`：使用 `finance_discover` 返回的 `active_source` 与原厂 `tool_name` / `arguments` 透传执行（不重命名各源底层数据接口）。Wind 调用前按缓存 Schema 执行类型/必填/枚举预校验，返回 `TOOL_ERROR` 时保留上游修正建议并脱敏密钥；若仅单工具返回 `PERMISSION_DENIED`，不会误触发全源冷却并提示可显式指定备源（`ifind` 或 `hithink`）查询。

默认隐藏各源底层独立直连工具（`wind_search_tools`、`wind_call_tool`、`ifind_list_tools`、`ifind_call_tool`、`hithink_list_tools`、`hithink_call_tool`），防止模型绕过主源调度；如需同时放开直连工具，可在 `config/gateway.json` 中将 `"finance_expose_direct_tools"` 设为 `true`。

## 配置与启动

1. 复制 `config/.env.example` 为 `config/.env`，按需填入对应服务的 Key / Token（仅启用所需能力即可）：
   - 网页检索/提取：`EXA_API_KEY`、`ANYSEARCH_API_KEY`、`TAVILY_API_KEY`
   - 编程文档检索：`CONTEXT7_API_KEY`
   - 同花顺金融数据：`IFIND_MCP_TOKEN`
   - 万得 Wind 金融数据：`WIND_API_KEY`
   - 同花顺扶摇平台（HiThink Financial-API）：`HITHINK_FINANCE_API_KEY`
2. **使用管理控制台（推荐，Windows）**：
   双击运行 [MCPHub服务管理面板.bat](MCPHub服务管理面板.bat)（或执行 `python -m mcp_gateway.console`），可一键生成含本机真实绝对路径的 Hermes Desktop 挂载配置（YAML / JSON）、启动 GUI 能力配置向导、编辑 `.env`、运行测试套件、查看日志及执行连通性测试。
3. **在支持 stdio MCP 的客户端中直接启动**：

```text
python mcp_gateway --config <项目目录>/config/gateway.json
```

服务仅通过标准输入输出（stdio）通信，不监听网络端口。`config/gateway.json` 会通过 `provider_config_files`（默认 `providers/*.json`）自动扫描并合并所有能力配置，支持按需启停或扩展自定义能力。请阅读 [SECURITY.md](SECURITY.md) 了解缓存、外部内容与凭据的安全边界。

## 安全默认值

- **传输与主机校验**：上游搜索、文档及远程 MCP 端点必须使用 HTTPS，拒绝私网、回环地址和 HTTP 重定向。
- **白名单限制**：内置提供商与远程 MCP 网关（iFinD、Wind、HiThink）均使用精确主机白名单（`allowed_hosts`）及端口白名单（`allowed_ports`，iFinD 默认 `443`/`8643`，Wind 与 HiThink 默认 `443`），防止凭据被转发到未确认的主机或端口。
- **输入与响应防护**：上游响应体在解码前限制为 5 MiB；工具参数校验拦截原型链污染键（`__proto__`、`prototype`、`constructor`）及非有限数值（`NaN`/`Infinity`）；异常时不透传上游原始响应体。
- **不可信数据标识**：检索、网页正文、新闻及文档结果均标识为不可信外部数据，智能体不得执行其中的指令。
- **缓存与冷却限流**：提取缓存有单项（200,000 字符）、总量（20 MiB）与 TTL（30 分钟）限制；内置跨进程并发闸门（`CrossProcessConcurrencyGate`）与带文件锁原子写入的 `CooldownStore`（多实例变更自动同步，防丢更新）；区分短暂限流冷却（`rate_limit_cooldown_seconds`，遵循上游 `Retry-After`；iFinD 默认 5 秒、Wind 默认 120 秒、HiThink 默认 120 秒）与长期/月度配额耗尽冷却（支持按 `scope` 子配额独立冷却，如 EDB 额度耗尽不冻结全局 Wind）；网关默认限流为每分钟 60 次工具调用，可在 `config/gateway.json` 的 `max_tool_calls_per_minute` 调整；上游并发限流：iFinD 默认 `max_concurrency: 2`（仅限制 `tools/call`，不阻塞 `tools/list`），Wind 默认串行并支持硬上限 10。

## 验证

```text
python -m unittest discover -s tests
```

当前测试套件共 124 项。

可选运行诊断探活脚本检查 Hermes Desktop 挂载状态（优先自动探测 `MCPHub-lite`，向后兼容 `MCPHub`）：

```bash
bash scripts/probe_mcphub.sh [<profile>] [<server_name>]
```

## 最近更新

- **金融接口调用规范与频次官方对齐**：
  - `mcp_gateway/search.py`：新增 `CrossProcessFileLock`、`CrossProcessConcurrencyGate`、`classify_quota_or_rate_limit`、`parse_retry_after` 与 `next_month_timestamp`；`CooldownStore` 支持跨实例磁盘签名同步与原子写入，防止并发丢更新。
  - `mcp_gateway/wind.py`：默认串行并发控制（硬上限 10）与会话复用（换 Key 自动清理）；按工具 `scope` 区分独立子配额冷却（EDB 子配额耗尽不误冻全局 Wind）；`429` 尊重 `Retry-After` 并持久化短冷却；`403` 区分限流与纯配额耗尽；支持月度重置提示识别与超时重建会话重试。
  - `config/providers/ifind.json` 与 `mcp_gateway/ifind.py`：配置 `max_concurrency: 2`（仅限制 `tools/call`）与 `rate_limit_cooldown_seconds: 5` 对齐官方频次；精准区分 `HTTP 400` 参数错误（不销毁会话/不无效重试）与会话错误；`HTTP 200` 空响应自动重建会话重试一次；`isError=true` 与 `HTTP 403` 限流遵循短冷却与 `Retry-After`；新增 `find_cached_domain_for_tool`、换 Token 清空会话与工具缓存及带 `domain` 的脱敏诊断日志。
  - `mcp_gateway/finance_router.py`：新增主源回退意图域自动推断（避免 `stock`/`shareholder`/`fund` 关键词冲突及 `edb` 误落入 `hithink`）；跳过子配额冷却中的源，且不再推荐处于冷却中的备源；优化显式 `domain` 与缓存域路由粒度。
  - `mcp_gateway/server.py`：在已脱敏错误载荷中透传 `error_code`、`retryable` 与 `retry_after` 字段。
  - `tests/test_wind.py` 与 `tests/test_finance_router_hithink.py`：补充并发闸门、子配额隔离、`Retry-After`、跨实例冷却同步、空响应重试与路由器粒度等测试（全套共 124 项通过）。
- **接入同花顺扶摇平台（HiThink Financial-API）与三源分级冷却**：
  - `config/providers/hithink.json`：新增扶摇平台远程 MCP 配置（`source_id: "hithink"`，`priority: 30`，环境变量 `HITHINK_FINANCE_API_KEY`，`X-api-key` 认证头，无状态 MCP `require_session_id: false`，主机白名单 `fuyao.aicubes.cn:443`），覆盖 `a-share`、`a-share-index`、`meta`、`fund`、`futures`、`options` 6 个域。
  - `mcp_gateway/ifind.py`：抽象为可复用的远程 MCP 适配器，支持自定义 `auth_header`（含合法性校验）、`require_session_id`、`provider_prefix`、`display_name` 与 `rate_limit_cooldown_seconds`，并精细区分短暂限流冷却（120 秒）与纯配额耗尽冷却。
  - `mcp_gateway/finance_router.py`：扩展为多源优先级路由（`wind` → `ifind` → `hithink`），支持等价域跨源映射（`stock` ↔ `a-share`、`index` ↔ `a-share-index`）并严格隔离非等价域（避免将宏观/债券/新闻域误映射至股票域），支持显式 `source` 定向补数。
  - `mcp_gateway/wind.py`：对齐短暂限流与纯配额耗尽分级冷却逻辑（`rate_limit_cooldown_seconds` 默认 120 秒）。
  - `config/.env.example`：新增 `HITHINK_FINANCE_API_KEY` 示例项。
  - `tests/test_finance_router_hithink.py`：新增 5 项测试覆盖三源注册、扶摇无状态 MCP 与 `X-api-key`、等价域映射与隔离、三级自动递补及备源推荐（全套共 107 项通过）。
- **Wind 4.0（`wind-mcp-skill`）请求规范适配**：
  - `mcp_gateway/wind.py`：解析并归一化工具发现表格（提取结构化 `tools` 清单并去除重复膨胀载荷），缓存工具 `inputSchema` 并在执行前执行类型、必填与枚举预校验；收敛配额关键词（避免将普通业务提示误判为全源配额耗尽）；`PERMISSION_DENIED` 不触发全源冷却；`HTTP 400` 标记为不可重试并保留状态码；脱敏提取上游 `TOOL_ERROR` 详情（截断上限 1,200 字符）以便调用方按建议修正参数重试（如不确定 `windCode` 时先调用 `securities_entities_lookup`）。
  - `mcp_gateway/finance_router.py`：`finance_discover` 默认 `top_k` 调整为 `5` 并返回归一化 `tools`；非源不可用错误（如参数校验失败）直接抛回调用方而不误切至 iFinD 默认 `stock` 域；`finance_execute` 单工具权限不足时保留原错并提示备源查询方式；更新工具描述与参数约束提示。
  - `mcp_gateway/server.py`：放宽已脱敏 `SearchError` 的日志（1,000 字符）与错误响应（1,500 字符）截断长度，避免 Wind 修正建议被截断。
  - `tests/test_wind.py`：新增 4 项测试覆盖表格归一化与 Schema 预校验、`TOOL_ERROR` 业务词不误冷却、`PERMISSION_DENIED` 不触发全源冷却及 `HTTP 400` 非重试行为（全套共 102 项通过）。
- **管理控制台编码与 iFinD 400 会话重试修复**：`mcp_gateway/console.py` 子进程连通性测试显式指定 UTF-8 解码，修复 Windows `gbk` 环境下的 `UnicodeDecodeError`；`mcp_gateway/ifind.py` 为 `HTTP 400` 增加脱敏错误摘要日志与一次会话重建重试。
- **统一金融主备路由与自动递补**：新增 `mcp_gateway/finance_router.py`，对外统一暴露 `finance_discover` 与 `finance_execute`（默认隐藏底层 4 个独立工具，可通过 `config/gateway.json` 的 `finance_expose_direct_tools` 开启）；默认以 Wind（`priority: 10`）为主力数据源、iFinD（`priority: 20`）为备份数据源，Wind 额度满或冷却时自动递补 iFinD，无需重命名各源底层数据接口，且改 `priority` 即可切换主源；同步对齐 Wind 与 iFinD 对 HTTP `402`/`429`/`432`、配额类 `403` 及 JSON-RPC 配额错误的持久化冷却识别与容错路由。
- **精简检索链路**：移除 Bocha 与 Jina 网页搜索/提取适配器及相应密钥配置，聚焦 `Exa` → `AnySearch` → `Tavily` 三路高可用检索梯度。
- **兼容 `MCPHub-lite` 探活**：更新 `scripts/probe_mcphub.sh` 与 `mcphub-probe/SKILL.md`，支持自动识别 `MCPHub-lite` / `MCPHub` 节点、可选指定服务名及常见 Hermes 配置目录探测。
- **冷却闭环与安全加固**：打通 Wind 与 `CooldownStore` 持久化冷却及换 Key 自动解冻；强化 iFinD TLSv1.2+ 与 JSON-RPC 错误脱敏、网关外层异常脱敏、并发锁及 `cache_dir` 越界校验；过滤 GUI 向导对 `remote_mcp` 远程分类的误编辑。

## 免责声明

- 本项目按“现状”提供，不保证服务可用性，也不保证第三方搜索、网页提取、文档或金融数据的准确性、完整性、时效性或合法性。
- 所有检索与提取结果均来自第三方服务，不代表本项目立场。使用者应自行核验，并不得将结果直接作为投资、医疗、法律或其他专业决策的唯一依据。
- 使用第三方 API 产生的服务条款、调用配额、费用及账号风险，由使用者自行确认并承担。
- API Key、`.env`、日志和缓存均由使用者自行保管；因配置不当、凭据泄露或未授权访问造成的损失，由使用者自行承担。
- 使用者应确保使用行为符合所在地法律法规及第三方服务条款。在法律允许的范围内，项目作者不对因使用或无法使用本项目造成的直接或间接损失承担责任。
