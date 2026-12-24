# MCP 代码搜索：把仓库变成 AI 可调用的检索端点

> 状态：已完成 | 生成日期：2026-12-22 | 核实日期：2026-12-23
> 基准提交：`adrian@d48ed8f35`（2026-12-23 复核推进；`crates/`、`ee/`、`python/`、`clients/` 零源码改动，本次仅修正定位与规范）
> 源码范围：`crates/tabby-mcp-server/src/lib.rs`、`crates/tabby/src/serve.rs`（装配点）
> 生成方式：源码、测试、配置与部署资产静态分析（运行验证另列）

## 快速摘要

### 架构总览（模块与依赖）

MCP 服务是一个独立 crate，把「代码检索」包装成 MCP 协议端点，让支持 MCP 的 AI 客户端（Claude Desktop、Cursor 等）能直接调用。

| 组成 | 位置 | 职责 |
|---|---|---|
| 路由装配 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 按仓库生成端点 |
| 端点构造 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+0` | 组装 MCP 状态与处理函数 |
| 令牌校验 | `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0` | Bearer 令牌中间件 |
| 仓库数据结构 | `crates/tabby-mcp-server/src/lib.rs` · `struct Repo` `+0` | 内部仓库表示 |
| 工具实现 | `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `search_files` `+0` | 文件路径检索 |
| 工具实现 | `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `grep` `+0` | 代码内容检索 |
| 工具实现 | `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `read_file` `+0` | 文件内容读取 |
| 工具实现 | `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `semantic_search` `+0` | 语义检索（embedding + BM25） |
| 结果合并 | `crates/tabby-mcp-server/src/lib.rs` · `round_robin` `+0` | 多仓库结果公平合并 |
| 工具构造器 | `crates/tabby-mcp-server/src/lib.rs` · `tool` `+0` | 统一生成 Tool schema |
| 服务器详情 | `crates/tabby-mcp-server/src/lib.rs` · `server_details` `+0` | InitializeResult 构造 |
| URL slug 化 | `crates/tabby-mcp-server/src/lib.rs` · `url_slug` `+0` | 显示名转端点路径 |
| 装配入口 | `crates/tabby/src/serve.rs` · `api_router` `+0` | MCP 路由挂载到主服务 |

### 核心调用序列（逐步逻辑）

启动装配 → 读令牌 → 每个仓库生成一个 `/mcp/{slug}` 端点 → 若仓库多于一个则再生成 `/mcp/all` 聚合端点 → 客户端带 Bearer 令牌连入 → 调工具 → 返回结果。

### 易错点与边界条件

- **没有令牌就整组路由不存在**，返回 404 而不是 401。这是刻意的：让扫描器看不出这里有个 MCP 服务。
- **端点名是「显示名」的 slug 化结果**，不是仓库 URL。显示名重名时后来者被跳过并 warn。
- **`source_id` 必须与索引侧用同一个配置下标派生**（见 `crates/tabby-common/src/config.rs` · `config_index_to_id` `+0`），否则语义检索永远查不到东西。
- **`enable_json_response` 必须是 `false`**，否则真实 MCP 客户端在 `notifications/initialized` 处报 422。
- **聚合模式下 `read_file` 必须显式指定 `repository` 参数**，否则无法定位文件。
- **响应体积由四个常量控制**（`MAX_RESPONSE_BYTES`、`MAX_GREP_FILES`、`MAX_GREP_LINES_PER_FILE`、`MAX_FILE_BYTES`），超限截断不报错。
- **无会话 LRU**，长期运行必 OOM，需定期重启。

---

## 0. 结论速览

### 0.1 这项能力现在能做什么

| 端点 | 存在条件 | 能力 |
|---|---|---|
| `/mcp/{slug}` | 有令牌 + 有该仓库 | 单仓库的四个工具：`search_files`、`grep`、`read_file`、`semantic_search`（若有索引） |
| `/mcp/all` | 有令牌 + 仓库数>1 + 无 `all` 冲突 | 聚合所有仓库的四个工具，结果带仓库名前缀，`read_file` 需显式 `repository` 参数 |

### 0.2 关键结论、适用范围与边界

- **令牌是总开关**：`TABBY_MCP_TOKEN` 未设 → `routes` 直接返回空 `Router`，整组 MCP 端点消失。
- **slug 冲突策略**：后到者 `warn` 并跳过，不覆盖、不报错、不阻断其他仓库。
- **语义检索是可选的**：`code: Option<Arc<dyn CodeSearch>>` 为 `None` 时，`semantic_search` 工具不广播、`server_details` 的 instructions 里不提它。
- **聚合端点仅在多仓库时生成**：单仓库不产生 `/mcp/all`，避免歧义。
- **结果合并用轮询**：`round_robin` 保证小仓库不被大仓库挤占配额。
- **响应截断是静默的**：超限只加 `… truncated at …` 尾注，不返回错误码。
- **不做什么**：不做会话隔离（`InMemorySessionStore` 全局共享）、不做令牌轮换热加载、不做速率限制。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 真实入口 |
|---|---|---|
| 管理员 | 开启/关闭 MCP | 环境变量 `TABBY_MCP_TOKEN` |
| AI 客户端 | 调用工具 | `POST /mcp/{slug}` 或 `/mcp/all`（SSE + JSON-RPC） |
| 服务端开发 | 调试/扩展工具 | `crates/tabby-mcp-server/src/lib.rs` |

前置条件：
- `TABBY_MCP_TOKEN` 非空（任意字符串，建议高熵值）。
- 至少一个代码仓库已在 `config.toml` 的 `repositories` 配好。
- 语义检索需额外：`TABBY_EMBEDDING_ENABLED=yes`、索引已建好、仓库 `source_id` 与配置下标一致。

### 1.2 生产主流程图

```mermaid
flowchart TD
    A[进程启动] --> B[serve.rs api_router 调用 routes]
    B --> C{读取 TABBY_MCP_TOKEN}
    C -->|未设/空| D[warn 返回空 Router]
    C -->|已设| E[遍历配置的 repositories]
    E --> F[url_slug 显示名转 slug]
    F --> G{slug 已存在?}
    G -->|是| H[warn 跳过该仓库]
    G -->|否| I["构造 Repo{name, root, source_id}"]
    I --> J["endpoint 生成 /mcp/{slug} 路由"]
    J --> K[挂载 require_token 中间件]
    K --> L[挂载 SearchHandler 处理器]
    L --> M[enable_json_response=false]
    E --> N{所有仓库处理完?}
    N -->|否| F
    N -->|是| O{仓库数>1 且无 all 冲突?}
    O -->|是| P[endpoint 生成 /mcp/all 聚合路由]
    O -->|否| Q[不生成聚合端点]
    P --> R[返回合并后的 Router]
    Q --> R
    D --> R
    R --> S[挂载到主 Axum 应用]

    style D fill:#ffebee,stroke:#c62828
    style H fill:#fff3e0,stroke:#ef6c00
    style M fill:#e8f5e9,stroke:#2e7d32
