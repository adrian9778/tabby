# 专题：MCP 代码搜索服务（`tabby-mcp-server`）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-17；相对 `3424897` 无源码改动，仅推进基准）。相关文件：`crates/tabby-mcp-server/src/lib.rs`（711 行）、`crates/tabby-mcp-server/Cargo.toml`、`crates/tabby/src/serve.rs`、`crates/tabby-common/src/config.rs`。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：讲清 Tabby 如何把 `config.toml` 里的每个 `[[repositories]]` 暴露成独立的 MCP（Model Context Protocol）代码搜索服务——启用条件、路径怎么来、四个工具各自做什么、返回体有什么预算、错误如何呈现，以及它和 EE 每小时建索引那条链路如何靠 `source_id` 对齐。**不覆盖**：`tabby serve` 的整体启动顺序（见 [serve 启动流程](topic-serve-startup.md)）、Tantivy 索引怎么建（见 [代码索引与检索](../sourceReader/11-代码索引与检索.md)）、MCP 协议本身的 JSON-RPC 规范。
> **术语**：**MCP** = Model Context Protocol，一个让 AI 客户端（Claude Code、Cursor 等）挂载外部工具/数据源的开放协议；**slug** = 由仓库显示名派生的 URL 片段，决定 `/mcp/<slug>` 这个路径；**aggregate** = 多仓库时额外挂的 `/mcp/all` 扇出端点；**RRF** = Reciprocal Rank Fusion，把 embedding 召回与 BM25 两路排序融合成一个分数。

---

## 0. 结论速览

### 0.1 一句话总览

`tabby serve` 启动时，如果环境变量 `TABBY_MCP_TOKEN` 已设置，就会给 `config.toml` 里**每一个** repository 挂一个 `/mcp/<slug>` 端点（多个仓库时再加一个 `/mcp/all`），让支持 MCP 的 AI 编码客户端能直接对 Tabby 已索引的代码做「找文件 / 正则搜 / 读文件 / 语义搜」四件事。没设 token 就整段不挂——因为 Tabby 默认绑 `0.0.0.0`，裸奔等于把源码检索能力开放给整个内网。

### 0.2 关键结论

| # | 结论 | 证据 |
|---|------|------|
| 1 | **没有 `TABBY_MCP_TOKEN` 就没有 MCP**。`routes()` 读到该变量失败时直接 `warn!` 并返回空 `Router`，不是「挂了但拒绝」，是「根本没挂」 | `crates/tabby-mcp-server/src/lib.rs` · `routes+0` |
| 2 | **端点路径来自 `display_name()`，不是 `git_url`**。`name` 字段写了就用它，没写才回落到 URL 末段 | `crates/tabby-mcp-server/src/lib.rs` · `url_slug` `+0` + `crates/tabby-common/src/config.rs` · `display_name+0` |
| 3 | **`semantic_search` 是否出现取决于 embedding 服务**。没有 embedding 时工具列表只有 3 个，但端点照常工作 | `crates/tabby/src/serve.rs` · `main` `+0`（`code` 为 `None`） |
| 4 | **`read_file` 读的是 HEAD，不是工作区**。用 `git2` 打开仓库、`head().peel_to_commit().tree().get_path()`，未提交改动看不见 | `crates/tabby-mcp-server/src/lib.rs` · `read_file+0` |
| 5 | **所有响应都有硬预算**，超了会截断并在尾部写明怎么缩小范围，不静默丢数据 | 常量块 + `crates/tabby-mcp-server/src/lib.rs` · `SearchHandler.grep` `+0` / `SearchHandler.search_files` `+0` |
| 6 | **`source_id` 必须与 EE 的 `SchedulerGitJob` 同源**，否则 `semantic_search` 过滤不到任何东西 | 见 §2.5 |

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 谁会用它、怎么接进来

MCP 端点不是给人用浏览器点的，是给 **AI 编码客户端**（Claude Code、Cursor、Cline、Continue 等）配置的。典型用法是在客户端的 MCP 配置里加一条：

```jsonc
// Claude Code: ~/.claude.json 的 mcpServers 段；Cursor: .cursor/mcp.json
{
  "mcpServers": {
    "tabby-my-repo": {
      "type": "http",
      "url": "http://tabby.internal:8080/mcp/my-repo",
      "headers": { "Authorization": "Bearer <TABBY_MCP_TOKEN 的值>" }
    }
  }
}
```

