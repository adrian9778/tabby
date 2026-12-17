# 第十五章：术语表与源码查找手册

> **本章定位**：全库的「消歧 + 索引 + 查找」枢纽。读其他章节卡在某个词、想找某段代码、或想验证一句结论时，回到这里。
> **代码基准**：`adrian@7d7bf73`（2026-12-16 核对，工作区含未提交改动）。
> **维护约定**：本编号固定为 15，不因篇目增减而移动；每轮文档更新必须回访本章。

---

## 0. 结论速览

| 你要解决的问题 | 跳到 |
|---|---|
| 「这个词到底指什么？」两个东西同名但不是一个东西 | §1 消歧表 |
| 「这个术语啥意思？」按字母查 | §2 术语表 |
| 「我想改 X 功能，该看哪个 crate / 哪个文件？」 | §3 模块索引 |
| 「这个符号在哪个文件？这行代码属于哪个函数？」 | §4 源码查找手册 |
| 「我要在仓库里找某类东西，命令怎么写？」 | §5 检索配方 |
| 全库篇目怎么排、先读哪篇 | §6 阅读路径 |

---

## 1. 消歧表（同名不同物，最容易读错）

下面每一组都是**在 Tabby 仓库里真实同名、但指向不同东西**的词。读文档时若发现「这句话怎么和代码对不上」，先回来查这张表。

| 易混词 | 含义 A | 含义 B | 怎么区分 |
|---|---|---|---|
| **`lib.rs`** | `ee/tabby-db/src/lib.rs` — EE 数据库 `DbConn`、迁移、备份 | `crates/llama-cpp-server/src/lib.rs` — 本地 llama-server 子进程装配；另有 `crates/tabby-download/src/lib.rs`、`crates/tabby-git/src/lib.rs`、`ee/tabby-db-macros/src/lib.rs` | **看上下文**：讲数据库/迁移 → `ee/tabby-db`；讲本地模型进程 → `crates/llama-cpp-server`。文档里写 `lib.rs:NNN` 属于坏记法，本轮已全部转成「文件 · 符号 `+N`」 |
| **`main`** | `crates/tabby/src/main.rs` 的 `fn main`（进程入口） | `crates/tabby/src/serve.rs` 的 `pub async fn main(config, args)`（serve 编排） | 前者是 `#[tokio::main]` 进程入口；后者只被前者在 `Commands::Serve` 分支调用 |
| **`event.rs`** | `crates/tabby/src/services/event.rs` — 事件写入（`create_event_logger`） | `crates/tabby-common/src/api/event.rs` — 事件 API 类型（`Event`） | 写盘/建目录在 services；数据结构定义在 common/api |
| **`config.rs`** | `crates/tabby-common/src/config.rs` — `Config` 与 `Config::load` | `ee/tabby-webserver/src/service/` 下没有 config.rs；EE 配置走 `setting.rs`（`ServerSetting`） | OSS 配置读 TOML；EE 设置读数据库 `server_setting` 表 |
| **`path.rs`** | `crates/tabby-common/src/path.rs` — `tabby_root()`、`models_dir()` 等 OSS 路径 | `ee/tabby-webserver/src/path.rs` — `db_file()` 等 EE 路径 | OSS 路径 vs EE 数据路径 |
| **`Index`（索引）** | **Tantivy 全文索引**（`crates/tabby-index/`） | **SQLite 索引**（`CREATE INDEX`） | 说「建索引/检索」指前者；说「查询慢/迁移」可能指后者 |
| **`Repository`（仓库）** | 用户代码仓库（`repositories` 表 / `crates/tabby-git`） | 模型注册表（`ModelRegistry`，`crates/tabby-common/src/registry.rs`） | 前者是用户的 git 仓库；后者是模型清单 |
| **`completion`（补全）** | 代码补全（FIM，`/v1/completions`） | 文档/聊天里的「完成」语义 | 本项目 `completion` 专指代码补全 |
| **`Page`（页面）** | EE 的可持久化回答页面（`pages` + `page_sections` 表） | 前端网页 | 文档中 `Page` 一律指 EE 数据实体 |
| **`Job`（任务）** | 后台定时任务（`background_job/`，`Job::NAME`） | GraphQL 的 job 查询（查 `job_runs`） | 执行体 vs 查询面 |
| **`Answer`** | `AnswerService`（RAG 问答） | `answer` 这个 GraphQL 字段 | 服务 vs 接口 |
| **`Worker`** | `worker.rs` — 后台作业队列 worker | EE 的 `worker` 服务访问器 | 执行线程 vs 服务入口 |
| **`License` 档位** | `Community` / `Team` / `Enterprise`（`LicenseType`） | 不是 `Free` / `Pro` / `Enterprise` | 代码里只有前三档 |
| **`Redis`** | —— | **本项目没有 Redis**；全仓唯一命中是爬虫种子 URL `https://redis.io/docs/`（`ee/tabby-webserver/src/service/preset_web_documents_data.rs` · `Const:PRESET_WEB_DOCUMENTS_DATA`） | 看到「Redis」先怀疑是不是这个字符串 |
| **`metal`** | —— | `crates/tabby/Cargo.toml` **没有** `metal` feature（只有 `cuda` / `rocm` / `vulkan`）；macOS 由 llama.cpp 二进制自行启用 Metal | 别在 feature 列表里找 `metal` |
| **`24 / 26 张表`** | —— | `ee/tabby-db/schema/schema.sql` 实测 **26 张业务表**（28 个 `CREATE TABLE` 减 `_sqlx_migrations`、`sqlite_sequence`） | 旧文档写 24 是错的，本轮已修正 |
| **`crate 数量`** | —— | workspace `members` 实测 **19** 个 = `crates/*` 15 + `ee/*` 4 | `ee/tabby-email` 是 npm 包、`ee/tabby-ui` 是前端，都不是 crate |

