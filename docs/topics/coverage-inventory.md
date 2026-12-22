# 覆盖清单（coverage-inventory）

> 回答两个问题：**这块代码有没有文档？**、**没写是不是漏了？**
> 口径：本表按「代码面」列，一行一个代码面；「覆盖处」写到篇 + 节，「部分」表示只讲了与本篇主题相关的切片。
> 与 `docs/sourceReader/` 的分工：那边是**代码结构库**（按 crate/模块逐层讲），这边是**专题库**（按一次真实操作把链路讲透）；同一块代码两边可以都有，但角度不同、不重复抄。

## 1. 已覆盖

| # | 代码面 | 覆盖处 | 说明 |
|---|---|---|---|
| 1 | `tabby serve` 启动链路：配置载入、参数覆盖、模型就绪、服务装配、路由挂载、监听 | [serve 启动流程](topic-serve-startup.md) §1.2、§2.3、§2.5、§2.6 | 主流程图 + 编号讲解 + 锚点表三段式 |
| 2 | CLI 参数与子命令（`tabby serve/download`、`tabby-index-cli inspect/bench/head`） | [命令行参数与子命令](topic-cli-args-subcommands.md) §1.4–§1.7、§2.2–§2.5 | 含退出码矩阵与隐藏/feature 门禁 |
| 3 | 模型下载、校验（SHA-256）、续传、缓存落盘 | [模型下载](topic-model-download.md) 全篇 | 含缺陷 D1（裸文件名相对 CWD 校验）与最小测试模型清单 |
| 4 | `llama-server` 二进制构建（build.rs → CMake → vendored llama.cpp）与运行期看护 | [llama-server](topic-llama-server.md) 全篇（含 §2.3 `create_embedding` 向量进程详解、§2.4 `create_completion_and_chat` 函数级详解、§2.5 `LlamaCppSupervisor::new` 构造详解）；[serve 启动流程](topic-serve-startup.md) §2.9 | 两篇分工：构建/生命周期 vs 启动链路中的那一步 |
| 5 | 补全与对话的 HTTP 面：路由、中间件、SSE、状态码 | [API 服务](topic-api-server.md) §1.3–§1.5、§2.6–§2.11 | 含 120 次/分限流判据、Stream ended 特判 |
| 6 | 一次对话的完整链路（OSS 直通 vs EE Answer Engine RAG） | [一次对话的完整生命周期](topic-chat-lifecycle.md) §1.5、§2.0–§2.2 | 双视角；含检索/鉴权/持久化 |
| 7 | 数据持久化面：SQLite（连接/迁移/备份/DAO/事务/缓存）、事件双写、tantivy 索引、落盘文件 | [数据库与存储相关操作](topic-database-storage.md) 全篇 | 含"本项目无 Redis"查证、26 表 ↔ DAO 对照 |
| 8 | 日志四通道：tracing、EventLogger（文件 JSONL + EE 库）、Prometheus、匿名遥测；外加子进程 stderr | [日志相关](topic-logging.md) 全篇 | 含下载进度条与子进程日志归属 |
| 9 | MCP 代码搜索服务：token 门禁、四个工具、响应预算、`source_id` 对齐 | [MCP 代码搜索服务](topic-mcp-server.md) 全篇 | 含跨仓库 round-robin 合并 |
| 10 | 后台定时任务（`@hourly` 清理、索引 GC、ingested 状态回写） | [数据库与存储相关操作](topic-database-storage.md) §2.10、§2.11 | — |
| 11 | 配置体系（`config.toml` 加载/校验/默认值/目录回退） | [serve 启动流程](topic-serve-startup.md) §2.2、§2.8；[命令行参数与子命令](topic-cli-args-subcommands.md) §2.8 | CLI 默认值 vs 配置文件默认值对照 |
| 12 | 代码索引与检索的**索引侧**（embedding 二值化、tantivy 三层 schema、增量判据、GC、分片与 embedding 总闸） | [代码索引与检索：索引侧](topic-code-indexing.md) 全篇 | 2026-12-22 新增；检索侧仍在 [MCP 代码搜索服务](topic-mcp-server.md) §2.5 |
| 13 | EE 鉴权与权限模型（token 签发/校验、`AccessPolicy` 按 `source_id` 的单一读权限 allow-list、组/成员建模） | [EE 鉴权与权限模型](topic-authn-authz.md) 全篇 | 2026-12-22 新增；**查证结论：本项目无「权限码」概念** |
| 14 | EE 管理面 GraphQL（根 Query/Mutation/Subscription 字段全景、resolver→`*ServiceImpl` 映射、门禁在 resolver） | [EE 管理面 GraphQL](topic-graphql-admin.md) 全篇 | 2026-12-22 新增 |
| 15 | 网页爬虫 / preset web documents 入库（katana 抓取、`llms-full.txt` 优先、preset 384 站 vs custom、**无定时重爬**） | [网页爬虫与 preset web documents](topic-web-crawler.md) 全篇 | 2026-12-22 新增；表结构仍在 [数据库与存储相关操作](topic-database-storage.md) §2.15 |
| 16 | 模型注册表远端同步（`models.json` 现拉、5s 超时、本地回退、分片与 `prefer_local_file`、两个下载域 env） | [模型注册表与下载](topic-model-registry.md) 全篇 | 2026-12-22 新增；落盘与 SHA-256 校验仍在 [模型下载](topic-model-download.md) |

## 2. 部分覆盖（知道去哪找，但没讲透）

本节当前为空：2026-12-22 原列出的 5 个缺口（代码索引侧 / EE 鉴权权限 / EE GraphQL 管理面 / 网页爬虫 / 模型注册表）已全部各自成篇，搬入 §1 的 #12–#16。

> 勘误：原 §2 第 5 行把注册表文件写成 `registry.json`，实际代码里是 `<TABBY_ROOT>/models/<org>/models.json`（`crates/tabby-common/src/registry.rs` · `models_json_file`），远端地址固定拼 `https://raw.githubusercontent.com/{registry}/registry-tabby/main/models.json`。

## 3. 刻意不覆盖

| 代码面 | 原因 |
|---|---|
| 前端 `clients/`（VS Code / IntelliJ / Eclipse 插件、Web UI） | 与"服务端机制"专题正交；需要时各自成篇 |
| 计费 / license / team 订阅 | 属产品与商务面，代码里是薄封装，写进来会冲淡机制主线 |
| 第三方 vendored 代码（`crates/llama-cpp-server/llama.cpp` 子模块内部实现） | 只讲 Tabby 怎么用它（构建参数、HTTP 契约），不抄上游实现 |
| 测试代码本身 | 只在"验证方式"里引用关键测试，不逐测试讲解 |

## 4. 维护约定

- 新增一篇专题 → 在本表 §1 加行、在 `README.md` 表格加行；
- 某代码面从「部分」变「已覆盖」→ 挪行并写清覆盖到哪节；
- 代码删掉的代码面 → 从本表删行，`README.md` 同步删行，避免"清单里还有、代码里没有"。
