> 代码基准 `adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。**代码侧零漂移已实测**：`3424897..HEAD` 无提交触碰 `crates/ ee/ python/ Cargo.toml`，本篇是「按骨架重排 + 回源码复核」，非追代码。
> 范围：进程分层、crates 依赖边界、补全/Chat 两条请求链路、定时任务、启动数据流。**不覆盖** API 逐条参数（见第五章）、模型提供商配置（见第六章）、EE 管理操作（见第九章）。

## 0. 结论速览

### 0.1 一句话

Tabby 是一个 **单二进制 Rust/Axum 服务**：同一个进程里同时跑「IDE 用的 HTTP 补全/Chat 接口」和「企业版 Admin（GraphQL + 后台任务 + SQLite）」，靠 cargo feature `ee` 在编译期决定是否把企业版链路编进来。

### 0.2 关键结论

| # | 结论 | 说明 |
|---|------|------|
| 1 | 三层架构：IDE Agent (TS) ↔ API Server (Rust/Axum) ↔ Model Backend | Agent 与 Server 之间是 HTTP + SSE，**没有 WebSocket 通道**（见第七章） |
| 2 | Rust workspace `members` = **19** | `crates/*` 15 个 + `ee/*` 4 个；`ee/tabby-ui` 是前端、`ee/tabby-email` 无 Cargo.toml，都不是 crate |
| 3 | 企业版靠 cargo feature `ee` 隔离 | `ee` 在 `default` features 里，默认 `cargo build --release` **就含 EE**；要排除需 `--no-default-features` |
| 4 | `crates/tabby` **不直接依赖** `tabby-index` / `tabby-git` / `tabby-crawler` | 它只**读**索引；索引由 EE 后台任务写入。`tabby-git` 是经 `tabby-mcp-server` 传递引入的 |
| 5 | 业务表 **26 张**（旧文档写 24 是错的） | `schema.sql` 28 个 `CREATE TABLE` 减 `_sqlx_migrations`、`sqlite_sequence` |
| 6 | 迁移 **49** 组 up/down，编号 0001→0050 **缺 0032** | `sqlx::migrate!` 启动时先 `validate()` 再 `run()` |
| 7 | 本项目**没有 Redis** | 全仓唯一命中是爬虫种子 URL `https://redis.io/docs/` |
| 8 | 定时任务不是 `tokio-cron-scheduler` | 该 crate 只在根 `[workspace.dependencies]` 声明，全仓无引用；真实实现是 `cron::Schedule` + 自研 `CronStream` |
| 9 | 开源侧 `/v1/chat/completions` **不做检索** | 带 RAG 的 Answer Engine 属 EE（`answer.rs`），比补全链路多一个检索阶段 |
| 10 | 补全 prompt 预算 **768 字符**，剩余额度 > **256** 且命中允许仓库才做 code search | `PromptBuilder::collect` 里两个常量 |

**适用范围**：单进程部署形态（本地 tabby serve / Docker 镜像）。**不做什么**：本文不描述多实例 HA、水平扩展、Redis 队列——仓库里不存在这些机制。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 用户视角的两条请求路径

生产上「用户看到的东西」只有两类：IDE 里的**行内补全**、Admin UI / IDE Chat 面板里的**对话回答**。两者的服务端路径完全不同，这也是排障时最先要分清的事：

| 你想用的能力 | 真实入口 | 走哪条链路 | 谁提供 |
|---|---|---|---|
| 行内补全 | `POST /v1/completions` | 开源侧 `routes/completions.rs` → prompt 组装 → 模型 → SSE 回流 | 开源核心 |
| Chat 补全透传 | `POST /v1/chat/completions` | 开源侧 `routes/chat.rs`，**只透传不做检索** | 开源核心 |
| Admin/IDE 里的 RAG 问答 | GraphQL `/graphql` → `thread.create` | EE `answer.rs`：先检索（代码 + 文档）再拼 prompt 再转模型 | 企业版 |
| Admin 面板操作 | GraphQL `/graphql` | 43 Queries / 62 Mutations / 5 Subscriptions | 企业版 |

### 1.2 前置条件

| 条件 | 说明 |
|---|---|
| 模型必须能加载 | 本地 GGUF（`~/.tabby/models/`）或 HTTP endpoint（llama.cpp / Ollama / OpenAI 兼容） |
| EE 链路需要 SQLite 可写 | `~/.tabby/ee/db.sqlite`，启动时先备份再迁移 |
| 检索类功能需要索引 | 索引由后台任务构建，`@hourly` 定时 + 保存仓库时触发；索引为空时 RAG 只有空上下文 |
| 补全 snippet 需要 code search 索引 | 且配置里 `git_url` 命中允许仓库 |

### 1.3 用户看到什么

- **补全**：编辑器里出现可 Tab 接受的多行建议；被 postprocess 判为重复/过短/缩进异常的会直接被丢掉（表现为「有时候不补」，这不是 bug）。
- **`/v1/health`**：只要进程活着就返回 200 的配置快照，**不会**因为模型未就绪返回 503（没有 `state: ready` 字段）。
- **对话**：SSE 流式；回答里引用的代码片段来自 Tantivy 检索，命中为空时回答仍会生成但没有上下文。

### 1.4 生产请求流程图

```mermaid
flowchart LR
    A["IDE / Admin UI"]
    A -->|"POST /v1/completions"| B["CompletionService<br/>(开源核心)"]
    A -->|"POST /v1/chat/completions"| C["ChatState 透传<br/>(开源核心, 无检索)"]
    A -->|"/graphql thread.create"| D["AnswerService (EE)<br/>检索→拼 prompt→模型"]
    B --> M["Model Backend<br/>llama.cpp / Ollama / OpenAI 兼容"]
    C --> M
    D --> M
    M -->|"SSE 回流"| A
    J["Background Jobs (EE)<br/>@hourly / @daily / 10s 摄取"] -->|"构建/更新"| I[("Tantivy 索引<br/>~/.tabby/index")]
    I --> B
    I --> D
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：三层架构与源码映射

Tabby 采用 **三层架构**，严格分离 IDE 端 Agent、API Server 和 Model Backend：

```mermaid
flowchart LR
    L1["Layer 1: IDE Agent<br/>TypeScript<br/>completion + chat"] <-->|"HTTP Streaming"| L2["Layer 2: API Server<br/>Rust / Axum<br/>REST + GraphQL + Jobs + Auth"]
    L2 <-->|"HTTP Result"| L3["Layer 3: Model Backend<br/>GGUF / Ollama / OpenAI API"]
```

| 概念 | 源码落点 |
|---|---|
| 进程入口 | `crates/tabby/src/main.rs` · `enum Commands` `+0`、`crates/tabby/src/serve.rs` · `main` `+0` |
| 路由装配 | `crates/tabby/src/serve.rs` · `api_router` `+0` |
| 配置与路径 | `crates/tabby-common/src/config.rs` · `Config` `+0`、`crates/tabby-common/src/path.rs` · `tabby_root` `+0` |
| 推理抽象 | `crates/tabby-inference/src/` · `trait CompletionStream` / `trait ChatCompletionStream` |
| 索引只读 | `crates/tabby/src/services/tantivy.rs` · `IndexReaderProvider::load` `+0` |
| 补全 prompt | `crates/tabby/src/services/completion/completion_prompt.rs` · `PromptBuilder::collect` `+0` |
| EE 服务装配 | `ee/tabby-webserver/src/service/mod.rs` · `create_service_locator` `+0` |
| 定时任务 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` |
| SQLite 连接与迁移 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0` |

### 设计原则

| 原则 | 说明 |
|------|------|
| **Self-contained** | 零外部依赖（无需 PostgreSQL/Redis），SQLite 即够 |
| **Feature Flag 隔离** | EE 功能通过 `--features ee` 编译开关控制，不影响开源核心 |
| **Backend Abstraction** | `http-api-bindings` + `ollama-api-bindings` 统一适配层 |
| **Indexing Decoupled** | Tantivy 索引与 server 解耦，可独立维护 |

---

### 2.2 Open Source Core vs Enterprise Edition

#### 编译时边界

```toml
# 根 Cargo.toml 的 [workspace] members（共 19 个）
[workspace]
members = [
    "crates/tabby",         # ← 开源核心 (Apache-2.0)
    "crates/tabby-common",
    "crates/tabby-inference",
    "crates/tabby-index",
    "crates/tabby-download",
    "crates/tabby-git",
    "crates/tabby-mcp-server",
    "crates/tabby-crawler",

    "crates/aim-downloader",
    "crates/http-api-bindings",
    "crates/llama-cpp-server",
    "crates/ollama-api-bindings",
    "crates/tabby-index-cli",
    "crates/hash-ids",
    "crates/sqlx-migrate-validate",

    # Enterprise Edition（商业授权，见 ee/LICENSE）
    "ee/tabby-webserver",
    "ee/tabby-db",
    "ee/tabby-db-macros",
    "ee/tabby-schema",
]
```

实测 `crates/` 15 个 + `ee/` 4 个 = 19 个 Rust crate。注意 `ee/` 目录下的另外两个子目录**不是 cargo crate**：`ee/tabby-ui` 是 React + Vite 前端 SPA，`ee/tabby-email` 没有 `Cargo.toml`（只有 `README.md` `components/` `emails/` `package.json`，是邮件模板工程），Rust 侧的 SMTP 发送在 `ee/tabby-webserver/src/service/email/`。

| 特性 | `crates/tabby/` | `ee/` |
|------|:---------------:|:-----:|
| 许可 | Apache-2.0（根 `LICENSE`） | Tabby Enterprise License（`ee/LICENSE`，非 OSI 开源） |
| 依赖 | 零 EE 依赖（`ee` feature 关闭时 `tabby-webserver` 不参与编译） | 依赖 `tabby-common` + SQLx |
| 运行时控制 | 通过 feature flag `--features ee` | 编译时嵌入 |
| API | REST `/v1/*` + `/v1beta/*` | GraphQL `/graphql` (Juniper) + Admin UI SPA |

---

### 2.3 Component Dependency Map

#### Crates Workspace 依赖图

```mermaid
flowchart TB
    T["crates/tabby<br/>Server Binary (CLI)<br/>main.rs · serve.rs"]
    TC["tabby-common<br/>Config, types, path.rs, api/"]
    TI["tabby-inference<br/>Completion/Chat/Embedding traits"]
    LCS["llama-cpp-server<br/>llama.cpp proc"]
    HAB["http-api-bindings<br/>+ ollama-bindings"]
    TIDX["tabby-index<br/>Tantivy + tree-sitter"]
    TGIT["tabby-git<br/>git2 + nucleo"]
    TMCP["tabby-mcp-server<br/>rust-mcp-axum"]
    T -->|requires| TC
    T -->|routes/svc layer| TI
    LCS -.implements.-> TI
    HAB -.implements.-> TI
    T -->|直接依赖| TMCP
    TMCP -->|传递引入| TGIT
    TIDX ---|被 ee/tabby-webserver 调用| T
```

上面这张图的连线已按 `crates/tabby/Cargo.toml` 逐条复核：`crates/tabby` 直接依赖 `tabby-common`、`tabby-inference`、`http-api-bindings`、`llama-cpp-server`、`tabby-mcp-server`、`tabby-download`（以及 `tantivy`），**并不直接依赖** `tabby-index` / `tabby-git` / `tabby-crawler`——注意 `tabby-git` 是经 `tabby-mcp-server` 传递引入的（`crates/tabby-mcp-server/Cargo.toml` 依赖 `tabby-git`），用于 `read_file` 读 HEAD 版本与 `grep`/`search_files` 的本地执行。开源服务端只是**读**索引：`crates/tabby/src/services/tantivy.rs` · `IndexReaderProvider::load` `+0` 用 `Index::open_in_dir(path::index_dir())` 打开已经建好的 Tantivy 索引；写入侧 `tabby-index` + `tabby-git` + `tabby-crawler` 由 EE 的后台任务调用（`ee/tabby-webserver/Cargo.toml`）。

#### EE Layer 依赖图（feature = ee）

```mermaid
flowchart TB
    WS["ee/tabby-webserver<br/>axum router + service layer + background jobs"]
    SCH["ee/tabby-schema<br/>GraphQL schema + ServiceLocator"]
    DB["ee/tabby-db<br/>SQLite/SQLx + 49 个 up 迁移"]
    MAIL["ee/tabby-email<br/>邮件模板工程，非 cargo crate"]
    MACRO["ee/tabby-db-macros<br/>proc macro: query_paged_as"]
    WS -->|provides| SCH
    WS -->|calls| DB
    DB --- MACRO
```

`ee/tabby-db/migrations/` 实测为 49 个 `.up.sql` + 49 个 `.down.sql`（编号到 `0050_add-repository-refs`，`0032` 缺号），由 `ee/tabby-db/src/lib.rs` 里的 `sqlx::migrate!("./migrations")` 在启动时先 `validate()` 再 `run()`。`ee/tabby-email/` 没有 `Cargo.toml`，只含 `README.md`、`components/`、`emails/`（4 个 `.tsx` 模板）、`package.json`；Rust 侧的 SMTP 发送与模板渲染在 `ee/tabby-webserver/src/service/email/`（`mod.rs` + `templates.rs`）。

---

### 2.4 请求链路：Code Completion

这是 Tabby 最核心的请求链路，涉及多层处理：

```mermaid
flowchart TB
    A["IDE Cursor Position"]
    B["tabby-agent (客户端)<br/>1. Capture context: prefix + suffix code<br/>2. Build prompt segments (LSP declarations、changed / recently opened files 的 snippets)<br/>3. POST /v1/completions"]
    C["crates/tabby (服务端 routes/completions.rs)<br/>prompt builder: 预算 768 字符，先吃客户端 segments (declarations→changed files→recently opened files)；剩余额度 > 256 且 git_url 命中允许仓库时才做 Tantivy code search 补 snippets；build_prefix() 拼进 prompt<br/>model inference: llama.cpp / Ollama / OpenAI compatible API<br/>Streaming response (SSE)"]
    D["tabby-agent (客户端 postprocess/，13 条规则)<br/>两段流水线 (index.ts 里按顺序串起来):<br/>preCacheProcess (5): trimMultiLineInSingleLineMode / removeLineEndsWithRepetition / dropDuplicated / trimSpace / dropMinimum<br/>postCacheProcess (10): removeRepetitiveBlocks / removeRepetitiveLines / limitScope / removeDuplicatedBlockClosingLine / formatIndentation / normalizeIndentation / dropDuplicated / trimSpace / removeDuplicateSuffixLines<br/>输出: inline completion suggestions"]
    A --> B -->|"HTTP request (JSON)"| C -->|"streaming completions chunk"| D
```

客户端规则清单见 `clients/tabby-agent/src/codeCompletion/postprocess/index.ts` · `preCacheProcess` / `postCacheProcess`，规则实现文件共 13 个（另有 `base.ts`、`index.ts`）。服务侧 snippet 组装逻辑见 `crates/tabby/src/services/completion/completion_prompt.rs` · `PromptBuilder::collect` `+0`（`quota_threshold_for_snippets_from_code_search = 256`、`max_snippets_chars_in_prompt = 768`）与 `extract_snippets_from_segments+0`。

#### Completion Config（默认值）

| 参数 | 默认值 | 含义 |
|------|--------|------|
| `max_input_length` | 1536 (1024+512) | prompt 最大长度 |
| `max_decoding_tokens` | 64 | 单次生成 token 上限 |
| `completion_timeout` | 30s | `/v1/completions` 路由的 TimeoutLayer 秒数 |

三个默认值分别取自 `crates/tabby-common/src/config.rs` · `default_max_input_length+0`、`default_max_decoding_tokens+0`、`ServerConfig::default+0`；超时在 `crates/tabby/src/serve.rs` · `api_router+0` 内 `TimeoutLayer::new(Duration::from_secs(config.server.completion_timeout))` 生效。

---

### 2.5 请求链路：Chat（Answer Engine）

需要先划清边界：**开源侧的 `/v1/chat/completions` 不做检索**，`crates/tabby/src/routes/chat.rs` · `chat_completions+0` 只把 `CreateChatCompletionRequest` 交给 `ChatState { chat_completion, logger }` 透传给 chat 模型并以 SSE 回流。**带 RAG 检索的 Answer Engine 属于 EE**，比上面的链路多了一个检索阶段：

```mermaid
flowchart TB
    U["User Message (Admin UI / IDE Chat Panel)"]
    G["GraphQL /graphql (Juniper)<br/>→ thread.create → AnswerService"]
    E["EE: ee/tabby-webserver/src/service/answer.rs<br/>1. Retrieve context (RetrievalService): Code search (Tantivy + tree-sitter) find_repository → collect_file_list → collect_relevant_code；Document search (web pages/docs) collect_relevant_docs；Repository / policy(allowed repos)<br/>2. Build prompt with retrieval results<br/>3. Forward to chat model<br/>4. Stream response back"]
    U --> G --> E
```

**Answer Config（默认值）**：

| 参数 | 默认值 | 含义 |
|------|--------|------|
| `answer.code_search_params.num_to_return` | 10 | 返回 top-K 搜索结果 |
| `answer.code_search_params.num_to_score` | 100 | 参与评分的候选数 |
| `answer.code_search_params.min_embedding_score` | 0.5 | embedding 最低相似度 |
| `answer.presence_penalty` | 0.5 | LLM presence penalty |

前三个不是 `AnswerConfig` 的直属字段，而是它内嵌的 `CodeSearchParams`，默认值来自 `crates/tabby-common/src/config.rs` · `default_answer_code_search_params+0`（同处还给出 `min_bm25_score = -1.0`、`min_rrf_score = -1.0`）；`presence_penalty` 才是 `AnswerConfig` 的字段（`default_presence_penalty+0`）。对照：补全侧的 `completion.code_search_params` 用 `CodeSearchParams::default+0`（`min_embedding_score 0.75` / `min_bm25_score 8.0` / `num_to_return 20` / `num_to_score 40`）。

---

### 2.6 后台任务调度

定时任务**不是** `tokio-cron-scheduler` 驱动的（根 `Cargo.toml` 的 `[workspace.dependencies]` 里有这一条，但全仓没有任何 `Cargo.toml` 引用它、也没有 `tokio_cron_scheduler::` 调用点）。真实实现是 `cron::Schedule` + 自研的 `CronStream`（`ee/tabby-webserver/src/service/background_job/helper/cron.rs` · `CronStream::new+0`，固定 UTC），再由 `background_job/mod.rs` · `start+0` 里一个 `tokio::select!` 循环同时驱动「定时器」和「任务队列」：

```mermaid
flowchart TB
    START["background_job::start (tokio::select!)"]
    CRON["三条 CronStream (cron crate, UTC):<br/>@hourly → Hourly<br/>@daily → Daily<br/>*/10 * * * * * → ingestion_index_sync (每 10 秒查一次是否有待摄取文档)"]
    QUEUE["任务队列侧:<br/>db.get_next_job_to_execute()<br/>空则 sleep 5s；job_runs 表落库/记日志"]
    HOURLY["Hourly 派生出的子任务:<br/>db_maintenance / scheduler_git<br/>third_party_repository_sync<br/>scheduler_github_gitlab / page_index<br/>index_garbage_collection"]
    DAILY["Daily 派生: license_check"]
    START --> CRON
    START --> QUEUE
    CRON --> HOURLY
    CRON --> DAILY