---

## 2. 术语表

按字母顺序。每条都回源码核对过：表名、字段名、数量、路径以当前提交为准，**不确定的写法一律删掉而不是「大概对」**。

### A

| 术语 | 定义 |
|------|------|
| **Access Policy** | EE 里的「谁能读哪个 source」映射，落在 `source_id_read_access_policies(source_id, user_group_id)` 表（**没有** `_access_policies` 这张表）。语义是 source → 允许读取的用户组，实现在 `ee/tabby-webserver/src/service/access_policy.rs` + `user_group.rs`；已失效 source 的残留策略由 hourly 的 `DbMaintenanceJob` 清理。 |
| **Agent (tabby-agent)** | 运行在 IDE 进程内的 TypeScript SDK（`clients/tabby-agent/`），负责与 server 通信、构建补全请求、跑 postprocess 管道、以及 chat 交互；各 IDE 插件都薄薄地包在它上面。 |
| **Answer Engine** | EE 的 RAG 对话引擎：把代码检索（Tantivy）、文档索引、用户问题拼成上下文交给聊天模型，输出带引用的回答。 |
| **AST (Abstract Syntax Tree)** | 源码的树形表示。`crates/tabby-index/src/code/languages.rs` · `Const:LANGUAGE_TAGS` 为 15 种语言配置 tree-sitter tags query，用于抽取符号与作用域信息。 |
| **Axum** | Rust HTTP 框架，server 侧路由与请求处理（`crates/tabby/src/routes/`）。 |

### B

| 术语 | 定义 |
|------|------|
| **BM25** | **Best Match 25**（Okapi BM25），Tantivy 使用的文本相关性打分算法 —— 不是「Boolean Matching」。Tabby 把它与 embedding 相似度做双路召回，再用 RRF 融合。 |

### C

| 术语 | 定义 |
|------|------|
| **Completion Pipeline** | IDE → Agent → Server 的完整补全链：context capture → prompt building → model inference → postprocess → inline display。后处理见 **Postprocessor**。 |
| **Config.toml** | **只有 TOML 一种格式**：`Config::load()` 用 `serdeconv::from_toml_file` 反序列化，没有 YAML 形态、也没有 `${ENV}` 展开。server 侧路径固定 `~/.tabby/config.toml`（`crates/tabby-common/src/path.rs` · `config_file` `+0`），顶层键共 7 个：`repositories` / `server` / `model` / `completion` / `embedding` / `answer` / `additional_languages`。详见第 12 章。 |
| **Context Provider** | tabby-agent 里收集 IDE 上下文的模块，位于 `clients/tabby-agent/src/contextProviders/`：`workspace.ts`、`documentContexts.ts`、`editorOptions.ts`、`editorVisibleRanges.ts`、`declarationSnippets.ts`、`recentlyChangedCodeSearch.ts`、`git/`。 |
| **CronScheduler** | 真实机制是 `cron` 0.12.1 的 `Schedule` + 仓库自研的 `CronStream`（`ee/tabby-webserver/src/service/background_job/helper/cron.rs`），由 `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` 里一个 `tokio::select!` 同时驱动 `@hourly`、`@daily`、一个 `*/10 * * * * *` 的快速轮询流和任务队列。**不是** `tokio-cron-scheduler` —— 根 `Cargo.toml` 里有这条 workspace 依赖，但全仓没有任何 `Cargo.toml` 引用它、也没有调用点。 |

