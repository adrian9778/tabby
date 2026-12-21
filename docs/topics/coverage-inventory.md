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
| 4 | `llama-server` 二进制构建（build.rs → CMake → vendored llama.cpp）与运行期看护 | [llama-server](topic-llama-server.md) 全篇（含 §2.3 `create_completion_and_chat` 函数级详解）；[serve 启动流程](topic-serve-startup.md) §2.9 | 两篇分工：构建/生命周期 vs 启动链路中的那一步 |
| 5 | 补全与对话的 HTTP 面：路由、中间件、SSE、状态码 | [API 服务](topic-api-server.md) §1.3–§1.5、§2.6–§2.11 | 含 120 次/分限流判据、Stream ended 特判 |
| 6 | 一次对话的完整链路（OSS 直通 vs EE Answer Engine RAG） | [一次对话的完整生命周期](topic-chat-lifecycle.md) §1.5、§2.0–§2.2 | 双视角；含检索/鉴权/持久化 |
| 7 | 数据持久化面：SQLite（连接/迁移/备份/DAO/事务/缓存）、事件双写、tantivy 索引、落盘文件 | [数据库与存储相关操作](topic-database-storage.md) 全篇 | 含"本项目无 Redis"查证、26 表 ↔ DAO 对照 |
| 8 | 日志四通道：tracing、EventLogger（文件 JSONL + EE 库）、Prometheus、匿名遥测；外加子进程 stderr | [日志相关](topic-logging.md) 全篇 | 含下载进度条与子进程日志归属 |
| 9 | MCP 代码搜索服务：token 门禁、四个工具、响应预算、`source_id` 对齐 | [MCP 代码搜索服务](topic-mcp-server.md) 全篇 | 含跨仓库 round-robin 合并 |
| 10 | 后台定时任务（`@hourly` 清理、索引 GC、ingested 状态回写） | [数据库与存储相关操作](topic-database-storage.md) §2.10、§2.11 | — |
| 11 | 配置体系（`config.toml` 加载/校验/默认值/目录回退） | [serve 启动流程](topic-serve-startup.md) §2.2、§2.8；[命令行参数与子命令](topic-cli-args-subcommands.md) §2.8 | CLI 默认值 vs 配置文件默认值对照 |

## 2. 部分覆盖（知道去哪找，但没讲透）

| # | 代码面 | 现有位置 | 缺口 |
|---|---|---|---|
| 1 | 代码索引与检索（embedding、`source_id`、tantivy schema、增量索引调度） | [MCP 代码搜索服务](topic-mcp-server.md) §2.5；[数据库与存储相关操作](topic-database-storage.md) §2.6、§2.11 | 只讲了"检索侧怎么用"，没讲"索引侧怎么建/怎么增量"；需要时另开一篇 |
| 2 | EE 鉴权与权限模型（token、`AccessPolicy`、组/权限码） | [API 服务](topic-api-server.md) §2.8、§2.11；[数据库与存储相关操作](topic-database-storage.md) §2.7 | 只到"进门怎么拦"，没到"谁能看哪个仓库"的完整策略 |
| 3 | EE 管理面 GraphQL（users/repositories/settings 的完整 schema 与 resolver） | [API 服务](topic-api-server.md) §1.5、§2.7 | 只列端点与装配门禁，未逐 resolver 展开 |
| 4 | 网页爬虫 / preset web documents 入库 | [数据库与存储相关操作](topic-database-storage.md) §2.15（表结构）、[日志相关](topic-logging.md)（作为日志/事件来源） | 抓取与切分流程未成篇 |
| 5 | 模型注册表远端同步（`registry.json` 拉取、镜像 host、增量更新） | [模型下载](topic-model-download.md) §2.4、§2.5 | 只讲到"URL 怎么生成"与落盘位置 |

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
