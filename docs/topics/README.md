# Tabby 源码专题目录

> 本目录收录按主题纵深讲解 Tabby 内部机制的专题文档。统一写法：**先总结、先生产视角（真实入口/操作/可见结果），再开发视角（源码锚点/调用链/字段）**；代码基准逐篇标注在文首。所有路径相对仓库根目录。 本次（2026-12-22）新增 5 篇专题（代码索引侧、EE 鉴权权限、EE GraphQL 管理面、网页爬虫、模型注册表），调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验。

| 专题 | 一句话定位 | 代码基准 | 状态 |
|---|---|---|---|
| [代码索引与检索：索引侧](topic-code-indexing.md) | 代码/文档索引**怎么建、怎么增量**：embedding 二值化、tantivy 三层 schema（corpus→document→chunk）、`SourceFileId` 增量判据、`failed_chunks_count`、分片与 embedding 两道总闸、GC 只删非活跃 `source_id` | `adrian@d48ed8f35` | 完成 |
| [EE 鉴权与权限模型](topic-authn-authz.md) | token 签发/校验链、`AccessPolicy` 按 `source_id` 的单一读权限 allow-list（**无权限码**）、组/成员建模、检索侧与仓库列表侧口径 | `adrian@d48ed8f35` | 完成 |
| [EE 管理面 GraphQL](topic-graphql-admin.md) | `/graphql` 端点完整 schema 与 resolver：根 Query 40 字段 / Mutation 57 字段 / Subscription 订阅链路、`*ServiceImpl` 映射、鉴权门禁在 resolver 而非中间件 | `adrian@d48ed8f35` | 完成 |
| [网页爬虫与 preset web documents](topic-web-crawler.md) | katana 子进程抓取、`llms-full.txt` 优先、preset(384 站) vs custom、**无定时重爬**、embedding 总闸、`source_id` 稳定性 | `adrian@d48ed8f35` | 完成 |
| [模型注册表与下载](topic-model-registry.md) | `models.json` 现拉+5s 超时+本地回退、分片命名、`.tmp`+rename、`prefer_local_file`、`TABBY_DOWNLOAD_HOST`/`TABBY_HUGGINGFACE_HOST_OVERRIDE` | `adrian@d48ed8f35` | 完成 |
| [日志相关](topic-logging.md) | 四条并行日志通道：结构化日志(tracing)、事件日志(EventLogger：HTTP 上报 + 服务端直接记录)、Prometheus 指标、匿名遥测，外加子进程 stderr/下载进度条 | `adrian@d48ed8f35` | 完成 |
| [MCP 代码搜索服务](topic-mcp-server.md) | 把每个 `[[repositories]]` 暴露成 `/mcp/{slug}` 端点：token 门禁、四个工具（找文件/正则/读 HEAD/语义搜）、响应预算、`source_id` 与索引对齐 | `adrian@d48ed8f35` | 完成 |
| [serve 启动流程](topic-serve-startup.md) | `tabby serve` 从命令行解析到监听端口的启动链路与各子服务装配 | `adrian@d48ed8f35` | 完成 |
| [一次对话的完整生命周期](topic-chat-lifecycle.md) | 用户发一条对话消息后，从接收请求到流式输出的服务、检索、鉴权、持久化全链路（OSS 直通 vs EE Answer Engine 双视角） | `adrian@d48ed8f35` | 完成 |
| [模型下载](topic-model-download.md) | 模型文件的下载、校验与缓存落盘机制 | `adrian@d48ed8f35` | 完成 |
| [数据库与存储相关操作](topic-database-storage.md) | 全部数据持久化面：EE SQLite（连接/迁移/备份/27 DAO/事务/缓存）、事件双写(文件 JSONL + 库)、tantivy 索引、进程内缓存、落盘文件；**含「本项目无 Redis」的查证结论** | `adrian@d48ed8f35` | 完成 |
| [llama-server](topic-llama-server.md) | `llama-server` 二进制的生成/编译（build.rs 驱动 CMake 编译 vendored llama.cpp 子模块）/发布打包，到运行期拉起子进程、本地 HTTP 调用、看护自愈与释放的完整链路；**含 `create_embedding` 向量进程详解**（§2.3：开关门控、`EmbeddingServer`、`--embedding --ubatch-size`、HTTP 客户端、失败口径）与 `create_completion_and_chat` 函数级详解（§2.4：六配置字段→命令行映射、进程数量矩阵、引用计数与失败口径）；**再含 `LlamaCppSupervisor::new` 构造详解**（§2.5：八参去向、命令行逐项叠加、同步段与看护任务边界、两种失败形态、60 秒退出闸门只护启动期） | `adrian@d48ed8f35` | 完成 |
| [命令行参数与子命令](topic-cli-args-subcommands.md) | 2 个用户 CLI 二进制（`tabby` 的 `serve`/`download`、`tabby-index-cli` 的 `inspect`/`bench`/`head`，另含 `tabby-schema` example）的**全部**参数：取值类型/默认值/依赖关系/隐藏参数/feature 门禁、参数如何变成配置（`merge_args` 覆盖规则、`--device` 只决定 `num_gpu_layers`）、以及参数错误(2)/配置校验失败(1)/panic(101) 三分退出码实测矩阵 | `adrian@d48ed8f35` | 完成 |
| [API 服务](topic-api-server.md) | 同一端口上的四类接口全貌：OSS REST（`/v1/*`、`/v1beta/*`）、Prometheus 指标、MCP 代码搜索、EE GraphQL/管理面；进门四层中间件顺序、鉴权与 120 次/分限流判据、每个端点的请求体与状态码、SSE 流式与「Stream ended」特判、OpenAPI/Swagger 挂载与三处文档不一致 | `adrian@d48ed8f35` | 完成 |

