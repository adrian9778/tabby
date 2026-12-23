# 专题：数据库相关的操作（这个项目里所有数据入库 / 落盘的情况）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-17；相对 `3424897` 无源码改动，仅推进基准）。所有路径相对仓库根目录。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：Tabby 全部**数据持久化面**——① EE SQLite 数据库（连接、迁移、备份、**27 个 DAO / 167 个 pub 函数 / 26 张业务表**、事务、缓存、**自动清理/保留**）；② 用户行为事件入库（OSS 文件 JSONL + EE SQLite 双写）；③ 代码/文档索引存储（tantivy，含 ingested 的 DB↔索引分工）；④ 进程内缓存；⑤ 其余落盘文件（配置、匿名 ID、仓库快照、模型清单）。**不覆盖**：模型文件本身的下载校验（见 `topic-model-download.md`）、日志记录通道（见 `topic-logging.md`）、tantivy 检索打分算法。
>
> **关于 Redis 的重点结论**：**这个项目没有 Redis，也没有任何 Redis 客户端依赖。** 全仓库（`*.rs` + 所有 `Cargo.toml`，关键词 `redis|memcached|fred|sled|rocksdb`，排除 node_modules）唯一命中是 `ee/tabby-webserver/src/service/preset_web_documents_data.rs` · `Const:PRESET_WEB_DOCUMENTS_DATA` `+29` 里的一条**网页爬虫种子配置** `"name":"Redis","crawlerStart":"https://redis.io/docs/"`——它只是让爬虫去抓 redis.io 的文档，跟 Redis 数据库毫无关系。Tabby 的"缓存/KV"角色全部由**进程内 `cached` crate** 和 **SQLite** 承担，详见 §0.2 与 §2.5。

---

## 0. 结论速览

### 0.1 这个项目现在会往哪里"存数据"

Tabby 的持久化不是一套数据库，而是**五个互不相同的存储面**，各自承担不同数据：

| # | 存储面 | 存什么 | 在哪（OSS / EE） | 介质 |
|---|---|---|---|---|
| ① | **SQLite 业务库** | 用户、邀请、刷新令牌、线程/消息、仓库、集成、访问策略、通知、任务、补全统计…共 49 次迁移建出的全部业务表 | **仅 EE**（`tabby-webserver`） | 单文件 `<TABBY_ROOT>/ee/db.sqlite`（WAL 模式） |
| ② | **事件存储** | 补全被查看/选中/放弃、对话完成等用户行为 | OSS 走文件；EE **文件 + SQLite 双写** | `events/YYYY-MM-DD.json`（JSONL）+ `user_events`/`user_completions` 表 |
| ③ | **代码/文档索引** | 代码片段、提交、PR、issue、网页、页面等可检索文档 | OSS + EE 共用 | tantivy 索引目录 `<TABBY_ROOT>/index/` |
| ④ | **进程内缓存** | 活跃用户数、管理员数、近一年补全日统计、限流器、OIDC 元数据、相关问题 | OSS + EE | 内存（`cached` crate），重启即失 |
| ⑤ | **其余落盘文件** | 配置、匿名统计 ID、git 仓库快照、模型清单 | OSS + EE | `config.toml` / `usage_anonymous_id` / `repositories/` / `models/*/models.json` |

**一句话**：想找"业务数据"去 ①（EE SQLite，唯一的真正关系库）；想找"用户行为流水"去 ②（文件好读、EE 还额外进库可查表）；想找"能被检索的代码/文档"去 ③（tantivy，不是 SQL 表）；"缓存"不是落盘的，是 ④（内存，重启清零）；⑤ 是散落的单文件持久化。

### 0.2 关键结论、适用范围与不做什么

| # | 结论 | 依据锚点 |
|---|---|---|
| 1 | **没有 Redis / memcached / 嵌入式 KV** | 全仓库 grep 无客户端依赖；唯一 `Redis` 字符串是爬虫种子 URL（`ee/tabby-webserver/src/service/preset_web_documents_data.rs` · `Const:PRESET_WEB_DOCUMENTS_DATA` `+29`） |
| 2 | **SQLite 仅在 EE 存在**，OSS 构建完全不建库 | 生产构造点唯一：`ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+4` DbConn::new(db_file())；`crates/tabby`（OSS 主程序）不依赖 `tabby-db` |
| 3 | **DB 文件路径随构建变**：prod `db.sqlite`，非 prod `dev-db.sqlite`，都在 `tabby_ee_root()` 下 | `ee/tabby-webserver/src/path.rs` · `db_file` `+0` |
| 4 | **打开数据库前会先做"迁移前自动备份"** | `DbConn::backup_db`（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0`）：校验到需要迁移才复制成 `db.backup-YYYYMMDD.sqlite` |
| 5 | **连接池：WAL + 最多 64 连接**，针对 `SQLITE_BUSY` 调优 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+8` journal_mode(Wal)、`:176-181` max 64 / min 2 / acquire 6s / idle 300s / lifetime 3600s |
| 6 | **迁移是编译期嵌入的 49 组 up/down**，开库即跑；建出 **26 张业务表** | `sqlx::migrate!("./migrations")`（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+1`）；`migrations/` 49 up + 49 down |
| 7 | **EE 下事件"双写"**：文件 JSONL 与 SQLite 同时落，任一失败不阻塞另一路 | `ComposedLogger::write`（`crates/tabby-common/src/api/event.rs` · `impl EventLogger` · `write` `+0`）顺序调两个 logger |
| 8 | **事件写库是异步后台单发**，无批量缓冲；且**无用户的补全统计会丢** | `DbEventLogger::write` 每条 `run_in_background`（`ee/tabby-webserver/src/service/event_logger.rs` · `run_in_background` `+0`）；`get_user_id` 为 None 时跳过 `create_user_event`（`:33-35`） |
| 9 | **事务只用在少数多步写入**（共 5 个 DAO 文件），无统一 `with_transaction` 封装 | `ee/tabby-db/src/users.rs` · `impl DbConn` · `create_user_impl` `+8` /99、`ee/tabby-db/src/oauth_credential.rs` · `impl DbConn` · `update_oauth_credential` `+9` /53、`ee/tabby-db/src/email_setting.rs` · `impl DbConn` · `update_email_setting` `+10` /63、`ee/tabby-db/src/server_setting.rs` · `impl DbConn` · `read_server_setting` `+1` /66、`ee/tabby-db/src/pages.rs` · `impl DbConn` · `move_page_section` `+1` /413 |
| 10 | **进程内缓存重启即失**，日统计缓存**无主动失效**（仅 1 小时 TTL） | `DbCache`（`ee/tabby-db/src/lib.rs` · `struct DbCache` `+0`）、`TimedSizedCache::with_size_and_lifespan(20,3600)`（`:151`） |
| 11 | **索引不是 SQL 表**，是 tantivy 段文件；GC 由 EE 后台任务按活跃 `source_id` 清理 | `IndexGarbageCollector`（`ee/tabby-webserver/src/service/background_job/index_garbage_collection.rs` · `impl IndexGarbageCollection` · `run` `+0`） |
| 12 | **数据库的"自动清理/保留"侧**：`@hourly` 后台任务定期删过期令牌、3 个月前任务/事件、7 天前临时线程 | `DbMaintenanceJob`（`ee/tabby-webserver/src/service/background_job/db.rs` · `impl DbMaintenanceJob` · `cron` `+0`）→ 6 个 `delete_*` DAO |
| 13 | **ingested 文档：DB 是真源、tantivy 只存可检索视图**——status/TTL/body 存 `ingested_documents` 表，索引 status 由后台任务回写 DB | `IngestionServiceImpl`（`ee/tabby-webserver/src/service/ingestion.rs` · `impl IngestionService` · `ingestion` `+0`）+ `SyncIngestionIndexJob`（`ee/tabby-webserver/src/service/background_job/index_ingestion.rs` · `impl SyncIngestionIndexJob` · `run` `+0`） |
| 14 | **git 仓库快照落盘 `repositories/`，但与 `repositories` 表无行级外键**——靠 `git_url` 间接对应 | `path.rs:repositories_dir:36`、`tabby-git/src/lib.rs:sync_refs:89`、`config.rs:resolve_dir_name:214` |
| 15 | **配置/模型清单是"直接覆盖写"非原子写**——中途断电可能留下半截文件 | `config.rs:save:92`、`registry.rs:save_model_info:165`（无 temp-file-then-rename） |

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

Tabby 是**常驻服务**（`tabby serve`），"数据库操作"不是用户手动触发的，而是**服务启动时自动建库/迁移/备份**、**运行中被 HTTP/GraphQL 请求驱动写入**。真实参与者与入口：

| 参与者 | 触发动作 | 涉及的存储面 | 前置条件 |
|---|---|---|---|
| 运维启动 `tabby serve`（EE 构建） | 服务初始化 | ①建库+迁移+备份，②注册两个事件 logger，③拉起后台任务 | `~/.tabby/`（或 `TABBY_ROOT`）可写；EE feature 已编译 |
| IDE 扩展 / Web UI 补全 | POST `/v1/events`（view/select/dismiss） | ②事件入库 | 服务已起；请求带可选 `x-tabby-user` 头 |
| 用户在 Web UI 用对话/Answer | GraphQL `/graphql` | ①业务表（线程、消息、附件、访问策略） | 已登录（EE）；embedding 可用（RAG） |
| 管理员在后台加仓库 / 配集成 | GraphQL mutation | ①`repositories`/`integrations` 等表 + ③索引 | 管理员权限 |
| 后台定时任务 | 索引 GC、清理过期数据 | ③索引 GC + ①任务表状态 | 服务持续运行 |
| 匿名遥测 | 启动/心跳 | ⑤`usage_anonymous_id` | 无（首次自动生成 ID 文件） |

> **OSS 与 EE 的分野**：OSS 构建（`cargo build`，无 `ee` feature）**只有 ②③④⑤**，完全没有 SQLite——业务数据（用户、线程、策略）在 OSS 里根本不存在。所有"入库到关系表"的能力都是 EE 专属。

### 1.2 生产主流程图（服务启动 → 建库 → 运行期写入）

```mermaid
flowchart TD
    A["运维执行 tabby serve（EE 构建）"] --> B["Webserver::new<br/>`ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+0`"]
    B --> C["DbConn::new(db_file())<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0`"]
    C --> D["建目录 + 开 WAL 连接池<br/>max 64 / min 2"]
    D --> E{"backup_db: 迁移校验<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0`"}
    E -->|"校验一致，无需迁移"| G["跳过备份"]
    E -->|"有待应用的迁移"| F["复制为 db.backup-YYYYMMDD.sqlite<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+24`"]
    F --> G
    G --> H["init_db: 跑 49 组迁移<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+1`"]
    H --> I["播种注册码 registration_token<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+4`"]
    I --> J["手工迁移 users.active 列<br/>`ee/tabby-db/src/lib.rs` · `impl DbConn` · `manual_users_active_migration` `+0`"]
    J --> K["finalize_stale_job_runs<br/>清理上次没跑完的任务"]
    K --> L["组装事件 logger<br/>文件logger + DBlogger 双写"]
    L --> M["服务就绪，监听端口"]
    M --> N["运行期：/v1/events、/graphql、后台任务<br/>持续写 ①②③⑤"]