配好之后，客户端会自动走一遍握手（`initialize` → `notifications/initialized`），然后就能在对话里调用这四个工具。用户看到的是「AI 能直接搜我公司代码库」，看不到 MCP 这一层。

### 1.2 启用前提（缺一条就不成立）

| 前提 | 不满足时的表现 |
|------|----------------|
| 进程环境里设了 `TABBY_MCP_TOKEN` | 启动日志出现 `TABBY_MCP_TOKEN is unset: MCP code search endpoints are disabled`，访问 `/mcp/*` 得到 404 |
| `config.toml` 至少有一个 `[[repositories]]` | 启动日志出现 `No repositories configured: MCP code search endpoints are not mounted` |
| 客户端带了正确的 `Authorization: Bearer` | 401 + `Missing or invalid bearer token` |
| 要用 `semantic_search` 还得有 embedding 模型 | 启动日志出现 `Embedding service is disabled: MCP semantic_search is not available`，工具列表少一项 |

### 1.3 生产流程图

```mermaid
flowchart TD
    A[tabby serve 启动] --> B{TABBY_MCP_TOKEN 是否设置}
    B -->|否| C[打 warn: endpoints are disabled<br/>不挂 /mcp/*]
    B -->|是| D{config.repositories 是否为空}
    D -->|空| E[打 warn: not mounted]
    D -->|非空| F[逐个仓库算 slug<br/>= url_slug display_name]
    F --> G{slug 是否重复}
    G -->|重复| H[跳过该仓库 + warn]
    G -->|唯一| I[挂 /mcp/slug<br/>带 require_token 中间件]
    I --> J{仓库数 > 1 且 all 未被占用}
    J -->|是| K[额外挂 /mcp/all]
    J -->|否| L[只有单仓库端点]
    K --> M[客户端 initialize]
    L --> M
    M --> N{Authorization 头是否匹配}
    N -->|否| O[401 Missing or invalid bearer token]
    N -->|是| P[进入 MCP 会话<br/>开放 SSE 流]
    P --> Q[客户端调 tools/list]
    Q --> R[客户端调 tools/call]
    R --> S[search_files / grep / read_file<br/>semantic_search 视 embedding 而定]
```

### 1.4 四个工具在用户侧看到什么

| 工具 | 用户/模型怎么用 | 返回形态 | 典型失败 |
|------|----------------|----------|----------|
| `search_files` | 「找一下 `cfgload` 这个文件」 | 每行 `path (file/dir)`，多仓库时带 `[repo]` 前缀 | 没有匹配 → `No matching paths.` |
| `grep` | 「哪里写了 `fn load_config`，只要 rust 文件，排除 test」 | 每文件一块：`[repo] path` 换行后 `行号: 内容` | 没有匹配 → `No matches for `query`.` |
| `read_file` | 「把 `crates/tabby/src/serve.rs` 第 1-400 行给我」 | 首行注记 `[repo] lines a-b of N, next offset=c`，正文带 `n: text` 前缀 | 路径不存在 → 工具级 error（`is_error=true`） |
| `semantic_search` | 「限流是在哪里处理的」 | 每条：`[repo] filepath  rrf=… bm25=… embedding=…  src=…` + 片段正文 | 索引没建好 → 在正常结果里写 `Skipped (index not ready): …` |

### 1.5 一次真实调用示例

假设 `config.toml` 有：

```toml
[[repositories]]
git_url = "git@github.com:adrian9778/tabby.git"
name = "tabby"

[[repositories]]
git_url = "git@github.com:acme/internal-tools.git"
```

则启动后挂载三个端点：`/mcp/tabby`、`/mcp/internal-tools`、`/mcp/all`（因为两个仓库且 slug 不冲突）。

客户端连 `/mcp/all`，调用：

```jsonc
{"jsonrpc":"2.0","id":7,"method":"tools/call",
 "params":{"name":"read_file",
           "arguments":{"path":"Cargo.toml","repository":"tabby"}}}
```

服务端行为：

1. `select_repo` 发现 `repos.len() > 1`，要求 `repository` 参数；大小写不敏感匹配到 `tabby`。
2. `git2::Repository::open(repo.root)` → `head().peel_to_commit()` → `tree().get_path("Cargo.toml")` → `peel_to_blob()`。
3. 读 blob 内容，超过 64000 字节就截断并加提示。
4. 默认 `offset=1`、`limit=400`，输出首行 `[tabby] lines 1-400 of 412, next offset=401`，随后每行带 `n: ` 前缀。