## 维护入口

- **更新规范**：[UPDATE-SPEC.md](UPDATE-SPEC.md)（基准怎么定、锚点怎么记、结构硬要求、校验命令、收尾清单）
- **覆盖清单**：[coverage-inventory.md](coverage-inventory.md)（哪些代码面已被哪篇专题覆盖、哪些刻意不覆盖）

## 速览：数据库与存储专题

- **没有 Redis**——全仓库唯一 `Redis` 字符串是网页爬虫种子 URL（`ee/tabby-webserver/src/service/preset_web_documents_data.rs` · `Const:PRESET_WEB_DOCUMENTS_DATA` `+29`），非客户端依赖；"缓存/KV"由进程内 `cached` crate + SQLite 承担。
- **SQLite 仅 EE 有**：`DbConn::new`（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `new` `+0`）开 WAL 池（max 64），开库前先做迁移校验式备份（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0`），再跑编译期嵌入的 49 组迁移（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `init_db` `+0`），建出 **26 张业务表 / 27 个 DAO / 167 个 pub 函数**。
- **事件 EE 下双写**：`ComposedLogger`（`crates/tabby-common/src/api/event.rs` · `impl EventLogger` · `write` `+0`）把同一事件同时写 `events/YYYY-MM-DD.json`（OSS 文件路，5s 批量刷盘）和 `user_events`/`user_completions` 表（EE 库路，异步单发）。
- **数据库有"另一侧"——后台定时清理**：`@hourly` → `DbMaintenanceJob`（`ee/tabby-webserver/src/service/background_job/db.rs` · `impl DbMaintenanceJob` · `cron` `+0`）定期删过期令牌、3 个月前任务/事件、7 天前临时线程。
- **ingested 文档 DB 是真源**：body/status/TTL 存 `ingested_documents` 表，tantivy 只存可检索视图，status 由后台任务回写 DB。
- **索引不是 SQL 表**：代码/文档可检索内容存 tantivy 段文件于 `<TABBY_ROOT>/index/`，由 EE 后台任务按活跃 `source_id` 做 GC。
- **配置/模型清单是非原子覆盖写**（无 temp-file-then-rename），中途断电可能留半截文件；库文件则有 WAL + 迁移前备份保护。


## rustRover

```
env:  TABBY_DISABLE_USAGE_COLLECTION=1;TABBY_ROOT=/Users/vincent/data/tabby/data;TABBY_EMBEDDING_ENABLED=yes
command: run --package tabby --bin tabby -- serve --device metal --model Qwen2.5-Coder-1.5B --chat-model Qwen2.5-Coder-1.5B-Instruct --port 9080
```

```
env: TABBY_DISABLE_USAGE_COLLECTION=1;TABBY_EMBEDDING_ENABLED=yes;TABBY_ROOT=/Users/vincent/data/tabby/data;TABBY_MODEL_CACHE_ROOT=/tmp/tabby
command:  run --package tabby --bin tabby -- download --model Qwen2.5-Coder-1.5B
```