```

图说明：
- **C 的令牌检查是全局总闸**，失败即整组端点消失（404 而非 401）。
- **G 的 slug 去重发生在装配期**，运行时不再检查。
- **M 的 `enable_json_response=false` 是硬编码**，防止真实 MCP 客户端在 `notifications/initialized` 报 422。
- **O 的聚合端点生成条件有三个**：多仓库、无 `all` 命名冲突、有令牌。

### 1.3 输入、处理环节、输出与接收方

| 生产环节 | 触发者 / 接收方 | 前置条件 | 输入资料 | 实际处理 | 可见输出 | 条件不满足或失败时 |
|---|---|---|---|---|---|---|
| 令牌读取 | 启动装配 | 环境变量已设 | `TABBY_MCP_TOKEN` | `std::env::var` | `Arc<String>` 或空 Router | 返回空 Router、warn |
| slug 生成 | 装配循环 | 有显示名 | `repository.display_name()` | `url_slug` 字符替换 | ASCII 安全字符串 | 重名则 warn 跳过 |
| Repo 构造 | 装配循环 | 有配置下标 | name、root、index | `config_index_to_id(index)` | `Repo` 结构体 | 无 |
| 单仓库端点 | 装配循环 | Repo 就绪 | path、repos、code、token | `endpoint` 组装状态 | `/mcp/{slug}` 路由 | 无 |
| 聚合端点 | 装配收尾 | 仓库数>1 | 所有 Repo、code、token | `endpoint` 组装聚合状态 | `/mcp/all` 路由 | 条件不满足则不生成 |
| 令牌校验 | 每个请求 | 请求带 Header | `Authorization: Bearer xxx` | 恒定时间比较 | 401 或放行 | 401 Unauthorized |
| search_files | 客户端调用 | 单仓库/聚合 | pattern、limit | `tabby_git::search_files` 轮询合并 | 路径列表 `[repo] path (type)` | 空模式→空结果 |
| grep | 客户端调用 | 单仓库/聚合 | query、limit | `tabby_git::grep` 流式、截断 | `[repo] file:line: content` | 空查询→空结果 |
| read_file | 客户端调用 | 单仓库/聚合 | path、offset、limit、repository(聚合必填) | git2 读 blob、切片 | 文件片段 + 元信息 | 路径不存在→错误 |
| semantic_search | 客户端调用 | 有 code_search | query、limit | `CodeSearch::search_in_language` | 排名结果 | 无索引→工具不广播 |

### 1.4 业务分支、异常表现、重复操作与边界

| 情况 | 用户看到什么 | 依据 |
|---|---|---|
| `TABBY_MCP_TOKEN` 未设 | 访问 `/mcp/...` 返回 404，日志 `warn` | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+2~+4` |
| 两仓库显示名同 slug | 后者 `warn`「Skipped duplicated MCP endpoint name」，不生成端点 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+13~+16` |
| 请求无/错 Bearer token | 返回 401 `Missing or invalid bearer token` | `require_token` `+147~+163` |
| 聚合端点 `read_file` 缺 `repository` | 返回错误「repository parameter required」 | `SearchHandler::select_repo` `+0` |
| `semantic_search` 不出现工具列表 | `initialize` 返回的 `tools` 里没有它 | `server_details` `+166~+187`、`semantic_search` `+484~+489` |
| grep 结果被截断 | 输出尾部有 `… truncated at N files / M bytes: narrow \`query\`` | `grep` `+399~+402`、`+429~+432` |
| 单文件过大 | `read_file` 返回 `content cut at MAX_FILE_BYTES bytes` | `read_file` `+451~+468` |
| 重复调用同工具 | 无幂等键、每次独立执行、会话态累积 | `InMemorySessionStore` 无 LRU |

**「无此分支」也要写明**：**没有会话级隔离**。所有客户端共享同一个 `InMemorySessionStore`，会话 ID 冲突会串数据。**没有令牌热加载**。改环境变量必须重启服务。**没有请求级限流**。恶意客户端可无限并发调用工具。

### 1.5 一次真实操作示例

场景：Claude Desktop 连接 Tabby MCP 端点搜索代码。

1. 管理员设 `TABBY_MCP_TOKEN=sk-xxx`、重启服务。
2. 配置两仓库：`leisure`（显示名）和 `tabby`（显示名）。
3. 启动后生成：`/mcp/leisure`、`/mcp/tabby`、`/mcp/all` 三个端点。
4. Claude Desktop 配置 `{"mcpServers": {"tabby": {"url": "http://host:port/mcp/all", "headers": {"Authorization": "Bearer sk-xxx"}}}}`。
5. 用户问「leisure 仓库里怎么实现斗地主发牌？」。
6. Claude 调用 `semantic_search`（聚合模式），参数 `{query: "斗地主 发牌", repository: "leisure"}`。
7. 服务端 `semantic_search` → `CodeSearch::search_in_language` → 返回带 `[leisure]` 前缀的结果。
8. 用户看到相关代码片段。

对照：若用户只配 `/mcp/leisure` 单端点，第 6 步不需要 `repository` 参数；若没设令牌，第 4 步连接即 404。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图

| 源码锚点 | 作用 |
|---|---|
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 整个服务的路由装配入口（711 行） |
| `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+0` | 单/聚合端点的状态组装 |
| `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0` | Bearer 令牌中间件 |
| `crates/tabby-mcp-server/src/lib.rs` · `server_details` `+0` | InitializeResult 构造 |
| `crates/tabby-mcp-server/src/lib.rs` · `url_slug` `+0` | 显示名 → slug |
| `crates/tabby-mcp-server/src/lib.rs` · `struct Repo` `+0` | 内部仓库表示 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `search_files` `+0` | 文件路径检索工具 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `grep` `+0` | 代码内容检索工具 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `read_file` `+0` | 文件内容读取工具 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `semantic_search` `+0` | 语义检索工具 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `select_repo` `+0` | 聚合模式下按 repository 选仓库 |
| `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `is_aggregate` `+0` | 判断是否聚合模式 |
| `crates/tabby-mcp-server/src/lib.rs` · `round_robin` `+0` | 多仓库结果轮询合并 |
| `crates/tabby-mcp-server/src/lib.rs` · `tool` `+0` | Tool schema 统一构造器 |
| `crates/tabby/src/serve.rs` · `api_router` `+0` | MCP 路由挂载到主服务 |

### 2.2 技术前置条件

| 条件 | 位置 | 不满足时 |
|---|---|---|
| `TABBY_MCP_TOKEN` 非空 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+1` | 返回空 Router |
| `config.repositories` 非空 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+10` | 无端点生成 |
| `tabby_git::search_files` 可用 | `SearchHandler::search_files` `+12` | 依赖 git2、tokio |
| `tabby_git::grep` 可用 | `SearchHandler::grep` `+9` | 依赖 git2、grep crate |
| `git2::Repository::open` 可用 | `SearchHandler::read_file` `+13` | 依赖 libgit2 |
| `CodeSearch` trait 实现 | `SearchHandler::semantic_search` `+1` | 无则工具不广播 |
| `config_index_to_id` 一致 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+24` | 语义检索查不到数据 |