### 1.6 边界与非目标

- **只读 HEAD**：未提交的改动、未 push 的本地分支内容，MCP 都看不到。
- **不做写操作**：没有「改文件」「提交」这类工具。
- **不替代 IDE 索引**：它是「让 AI 客户端来查」，不是给 IDE 补全用的（补全走 `/v1/completions`）。
- **token 是单一全局值**：所有仓库共用同一个 `TABBY_MCP_TOKEN`，不能按仓库分权限。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图

| 位置 | 职责 |
|------|------|
| `crates/tabby-mcp-server/src/lib.rs` · `routes+0` | 读 token、遍历仓库、算 slug、装配 Router |
| `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+0` | 单个仓库的 MCP Router：`McpAppState` + `streamable_http_routes` + `require_token` |
| 同文件 · `require_token+0` | Bearer 校验中间件 |
| 同文件 · `server_details+0` | `initialize` 返回的 server info 与 instructions |
| 同文件 · `SearchHandler` + `ServerHandler` impl | `tools/list` 与 `tools/call` 的实现 |
| 同文件 · `SearchHandler.search_files` `+0` / `SearchHandler.grep` `+0` / `SearchHandler.read_file` `+0` / `SearchHandler.semantic_search` `+0` | 四个工具本体 |
| 同文件 · `round_robin+0` | 跨仓库结果轮转合并 |
| 同文件 · `truncate_chars+0` | UTF-8 安全截断 |
| `crates/tabby/src/serve.rs` · `main` `+0` | 把 `routes(config, code)` 推进 `routers` |
| `crates/tabby-common/src/config.rs` · `display_name` `+0` / `RepositoryConfig.dir` `+0` / `config_index_to_id` `+0` | 显示名、落盘目录、索引 id |

### 2.2 装配链路

```mermaid
flowchart TB
    RUN["crates/tabby/src/serve.rs · run+0"] --> G1{"embedding 已启用？"}
    G1 -->|"否"| W1["warn(&quot;Embedding service is disabled: MCP semantic_search is not available&quot;)"]
    G1 -->|"是"| G2{"config.repositories 非空？"}
    G2 -->|"否"| W2["warn(&quot;No repositories configured: MCP code search endpoints are not mounted&quot;)"]
    G2 -->|"是"| PUSH["routers.push(tabby_mcp_server::routes(config, code))"]

    PUSH --> RT["routes+0"]
    RT --> T1{"env::var(&quot;TABBY_MCP_TOKEN&quot;) 成功？"}
    T1 -->|"失败"| T1W["warn + 返回空 Router"]
    T1 -->|"成功"| LOOP["for (index, repository) in config.repositories.iter().enumerate()"]

    LOOP --> SLUG["slug = url_slug(repository.display_name())"]
    SLUG --> DUP{"slug 已存在？"}
    DUP -->|"是"| DUPW["warn(&quot;Skipped duplicated MCP endpoint name ...&quot;) + continue"]
    DUP -->|"否"| REPO["Repo { name, root: repository.dir(), source_id: config_index_to_id(index) }"]
    REPO --> MERGE["router.merge(endpoint(&quot;/mcp/&lt;slug&gt;&quot;, ...))"]

    MERGE --> ALL{"repos.len() &gt; 1 且无 &quot;all&quot; 冲突？"}
    ALL -->|"是"| ALLM["merge(endpoint(&quot;/mcp/all&quot;, ...))"]
```

### 2.3 `endpoint()` 里的关键配置

```rust
McpAppState {
    session_store: InMemorySessionStore::new(),
    id_generator: UuidGenerator,
    stream_id_gen: FastIdGenerator::new(Some("s_")),
    server_details: server_details(&repos, code.is_some()),
    handler: SearchHandler { repos, code },
    ping_interval: Duration::from_secs(12),
    enable_json_response: false,
}
```

`enable_json_response: false` 不是随意选择：保持 `initialize` 响应为**开放 SSE 流**，否则 session transport 在响应后提前结束，真实客户端紧接着发的 `notifications/initialized` 会收到 422。`rust-mcp-axum 1.0.2` 的 `streamable_http_routes::routes(path)` 在同一个 path 上同时注册 GET/POST/DELETE。

### 2.4 四个工具的字段与分支