### D

| 术语 | 定义 |
|------|------|
| **DbMaintenanceJob** | `Job::NAME = "db_maintenance"`（`ee/tabby-webserver/src/service/background_job/db.rs`），由 `HourlyJob::run` 每小时调用一次。做的事：删过期 refresh token、过期 password reset、过期 ephemeral thread、未被引用的 read access policy，并执行 3 个月数据保留（`job_runs`、`user_events`）。**不做 VACUUM，也不回收磁盘空间。** |

### F

| 术语 | 定义 |
|------|------|
| **FIM (Fill-in-the-Middle)** | 给定 prefix + suffix 让模型预测中间内容的推理模式，是代码补全的基础形态。`prompt_template` 用 `{prefix}` / `{suffix}` 两个占位符（`crates/tabby/src/services/completion/completion_prompt.rs` · `build_prompt` `+0` 的 `strfmt!` 渲染）。 |
| **Fusion (RRF)** | Reciprocal Rank Fusion —— 把 BM25 与 embedding 两路排序合并成最终顺序；对应 `CodeSearchParams::min_rrf_score`。 |

### G

| 术语 | 定义 |
|------|------|
| **GGUF** | llama.cpp 使用的模型权重容器格式。Tabby 的本地模型放在 `~/.tabby/models/<org>/<name>/`，权重在 `ggml/` 子目录，另有 `tabby.json` 描述 prompt 模板等元数据；由 `llama-cpp-server` crate 拉起子进程加载。 |
| **GraphQL** | EE 管理面协议。实测字段数：**43 Queries / 62 Mutations / 5 Subscriptions**（`ee/tabby-schema/src/schema/mod.rs` 里两个 `#[graphql_object]` 块 + 一个 `#[graphql_subscription]` 块）。5 个 subscription 是 `createThreadAndRun` / `createThreadRun` / `createPageRun` / `createThreadToPageRun` / `createPageSectionRun`。 |
| **JWT (JSON Web Token)** | 用户访问令牌。**有效期都是写死的**：access token 30 分钟（`ee/tabby-webserver/src/jwt.rs` · `Const:JWT_DEFAULT_EXP`），refresh token 7 天（`ee/tabby-db/src/refresh_tokens.rs` · `create_refresh_token` 里的 SQL 字面量 `datetime('now', '+7 days')`）。登录 mutation 是 `tokenAuth`（LDAP 走 `tokenAuthLdap`）。 |

### I

| 术语 | 定义 |
|------|------|
| **Ingestion** | 用户通过 API 提交的文档片段，落到 `ingested_documents` 表，再由 `SyncIngestionIndexJob` 同步进 Tantivy。与 crawler 抓回来的 web 文档是两条不同的链路。 |
| **Integration (GitHub/GitLab)** | EE 的第三方代码平台集成（`oauth_credential` 表 + `integrations` 表）：同步 Issue/PR/MR/Commit 作为可检索文档，并为用户组提供代码来源策略。 |
| **Index** | Tantivy 索引。Tabby 在 `crates/tabby-index/src/` 下分两个写入面：`code/`（源码符号）与 `structured_doc/`（6 类文档：commit / ingested / issue / page / pull / web）。 |

### J

| 术语 | 定义 |
|------|------|
| **Juniper** | Rust GraphQL server library，EE 用它声明并实现全部 schema。 |

### L