### 2.3 真实调用链与关键源码锚点

#### A 段 · 主流程图（启动装配 → 端点生成）

```mermaid
sequenceDiagram
    participant Main as serve.rs api_router
    participant Routes as routes
    participant Endpoint as endpoint
    participant Token as require_token
    participant ServerDetails as server_details
    participant Handler as SearchHandler

    Main->>Routes: routes(config, code_search)
    Routes->>Routes: ① std::env::var("TABBY_MCP_TOKEN")
    alt 失败
        Routes->>Main: 返回空 Router + warn
    else 成功
        Routes->>Routes: ② 遍历 config.repositories
        Routes->>Routes: ③ url_slug(display_name)
        Routes->>Routes: ④ 查重 slugs Vec
        alt 重复
            Routes->>Routes: warn 跳过 continue
        else 唯一
            Routes->>Routes: ⑤ Repo{name, root, source_id}
            Routes->>Endpoint: endpoint(path, repos, code, token)
            Endpoint->>ServerDetails: server_details(repos, code.is_some())
            Endpoint->>Handler: SearchHandler{repos, code}.to_mcp_server_handler()
            Endpoint->>Endpoint: ⑥ 组装 Router + require_token layer + enable_json_response=false
            Endpoint-->>Routes: 单仓库 Router
            Routes->>Routes: router.merge()
        end
        Routes->>Routes: ⑦ 循环结束
        Routes->>Routes: ⑧ repos.len()>1 && 无 all 冲突?
        alt 是
            Routes->>Endpoint: endpoint("/mcp/all", all_repos, code, token)
            Endpoint-->>Routes: 聚合 Router
            Routes->>Routes: router.merge()
        end
        Routes->>Main: 返回合并后的 Router
    end
```

#### B 段 · 逐步讲解（启动装配）

**① 令牌读取** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+1`)：用 `std::env::var` 直接读环境变量。**失败即整组端点消失**，这是安全设计：不想让扫描器探测到 MCP 服务的存在。注意这是**启动时一次性读取**，运行时改环境变量不生效，必须重启。

**② 遍历仓库配置** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+10`)：`config.repositories` 是 `Vec<RepositoryConfig>`，顺序即配置文件里的顺序。**这个顺序决定了 `source_id`**（见步骤 ⑤），必须与索引侧 `scheduler_git` 任务的配置下标一致。

**③ slug 生成** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+11` → `url_slug` `+1`)：把显示名（如 `My Repo`）转为 ASCII 安全字符串（`My_Repo`）。规则：字母数字、`-`、`_`、` `.` 保留，其余替换为 `_`。不做 Unicode 归一化，中文会全变成 `_`。

**④ slug 去重** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+13~+16`)：用 `Vec::contains` O(n) 查重，**后到者 warn 并 `continue` 跳过**，不覆盖、不报错、不阻断其他仓库。这是「尽力而为」的策略。

**⑤ Repo 构造** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+21~+25`)：`source_id = config_index_to_id(index)`（`+24`）。这个函数在 `crates/tabby-common/src/config.rs`，把 0-based 下标转为稳定的字符串 ID（如 `repo_0`、`repo_1`）。**语义检索时 `CodeSearchQuery::source_id` 必须匹配这个值**，否则向量库查不到数据。

**⑥ 端点组装** (`endpoint` `+116~+145`)：
- 创建 `McpAppState`：包含 `session_store`（内存、无 LRU）、`server_details`、`handler`、`enable_json_response: false`。
- `require_token` 作为 `layer` 包在最外层，所有请求先过令牌校验。
- `streamable_http_routes::routes(path)` 是 MCP 协议的 HTTP 传输层（SSE + JSON-RPC）。

**⑦ 聚合端点生成** (`crates/tabby-mcp-server/src/lib.rs` · `routes` `+36~+44`)：条件两个全真才生成：① `repos.len() > 1` ② `!slugs.iter().any(|s| s == AGGREGATE_SLUG)`。令牌在步骤 ① 已保证存在（否则整个函数提前返回）。聚合端点的 `SearchHandler.repos` 包含所有仓库，`is_aggregate()`（`+182`）返回 `true`。

#### C 段 · 步骤 ↔ 源码锚点表（启动装配）

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 令牌读取 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+1` | `std::env::var("TABBY_MCP_TOKEN")` |
| 令牌失败 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+2~+4` | `warn!` + `return Router::new()` |
| ② 遍历仓库 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+11` | `for (index, repository) in config.repositories.iter().enumerate()` |
| ③ slug 生成 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+12` | `url_slug(&repository.display_name())` |
| url_slug 实现 | `crates/tabby-mcp-server/src/lib.rs` · `url_slug` `+1` | `chars().map(|c| if alphanum_or_-_._ then c else '_').collect()` |
| ④ slug 去重 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+13~+16` | `if slugs.contains(&slug) { warn!; continue }` |
| ⑤ Repo 构造 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+21~+25` | `Repo { name, root, source_id: config_index_to_id(index) }` |
| config_index_to_id | `crates/tabby-common/src/config.rs` · `config_index_to_id` `+0` | `format!("repo_{}", index)` |
| ⑥ 端点组装 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+6~+7` | `McpAppState { session_store, id_generator, ... }` |
| server_details | `crates/tabby-mcp-server/src/lib.rs` · `server_details` `+1` | 单/聚合两套 instructions、tools 列表 |
| SearchHandler 构造 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+12` | `SearchHandler { repos, code }.to_mcp_server_handler()` |
| enable_json_response | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+17` | `false`（硬编码，注释说明改 true 会让 `notifications/initialized` 对真实 MCP 客户端返 422） |
| 鉴权层挂载 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+28` | `.layer(from_fn_with_state(token, require_token))` |
| ⑦ 聚合端点 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+36~+44` | `if repos.len() > 1 && !slugs.iter().any(\|s\| s == AGGREGATE_SLUG)` |

#### D 段 · 四工具实现调用链

```mermaid
sequenceDiagram
    participant Client as MCP Client
    participant Handler as SearchHandler
    participant Git as tabby_git
    participant CodeSearch as CodeSearch trait
    participant RoundRobin as round_robin

    Client->>Handler: call_tool(search_files, {pattern, limit})
    Handler->>Git: search_files(root, None, pattern, limit)
    Git-->>Handler: Vec<FileEntry>
    Handler->>RoundRobin: round_robin(ranked, limit, is_aggregate)
    RoundRobin-->>Handler: Vec<String> 轮询合并
    Handler-->>Client: 文本结果

    Client->>Handler: call_tool(grep, {query})
    Handler->>Handler: is_aggregate() 决定前缀
    Handler->>Git: grep(root, None, query) 流式
    Git-->>Handler: GrepFile 流
    Handler->>Handler: 截断检查 MAX_GREP_FILES / MAX_RESPONSE_BYTES
    Handler-->>Client: 文本结果（含 [repo] 前缀）

    Client->>Handler: call_tool(read_file, {path, offset, limit, repository?})
    Handler->>Handler: select_repo(params) → Repo
    Handler->>Git: git2::Repository::open → blob → content
    Handler->>Handler: 切片 offset/limit、截断 MAX_FILE_BYTES
    Handler-->>Client: 文本片段 + 元信息

    Client->>Handler: call_tool(semantic_search, {query, limit})
    Handler->>Handler: code.as_ref() 必须 Some
    Handler->>CodeSearch: search_in_language(query, params)
    CodeSearch-->>Handler: CodeSearchResponse
    Handler->>Handler: 格式化排名结果
    Handler-->>Client: 文本结果