| 工具 | 必填 | 可选（默认/上限） | 主要分支 |
|------|------|-------------------|----------|
| `search_files` | `pattern` | `limit`（40 / 200，`clamp(1, 200)`） | 空结果 → `No matching paths.`；达到 limit 且有仓库返回满额 → 追加 `… capped at {limit} paths` |
| `grep` | `query` | — | 每文件最多 12 行；总文件 15；总字节 24000；base64 行被丢弃；截断追加 `… truncated at 15 files / 24000 bytes` |
| `read_file` | `path`（aggregate 时加 `repository`） | `offset`（默认 1，最小 1）、`limit`（400 / 2000，`clamp(1, 2000)`） | blob > 64000 字节截断；`offset` 越过末尾 → 注记 `offset N is past the end of the file` |
| `semantic_search` | `query` | `language`、`filepath`、`limit`（10 / 20，`clamp(1, 20)`） | `CodeSearchError::NotReady` → 收集进 `unavailable` 并写 `Skipped (index not ready)`；其它错误 → `format!("{}: {other}")` |

`semantic_search` 的检索参数固定 `num_to_return = limit`、`num_to_score = limit * 2`，其余字段用 `CodeSearchParams::default()`；结果按 `scores.rrf` 降序、`truncate(limit)`。

### 2.5 `source_id`：索引侧与检索侧必须同源

这是本专题最容易踩的坑。`source_id` 不是数据库 id，是从 `[[repositories]]` **数组下标**经 hash-ids 混淆得到：

```rust
// crates/tabby-common/src/config.rs · config_index_to_id+0
format!("config:{}", HASHER.encode(&[index as u64]))
```

| 使用方 | 调用点 | 用途 |
|--------|--------|------|
| 索引写入（EE） | `ee/tabby-webserver/src/service/background_job/git.rs` · `SchedulerGitJob`（`CodeRepository::new(x.git_url(), &config_index_to_id(index), x.git_refs())`） | 每小时建索引时写进每个 doc |
| 检索（MCP） | `crates/tabby-mcp-server/src/lib.rs` · `routes+0`（`Repo { source_id: config_index_to_id(index) }`） | `semantic_search` 按它过滤 |

检索侧的过滤是 `Occur::Must`（`crates/tabby-common/src/index/code/mod.rs` · `CodeSearchQuery` 的 query builder `+0`，`schema.source_id_query(&query.source_id)` 包在 `ConstScoreQuery` 里且 `Occur::Must`），所以 `source_id` 对不上时结果是**空列表**，不是报错。

推论：**调整 `[[repositories]]` 顺序等于换索引命名空间**。往中间插入一个仓库会让它后面所有仓库的 `source_id` 全部位移，旧索引内容对新 id 不可见，要等下一轮 hourly job 重建。

### 2.6 跨仓库结果合并：round-robin

`search_files` 与 `grep` 都是逐仓库取结果后合并。若简单拼接，第一个仓库就能吃满 `limit`，后面的永远看不到。`round_robin(groups, limit, label)` 按「各仓库结果数组的第 k 个」轮转取，保证每个仓库都有机会出现在前排。`semantic_search` 则不同：它把所有仓库的 hit 汇总后按 `rrf` 全局排序，不做轮转。

### 2.7 错误呈现约定

| 场景 | 返回 | `is_error` |
|------|------|:----------:|
| 工具不存在 | `CallToolError::unknown_tool(name)` | —（协议级错误） |
| 工具执行失败 | `"{repo_names} search failed: {err}"` | `true` |
| `semantic_search` 但无 embedding | `"semantic search is unavailable: Tabby started without an embedding service"` | `true` |
| `read_file` 找不到路径 | `git2` 的错误原文 | `true` |
| 索引未就绪 | 混在正常文本里：`Skipped (index not ready): {repo} (source_id = …)` | `false`（这是可恢复状态，不是错误） |

最后一条的设计意图值得注意：**索引没建好不算错误**，因为客户端重试或换个查询就可能有结果；但如果它和真实失败混在一起，模型会误判成「工具坏了」。

### 2.8 验证方式

```bash
# 1) 端点是否挂上（未设 token 应为 404）
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8080/mcp/all

# 2) 认证是否生效（应 401）
curl -s -i http://localhost:8080/mcp/all -X POST \
  -H 'Content-Type: application/json' -d '{}' | head -3

# 3) initialize 是否走 SSE（应看到 event: 行）
curl -sN http://localhost:8080/mcp/all -X POST \
  -H "Authorization: Bearer $TABBY_MCP_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'

# 4) 工具列表是否含 semantic_search（取决于 embedding 是否启用）
#    在 initialize 拿到 Mcp-Session-Id 后调 tools/list
```