| 术语 | 定义 |
|------|------|
| **LDAP** | EE 支持的目录服务认证。真实字段（`ldap_credential` 单行表 + `UpdateLdapCredentialInput`）：`host`、`port`（列默认 389）、`bind_dn`、`bind_password`、`base_dn`、`user_filter`、`encryption`（`none` / `starttls` / `ldaps`）、`skip_tls_verify`、`email_attribute`（默认 `email`）、`name_attribute`。**没有** `search_base` / `search_filter` / `bind_dn_password` 这三个名字。 |
| **License** | EE 许可管理。档位只有三档：`LicenseType { Community, Team, Enterprise }`（**不是** Free/Pro/Enterprise），座位上限 5 / 50 / 无限，管理员上限 1 / 3 / 无限；license 是一串 JWT 原文，存在 `server_setting.billing_enterprise_license` 列里，用编译期烧进去的 RSA 公钥验签。详见第 12 章 §12.7。 |
| **LLM Context** | Prompt 里附带的外部信息（代码片段、声明、文件路径等），来源包括 Tantivy code search、LSP declaration、最近修改的代码。 |

### M

| 术语 | 定义 |
|------|------|
| **Metal** | Apple 的 GPU API。注意 `crates/tabby/Cargo.toml` 只有 `cuda` / `rocm` / `vulkan` 三个 device feature，**没有 `metal` 这一档** —— macOS 上由 llama.cpp 二进制自行启用 Metal。 |

### O

| 术语 | 定义 |
|------|------|
| **OAuth** | EE 支持 GitHub / Google / GitLab / OIDC 四种 provider（`OAuthProvider` 枚举），代码在 `ee/tabby-webserver/src/oauth/`，凭证统一存 `oauth_credential` 表、以 `provider` 为业务主键。回调地址由 `network_setting.external_url` 拼出 `{external_url}/oauth/callback/{provider}`，**不是**可配字段。 |

### P

| 术语 | 定义 |
|------|------|
| **Postprocessor** | tabby-agent 对补全候选做过滤/变换的规则集，位于 `clients/tabby-agent/src/codeCompletion/postprocess/`：**13 个规则文件**（dropDuplicated、dropMinimum、formatIndentation、limitScope、limitScopeByIndentation、normalizeIndentation、removeDuplicateSuffixLines、removeDuplicatedBlockClosingLine、removeLineEndsWithRepetition、removeRepetitiveBlocks、removeRepetitiveLines、trimMultiLineInSingleLineMode、trimSpace）。默认两条链：`preCacheProcess` 串 5 个、`postCacheProcess` 串 10 个（合计 12 个不重复过滤器；`limitScopeByIndentation` 不在这两条链上）。 |
| **PR (Pull Request)** | `PullDocument { link, title, author_email, body, diff, merged }`（`crates/tabby-index/src/structured_doc/types/pull.rs`）；`diff` 只在 ≤1MB 时存属性，且**当前不进 chunk 索引**（`build_chunk_attributes` 只用 title + body）。没有 `changed_files` 字段。用途是 Answer Engine 检索，不是补全上下文。 |

### R

| 术语 | 定义 |
|------|------|
| **RAG (Retrieval-Augmented Generation)** | 先检索再生成：Answer Engine 从 Tantivy 取 top-K 片段拼进 prompt。 |
| **RBAC (Role-Based Access Control)** | EE 的访问控制：`users` / `user_groups` / `user_group_memberships` / `source_id_read_access_policies` 四张表构成「用户 → 组 → 可读 source」链路。 |

### S

| 术语 | 定义 |
|------|------|
| **Service Locator** | EE 的依赖注入约定：`ServiceLocator` trait（`ee/tabby-schema/src/schema/mod.rs`）暴露 **23 个服务访问器**，名字就是这 23 个：`auth`、`worker`、`code`、`chat`、`completion`、`embedding`、`logger`、`ingestion`、`job`、`repository`、`integration`、`email`、`setting`、`license`、`analytic`、`user_event`、`web_documents`、`thread`、`page`、`context`、`user_group`、`access_policy`、`notification`。GraphQL resolver 与 background job 都通过它取服务（没有 `webSearch()` / `analytics()` 这种名字）。 |
| **SSE (Server-Sent Events)** | 单向流式推送协议，chat 与 completion 的 token-by-token 输出都走它。 |
| **SQLx** | 异步 SQL toolkit。`ee/tabby-db` 用它连 SQLite（WAL），migration 文件放在 `ee/tabby-db/migrations/`，并用编译期宏 `query!` / `query_as!` 做 SQL 校验。 |