```

**图的关键节点解释**：
- **D（WAL 池）**：WAL（写前日志）模式是为了减少 SQLite 的 `SQLITE_BUSY(code 5)` 锁冲突，让读写能并发；池上限 64 连接、6 秒拿不到连接就超时。
- **E→F（备份前置）**：这是一个"防迁移搞坏数据"的安全网——**只有校验到确实要跑迁移时才备份**，平时重启不产生备份文件。备份命名 prod 为 `db.backup-日期.sqlite`。
- **H/I/J（迁移与播种）**：迁移用编译期嵌进二进制的 SQL 脚本，保证版本与代码一致；注册码是每台服务器唯一的一行记录，`INSERT OR IGNORE` 保证重复启动不会覆盖。
- **L（双写 logger）**：EE 下同一个事件会先写文件、再写库（见 §2.5），所以事件既能在 `events/` 里当流水读，也能查 `user_events` 表做统计。

### 1.3 输入、处理环节、输出与接收方（以"一次事件上报"为例）

| 环节 | 输入 | 处理 | 输出 / 落点 | 接收方 |
|---|---|---|---|---|
| 客户端上报 | POST `/v1/events`，body 含 `type=view/select/dismiss`、`completion_id` 等；头 `x-tabby-user` | `log_event`（`crates/tabby/src/routes/events.rs` · `log_event` `+0`）解析成 `Event` | `LogEntry` | 事件 logger |
| logger 分发 | `LogEntry` | `ComposedLogger::write` 克隆后分别交给文件 logger 与 DB logger | 双路 | ②文件 + ②库 |
| OSS 文件路 | `LogEntry` | `EventService::write` 序列化 JSON → 无界 channel → 独立 tokio 任务按 5s 批量刷盘 | `events/YYYY-MM-DD.json`（一行一条） | 运维/分析（读 JSONL） |
| EE 库路 | `LogEntry` | `DbEventLogger::write` 按事件类型累加 `user_completions` 的 views/selects/dismisses，并 `create_user_event` 存原始 JSON | `user_completions` + `user_events` 表 | 后台统计/GraphQL 查询 |

### 1.4 业务分支、异常表现、重复操作与边界

| 场景 | 条件 | 结果 | 用户可见表现 |
|---|---|---|---|
| **首次启动（全新库）** | `db.sqlite` 不存在 | `create_if_missing(true)` 建库 → 跑全部 49 迁移 → 播种注册码 | 服务正常起；无备份文件产生 |
| **升级启动（需迁移）** | 校验发现有待应用迁移 | 先复制 `db.backup-日期.sqlite` → 再跑迁移 | 服务起；目录多一个备份文件 |
| **迁移已一致** | 校验通过 | 跳过备份，直接开服务 | 重启不产生备份 |
| **迁移脚本被改坏（checksum 不符）** | 库里记录的 checksum 与编译期不一致 | `sqlx-migrate-validate` 报 `VersionMismatch`，迁移失败 | **启动失败**（这是设计意图，防止带病迁移） |
| **有脏版本（上次迁移中断）** | `dirty_version()` 非空 | 报 `MigrateError::Dirty` | 启动失败，需人工介入 |
| **事件无用户身份** | `x-tabby-user` 缺失/无法解析为 rowid | `add_to_user_completion` 照写（补全统计），但 `create_user_event` **跳过** | 该事件进统计但不进事件明细表 |
| **JSON 序列化失败** | 事件无法转 JSON | `warn!` 日志 + 直接 return，该条丢弃 | 无界面报错，仅日志可见 |
| **连接池耗尽** | 6s 内拿不到连接 | `acquire_timeout` 超时，查询报错 | 请求 500/GraphQL 报错 |
| **重复启动/重复事件** | 幂等性 | 注册码 `INSERT OR IGNORE` 不覆盖；事件是 append-only 累加（`views=views+?`），**重复上报会重复累加**（无去重） | 统计数字可能偏高 |

### 1.5 一次真实操作示例（补全被"选中"事件入库）

**输入**（IDE 扩展发出）：
```
POST /v1/events
x-tabby-user: 42
{ "type": "select", "completion_id": "abc123", "choice_index": 0, "view_id": "v1", "elapsed": 1200 }
```

**逐步处理与落点**：
1. `log_event`（`crates/tabby/src/routes/events.rs` · `log_event` `+0`）识别 `type=select`，解析用户头 `42` → `User`，组装 `Event::Select{completion_id:"abc123",..}` 与 `LogEntry{user,ts,event}`。
2. `ComposedLogger::write`（`crates/tabby-common/src/api/event.rs` · `impl EventLogger` · `write` `+0`）先 `logger1.write(clone)`（OSS 文件路），再 `logger2.write(x)`（EE 库路）。
3. **文件路**：`EventService::write` 把整条 `LogEntry` 序列化成一行 JSON，投进 channel；后台任务在下一个 5s tick 时 flush 进 `~/.tabby/events/2026-12-11.json`（**当天文件名，跨天自动换文件**）。
4. **库路**：`DbEventLogger::write` 的 `Event::Select` 分支（`ee/tabby-webserver/src/service/event_logger.rs` · `impl DbEventLogger` · `write` `+27`）`run_in_background` 异步执行两条写：
   - `db.add_to_user_completion(ts, "abc123", 0, 1, 0)` → `user_completions` 表该补全行的 `selects` 列 +1；
   - `db.create_user_event(42, "select", ts, event_json)` → `user_events` 表插入一条原始事件记录。

**成功输出**：`user_completions` 里 `completion_id=abc123` 的行 `selects` 加 1；`user_events` 多一行 `kind='select'`；`$TABBY_ROOT/events/2026-12-11.json` 末尾多一行 JSON。

**失败表现对照**：
- 若 `x-tabby-user` 缺失 → 第 4 步只执行 `add_to_user_completion`（统计加 1），`create_user_event` 被跳过 → **`user_events` 表查不到这条，但补全统计已计入**。
- 若是 OSS 构建（无 EE）→ 第 4 步整段不存在，只有第 3 步文件写入 → **数据只落在 JSONL 文件里，无表可查**。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：crate、进程归属与核心源码

| 存储面 | 所属 crate | 核心源码文件 | 进程归属 |
|---|---|---|---|
| ① SQLite | `ee/tabby-db`（连接+DAO）、`ee/tabby-db-macros`（分页宏）、`crates/sqlx-migrate-validate`（迁移校验） | `ee/tabby-db/src/lib.rs` + 27 个 DAO 文件 | `tabby-webserver`（EE 进程内） |
| ② 事件 | OSS：`crates/tabby/src/services/event.rs`；EE：`ee/tabby-webserver/src/service/event_logger.rs`；契约：`crates/tabby-common/src/api/event.rs` | 见左 | OSS 文件路在 `tabby` 主程序；EE 库路在 `tabby-webserver` |
| ③ 索引 | `crates/tabby-index`、`crates/tabby-index-cli` | `src/indexer.rs`、`src/code/index.rs`、`src/structured_doc/*` | 主程序 + EE 后台任务 |
| ④ 缓存 | `ee/tabby-db`、`tabby-webserver` 各 service | `cache.rs`、`rate_limit.rs`、`oauth/oidc.rs` 等 | 各自进程内 |
| ⑤ 落盘文件 | `crates/tabby-common` | `crates/tabby-common/src/path.rs`、`crates/tabby-common/src/config.rs`、`crates/tabby-common/src/usage.rs`、`crates/tabby-common/src/registry.rs` | 主程序 |

### 2.2 技术前置条件

| 项 | 值 | 锚点 |
|---|---|---|
| DB 文件 | prod `tabby_ee_root()/db.sqlite`；非 prod `dev-db.sqlite` | `ee/tabby-webserver/src/path.rs` · `db_file` `+0` |
| 日志模式 | WAL（`SqliteJournalMode::Wal`） | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+8` |
| 连接池 | max 64 / min 2 / acquire 6s / idle 300s / max_lifetime 3600s | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+11` |
| 迁移来源 | 编译期嵌入 `ee/tabby-db/migrations/`（49 up + 49 down，命名 `NNNN_描述.(up\|down).sql`） | `sqlx::migrate!` `ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+1` |
| 时间戳约定 | 统一用字符串 `%F %X`（**项目 fork 了 sqlx，禁用 `chrono::DateTime<Utc>` 直接 bind**，因其格式与 SQLite `DATETIME("now")` 不兼容） | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `_datetime_utc_shouldnt_be_bindable` `+0`、`AsSqliteDateTimeString` `ee/tabby-db/src/lib.rs` · `trait AsSqliteDateTimeString` `+0` |
| 测试库 | `new_in_memory()`（内存、单连接、跑迁移）/ `new_blank()`（内存、不迁移），均 `#[cfg(test/testutils)]` | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new_in_memory` `+0` /135 |

### 2.3 真实调用链与关键源码锚点（连接生命周期）

> 调用链三段式：A 主流程图 → B 编号白话讲解（无路径/函数名/行号）→ C 单一锚点表（本节的唯一代码位置出口）。

**A 段 · 主流程图**（谁发起了什么 → 每步做什么 → 分支与结局）：

```mermaid
flowchart TD
    A["Webserver::new<br/>收到日志器与 embedding 服务"] --> B{"数据库能连接吗？"}
    B -->|"不能（expect 直接 panic）"| F1["启动失败：Must be able to initialize db"]
    B -->|"能"| C["DbConn::new<br/>开池（WAL / 64 连接 / 6s 获取超时）"]
    C --> D{"需迁移则先备份？"}
    D -->|"是（backup_db）"| E["复制旧库为 db.backup-日期.sqlite"]
    D -->|"否"| E
    E --> G["init_db<br/>应用迁移 + 播种 + 手工迁移"]
    G -->|"迁移失败"| F2["整个启动失败（迁移错误向上抛）"]
    G -->|"成功"| H["finalize_stale_job_runs<br/>把上次残留的运行中任务标记为失败"]
    H --> I["create_event_logger(db)<br/>构造 DbEventLogger（EE 入库）"]
    I --> J["ComposedLogger::new(logger1, logger2)<br/>文件链路 + 数据库链路双写"]
    J --> K["Webserver{ db, logger }<br/>返回 Arc<Self>"]
```

**B 段 · 逐步讲解**（图上每行一段；只说干什么 / 为什么这么设计 / 失败看到什么）：

1. **开库**：EE 构建拉起 Webserver 时，第一步就是打开数据库。路径来自 `db_file()`，连接失败（路径不可写、文件损坏打不开）会 `.expect` 直接 panic，启动立即失败——没有「先起来再重试」的兜底。
2. **开池参数**：连接池用 WAL 日志模式、最多 64 连接、最少 2 连接、获取连接超时 6 秒、空闲 300 秒、连接最长 3600 秒。这些是 SQLite 在 Tabby 里的实际运行参数，不是默认值。
3. **先备份再迁移**：如果旧库文件存在，会先复制成 `db.backup-<日期>.sqlite`（非生产为 `dev-db.backup-<日期>.sqlite`），然后才跑迁移。这样应用迁移失败时，旧库仍可回滚。
4. **应用迁移**：`init_db` 跑编译进二进制的全部迁移、播种默认数据与手工迁移；任何一步失败都向上抛，整个启动失败。
5. **清理残留任务**：上次进程异常退出会留下「运行中」的后台任务记录，启动时把它们统一标记为失败，避免它们永远卡在 running 状态。
6. **装配双写日志器**：EE 用 `ComposedLogger` 把「写文件的 OSS 日志器」与「写数据库的 DbEventLogger」组合起来，同一个事件同时走两条链路。任一条失败不阻塞另一条。
7. **返回**：`Webserver` 持有 `db`（连接池 + 缓存）与 `logger`，后面所有 service 通过 clone 分发。

**C 段 · 步骤 ↔ 源码锚点表**：

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 开库 | `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+5` | `DbConn::new(db_file().as_path()).await.expect("Must be able to initialize db")` |
| ② 开池 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0` | 构造 `SqlitePoolOptions`（WAL / max 64 / min 2 / acquire 6s / idle 300s / lifetime 3600s），`connect_with` 后进入备份/迁移 |
| ③ 备份 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0` | 复制旧库为 `<前缀>db.backup-<日期>.sqlite`；文件名非 `.sqlite` 时报错 |
| ④ 迁移 | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+0` | `sqlx::migrate!` 应用未应用迁移 + 播种 + 手工迁移；脏版本/checksum 不符 → `MigrateError` |
| ⑤ 清理残留 | `ee/tabby-db/src/job_runs.rs` · `impl DbConn` · `finalize_stale_job_runs` `+0` | 把上次残留的运行中 job 标记为失败；调用处 `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+8` |
| ⑥ 双写日志器 | `ee/tabby-webserver/src/service/event_logger.rs` · `create_event_logger` `+0` → `crates/tabby-common/src/api/event.rs` · `impl ComposedLogger` · `new` `+0` | 构造 `DbEventLogger(db)` 后与文件 logger 组合成 `ComposedLogger`；装配在 `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+10` |
| ⑦ 返回 | `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+12` | `Arc::new(Webserver { db, logger, ... })` |

### 2.4 迁移校验机制（`sqlx-migrate-validate`）

这是 Tabby fork 出来的小 crate，用于在**应用迁移前**保证库与代码一致。`Validator::validate`（`crates/sqlx-migrate-validate/src/validate.rs` · `impl Validator` · `validate` `+0`）四步：
1. **加锁**（`:151`）避免并发迁移；
2. **查脏版本**（`:155`）：上次迁移中断留下的 dirty 记录 → 报 `Dirty`，拒绝继续；
3. **校验已应用迁移**（`:224`）：库里的版本若在源码里已不存在 → `VersionMissing`（除非 `ignore_missing`）；
4. **逐个比对**（`:169` 起）：已应用但 **checksum 不符** → `VersionMismatch`；未应用 → `VersionNotApplied`（这些才会被 `run` 执行）。

**为什么这么设计**：Tabby 把迁移 SQL 编译进二进制，校验保证"运行的那个二进制"和"库里已应用的历史"是同一套演进线，防止用旧二进制动新库（或反之）造成不可逆损坏。**失效条件**：如果手工改了已应用过的迁移文件内容，checksum 变了，服务会拒绝启动——这是保护，不是 bug。

### 2.5 函数级：DAO 数据访问模式（27 个文件的统一范式）

所有 DAO 都**不是独立 struct**，而是 `impl DbConn` 的扩展块（跨文件靠 `super::DbConn` 复用同一个连接池）。代表性范式：

**(a) 分页宏 `query_paged_as!`**（`ee/tabby-db-macros/src/lib.rs` · `query_paged_as` `+0`，全仓库唯一 proc_macro）
- 输入：`(目标Type, 表名, [列…], limit, skip_id, backwards[, condition])`；列支持 `!` 非空标注与 `as "别名!:"` 重命名（`ee/tabby-db-macros/src/lib.rs` · `impl Parse for PaginationQueryInput` · `parse` `+0`）。
- 展开为 `sqlx::query_as(make_pagination_query_with_condition(…))`（`:115-118`）；SQL 由 `make_pagination_query_with_condition`（`ee/tabby-db/src/lib.rs` · `make_pagination_query_with_condition` `+0`）生成：内层 `SELECT * FROM 表 [WHERE condition]`，外层按 `id` 游标分页——正向 `id > skip_id ORDER BY id ASC`，反向 `id < skip_id ORDER BY id DESC`，再 `LIMIT`。

**(b) CRUD 代表**：

| DAO | Create | Read | Update | Delete/软删 | Upsert |
|---|---|---|---|---|---|
| `users.rs` | `create_user_impl+0`（**用事务**：`:87 begin`→删邀请→INSERT→`:99 commit`→失效缓存） | `get_user`(:109)、`get_user_by_email`(:115) | `update_user_active`(:197，带 `AND active=?` 幂等校验) | — | — |
| `job_runs.rs` | `create_job_run`(:45 INSERT) | `get_next_job_to_execute`(:54) | `update_job_stdout`(:64, `stdout=stdout\|\|?` 追加)、`update_job_status`(:73) | `delete_pending_job_run`(:110，**软删**置 `exit_code=-1`) | — |
| `web_documents.rs` | `create_web_document`(:82) | `list_preset_web_documents`(:20，condition `is_preset=true`) | `deactivate_preset_web_document`(:100，影响 0 行报错) | `delete_web_document`(:110) | — |
| `access_policy.rs` | — | `allow_read_source`(:7，先判 public 再三表 JOIN) | — | `delete_source_id_read_access_policy`(:57，0 行报错) | `upsert_source_id_read_access_policy`(:37，`ON CONFLICT(source_id,user_group_id) DO UPDATE SET updated_at`) |
| `user_completions.rs` | `create_user_completion`(:34) | — | `add_to_user_completion`(:58，`views=views+?` **累加**) | — | — |

**(c) 事务使用**：全仓库仅 5 个 DAO 用 `self.pool.begin()` + `tx.commit()`（无 `with_transaction` 封装）：`ee/tabby-db/src/users.rs` · `impl DbConn` · `create_user_impl` `+8` /99、`ee/tabby-db/src/oauth_credential.rs` · `impl DbConn` · `update_oauth_credential` `+9` /53、`ee/tabby-db/src/email_setting.rs` · `impl DbConn` · `update_email_setting` `+10` /63、`ee/tabby-db/src/server_setting.rs` · `impl DbConn` · `read_server_setting` `+1` /66、`ee/tabby-db/src/pages.rs` · `impl DbConn` · `move_page_section` `+1` /413。**未用事务的多步写入**（如 `DbEventLogger` 的"累加统计 + 插事件"两条写）是**非原子的**——两条都在后台任务里独立执行，第一条成功第二条失败会出现"统计加了但明细没记"的中间态（见 §1.5 失败对照）。

**(d) 进程内缓存 `DbCache`**（`ee/tabby-db/src/lib.rs` · `struct DbCache` `+0`）：
- `active_user_count` / `active_admin_count`：自定义 `Cache<T>`（`ee/tabby-db/src/cache.rs` · `struct Cache` `+0`，内部 `RwLock<Option<T>>`），仅 `users.rs` 的 `count_active_users`(:260)/`count_active_admin_users`(:272) 使用；失效点：`create_user_impl` 后(:101/:103)、`update_user_active`(:211-212)、`update_user_role`(:230)。
- `daily_stats_in_past_year`：`Arc<Mutex<TimedSizedCache<Option<i64>, Vec<…>>>>`，`with_size_and_lifespan(20, 3600)`（容量 20 项、TTL 1 小时），经 `cached::CachedAsync` 的 `try_get_or_set_with`（`ee/tabby-db/src/user_completions.rs` · `impl DbConn` · `compute_daily_stats_in_past_year` `+12`）。**无主动失效**，改了历史补全数据最长 1 小时才反映。

**(e) DbConn 的消费路径**：唯一生产构造在 `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+4`；`ServerContext.db_conn`（`ee/tabby-webserver/src/service/mod.rs` · `struct ServerContext` `+1`）clone 分发给 auth/notification/job/web_documents/thread/ingestion/user_event/user_group/access_policy 等各 service（`ee/tabby-webserver/src/service/background_job/mod.rs` · `background_job_notification_name` `+8`）。GraphQL 层 `ee/tabby-schema` **基本不直连 DAO**，只经 service trait；例外是 `ee/tabby-schema/src/schema/access_policy.rs` 的 `AccessPolicy{db:DbConn}`，其 `check_read_source` 委托 `db.allow_read_source`（`ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `check_read_source` `+7`）。

### 2.6 索引存储（tantivy，非 SQL 表）

- **目录**：`path::index_dir()`（`crates/tabby-common/src/path.rs` · `index_dir` `+0`）→ `<TABBY_ROOT>/index/`，所有 corpus（`code`/`structured_doc`）共用，字段 `source_id`、`attributes`（`crates/tabby-common/src/index/mod.rs` · `Const:FIELD_SOURCE_ID` `+0`）。
- **写入**：`open_or_create_index`（`crates/tabby-index/src/indexer.rs` · `impl Indexer` · `new` `+2` /414，writer 缓冲 150MB）；代码索引 `index_repository`（`crates/tabby-index/src/code/index.rs` · `index_repository` `+0`）→ 逐文档 `index.delete(&id)` 后 `add` 再 `commit`（`crates/tabby-index/src/code/index.rs` · `add_changed_documents` `+46` /167）；文档 ID 由 `SourceCode::to_index_id(source_id, key)`（`crates/tabby-index/src/code/index.rs` · `add_changed_documents` `+18`）生成。
- **GC**：`IndexGarbageCollector`（`crates/tabby-index/src/indexer.rs` · `struct IndexGarbageCollector` `+0`）按活跃 `source_id` 删除失效文档；EE 后台任务 `ee/tabby-webserver/src/service/background_job/index_garbage_collection.rs` · `impl IndexGarbageCollection` · `run` `+0` run 调度。

### 2.7 开发实现图（写入路径全景）

```mermaid
flowchart LR
    subgraph REQ["请求驱动"]
        EV["POST /v1/events<br/>`crates/tabby/src/routes/events.rs` · `log_event` `+0`"]
        GQL["GraphQL /graphql<br/>ee/tabby-schema"]
    end
    subgraph LOGGER["事件双写 ComposedLogger<br/>`crates/tabby-common/src/api/event.rs` · `impl EventLogger` · `write` `+0`"]
        L1["EventService.write<br/>`crates/tabby/src/services/event.rs` · `impl EventService` · `write` `+0`"]
        L2["DbEventLogger.write<br/>`ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger for DbEventLogger` · `write` `+0`"]
    end
    subgraph FILES["文件落盘"]
        J["events/YYYY-MM-DD.json<br/>5s批量 flush"]
    end
    subgraph DB["SQLite（ee/tabby-db）"]
        UC["user_completions<br/>add_to_user_completion+58"]
        UE["user_events<br/>create_user_event+20"]
        OTHER["users/threads/repositories/<br/>job_runs/access_policy… 27 DAO"]
    end
    subgraph IDX["tantivy index/"]
        TI["Indexer.add/commit<br/>`crates/tabby-index/src/indexer.rs` · `struct Indexer` `+0`"]
    end
    EV --> LOGGER
    L1 --> J
    L2 --> UC
    L2 --> UE
    GQL --> OTHER
    GQL --> TI
```

### 2.8 配置与开关总表

| 开关/路径 | 默认值 | 生效位置 | 改了会怎样 |
|---|---|---|---|
| `TABBY_ROOT` | `~/.tabby` | `crates/tabby-common/src/path.rs` · `TABBY_ROOT` `+3` | 决定所有落盘根目录（库/事件/索引/模型/仓库） |
| `TABBY_MODEL_CACHE_ROOT` | 未设则 `TABBY_ROOT/models` | `crates/tabby-common/src/path.rs` · `TABBY_MODEL_CACHE_ROOT` `+1`；同文件 · `models_dir` `+0` | 仅迁移模型缓存位置 |
| 是否 EE 构建（`--features ee`） | OSS 默认关 | `crates/tabby/src/serve.rs` · `main` `+20` #[cfg(feature="ee")] | 决定有无 SQLite、有无双写事件 |
| `--no-webserver` | 关 | `crates/tabby/src/serve.rs` · `main` `+21` | 跳过 `Webserver::new` → 完全不建库 |
| 事件刷盘间隔 | 5s | `crates/tabby/src/services/event.rs` · `WRITER` `+5`（`Duration::from_secs(5)`）；同文件 · `EventWriter` · `flush` `+0` | 调小更实时、IO 更频繁 |
| 连接池 acquire_timeout | 6s | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+14` | 高并发下改大可减少超时但增加等待 |

### 2.9 隐式知识显式化（一改就踩坑的点）

| 类别 | 具体项 | 锚点 | 后果 |
|---|---|---|---|
| **硬编码** | 事件刷盘 5s、连接池 64/2/6s/300s/3600s、日统计缓存容量 20/TTL 3600s | `crates/tabby-common/src/api/event.rs` · `struct Choice` `+1`、`ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+11`、`ee/tabby-db/src/lib.rs` · `impl DbConn` · `new_blank` `+16` | 全是写死的常量，未外置成配置；要调需改代码重编译 |
| **硬编码** | 时间戳格式 `%F %X` 字符串，且 fork 的 sqlx **禁止 bind `DateTime<Utc>`** | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `_datetime_utc_shouldnt_be_bindable` `+0`、`ee/tabby-db/src/lib.rs` · `trait AsSqliteDateTimeString` `+0` | 直接 `bind(Utc::now())` 会编译失败（有 `compile_fail` 测试锁死）；必须先 `.as_sqlite_datetime()` 转字符串 |
| **未处理失败** | `DbEventLogger` 的 JSON 序列化失败只 `warn!` 后 return | `ee/tabby-webserver/src/service/event_logger.rs` · `impl DbEventLogger` · `write` `+3` | 事件静默丢弃，无重试无死信 |
| **未处理失败** | OSS 文件路的 channel `send` 失败只 `error!` | `crates/tabby-common/src/api/event.rs` · `timestamp` `+0` | 后台写任务若已崩，事件静默丢 |
| **非原子多步写** | 事件库路"累加统计 + 插明细"两条独立后台写 | `ee/tabby-webserver/src/service/event_logger.rs` · `impl DbEventLogger` · `write` `+9` | 第一条成功第二条失败 → 统计与明细不一致（无事务） |
| **隐含前提** | OSS 构建没有任何 SQLite；找"业务表"必须先确认是 EE 构建 | `crates/tabby/src/serve.rs` · `main` `+20` | 在 OSS 上找 `users` 表会一无所获 |
| **幂等缺口** | 事件是 append/累加，无去重键 | `ee/tabby-db/src/user_completions.rs` · `impl DbConn` · `add_to_user_completion` `+0` | 客户端重试/重复上报会重复累加统计 |
| **无主动失效** | `daily_stats_in_past_year` 只靠 TTL | `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new_blank` `+16` | 改历史数据最长 1h 才反映 |

### 2.10 数据库的"另一侧"：后台定时任务的自动写入与清理

前几节讲的都是"请求驱动写入"。EE 还有一条**时间驱动**的写入/删除链路——这是数据库操作最容易被忽略的一半：**谁定期删过期数据？谁把 pending 的索引任务跑完？**

#### 2.10.1 调度机制（不是 `tokio-cron-scheduler`，是自己写的 `CronStream`）

调度器在 `ee/tabby-webserver/src/service/background_job/mod.rs::start`（`+217`），由 `ServerContext::new`（`ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `new` `+47`）拉起。用 `cron::Schedule` 建**三条流**（`helper/cron.rs::into_stream:28`，UTC 时区）：`@hourly`、`@daily`、`*/10 * * * * *`（每 10 秒）。`tokio::select!` 循环的关键设计：**到点只把"要跑的命令"序列化写进 `job_runs` 表**（经 `job_service.trigger`），另一个分支 `db.get_next_job_to_execute()` 取 pending 行来执行——**调度与执行解耦，靠 `job_runs` 表当队列**（这正是任务断电可恢复的原因）。10 秒流只触发 `SyncIngestionIndexJob::cron`，且**仅当有 pending 才触发**。

#### 2.10.2 作业清单与触点

| 作业文件 | 作业 | 触及的表 / 索引 |
|---|---|---|
| `hourly.rs` `HourlyJob` | 小时聚合：依次跑 DbMaintenance、SchedulerGit、SyncIntegration、GithubGitlab、IndexGarbageCollection、SyncPageIndex | 见各子作业 |
| `daily.rs` `DailyJob` | 仅 `LicenseCheckJob` | license / notification |
| `db.rs` `DbMaintenanceJob` | **清理/保留**（见下） | refresh_tokens、password_reset、threads、source_id_read_access_policies、job_runs、user_events |
| `index_garbage_collection.rs` `IndexGarbageCollection` | 三段 GC：tantivy 过期 segment、删多余 clone 目录、`StructuredDocGarbageCollector` | tantivy index + `repositories/` 目录 + ingested 索引 |
| `index_ingestion.rs` `SyncIngestionIndexJob` | DB pending 行 → tantivy | `ingested_documents` + structured_doc 索引 |
| `index_pages.rs` / `index_commits.rs` / `git.rs` / `third_party_integration.rs` / `web_crawler.rs` / `license_check.rs` | 页面、commit、git clone+索引、第三方 repo/issue/pull、网页爬取、license 校验 | 对应 tantivy corpus + `repositories`/`provided_repositories` |

#### 2.10.3 `DbMaintenanceJob`：删数据的六个入口（保留策略）

`db.rs::cron`（`+18`）调 `data_retention`（`+77`），逐个删：

| 删什么 | 表 | DAO 函数锚点 | 保留窗口 |
|---|---|---|---|
| 过期刷新令牌（`expires_at < now` 硬删） | `refresh_tokens` | `refresh_tokens.rs:delete_expired_token:63` | `expires_at` 已过（令牌本身 7 天，`ee/tabby-db/src/refresh_tokens.rs` · `create_refresh_token` `+0` 设 `expires_at=now+7d`） |
| 过期密码重置码 | `password_reset` | `password_reset.rs:delete_expired_password_resets:92` | 1 小时前 |
| 过期临时线程（`is_ephemeral` 且 7 天前） | `threads`（级联删 `thread_messages`） | `threads.rs:delete_expired_ephemeral_threads:393` | 7 天前 |
| 无主访问策略 | `source_id_read_access_policies` | `access_policy.rs:delete_unused_source_id_read_access_policy:81` | `source_id` 不在活跃集合 |
| 3 个月前的任务（`updated_at<? AND exit_code IS NOT NULL`） | `job_runs` | `job_runs.rs:delete_job_run_before_three_months:119` | 3 个月 |
| 3 个月前的事件 | `user_events` | `user_events.rs:delete_user_events_before_three_months:77` | 3 个月 |

> **注意**：这些都是**硬删**（`DELETE FROM`），不是软删。唯一例外是 `job_runs` 的"软删"仅指把某条 pending 任务标失败（`delete_pending_job_run:110` 置 `exit_code=-1`），不是删行。

#### 2.10.4 `job_runs`：任务表的生命周期

| 阶段 | 函数 | 锚点 | 做什么 |
|---|---|---|---|
| 建 | `create_job_run` | `ee/tabby-db/src/job_runs.rs` · `impl DbConn` · `create_job_run` `+0` | INSERT 后即 pending（`exit_code`/`started_at` 均 NULL） |
| 起 | `update_job_started` | `:82` | 置 `started_at` |
| 收 | `update_job_status` | `:73` | 置 `end_ts` + `exit_code` |
| 收尾 | `logger.finalize()` | `helper/logger.rs` | 写完 stdout 追加 |
| 判定 | `is_running`/`is_pending` | `:27`/`:31` | 按列判态 |
| **启动清理** | `finalize_stale_job_runs` | `:209` | **服务启动时**把所有 `exit_code IS NULL` 残留行一次性置 `exit_code=-1`（`ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+7` 与 `ee/tabby-webserver/src/service/job.rs` · `test_clear` `+19` 调用） |

### 2.11 ingested 文档：DB 是真源、tantivy 是可检索视图（最重要的一个"双存储"分工）

`ingestion` 是**外部文档摄取**（用户通过 API 推入文档让 Tabby 可检索）。这里**DB 与索引各存一半**，不是简单镜像：

| 存储侧 | 存什么 | 锚点 |
|---|---|---|
| **SQLite `ingested_documents` 表**（真源） | source（加 `ingested:` 前缀）、url-encode 的 id、body、status（Pending/Indexed/Failed）、TTL `expired_at`（**默认 90 天**）、error | `IngestionServiceImpl::ingestion`（`ee/tabby-webserver/src/service/ingestion.rs` · `impl IngestionService` · `ingestion` `+0`） |
| **tantivy `structured_doc` corpus**（视图） | TITLE、可选 LINK、分块后的 `CHUNK_BODY`（`TextSplitter 2048`） | `crates/tabby-index/src/structured_doc/types/ingested.rs` |

**写路径**（两段，靠 DB status 串起来）：
1. **入段**：`ingestion()` 只写 `ingested_documents` 表，`status=Pending`，**不直接写索引**（`ee/tabby-db/src/ingestion.rs` · `impl DbConn` · `list_ingested_documents` `+9`）。
2. **索引段**：`SyncIngestionIndexJob::run`（`ee/tabby-webserver/src/service/background_job/index_ingestion.rs` · `impl SyncIngestionIndexJob` · `run` `+0`，10 秒检查 + 小时兜底）`fetch_all_ingested_documents`（`:82`，按 pending 分页）→ `StructuredDocIndexer::sync` → 每 100 条 `commit()` → `mark_all_indexed` **回写 DB status**。

**DAO 侧**（`ee/tabby-db/src/ingestion.rs`）：`upsert_ingested_document` `+0`（`ON CONFLICT(source,doc_id)`，**恒置 Pending**）、`mark_ingested_document_indexed` `+0`、`list_ingested_document_statuses` `+0`（SUM 聚合 pending/failed/total）、`count_pending_ingested_documents` `+0`、`list_ingested_document_sources` `+0`（DISTINCT source 分页）、`delete_ingested_document` `+0`/`delete_ingested_document_by_source` `+0`。

> **失效/清理**：过期清理见 GC 里 `should_keep_ingested`（以 `ingestion.get` 是否 Ok 为准），**未见独立按 `expired_at` 的 DELETE 作业** [源码未确认]。

### 2.12 git 仓库快照：磁盘目录与 `repositories` 表的关系（无行级外键）

| 侧 | 位置 | 关键函数 | 内容 |
|---|---|---|---|
| **磁盘** | `<TABBY_ROOT>/repositories/` | `path.rs:repositories_dir:36`；clone/pull：`tabby-git/src/lib.rs:sync_refs:89`（不存在则 `git clone`，已存在按 ref `git pull` 或 `git fetch +ref:ref`，失败 `remove_dir_all`） | 非 bare 的 git 工作树，供代码索引逐文件读 |
| **SQLite `repositories` 表** | `repositories` | `ee/tabby-db/src/repositories.rs`：`create_repository` `+0`（refs 存 JSON 字符串）、`update_repository` `+0`、`delete_repository` `+0`、`get_repository` `+0`、`list_repositories_with_filter` `+0` | 元数据 id/name/git_url/refs |

**关键**：两者**没有行级外键**，目录名由 `RepositoryConfig::resolve_dir_name(git_url)`（`crates/tabby-common/src/config.rs` · `impl RepositoryConfig` · `resolve_dir` `+10`）从 URL 派生——**靠 `git_url` 间接对应**。上层 `crates/tabby-index/src/code/repository.rs`：`sync_repository` `+0`、`resolve_commits` `+0`（git2 读 ref→sha）、`checkout` `+0`、`garbage_collection` `+0`（**删 `repositories/` 下所有非配置内目录/文件**）。

### 2.13 落盘文件的写入安全性：**非原子写**（中途断电会留半截文件）

全仓库**未发现 temp-file-then-rename 原子写模式**：

| 文件 | 写法 | 锚点 | 风险 |
|---|---|---|---|
| `config.toml` | `serdeconv::to_toml_file` 直接覆盖写（testutils-only） | `config.rs:save:92` | 写一半崩溃 → 文件损坏 |
| `models.json` / `tabby.json` | 直接 `to_json_file` 覆盖 | `crates/tabby-common/src/registry.rs` · `save_model_info`（`+165`）/ `+69` | 同上 |

仅有的 rename：`crates/tabby-common/src/registry.rs` · `impl ModelRegistry` · `migrate_model_path` `+9`（legacy 模型文件迁移）、`crates/tabby-download/src/lib.rs` · `download_file` `+22`（`.tmp`→正式名，**仅下载场景**）。锁均为**内存锁**（`path.rs` TABBY_ROOT Mutex、oidc/rate_limit Mutex），**无磁盘 `.lock` 文件**。

> 与 SQLite 的对比：**库文件有 WAL + 迁移前备份**保护，**散落的 JSON/TOML 文件没有任何原子写保护**——这是"哪些数据安全、哪些危险"的分水岭。

### 2.14 `attachment` JSON 列：一个"列内嵌套结构"的入库模式

`thread_messages` 和 `page_sections` 各有一个 `attachment` JSON(BLOB) 列，Rust 形状定义在 `ee/tabby-db/src/attachment.rs`（**0 个 DAO 函数，纯 serde 类型**）：

- `Attachment+4`：`code`/`client_code`/`doc`/`code_file_list` 四个可选字段。
- `ee/tabby-db/src/attachment.rs` · `AttachmentDoc` `+0`：`#[serde(untagged)]` 枚举，六形态（Web/Issue/Pull/Commit/Page/Ingested），**靠字段名区分**。