```

#### EE Background Jobs（`ee/tabby-webserver/src/service/background_job/`）

| Job | 职责 | 触发方式 |
|-----|------|---------|
| `hourly.rs` (`NAME = "hourly"`) | 派发 db/git/integration/third-party 子任务，并直接跑一次索引 GC | `@hourly` |
| `daily.rs` (`"daily"`) | 只做一件事：派发 `license_check` | `@daily` |
| `git.rs` (`"scheduler_git"`) | clone/pull 配置的 git repo 并重建索引 | `HourlyJob::run` 内逐仓库入队 |
| `index_commits.rs` | 非独立任务：`refresh()` 写 commit 索引 + GC，由 `git.rs` / `third_party_integration.rs` 调用 | 随上游任务 |
| `index_pages.rs` (`"page_index_sync"`) | Web Pages / Custom Documents 索引 | `@hourly` 分支内 `SyncPageIndexJob::cron` |
| `index_ingestion.rs` (`"ingestion_index_sync"`) | 文档摄取队列处理 | 每 10 秒检查，`should_ingest()` 为真才入队 |
| `license_check.rs` (`"license_check"`) | Enterprise license 过期提醒（Community 直接返回） | 由 `daily.rs` 派发 |
| `web_crawler.rs` (`"web_crawler"`) | 自定义 URL 爬取 + 内容提取 | **不是定时**：保存 Web Documents 时由 `ee/tabby-webserver/src/service/web_documents.rs` `trigger` |
| `third_party_integration.rs` (`"third_party_repository_sync"` / `"scheduler_github_gitlab"`) | GH/GL issue+PR 同步与索引（设了 `TABBY_INDEX_REPO_IN_SHARD` 且仓库数 > 20 时，按每片 7 个仓库轮转分片） | `HourlyJob::run` 派发 |
| `index_garbage_collection.rs` (`"index_garbage_collection"`) | 删除已不存在仓库的索引 | `Hourly` 直接执行；删仓库时也会 trigger |
| `db.rs` (`"db_maintenance"`) | 清理过期 token / 密码重置 / 临时 thread、无用 access_policy、`data_retention` 保留策略 | `HourlyJob::run` 派发 |

注意 `hourly.rs` 只采集任务派发所需的状态并串起子任务，「每日使用统计」并不在这些文件里，它由 `ee/tabby-webserver/src/service/analytic.rs` 按 DB 记录聚合。

---

### 2.7 启动与运行时数据流

完整数据流（从初始化到运行时）：

```mermaid
flowchart TB
    subgraph START["Startup Phase"]
        S1["1. Config::load() 读 ~/.tabby/config.toml"]
        S2["2. 建 tabby_root() 并 chmod 0700（Unix）"]
        S3["3. merge_args + load_model（GGUF 下载 / HTTP endpoint 由 config 决定）"]
        S4["4. embedding::create（仅当 TABBY_EMBEDDING_ENABLED=yes）"]
        S5["5. [EE] Webserver::new：连 SQLite(WAL) + 必要时备份 + 跑 pending migrations"]
        S6["6. IndexReaderProvider / CodeSearch / DocSearch / CompletionService / ChatState"]
        S7["7. api_router + OpenAPI（EE doc 合并）+ SwaggerUi；[EE] ws.attach() 挂 /graphql"]
        S8["8. [EE] create_services 内 background_job::start 拉起定时任务；run_app 监听端口"]
        S1-->S2-->S3-->S4-->S5-->S6-->S7-->S8
    end
    subgraph RUN["Runtime Phase"]
        R1["Request → Route Handler → Service → Model Backend → Response"]
        R2["Context Retrieval ← Tantivy Search ← Index (background job)"]
        R1 --> R2
    end