### T

| 术语 | 定义 |
|------|------|
| **Tantivy** | Rust 全文搜索引擎（对标 Lucene）。Tabby 用 `code/` 与 `structured_doc/` 两类 schema 建索引，做 BM25 + embedding 双路检索。 |
| **tree-sitter** | 增量解析库。`crates/tabby-index/Cargo.toml` 引入 15 个 `tree-sitter-*` grammar；`crates/tabby-index/src/code/languages.rs` · `Const:LANGUAGE_TAGS` 的 15 个 key 是 python、rust、java、scala、kotlin、javascript-typescript、elixir、go、ruby、c、cpp、csharp、solidity、lua、gdscript。其余语言走纯文本切分（可通过 `additional_languages` 补 `line_comment` / `top_level_keywords` 来改善 stop words，但**不能**注册新 grammar）。 |
| **TABBY_ROOT** | server 数据根目录环境变量，默认 `~/.tabby`，Docker 里约定 `/data`。真实子路径（`crates/tabby-common/src/path.rs`）：`config.toml`、`usage_anonymous_id`、`repositories/`（**不是** `repos/`）、`index/`、`models/`、`events/`；EE 的数据库是 `ee/db.sqlite`（dev 构建为 `dev-db.sqlite`，见 `ee/tabby-webserver/src/path.rs` · `db_file` `+0`），**没有 `db/` 目录**。 |
| **TRUNCATE (WAL Checkpoint)** | SQLite 的 `PRAGMA wal_checkpoint(TRUNCATE)`，把 WAL 内容折回主库文件并截断 WAL —— 做冷备份前常用；Tabby 自身没有对它做定时任务（`DbMaintenanceJob` 只做行级清理）。 |

### V

| 术语 | 定义 |
|------|------|
| **Vulkan** | 跨平台 GPU API，通过 `--features vulkan` 编译开关启用（与 `cuda` / `rocm` 并列，见 `crates/tabby/Cargo.toml`）。 |

### W

| 术语 | 定义 |
|------|------|
| **Web Page** | EE 中可持久化、可分节的回答页面，存 `pages` + `page_sections` 两张表。**没有 `createPage` mutation** —— 页面内容由 subscription 产生（`createPageRun` / `createThreadToPageRun` / `createPageSectionRun`），mutation 侧只有 `updatePageTitle` / `updatePageContent` / `updatePageSectionTitle` / `updatePageSectionContent` / `deletePage` / `deletePageSection`。 |
| **WAL (Write-Ahead Logging)** | SQLite 预写日志模式，EE 数据库启用，允许读写并发；副作用是多出一个 `db.sqlite-wal` 文件，直接复制主库文件可能拿不到最新事务 —— 备份请用 `sqlite3 .backup` 或先做 checkpoint（见第 8 章 §8.9）。 |

---

## 3. 模块索引（想改什么 → 看哪个 crate / 目录）

**实测规模**（`find <dir>/src -name '*.rs' | wc -l` 与 `cat | wc -l`，2026-12-16）：