**写入模式**：统一走 **`JSON_SET` 增量更新而非整列覆盖**——如 `ee/tabby-db/src/threads.rs` · `update_thread_message_code_attachments` `+0`、`ee/tabby-db/src/pages.rs` · `update_page_section_code_attachments` `+0`（`JSON_SET(attachment,'$.code',?)`）。使用方：`ee/tabby-db/src/threads.rs` · `impl ThreadDAO` · `ee/tabby-db/src/threads.rs` · `update_thread_message_code_attachments` `+0`、`ee/tabby-db/src/pages.rs` · `struct PageDAO` `+0`。

> **澄清两个"看起来像 DAO 但不是"的文件**：
> - `conversions.rs`：**空文件（仅 1 空行）且未在 `lib.rs` 声明为模块**（无 `mod conversions`）——死文件/占位，无任何引用方。
> - `cache.rs`：不是表，是 `Cache<T>` 泛型内存缓存构件（`ee/tabby-db/src/cache.rs` · `Cache.new` `+0` / `Cache.invalidate` `+0` / `Cache.get_or_refresh` `+0`，双检查），仅被 `users.rs` 与 `user_completions.rs` 使用（见 §2.5d）。

### 2.15 全 26 张业务表 ↔ DAO 模块对照（一表看全）

| 表 | DAO 文件 | 角色一句话 |
|---|---|---|
| `users` | `users.rs` | 用户主表；活跃数走缓存 |
| `invitations` | `invitations.rs` | 邮箱邀请码（create 先查邮箱未注册） |
| `refresh_tokens` | `refresh_tokens.rs` | 登录刷新令牌（7 天，无单条 revoke） |
| `password_reset` | `password_reset.rs` | 密码重置码（一用户一码，ON CONFLICT 覆盖，15 分钟有效） |
| `job_runs` | `job_runs.rs` | 后台任务队列+历史（3 个月保留） |
| `oauth_credential` | `oauth_credential.rs` | OAuth provider 配置（**事务**保密码缺省复用旧值） |
| `ldap_credential` | `ldap_credential.rs` | LDAP 配置（单行 id=1） |
| `email_setting` | `email_setting.rs` | 邮件配置（单行 id=1，**事务**保密码复用） |
| `server_setting` | `server_setting.rs` | 服务器级设置（单行 id=1，缺行事务内兜底插入） |
| `repositories` | `repositories.rs` | Git 仓库元数据（与磁盘目录无外键，见 §2.12） |
| `provided_repositories` | `provided_repositories.rs` | 第三方仓库（乐观更新 active，0 行报错） |
| `integrations` | `integrations.rs` | 第三方集成（密钥不变复用旧值） |
| `web_documents` | `web_documents.rs` | 网页文档/预设爬虫种子 |
| `threads` / `thread_messages` | `threads.rs` | 对话线程+消息（级联删，attachment JSON） |
| `pages` / `page_sections` | `pages.rs` | 页面+分段（**事务**保 position 交换不违反 UNIQUE） |
| `user_events` | `user_events.rs` | 事件明细流水（3 个月保留） |
| `user_completions` | `user_completions.rs` | 补全统计累加（views/selects 无去重） |
| `user_groups` / `user_group_memberships` | `user_groups.rs` | 用户组+成员（upsert 成员） |
| `source_id_read_access_policies` | `access_policy.rs` | 代码源读权限（清理无主策略） |
| `notifications` / `read_notifications` | `notifications.rs` | 通知+已读（双 FK 级联） |
| `ingested_documents` | `ingestion.rs` | 外部摄取文档（DB 真源，见 §2.11） |
| `registration_token` | `lib.rs`（非独立 DAO） | 注册码（单行，INSERT OR IGNORE） |