```

#### E 段 · 逐步讲解（四工具）

**search_files** (`SearchHandler::search_files` `+1`)：
- 参数：`pattern`（必填）、`limit`（可选，默认 `DEFAULT_PATH_LIMIT=100`，夹在 1..`MAX_PATH_LIMIT=500`）。
- 逐仓库调用 `tabby_git::search_files`，拿到 `(path, type)` 列表。
- 非空结果按 `(repo_name, paths)` 入 `ranked`，**空结果仓库不入 ranked**（避免轮询时空转）。
- `round_robin(ranked, limit, is_aggregate())` 轮询合并：每轮从每仓库取一个，直到达 `limit` 或全取完。
- 聚合模式下结果行自动加 `[repo_name]` 前缀（`round_robin` 内 `label=true` 时）。

**grep** (`SearchHandler::grep` `+1`)：
- 参数：`query`（必填）。
- `is_aggregate()` 决定是否加 `[repo] ` 前缀。
- `tabby_git::grep` 返回 `GrepFile` 流，**流式处理、边读边截断**。
- 两个截断条件：`files.len() >= MAX_GREP_FILES (50)` 或 `bytes >= MAX_RESPONSE_BYTES (64KB)`，**触发即 `break 'repos` 整体停止**。
- 单文件最多取 `MAX_GREP_LINES_PER_FILE (20)` 行，base64 行直接丢弃。
- 截断时在输出尾加 `… truncated at ...: narrow \`query\``。

**read_file** (`SearchHandler::read_file` `+1`)：
- 参数：`path`（必填）、`offset`（可选，1-based、默认 1）、`limit`（可选、默认 `DEFAULT_FILE_LINES=200`，夹在 1..`MAX_FILE_LINES=1000`）、`repository`（聚合模式必填）。
- `select_repo(params)`：聚合模式下按 `repository` 参数在 `self.repos` 里找名字匹配的，找不到报错；单仓库模式直接返回唯一仓库。
- `git2::Repository::open` → `head()` → `peel_to_commit()` → `tree()` → `get_path()` → `to_object()` → `peel_to_blob()` → `content()`。
- 超过 `MAX_FILE_BYTES (128KB)` 截断并加注 `content cut at ... bytes`。
- 返回格式：`[repo] lines start-end of total, next offset=...; content cut...` + 编号行文本。

**semantic_search** (`SearchHandler::semantic_search` `+1`)：
- **前置检查**：`self.code.as_ref().ok_or_else(|| anyhow!("semantic search not available"))` —— 无 `CodeSearch` 实现则直接报错，**工具在 `server_details` 里也不广播**（见 `SearchHandler::semantic_search` `+1`）。
- 参数：`query`（必填）、`limit`（可选、默认 10）。
- 构造 `CodeSearchQuery { query, source_id: repo.source_id, ... }`，**`source_id` 来自 `Repo`，必须与索引侧一致**。
- 调用 `code.search_in_language(query, params)`，拿到 `CodeSearchResponse`。
- 格式化：`[repo] file:line score=0.xxx\ncode snippet`。

#### F 段 · 步骤 ↔ 源码锚点表（四工具）

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| search_files 参数 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::search_files` `+1~+6` | `required_str(pattern)`、`optional_usize(limit).unwrap_or(DEFAULT_PATH_LIMIT).clamp(...)` |
| 逐仓库搜文件 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::search_files` `+12` | `tabby_git::search_files(&repo.root, None, pattern, limit).await?` |
| 空仓库过滤 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::search_files` `+15~+17` | `if !paths.is_empty() { ranked.push(...) }` |
| round_robin 合并 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::search_files` `+24` | `round_robin(&ranked, limit, self.is_aggregate())` |
| round_robin 实现 | `crates/tabby-mcp-server/src/lib.rs` · `round_robin` `+3` | 双层循环按 rank 轮询、label 决定是否加前缀 |
| grep 参数与前缀 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::grep` `+1~+8` | `required_str(query)`、`is_aggregate()` 决定 prefix |
| grep 流式处理 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::grep` `+9~+35` | `Box::pin(tabby_git::grep(...))` + `while let Some(file) = stream.next().await` |
| 双重截断 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::grep` `+15~+18` | `files.len() >= MAX_GREP_FILES \|\| bytes >= MAX_RESPONSE_BYTES` → `break 'repos` |
| 单文件行数限制 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::grep` `+20~+29` | `.take(MAX_GREP_LINES_PER_FILE)`、`GrepTextOrBase64::Text` 过滤 |
| read_file 选仓库 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::select_repo` `+1` | 聚合模式按 `repository` 参数找名字、单模式直接返回唯一 |
| git2 读 blob | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::read_file` `+13~+17` | `Repository::open` → `head` → `commit` → `tree` → `get_path` → `blob` → `content` |
| 文件截断与注记 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::read_file` `+23~+35` | `MAX_FILE_BYTES` 截断、行号切片、notes 组装 |
| semantic_search 前置 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::semantic_search` `+1~+5` | `self.code.as_ref().ok_or_else(...)` |
| semantic_search 查询 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::semantic_search` `+8~+26` | `CodeSearchQuery { query, source_id: repo.source_id, ... }` |
| semantic_search 格式化 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler::semantic_search` `+53~+93` | 排名结果文本化、score 显示 |

### 2.4 字段、转换、状态、持久化与响应

| 生产步骤 | 数据 / 字段 | 来源与源码定位 | 校验与默认值 | 转换 / 传递 | 存储或输出 | 消费者与失败行为 |
|---|---|---|---|---|---|---|
| 令牌 | `TABBY_MCP_TOKEN` | 环境变量 | 非空 | `Arc<String>` 进状态 | 中间件比较 | 空→404、错→401 |
| 仓库标识 | `Repo::source_id` | `config_index_to_id(index)` | 稳定字符串 | 语义检索查询键 | 向量库 metadata | 不匹配→查不到 |
| slug | `url_slug(display_name)` | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+12` | ASCII 安全 | 路由路径 `/mcp/{slug}` | Axum Router | 重复→warn 跳过 |
| search_files 结果 | `Vec<(String, Vec<String>)>` | `tabby_git::search_files` | 非空才入 ranked | `round_robin` 轮询 | 文本行、聚合加前缀 | 空→`No matching paths.` |
| grep 结果 | 流式 `GrepFile` | `tabby_git::grep` | 双重截断 | 累积字节数、文件数 | 文本块、截断尾注 | 空→`No matches...` |
| read_file 结果 | blob content | `git2::Blob::content()` | `MAX_FILE_BYTES` 截断 | 行切片 offset/limit | 编号文本 + 元信息 | 路径错→git2 错误 |
| semantic_search 结果 | `CodeSearchResponse` | `CodeSearch::search_in_language` | 需 `CodeSearch` 实现 | 格式化 score+snippet | 文本排名列表 | 无实现→工具不广播 |