| 目录 | .rs 文件 | 行数 | 一句话职责 |
|---|---:|---:|---|
| `crates/tabby` | 25 | 3,628 | **OSS 主程序**：`main` 子命令分发、`serve` 编排、`routes/` 8 个路由、`services/` 装配 |
| `crates/tabby-common` | 19 | 2,947 | 公共类型：`config`、`path`、`registry`、`api/`、`index/`、`languages`、`usage` |
| `crates/tabby-index` | 21 | 2,967 | Tantivy 索引：`code/`（符号）+ `structured_doc/`（6 类文档）+ `indexer` |
| `crates/tabby-inference` | 6 | 510 | 推理抽象：`ChatCompletionStream` 等 trait |
| `crates/http-api-bindings` | 12 | 1,229 | 远程 API 模型：OpenAI / llama / 等 `chat`、`completion`、`embedding` 绑定 |
| `crates/llama-cpp-server` | 2 | 622 | 本地 llama-server 子进程装配（`create_completion` / `create_chat_completion` / `create_embedding`） |
| `crates/ollama-api-bindings` | 4 | 247 | Ollama API 绑定 |
| `crates/tabby-download` | 1 | 486 | 模型下载/校验/续传核心 |
| `crates/tabby-git` | 8 | 1,497 | git 仓库操作（clone/pull/status） |
| `crates/tabby-crawler` | 3 | 551 | 网页抓取（web documents） |
| `crates/tabby-mcp-server` | 1 | 711 | MCP server（`/mcp/*`） |
| `crates/tabby-index-cli` | 6 | 408 | 索引 CLI 工具 |
| `crates/aim-downloader` | 10 | 1,067 | 多线程下载器（vendored） |
| `crates/hash-ids` | 1 | 615 | HashID 编解码 |
| `crates/sqlx-migrate-validate` | 3 | 358 | 迁移校验（vendored） |
| `ee/tabby-db` | 27 | 5,230 | **EE 数据库层**：`DbConn`、49 组迁移、**167** 个 pub fn、26 张表 DAO |
| `ee/tabby-db-macros` | 1 | 121 | `query_paged_as!` 等宏 |
| `ee/tabby-schema` | 38 | 7,771 | **GraphQL schema**（43 Q / 62 M / 5 S）+ 服务 trait |
| `ee/tabby-webserver` | 78 | 18,250 | **EE 服务实现**：23 个 service、OAuth、后台任务、索引同步、answer |

**按功能找代码**：