> **未列的两张系统表**：`_sqlx_migrations`（迁移历史）、`sqlite_sequence`（AUTOINCREMENT 计数），由 sqlx/SQLite 自管，业务代码不直接读写。

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 验证方式 | 状态 |
|---|---|---|
| 无 Redis / 无 KV 客户端依赖 | 主代理 + 子代理两轮独立 grep（`*.rs`+`Cargo.toml`，关键词 `redis\|memcached\|fred\|sled\|rocksdb`），仅命中爬虫种子 URL | **已回核代码** |
| 连接池/WAL/备份/迁移参数 | 直接读 `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0` | **已回核代码** |
| 迁移数 49 up + 49 down；建出 26 张业务表 | `ls migrations/*.up.sql \| wc -l`；`grep -oE "CREATE TABLE …" schema/schema.sql` | **已回核** |
| 事件 EE 双写（文件+库） | 读 `ComposedLogger::write`（`crates/tabby-common/src/api/event.rs` · `impl EventLogger` · `write` `+0`）+ `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `new` `+10` + `crates/tabby/src/serve.rs` · `main` `+24` | **已回核代码** |
| 全 27 DAO 函数级 / 事务仅 5 文件 | 子代理逐文件读 + 全仓库 grep `begin/commit`；`conversions.rs` 空且未声明为模块 | **已回核代码** |
| 后台任务/保留清理链路 | 读 `background_job/mod.rs::start:217`、`ee/tabby-webserver/src/service/background_job/hourly.rs` · `impl HourlyJob` · `run` `+7`、`db.rs::cron:18`/`data_retention:77`、6 个 `delete_*` DAO | **已回核代码** |
| ingested 的 DB↔tantivy 分工 | 读 `ee/tabby-webserver/src/service/ingestion.rs` · `impl IngestionService` · `ingestion` `+0`、`ee/tabby-webserver/src/service/background_job/index_ingestion.rs` · `impl SyncIngestionIndexJob` · `run` `+0`、`structured_doc/*` | **已回核代码** |
| 仓库快照与 `repositories` 表无行级外键 | 读 `crates/tabby-common/src/path.rs` · `repositories_dir` `+0`、`tabby-git/src/lib.rs:sync_refs:89`、`config.rs:resolve_dir_name:214` | **已回核代码** |
| 配置/模型清单非原子写 | 读 `config.rs:save:92`、`registry.rs:save_model_info:165`；grep 无 temp-file-then-rename | **已回核代码** |
| 生产实际库文件/表行数/事件量 | 未连生产实例查询 | **[待运行验证]** |

### 3.2 已知缺口和待验证事项

- **ingested `expired_at` 过期清理**：GC 里 `should_keep_ingested` 以 `ingestion.get` 是否 Ok 为准，**未见独立按 `expired_at` 的 DELETE 作业**——90 天 TTL 是否真被自动清理 **[源码未确认]**。
- **`user_group_memberships` 删组时的级联**：`user_groups.rs:delete_user_group:96` 是否级联删成员（migration 0038 两种 membership 表均 CASCADE `user_group_id`，但未逐行确认应用层行为）**[源码未确认]**。
- **tantivy 索引目录级文件布局**（段文件内部结构）未逐文件展开 **[源码未确认]**。
- **生产实测**：所有"表里有多少行、事件量多大、备份文件实际叫什么"均未在生产/开发实例上只读核验 **[待运行验证]**。

### 3.3 修改联动清单、源码索引与关联文档

**改这块前必查**：
- 改**连接池/WAL 参数** → 只动 `ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0`，注意测试库 `new_in_memory`/`new_blank` 是独立的单连接配置，别误改。
- 改**迁移** → 必须新增 `migrations/NNNN_*.up.sql` + `.down.sql` 成对，且**不能修改已应用过的迁移文件**（checksum 会变导致启动失败）；改完用 `sqlx-migrate-validate` 校验。
- 改**事件写入** → 先确认 OSS（`crates/tabby/src/services/event.rs`）与 EE（`ee/tabby-webserver/src/service/event_logger.rs`）两侧，`ComposedLogger` 是双写汇合点；改字段要同步 `crates/tabby-common/src/api/event.rs` 的 `Event`/`LogEntry`。
- 改**时间戳** → 记住 fork 的 sqlx 禁止直接 bind `DateTime<Utc>`，统一走 `as_sqlite_datetime()`。
- 改**索引** → 同步 `crates/tabby-index` 的写入与 GC 两侧，别只改 add 不改 GC（会留垃圾段）。

**关联专题**：`docs/topics/topic-logging.md`（日志通道，与事件存储区分）、`docs/topics/topic-model-download.md`（模型文件下载校验）、`docs/topics/topic-serve-startup.md`（启动流程，含建库时机）、`docs/topics/topic-chat-lifecycle.md`（对话链路，消费线程/消息表）。

**源码索引**（跳转用绝对行号，正文锚点用符号+偏移）：

| 主题 | 文件:函数:行 |
|---|---|
| 连接与池 | `ee/tabby-db/src/lib.rs:DbConn::new:165`、`backup_db:192`、`init_db:226`、`manual_users_active_migration:255` |
| 注册码 | `ee/tabby-db/src/lib.rs:read_registration_token:274`、`reset_registration_token:283` |
| 时间戳 | `ee/tabby-db/src/lib.rs:AsSqliteDateTimeString:303` |
| 迁移校验 | `crates/sqlx-migrate-validate/src/validate.rs:Validator::validate:146` |
| 分页宏 | `ee/tabby-db-macros/src/lib.rs:query_paged_as:86`、`make_pagination_query_with_condition:81` |
| 事件契约 | `crates/tabby-common/src/api/event.rs:ComposedLogger:145` |
| OSS 事件 | `crates/tabby/src/services/event.rs:EventService::write:105`、`EventWriter::write_line:68` |
| EE 事件 | `ee/tabby-webserver/src/service/event_logger.rs:DbEventLogger::write:21` |
| 事件端点 | `crates/tabby/src/routes/events.rs:log_event:28` |
| 代表 DAO | `users.rs:create_user_impl:79`、`job_runs.rs:finalize_stale_job_runs:209`、`access_policy.rs:upsert_source_id_read_access_policy:37`、`user_completions.rs:add_to_user_completion:58` |
| 保留清理 | `background_job/db.rs:DbMaintenanceJob::cron:18`、`data_retention:77`、`refresh_tokens.rs:delete_expired_token:63`、`threads.rs:delete_expired_ephemeral_threads:393`、`user_events.rs:delete_user_events_before_three_months:77`、`job_runs.rs:delete_job_run_before_three_months:119`、`access_policy.rs:delete_unused_source_id_read_access_policy:81`、`password_reset.rs:delete_expired_password_resets:92` |
| 后台调度 | `background_job/mod.rs:start:217`、`helper/cron.rs:into_stream:28`、`hourly.rs:HourlyJob::run:35` |
| ingestion | `service/ingestion.rs:IngestionServiceImpl::ingestion:80`、`background_job/index_ingestion.rs:SyncIngestionIndexJob::run:36`、`ingestion.rs:upsert_ingested_document:127`、`mark_ingested_document_indexed:207` |
| structured_doc | `crates/tabby-index/src/structured_doc/mod.rs:create_structured_doc_builder:47`、`public.rs:StructuredDocIndexer::sync:76`、`types/ingested.rs` |
| 仓库快照 | `crates/tabby-common/src/path.rs:repositories_dir:36`、`crates/tabby-git/src/lib.rs:sync_refs:89`、`config.rs:resolve_dir_name:214`、`code/repository.rs:garbage_collection:117` |
| 非原子写 | `crates/tabby-common/src/config.rs:save:92`、`registry.rs:save_model_info:165` |
| attachment | `ee/tabby-db/src/attachment.rs:Attachment:4`、`AttachmentDoc:25`；写入 `threads.rs:update_thread_message_code_attachments:200`、`pages.rs:update_page_section_code_attachments:263` |
| 路径 | `crates/tabby-common/src/path.rs:events_dir:52`、`index_dir:40`、`repositories_dir:36` |
| 索引 | `crates/tabby-index/src/indexer.rs:open_or_create_index:202`、`code/index.rs:index_repository:28` |

### 3.4 本专题的加深变更（2026-12-11）

初版只展开了 5 个代表 DAO。本次加深把覆盖补到**全量**：

1. **§2.5 DAO 覆盖从 5 → 27**：补 pages、threads、ingestion、server_setting、refresh_tokens、password_reset、user_groups、provided_repositories、integrations、notifications、user_events、oauth_credential、ldap_credential、email_setting、repositories、invitations、user_chats、attachment、cache 全部函数级；澄清 `conversions.rs` 是死文件。
2. **新增 §2.10 后台任务的自动写入与清理**（初版完全缺失的"数据库另一侧"）：调度器、作业清单、`DbMaintenanceJob` 六个删除入口与保留窗口、`job_runs` 生命周期。
3. **新增 §2.11 ingested 的 DB↔tantivy 分工**：DB 真源 / 索引视图 / status 回写。
4. **新增 §2.12–2.14**：仓库快照与 `repositories` 表无外键、落盘文件非原子写、attachment JSON 列入库模式。
5. **新增 §2.15 全 26 张业务表 ↔ DAO 对照表**。
6. **§2.9/§3 补三条"一改就踩坑"**：非原子写、ingested 90 天 TTL 清理存疑、事件累加无去重。