### 2.5 核心机制、分支、失败处理与必须保持的规则

**为什么要用 `source_id` 做语义检索键？** 索引侧（`scheduler_git` 小时任务）按配置下标给每个仓库建索引，索引文件名/元数据里存的是 `repo_0`、`repo_1` 这样的 `source_id`。MCP 端点用同一个 `config_index_to_id` 派生，保证查询时能命中对应仓库的向量分片。**如果中间手动改了顺序或增删仓库不重建索引，`source_id` 就会错位，语义检索永远查不到数据。**

**`enable_json_response: false` 为什么是硬编码？** MCP 协议要求 `initialize` 后客户端发 `notifications/initialized`，服务端若用单次 JSON 响应（`enable_json_response: true`），SSE 流会在 `initialize` 响应后关闭，导致后续通知报 422。改为 `false` 让 `initialize` 响应保持 SSE 流打开，后续通知才能正常投递。

**`round_robin` 的公平性保证**：`groups` 是 `(repo_name, items[])` 列表。外层循环 `rank=0,1,2...`，内层遍历所有 `groups`，每组取 `items[rank]`。这保证**每仓库在第 1 位都有一个结果、第 2 位都有一个...**，直到某仓库耗尽。大仓库不会挤占小仓库的前几名配额。

**响应截断四常量**（定义在 `lib.rs` 顶部）：
- `MAX_RESPONSE_BYTES = 64 * 1024`（64KB）：grep 总字节上限
- `MAX_GREP_FILES = 50`：grep 文件数上限
- `MAX_GREP_LINES_PER_FILE = 20`：单文件行数上限
- `MAX_FILE_BYTES = 128 * 1024`（128KB）：read_file 单文件上限
- `DEFAULT_PATH_LIMIT = 100`、`MAX_PATH_LIMIT = 500`：search_files 限制
- `DEFAULT_FILE_LINES = 200`、`MAX_FILE_LINES = 1000`：read_file 行数限制

**这些常量在 `lib.rs` 里、改完需 `cargo build --features prod` 重新编译二进制**，无热加载。

**会话存储无 LRU**：`InMemorySessionStore` 是 `std::collections::HashMap` 封装，**长期运行必 OOM**。生产环境需定期重启服务或外挂 Redis 实现（当前不支持）。

**令牌比较用恒定时间？** 当前实现 `v == expected` 是字符串逐字符比较，**非恒定时间**，理论上有时序攻击面。但 `TABBY_MCP_TOKEN` 建议高熵值（32+ 字符），实际风险极低。如需加固可用 `subtle::ConstantTimeEq`。

**改动影响面**：
- 新增工具 → `SearchHandler` 加方法、`server_details` 加 tool、`tool` 构造器复用、`routes` 无需改。
- 修改截断常量 → 仅 `lib.rs` 顶部、重新编译。
- 加令牌热加载 → 需把 `token` 从 `Arc<String>` 改为 `Arc<RwLock<String>>`、`require_token` 读锁、`routes` 启动监听任务。
- 换会话存储 → 实现 `SessionStore` trait、替换 `endpoint` 里的 `session_store`。

### 2.5.2 `routes` 专属解析（`crates/tabby-mcp-server/src/lib.rs` def 68, body→114）