| 我要找… | 去哪 |
|---|---|
| CLI 子命令定义 | `crates/tabby/src/main.rs` · `enum Commands` `+0` |
| serve 启动编排 | `crates/tabby/src/serve.rs` · `main` `+0` |
| HTTP 路由表 | `crates/tabby/src/serve.rs` · `api_router` `+0`（路由模块本身在 `crates/tabby/src/routes/`） |
| 补全请求处理 | `crates/tabby/src/routes/completions.rs` |
| 聊天请求处理 | `crates/tabby/src/routes/chat.rs` |
| 配置结构体与加载 | `crates/tabby-common/src/config.rs` · `Config` / `Config::load` |
| 路径约定（`~/.tabby/*`） | `crates/tabby-common/src/path.rs` |
| 模型注册表 | `crates/tabby-common/src/registry.rs` |
| 本地 llama 进程装配 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` |
| 补全服务装配 | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+0` |
| 事件日志写入 | `crates/tabby/src/services/event.rs` · `create_event_logger` `+0` |
| 数据库连接/迁移/备份 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` / `init_db` / `backup_db` |
| 26 张表的 DAO | `ee/tabby-db/src/*.rs`（每表一文件） |
| GraphQL 查询定义 | `ee/tabby-schema/src/schema/mod.rs` |
| 认证 / JWT / OAuth | `ee/tabby-webserver/src/auth/`、`ee/tabby-webserver/src/jwt.rs`、`ee/tabby-webserver/src/oauth/` |
| 后台任务 | `ee/tabby-webserver/src/service/background_job/` |
| Answer Engine (RAG) | `ee/tabby-webserver/src/service/answer.rs`、`retrieval.rs` |
| 索引同步 | `ee/tabby-webserver/src/service/snapshots/`、`crates/tabby-index/src/indexer.rs` |
| IDE 客户端 | `clients/tabby-agent/src/`（TypeScript） |

---

## 4. 源码查找手册

### 4.1 本库的引用记法（必须遵守）

统一写成 **`文件` · `符号` `+N`**，其中 `+N` 是「从该符号声明行的下一行起算的偏移行数」（`+0` = 声明行本身）。

| 形态 | 例子 | 说明 |
|---|---|---|
| 自由函数 / 结构体 | `crates/tabby/src/serve.rs` · `main` `+0` | 文件内唯一的符号，直接写名字 |
| impl 内方法（**必须**） | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0` | Rust 里 `backup_db` 不唯一，必须带所属 impl |
| 常量 / 静态 | `crates/tabby-index/src/code/languages.rs` · `Const:LANGUAGE_TAGS` | 用 `Const:` 前缀 |
| 枚举 | `crates/tabby/src/main.rs` · `enum Commands` `+0` | |

**为什么不用绝对行号**：行号随任何一次无关改动而失效；「符号 + 偏移」只需符号还在，就能定位。

### 4.2 自己动手定位一个符号

```bash
# 符号定义行 + 函数体结束行
python3 docs/sourceReader/.progress/anchor.py offset ee/tabby-db/src/lib.rs backup_db

# 列出文件内所有符号
python3 docs/sourceReader/.progress/anchor.py syms ee/tabby-db/src/lib.rs

# 把一篇文档里的裸行号批量转成「符号+偏移」
python3 docs/sourceReader/.progress/anchor.py convert docs/topics/topic-logging.md --apply

# 校验一篇/全部文档的锚点是否仍然有效
python3 docs/sourceReader/.progress/anchor.py verify docs/sourceReader/*.md docs/topics/*.md
```

> `anchor.py` 是 Rust/TS/Go 感知的；仓库自带的 `sr_tools.py` 只认 Go，会把所有 Rust 符号误判为 MISS —— **本项目请用 `anchor.py`**。

### 4.3 常见「查不到」的原因

| 现象 | 原因 | 处理 |
|---|---|---|
| `verify` 报 `NOFILE` | 文档写的是裸文件名（如 `server.ts`），而仓库里有多处同名 | 补全为仓库相对路径 |
| 报 `NOSYM` | 「符号」位写成了带修饰符的签名（如 `pub async fn main`） | 只写名字 `main` |
| 报 `OFFRANGE` | 偏移超出了该符号的函数体 | 换到真正包含该行的符号 |
| 明明存在却判失效 | 用了 `sr_tools.py` | 换 `anchor.py` |

---

## 5. 检索配方（照着敲就能找到东西）

```bash
# ① 找某个配置项在哪被读
grep -rn "TABBY_EMBEDDING_ENABLED" crates ee --include=*.rs

# ② 找某个 HTTP 路由怎么挂的
grep -rn "route(" crates/tabby/src/routes/ | head -40

# ③ 找某张表被哪些 DAO 用
grep -rn "FROM <table>\|INTO <table>" ee/tabby-db/src/

# ④ 找某个 GraphQL 字段的实现
grep -rn "async fn <field_name>" ee/tabby-schema/src/schema/

# ⑤ 找某个服务是怎么被取的
grep -rn "locator\.<service>()" ee/tabby-webserver/src/ | head

# ⑥ 找迁移编号与表结构
ls ee/tabby-db/migrations/*.up.sql | wc -l          # 49
grep -oE 'CREATE TABLE[^(]*' ee/tabby-db/schema/schema.sql | wc -l   # 28（含 2 张 sqlx 内部表）

# ⑦ 找本地模型进程被谁拉起
grep -rn "LlamaCppSupervisor::new\|create_completion_and_chat" crates ee

# ⑧ 找前端上下文采集
grep -rn "contextProviders" clients/tabby-agent/src/ | head
```

**反向核验一条文档断言**（本库要求所有数字都能这样复现）：

```bash
# 例：文档说「workspace 19 个 crate」
python3 - <<'EOF'
import re;s=open('Cargo.toml').read()
m=re.search(r'members\s*=\s*\[(.*?)\]',s,re.S)
print(len([x for x in m.group(1).split('\n') if x.strip().strip('",')]))
EOF
```

---

## 6.1 阅读路径

| 你是 | 建议顺序 |
|---|---|
| 刚接手，想先能跑起来 | 01 → 08 → 12 → 14 |
| 想搞懂一次补全请求怎么走完 | 02 §2.4 → 03 → topics/`topic-chat-lifecycle` → 05 §5.2 |
| 想改 EE 数据库 | topics/`topic-database-storage` → 04 → 09 |
| 想接入新模型 provider | 06 → topics/`topic-model-download` → topics/`topic-llama-server` |
| 排查线上问题 | 14 → topics/`topic-logging` → 08 |
| 想改索引/检索 | 10 → topics/`topic-database-storage` §索引 → 05 §5.9 |

---

## 7. 交叉引用

- 全库总目录：[00-文档总览.md](./00-文档总览.md)
- 纵深专题（7 篇）：[docs/topics/](../topics/README.md)
- 配置项逐个对照：[12-configuration-reference.md](./12-configuration-reference.md)
- 架构与调用图：[02-architecture.md](./02-architecture.md)