```

步骤 5 的「先备份再迁移」顺序在 `ee/tabby-db/src/lib.rs` · `DbConn::new+0` → `backup_db+0`（用 `sqlx::migrate!("./migrations").validate()` 判断是否需要迁移，需要则复制成 `db.backup-YYYYMMDD.sqlite`）→ `init_db+0`（`run()`）；`background_job::start` 在 `ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `new+0` 内被调用，`ServerContext` 又由 `create_service_locator+0` 构造（调用点 `ee/tabby-webserver/src/webserver.rs` · `Webserver::attach+0`）。

#### 关键路径（文件系统）

| 路径 | 用途 |
|------|------|
| `~/.tabby/config.toml` | 全局配置（`crates/tabby-common/src/path.rs` · `config_file+0`） |
| `~/.tabby/models/` | GGUF 模型存储，可被 `TABBY_MODEL_CACHE_ROOT` 覆盖 |
| `~/.tabby/models/{Registry}/{ModelName}/ggml/` | 分片落盘位置，入口 `model-00001-of-*.gguf` |
| `~/.tabby/repositories/` | Git 仓库克隆（`repositories_dir+0`；`file://` 开头则直接用本地路径） |
| `~/.tabby/index/` | Tantivy 索引目录（`index_dir+0`） |
| `~/.tabby/events/` | 开源侧事件落盘，按天一个 `YYYY-MM-DD.json`（每行一个 JSON；`path.rs` · `events_dir+0`） |
| `~/.tabby/usage_anonymous_id` | 匿名统计 ID（`usage_id_file+0`） |
| `~/.tabby/ee/db.sqlite` | SQLite 数据库文件 [EE]（`ee/tabby-webserver/src/path.rs` · `db_file+0`，非 prod 编译为 `dev-db.sqlite`） |
| `~/.tabby/ee/jobs` | 后台任务日志目录 [EE]（`background_jobs_dir+0`，非 prod 为 `dev-jobs`） |
| `$TABBY_ROOT/` | 根数据目录（环境变量覆盖，默认为 `~/.tabby`） |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|---|---|---|
| workspace members=19 | `git ls-files` + 读根 `Cargo.toml` `[workspace]` | ✅ 15 crates + 4 ee |
| `crates/tabby` 不直接依赖 `tabby-index`/`tabby-git`/`tabby-crawler` | 读 `crates/tabby/Cargo.toml` `[dependencies]` | ✅ 经 `tabby-mcp-server` 传递引入 `tabby-git` |
| 业务表 26 张 | `ee/tabby-db/schema/schema.sql` 数 `CREATE TABLE` | ✅ 28 − `_sqlx_migrations` − `sqlite_sequence` |
| 迁移 49 组、缺 0032 | `ls ee/tabby-db/migrations/*.up.sql` | ✅ |
| 无 Redis | `grep -rni redis crates/ ee/` | ✅ 唯一命中是爬虫种子 URL |
| 定时任务用 `cron::Schedule` + `CronStream` | `grep -r tokio_cron_scheduler` | ✅ 零调用点 |
| `ee` feature 在 default 里 | 读根 `Cargo.toml` `[features]` | ✅ 默认构建含 EE |
| 补全预算 768 / 阈值 256 | `completion_prompt.rs` 常量 | ✅ |