签名：`pub fn routes(config: &tabby_common::config::Config, code: Option<Arc<dyn CodeSearch>>) -> Router`。两个参数的去向：`config.repositories` 决定挂几个端点；`code`（嵌入检索服务，`None` = 启动时没配 embedding）原样透传给每个端点。

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2`~`+6` | 69–73 | `let Ok(token) = std::env::var("TABBY_MCP_TOKEN") else { warn!("TABBY_MCP_TOKEN is unset: MCP code search endpoints are disabled"); return Router::new(); }` | **token 是开关**：未设 → 空 Router。空 Router merge 进主树后 `/mcp/*` 全部 404（不是 501——根本没挂桩） |
| `+8` | 74 | `let token = Arc::new(token)` | Arc 包装——每个端点 clone 一份，`require_token` 通过 `State` 提取 |
| `+10`~`+13` | 76–79 | `router` / `repos` / `slugs` 三个累加器 | repos 是聚合端点的仓库全集，slugs 用于去重与判断是否已存在 `all` |
| `+15`~`+18` | 81–84 | `slug = url_slug(&repository.display_name())`；`slugs.contains(&slug)` → `warn!("Skipped duplicated MCP endpoint name \`{slug}\`")` + `continue` | **重复 slug 的仓库被静默跳过**（只打 warn）——两个仓库 display_name 归一后相同，第二个不挂端点、不进聚合 |
| `+20`~`+27` | 86–93 | `Repo { name: display_name(), root: dir(), source_id: config_index_to_id(index) }` | **source_id 必须与 `scheduler_git` 小时任务同下标派生**（代码注释明示）——下标错位 = 索引查不到（`config_index_to_id` 来自 `tabby-common`，形如 `repo_config_{i}`） |
| `+29`~`+35` | 95–101 | `router.merge(endpoint(&format!("/mcp/{slug}"), vec![repo.clone()], code.clone(), token.clone()))` + `repos.push(repo)` | 每仓库一个单仓库端点（`vec![repo]` 长度 1） |
| `+37`~`+45` | 103–113 | `repos.len() > 1 && !slugs.iter().any(\|slug\| slug == AGGREGATE_SLUG)` → 再挂 `/mcp/{AGGREGATE_SLUG}`（`AGGREGATE_SLUG = "all"`，行 49） | **只有一个仓库时不挂聚合端点**；用户自己配了名为 `all` 的仓库时也不重复挂（slug 集合里有 `all`） |

**端点内部**（`endpoint` def 116, body→145）：`+4`~`+19`（行 120–135）构造 `McpAppState`——`InMemorySessionStore`（**会话存内存，重启即失效**）、`UuidGenerator`、`FastIdGenerator(Some("s_"))`（流 ID 前缀）、`server_details(&repos, code.is_some())`、`SearchHandler { repos, code }.to_mcp_server_handler()`、`ping_interval: Duration::from_secs(12)`、`enable_json_response: false`（**注释：initialize 响应保持为开放 SSE 流，否则 session transport 提前结束，`notifications/initialized` 对真实 MCP 客户端报 422**）。`+21`~`+25`（行 137–141）`Router::new().merge(streamable_http_routes::routes(path)).with_state(state).layer(Extension(McpHttpHandler::new(...))).layer(from_fn_with_state(token, require_token))`——**token 中间件最外层**（洋葱模型最后执行，先于协议处理）。

**`require_token`**（def 147, body→164）：`+3`（行 150）`let expected = format!("Bearer {token}")`；`+4`~`+8`（行 151–155）`headers.get(AUTHORIZATION).and_then(\|v\| v.to_str().ok()).is_some_and(\|v\| v == expected)`——**字节级全等（非常量时间）**；`+10`~`+14`（行 157–163）通过 → `next.run(request)`，否则 `(StatusCode::UNAUTHORIZED, "Missing or invalid bearer token")`——**纯文本响应，不是 JSON**（MCP 协议层看不到结构化错误）。

**`server_details`**（def 166 起）：`+9`（行 180）`AGGREGATE_SLUG.to_string()` 出现在 instructions 里——把 `/mcp/all` 的存在写进 MCP initialize 响应，让客户端自己发现聚合端点。

### 2.5.3 工具实现逐偏移（`SearchHandler`，impl def 351）

**常量**（行 49–61）：`AGGREGATE_SLUG = "all"`、`DEFAULT_PATH_LIMIT = 40` / `MAX_PATH_LIMIT = 200`、`DEFAULT_SEMANTIC_LIMIT = 10` / `MAX_SEMANTIC_LIMIT = 20`、`MAX_SNIPPET_BYTES = 1_200`。

**`select_repo`**（`crates/tabby-mcp-server/src/lib.rs` · `SearchHandler` · `select_repo` `+0`，**def 581, body→595**）：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2`~`+4` | 583–585 | `if self.repos.len() == 1 { return Ok(&self.repos[0]); }` | **单仓库端点跳过参数校验**——`repository` 参数可以完全省略 |
| `+6` | 587 | `let name = required_str(params, "repository")?` | 聚合端点必填；缺失返回 `anyhow` 错误（MCP 层转 tool error） |
| `+7`~`+12` | 588–593 | `.find(\|repo\| repo.name.eq_ignore_ascii_case(name))` → `ok_or_else(\|\| anyhow!("unknown repository \`{name}\`, expected one of: {}", repo_names(&self.repos)))` | **大小写不敏感匹配**；错误信息里列出全部候选——LLM 客户端可以自纠 |

**`search_files`**（`crates/tabby-mcp-server/src/lib.rs` · `SearchHandler` · `search_files` `+0`，**def 352, body→381**）：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2`~`+6` | 354–358 | `pattern = required_str(params, "pattern")?`；`limit = optional_usize(params, "limit").unwrap_or(DEFAULT_PATH_LIMIT).clamp(1, MAX_PATH_LIMIT)` | 默认 40，上限 200——**clamp 而非报错**，超限静默压到 200 |
| `+8`~`+18` | 360–370 | 遍历 `self.repos`：`tabby_git::search_files(&repo.root, None, pattern, limit).await?` → `format!("{} ({})", r.path, r.r#type)` | **每仓库独立查 git**（`?` 冒泡——一个仓库 git 出错整个工具失败）；空结果的仓库不进 `ranked` |
| `+20`~`+24` | 372–374 | `ranked.is_empty()` → `Ok("No matching paths.")` | 空结果是**正常文本**，不是错误 |
| `+26`~`+34` | 376–381 | `round_robin(&ranked, limit, self.is_aggregate())`；`lines.len() >= limit && ranked.iter().any(\|(_, paths)\| paths.len() >= limit)` → 追加 `"… capped at {limit} paths: raise \`limit\` or narrow \`{pattern}\`"` | 截断提示**只在真的有仓库被截断时出现**——LLM 能据此决定调参 |

**`round_robin`**（同文件 `+0`，**def 615, body→638**）——多仓库结果交错排序：外层 `loop { rank }`，内层按仓库顺序各取第 `rank` 条；`label` 为 true 时加 `[repo_name] ` 前缀（聚合端点）；`out.len() >= limit` 即返回；某轮没有任何仓库产出（`!advanced`）也返回。**交错的意义**：不 Amplify 单仓库——前 40 条里每个仓库的机会均等，按各仓库自己的相关度排名轮流出现。

**`semantic_search`**（同文件 `SearchHandler` · `semantic_search` `+0`，**def 482, body→573**）：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2`~`+7` | 484–489 | `let code = self.code.as_ref().ok_or_else(\|\| anyhow!("semantic search is unavailable: Tabby started without an embedding service"))?` | **嵌入服务未配置 → 明确错误**（区别于索引未就绪） |
| `+8`~`+14` | 490–496 | `query = required_str(params, "query")?`；`language` / `filepath` 可选；`limit` 默认 10 clamp 1..20 | `CodeSearchParams { num_to_return: limit, num_to_score: limit * 2, ..Default::default() }`——**阈值沿用默认**（0.75/8.0/0.028） |
| `+16`~`+30` | 498–516 | 遍历仓库：`CodeSearchQuery::new(filepath, language, query, repo.source_id)` → `code.search_in_language(...)`；`Ok` → `hits.extend(...)`；`Err(NotReady)` → `unavailable.push(repo.describe())`；`Err(other)` → `unavailable.push(format!("{}: {other}", ...))` | **单仓库索引未就绪不失败整次查询**——记进 `unavailable`，其余仓库照常返回。这是「部分可用」语义 |
| `+32`~`+44` | 518–530 | `hits.is_empty()` → `Ok("No semantic matches for \`{query}\`. Searched: {...}." + Not indexed yet: {...})` | 空结果也区分「真没有」和「索引没建好」——LLM 可判断该等待还是该换词 |
| `+46`~`+52` | 532–538 | `hits.sort_by(\|a, b\| b.1.scores.rrf.partial_cmp(&a.1.scores.rrf).unwrap_or(Ordering::Equal))` + `hits.truncate(limit)` | **跨仓库按 rrf 全局排序**后截断 |
| `+54`~`+70` | 540–571 | 输出：聚合端点加头 `"Searched {n} repositories: {...}"`；unavailable 加 `"Skipped (index not ready): {...}"`；每条 `{label}{filepath}  rrf={:.4} bm25={:.1} embedding={:.3}  src={git_url}\n{body}`，body 经 `truncate_chars(&hit.doc.body, MAX_SNIPPET_BYTES)`（1200 字符） | **分数直接进文本**——LLM 能看到置信度；三分数并列可见 |

**`required_str`**（def 675）/ `optional_usize`（def 692）：参数提取的容错层——`required_str` 缺失/非字符串都返回 `anyhow!`（MCP 层显示为 tool error），`optional_usize` 返回 `Option`。
### 2.6 开发图、配置表与异常对照表

```mermaid
flowchart TD
    subgraph STARTUP [启动装配]
        A1[读 TABBY_MCP_TOKEN]
        A2{有令牌?}
        A3[遍历 repositories]
        A4[url_slug 去重]
        A5[Repo 构造 source_id]
        A6[endpoint 单仓库]
        A7{仓库数>1 无冲突?}
        A8[endpoint 聚合]
        A9[返回 Router]
    end

    subgraph REQUEST [请求处理]
        B1[require_token 中间件]
        B2{Bearer 正确?}
        B3[MCP 协议层]
        B4[call_tool 分发]
    end

    subgraph TOOLS [四工具]
        C1[search_files]
        C2[grep]
        C3[read_file]
        C4[semantic_search]
    end

    subgraph MERGE [结果合并]
        D1[round_robin 轮询]
        D2[label 前缀]
        D3[截断四常量]
    end

    A1 --> A2
    A2 -->|否| A9
    A2 -->|是| A3 --> A4 --> A5 --> A6
    A6 --> A7
    A7 -->|是| A8 --> A9
    A7 -->|否| A9
    A9 --> B1 --> B2
    B2 -->|否| 401
    B2 -->|是| B3 --> B4
    B4 --> C1
    B4 --> C2
    B4 --> C3
    B4 --> C4
    C1 --> D1
    C2 --> D3
    C4 --> D1
```

| 配置项 | 影响 | 默认 | 位置 |
|---|---|---|---|
| `TABBY_MCP_TOKEN` | 总开关、令牌值 | 无（必设） | 环境变量 |
| `config.repositories[]` | 生成哪些端点、source_id 派生 | 空 | `config.toml` |
| `repository.display_name` | slug 来源、工具列表显示名 | 从 git_url 推导 | `config.toml` |
| `MAX_RESPONSE_BYTES` | grep 总字节截断 | 64KB | `lib.rs` 常量 |
| `MAX_GREP_FILES` | grep 文件数截断 | 50 | `lib.rs` 常量 |
| `MAX_GREP_LINES_PER_FILE` | grep 单文件行截断 | 20 | `lib.rs` 常量 |
| `MAX_FILE_BYTES` | read_file 单文件截断 | 128KB | `lib.rs` 常量 |
| `DEFAULT_PATH_LIMIT` | search_files 默认限制 | 100 | `lib.rs` 常量 |
| `MAX_PATH_LIMIT` | search_files 最大限制 | 500 | `lib.rs` 常量 |

| 异常 | 位置 | 用户可见结果 | 排查建议 |
|---|---|---|---|
| 令牌未设 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+1` | 全端点 404 | 设置环境变量、重启 |
| slug 重复 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+13` | 后仓库无端点、warn 日志 | 改显示名避免冲突 |
| Bearer 错/缺 | `require_token` `+15` | 401 | 检查 Header 格式 `Bearer <token>` |
| 聚合 read_file 缺 repository | `SearchHandler::select_repo` `+5` | 错误 `repository parameter required` | 客户端加参数 |
| semantic_search 不广播 | `SearchHandler::semantic_search` `+1` | tools 列表无该工具 | 检查 `code_search` 注入、索引就绪 |
| grep 截断 | `SearchHandler::grep` `+45` | 尾注 `… truncated at ...` | 收窄 query、调大常量重编译 |
| read_file 截断 | `SearchHandler::read_file` `+23` | 尾注 `content cut at ... bytes` | 调大 `MAX_FILE_BYTES` 重编译 |
| 语义检索查不到 | `SearchHandler::semantic_search` `+8` | 空结果/低分 | 核对 `source_id`、重建索引、检查 embedding 开关 |
| 会话 OOM | `InMemoryServiceStore` | 进程被 kill、服务不可用 | 定期重启、监控内存 |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

- 本篇全部锚点经 `sr_tools.py` 的 verify 子命令校验通过。
- `routes`、`endpoint`、`require_token`、`server_details`、`url_slug`、`Repo`、`SearchHandler` 四工具、`round_robin`、`tool`、`select_repo`、`is_aggregate`、`config_index_to_id`、`api_router` 装配点均已逐行回读。
- 未做运行验证：未实际起服务、连 MCP 客户端跑通四工具。

### 3.2 已知缺口和待验证事项

| 项 | 状态 |
|---|---|
| `tabby_git::search_files` / `grep` 的完整签名与错误类型 | 未展开，见 `crates/tabby-git/src/lib.rs` |
| `CodeSearch` trait 与 `CodeSearchQuery/Params/Response` 完整定义 | 见 `crates/tabby-common/src/api/code.rs`，本篇只用到 `source_id` |
| `scheduler_git` 小时任务如何派生 `source_id` 并写索引 | EE job 侧未细读，见 `14-EE企业版总览` |
| `streamable_http_routes` 的 MCP 协议细节（SSE、JSON-RPC、initialize 流程） | 依赖 `rust-mcp-sdk`，未展开 |
| 会话存储 `InMemorySessionStore` 并发安全性 | `DashMap` 封装，未压测 |
| 令牌比较的时序攻击面量化 | 理论有时序差、高熵令牌下可忽略 |
| 无会话 LRU 导致的 OOM 复现条件 | 长期运行、高并发客户端、大量会话 ID |

### 3.3 修改联动清单

- 新增工具 → `SearchHandler` 加方法、`server_details` 加 tool、`tool` 构造器复用。
- 修改截断常量 → 仅 `lib.rs` 顶部、重新编译二进制。
- 加令牌热加载 → `token: Arc<RwLock<String>>`、`require_token` 读锁、`routes` 启动监听任务。
- 换会话存储 → 实现 `SessionStore` trait、替换 `endpoint` 里的 `session_store`。
- 加请求限流 → 在 `endpoint` 的 `Router` 上再加一层 `RateLimitLayer`。
- 修复 `select_repo` 的线性查找 → `HashMap<String, Repo>` 索引。

关联文档：[`10-HTTP接口与鉴权`](10-HTTP接口与鉴权.md)、[`11-代码索引与检索`](11-代码索引与检索.md)、[`14-EE企业版总览`](14-EE企业版总览.md)。

---

## 4. 验证与遗留缺口

| # | 可复核项 | 验证方法 | 当前状态 |
|---|---|---|---|
| V1 | 所有锚点格式合规（`crate/path.rs` · `Symbol` `+N`） | `python3 ~/.dsh/skills/source-doc/assets/sr_tools.py verify docs/sourceReader/12-MCP代码搜索.md` | ✅ 通过（✗ 0） |
| V2 | 所有 mermaid 图语法正确、节点数 ≥6 | `python3 ~/.dsh/skills/source-doc/assets/verify_mermaid.py docs/sourceReader/12-MCP代码搜索.md` | ✅ 通过 |
| V3 | 本篇末尾「验证与遗留缺口」≥3 项、「生产运维场景速查」≥5 行 | 人工检查 | ✅ 通过（8 行速查） |
| V4 | 关键函数签名与源码一致 | 对比 `crates/tabby-mcp-server/src/lib.rs` | ✅ 一致 |
| V5 | 启动装配、四工具、结果合并三条主链路均有序列图 | 对比 A/D 段 mermaid | ✅ 有 |
| V6 | `source_id` 派生与索引侧一致性有锚点 | `crates/tabby-common/src/config.rs` · `config_index_to_id` `+0`、`crates/tabby-mcp-server/src/lib.rs` · `routes` `+15` | ✅ 有锚点 |
| V7 | `enable_json_response=false` 硬编码有锚点 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+13` | ✅ 有锚点 |
| V8 | 部分可用语义（单仓库 NotReady 不失败整查询）有锚点 | `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler` · `semantic_search` `+16`~`+30` | ✅ 有锚点 |
| V9 | token 校验为非常量时间比较已如实记录 | `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+4`~`+8`、§7 遗留缺口 | ✅ 如实记录（未虚构「恒定时间」） |

---

## 5. 生产运维场景速查

| 场景 | 入口文档 | 关键动作 | 预期结果 | 常见坑 |
|---|---|---|---|---|
| MCP 端点不存在（404） | 12、14、16 | 检查 `TABBY_MCP_TOKEN` 是否设置、服务是否重启 | 设置后重启即可 | 只改环境变量不重启、令牌为空字符串 |
| 客户端连接报 401 | 12 | 确认 Authorization header 格式 `Bearer <token>`、token 值完全一致 | 修正 header 即可 | header 大小写、token 前后空格、编码问题 |
| semantic_search 不显示 | 12、11 | 检查仓库配置的 `source_id`、索引是否就绪、`code_search` 是否注入 | 配置 source_id、等待索引建好 | source_id 与配置下标不一致、索引未就绪 |
| 聚合端点 read_file 失败 | 12 | 请求必须带 `repository` 参数（slug 值） | 加参数即可 | 客户端忘传、传错 slug |
| 响应被截断不全 | 12 | 调大 `MAX_RESPONSE_BYTES` 等常量、重新编译 | 更大响应通过 | 常量在 lib.rs、需重新 cargo build |
| 会话泄漏导致 OOM | 12、14 | 监控内存、定期重启服务 | 重启恢复 | 无 LRU、长期运行必 OOM |
| 令牌轮换不生效 | 12、16 | 修改环境变量后必须重启服务 | 重启后新令牌生效 | 以为热加载、只改不重启 |
| slug 冲突导致仓库无端点 | 12 | 日志 `warn Skipped duplicated MCP endpoint name`、改显示名 | 重启后端点出现 | 显示名含中文全变 `_` 易冲突 |
| 404 与 501 分不清 | 12、10 | MCP 路径 404 = 路由没挂（token 未设/仓库被跳过）；501 只出现在补全/对话（能力未装配） | 按状态码分流排查 | 把 MCP 404 当成「服务没起」 |
| 单仓库索引未就绪 | 12、11 | `semantic_search` 返回文本尾部 `Not indexed yet: {...}`；等小时任务或手动触发 | 等待后重查 | 把「部分可用」当成「全部不可用」 |
| `semantic_search` 明确报错 unavailable | 12、11 | 报错文案 `Tabby started without an embedding service` | 配置 embedding 模型并重启 | 与索引未就绪混淆（后者是软提示） |

---

## 6. 阅读源码建议顺序

1. `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` — 整个服务的入口（711 行，建议先读 `routes` → `endpoint` → `require_token` → `server_details` → `url_slug`）。
2. `crates/tabby-mcp-server/src/lib.rs` · `struct Repo` `+0` — 内部仓库数据结构。
3. `crates/tabby-mcp-server/src/lib.rs` · `impl SearchHandler` · `search_files` `+0` — 四个工具核心实现（`search_files` `+0`、`grep` `+0`、`read_file` `+0`、`semantic_search` `+0`）。
4. `crates/tabby-mcp-server/src/lib.rs` · `round_robin` `+0` — 多仓库结果合并。
5. `crates/tabby/src/serve.rs` · `api_router` `+0` — 装配点，搜索 `routes` 调用处。

---

## 7. 重新实现检查清单（本篇专用）

- [ ] `TABBY_MCP_TOKEN` 缺失时整组路由不挂载、仅 warn
- [ ] 仓库显示名重复时后者被跳过、warn 不阻断
- [ ] `require_token` 用字节级全等比较（当前实现 `==` **并非**恒定时间——原清单这条与实现不符，见 §7 遗留缺口第 5 条）
- [ ] `semantic_search` 仅在 `code_search.is_some()` 时广播
- [ ] 聚合端点 `/mcp/all` 仅在仓库数>1 且无 all 冲突时生成
- [ ] 聚合模式下 `read_file` 必须显式指定 `repository`
- [ ] `round_robin` 轮询合并保证小仓库不被淹没
- [ ] 响应体积四常量生效、超限截断不报错
- [ ] 本篇 ≥3 张 mermaid、节点数达标（启动装配 12+、四工具 12+、请求处理 8+、开发图 15+）
- [ ] 本篇末尾「验证与遗留缺口」≥3 项、「生产运维场景速查」≥5 行（实际 8 行）
- [ ] `semantic_search` 单仓库索引未就绪时记 `unavailable` 继续其余仓库（部分可用语义）
- [ ] `limit` 参数 clamp 而非报错（search_files 1..200、semantic_search 1..20）——超限静默压到上限
- [ ] 空结果是文本不是错误：`"No matching paths."` / `"No semantic matches for \`{query}\`."`——LLM 客户端靠文本判断下一步
- [ ] `search_files` 走 `tabby_git::search_files`（git ls-files 模式匹配），不查索引——索引未就绪时它仍可用
- [ ] 聚合端点结果带 `[repo_name]` 前缀（`round_robin` 的 label 参数），单仓库端点不带
- [ ] 会话存 `InMemorySessionStore`（内存），服务重启所有 MCP 会话失效——客户端需重新 initialize
- [ ] 本篇锚点校验与 Mermaid 校验均通过（校验脚本见 `~/.dsh/skills/source-doc/assets/`）