代码侧无单元测试覆盖（`crates/tabby-mcp-server` 下无 `#[cfg(test)]`），验证只能靠上面的手工链路。

### 2.9 后续引用与修改联动

| 改动 | 必须同步 |
|------|----------|
| 新增/调整 `[[repositories]]` 顺序 | 提醒用户 `source_id` 会位移、需等重建索引（见 §2.5） |
| 改 `TABBY_MCP_TOKEN` 语义 | `docs/readme.md` 的 MCP 接入说明、`12-configuration-reference.md` 环境变量表 |
| 加新工具 | `handle_list_tools_request` 的 `tools` 数组 + `handle_call_tool_request` 的分发 + 本专题 §1.4 与 §2.4 |
| 改响应预算常量 | 本专题 §1.4、[MCP 代码搜索](../sourceReader/12-MCP代码搜索.md) §2.4 |
| 改 `rust-mcp-*` 版本 | `endpoint()` 里 `McpAppState` 字段与 `streamable_http_routes` 签名可能变化 |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核记录

- `routes+0` 的 token 缺失分支、slug 去重、aggregate 挂载条件：读 `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0`。
- `require_token+0` 的 `format!("Bearer {token}")` 与 `(StatusCode::UNAUTHORIZED, "Missing or invalid bearer token")`：`crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0`。
- `server_details+0` 的 `protocol_version: ProtocolVersion::V2025_11_25.into()`：`crates/tabby-mcp-server/src/lib.rs` · `server_details` `+0`。
- 四个工具的常量与分支：`crates/tabby-mcp-server/src/lib.rs` · `search_files` `+0` / `grep` `+0` / `read_file` `+0` / `semantic_search` `+0`。
- `source_id` 的 `Occur::Must` 过滤：`crates/tabby-common/src/index/code/mod.rs` · `code_search_query` `+1`（`Occur::Must` 的四个 query 在 `+8`～`+31`）。
- `config_index_to_id` 与 EE 侧调用：`crates/tabby-common/src/config.rs` · `config_index_to_id` `+0`、调用点在 `ee/tabby-webserver/src/service/background_job/git.rs` · `Job` 实现体的 `+18` 处（`CodeRepository::new(..., &config_index_to_id(index), ...)`）。
- `rust-mcp-axum 1.0.2` 的 `streamable_http_routes::routes` 同时注册 GET/POST/DELETE：读依赖 crate 源码 `rust-mcp-axum-1.0.2/src/routes/streamable_http_routes.rs` 的 `routes` 函数（crates.io 注册表，不在本仓库内）。

### 3.2 已知缺口与待验证事项

- 真实客户端（Claude Code / Cursor）握手是否一次成功、`Mcp-Session-Id` 的生命周期行为。
- `semantic_search` 在真实索引上的返回质量与 `rrf`/`bm25`/`embedding` 三个分值的实际量级。
- 大量仓库（>20）时 `/mcp/all` 的 round-robin 合并耗时。
- `ee/db.sqlite` 是 0 字节文件被提交进仓库（`git ls-files -s ee/db.sqlite` → `e69de29`），与 MCP 无关，但同属本轮核对发现的问题。

### 3.3 源码索引

| 符号 | 文件 | 说明 |
|------|------|------|
| `routes` | `crates/tabby-mcp-server/src/lib.rs` | 顶层装配 |
| `endpoint` | 同上 | 单仓库 Router |
| `require_token` | 同上 | Bearer 中间件 |
| `server_details` | 同上 | `initialize` 返回体 |
| `SearchHandler` | 同上 | `ServerHandler` 实现 |
| `Repo` | 同上 | `{name, root, source_id}` |
| `url_slug` | 同上 | 非 `[A-Za-z0-9_.-]` 一律替换为 `_` |
| `round_robin` | 同上 | 跨仓库轮转 |
| `truncate_chars` | 同上 | UTF-8 边界截断 |
| `display_name` | `crates/tabby-common/src/config.rs` | 显式 `name` 优先 |
| `dir` | 同上 | 只认 `git_url` |
| `config_index_to_id` | 同上 | 下标 → `config:{hash}` |

**入站链接**：[专题目录](README.md)、[serve 启动流程](topic-serve-startup.md)、[系统骨架与生产总览](../sourceReader/02-系统骨架与生产总览.md) §3.1、[MCP 代码搜索](../sourceReader/12-MCP代码搜索.md) §2.4。