### 3.2 已知缺口与待验证事项

- [ ] 双实例 / HA：仓库没有多实例机制，本文按单进程写。
- [ ] `vulkan` feature 的镜像构建：根 `Cargo.toml` 有 `vulkan`，但 Docker CI matrix 只有 `cuda`，ROCm/Vulkan 需自构建（见第八章）。
- [ ] `answer.code_search_params` 三个默认值来自 `default_answer_code_search_params`，`min_bm25_score`/`min_rrf_score` 默认 `-1.0`（即不启用该路召回）——`-1.0` 的实际语义待跑真实索引验证。

### 3.3 本篇纠正清单（相对旧版）

| # | 旧版断言 | 实测结论 |
|---|---|---|
| 1 | 「业务表 24 张」 | **26 张** |
| 2 | 定时任务由 `tokio-cron-scheduler` 驱动 | 该 crate 无任何引用点；真实实现是 `cron::Schedule` + 自研 `CronStream` |
| 3 | `tabby-git` 被 `crates/tabby` 直接依赖 | 经 `tabby-mcp-server` 传递引入 |
| 4 | EE 层依赖图里 `ee/tabby-email` 是 crate | 不是（无 Cargo.toml，邮件模板工程） |
| 5 | `/v1/health` 会因模型未就绪返回 503 | 无 `state` 字段；进程活着就 200（详见第一章、第五章） |
