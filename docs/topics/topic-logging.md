# 专题：日志相关（这个项目里记录日志的内容与机制）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-18；`crates/`、`ee/` 相对 `7d7bf73` 零 diff）。全文上次整体复核为 `7d7bf73`（2026-12-16），EventLogger 相关内容于 2026-12-17 单独核对过。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：覆盖 Tabby 主进程与各子进程**产生的全部日志**——① Rust 结构化日志（`tracing`，含文件/行号、级别、`RUST_LOG` 控制、OTLP 导出）；② 事件日志（`EventLogger` 记录的补全生成/查看/选中/放弃与对话完成事件；客户端经 `/v1/events` 上报 view/select/dismiss，服务端补全/对话流程也会直接产生事件；落地链路包括 OSS 文件 JSONL、EE SQLite 和 Hub `write_log` 转发）；③ Prometheus `/metrics`；④ 匿名用量遥测（`usage`）；⑤ `llama-server` 子进程 stderr 的收集、诊断与重试；⑥ 模型下载的进度条与完整性日志；⑦ 启动/下载子命令的用户可见提示（banner、InfoMessage、spinner）。**不覆盖**：HTTP 请求的访问日志中间件（项目无独立的 access-log 中间件，见 §3.2）、LLM 推理服务自身（`http_api_bindings` 等）的内部日志细节、前端 IDE 扩展的日志、数据库表内容的业务含义。
> **术语约定**：OSS = 开源构建（`cargo build`，无 `ee` feature）；EE = 企业版（`cargo build --features ee`，对应 `tabby_webserver` crate）；`prod` feature = 生产构建特性（`cfg!(feature = "prod")`，影响默认日志级别与启动 spinner）；TABBY_ROOT = 数据根目录（默认 `~/.tabby`，可用 `TABBY_ROOT` 覆盖）；事件日志 = 由 `EventLogger` 接收的结构化业务事件，其中 view/select/dismiss 通常由 IDE 扩展 POST 到 `/v1/events`，completion/chat_completion 主要由服务端流程直接记录，与「服务端 tracing 结构化日志」是两套东西。

---

## 0. 结论速览

### 0.1 这个项目现在会记录哪些日志

这个项目不是「一套日志」，而是**四条并行、互不相同的记录通道**，各自服务不同对象：

| 通道 | 记录什么 | 谁写 | 写到哪 | 怎么读 |
|---|---|---|---|---|
| **① 结构化日志** | 服务运行状态：错误、警告、调试信息（含文件+行号） | Tabby 主进程（`tracing`） | 标准输出/错误（终端），可选 OTLP 导出 | 看终端，或接 OTLP 采集器 |
| **② 事件日志** | 补全生成/查看/选中/放弃、对话完成 | IDE 扩展 POST `/v1/events`；服务端补全/对话流程直接调用 `EventLogger` | OSS：`<TABBY_ROOT>/events/YYYY-MM-DD.json`；EE：SQLite 表；Hub 装配下可 RPC 转发 | 读 JSONL 文件 / 查 `user_events`、`user_completions` 表 |
| **③ 指标** | Prometheus 指标（HTTP 请求、补全等） | Prometheus 中间件 + 各 handler | 暴露在 `/metrics` | `curl /metrics` |
| **④ 匿名遥测** | 启动/心跳等匿名使用事件 | 后台 `usage::capture` | POST 到 `https://app.tabbyml.com/api/usage` | 外部服务（不可本地看） |

外加三类**进程级**记录：`llama-server` 子进程的 **stderr 被主进程收集**（诊断+重启）、模型**下载进度条**（stderr 绘制）、`tabby download`/`serve` 的**用户提示**（banner / InfoMessage / spinner）。

**一句话**：想「看日志」先分清你要的是哪一类——排障看①（结构化日志，`RUST_LOG` 控制）；做数据回收/分析看②（事件日志文件或 EE 表）；看性能/流量看③（`/metrics`）；「这台实例被用得多不多」是④（遥测，本地看不到）。

### 0.2 关键结论、适用范围与不做什么

| # | 结论 | 说明 |
|---|---|---|
| 1 | **结构化日志恒写到终端**，无文件 sink | `otel.rs` 只有 `fmt::layer()`（stdout/stderr）与可选的 OpenTelemetry layer，**没有 `tracing_appender`**；想落文件要自己重定向 stdout/stderr |
| 2 | **默认级别随构建变** | `prod` feature：`tabby=info,otel=debug,http_api_bindings=info,llama_cpp_server=info`；非 prod：全部 `=debug`；两者都可通过 `RUST_LOG` 追加覆盖 |
| 3 | **日志格式含文件+行号** | `fmt::layer().with_file(true).with_line_number(true)`，方便直接跳源码 |
| 4 | **OTLP 是可选开关** | 隐藏 CLI 参数 `--otlp-endpoint` 有值才建 exporter；导出超时 3s，batch exporter 失败被静默吞掉（不影响服务） |
| 5 | **事件日志分两套实现** | OSS 走文件 JSONL（`events/<date>.json`，5s 批量 flush）；EE 走 SQLite（`user_events`/`user_completions`），**用户行为入库** |
| 6 | **`/v1/events` 只认三种 type** | `view`/`select`/`dismiss`；未知 type 返回 **400 BAD_REQUEST** |
| 7 | **用户身份从请求头来** | `x-tabby-user`（`USER_HEADER_FIELD_NAME`），缺失则 `user=None`，EE 链路里 `Completion`/`ChatCompletion` 无用户会**直接丢弃不写库** |
| 8 | **子进程 stderr 是「诊断+重启」依据** | `llama-server` 退出时主进程收集最近 100 行 stderr，`analyze_error_message` 给 CUDA/AVX2 建议；连续 5 次且 <60s → `exit(1)` |
| 9 | **下载进度条只在有终端时显示** | `WrappedBar` 在文件 <1MiB 或非交互时静默；进度条绘到 stderr |
| 10 | **fatal! 是「带日志退出」的宏** | `tracing::error!(...); process::exit(1)`，一切不可恢复错误用它，保证不带病运行 |
| 11 | **`EventLogger` 只承诺“接收事件”，不承诺已经持久化** | `log` 生成 `ts` 后调 `write`；`write` 同步返回 `()`，OSS 只投递到 channel，EE/Hub 的数据库/RPC 任务通过 `tokio::spawn` 后台执行，所以 `/v1/events` 返回 200 不等于文件已刷盘或数据库已提交 |

**适用范围**：所有 `tabby serve` / `tabby download` 运行形态（OSS 与 EE）。**不做什么**：不实现请求访问日志（无中间件）；不持久化结构化日志到文件；不记录 LLM 推理服务内部日志；不对 tracing 内容或 EventLogger 事件做统一脱敏/审计（匿名遥测仅统计事件名，不含用户输入）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 说明 |
|---|---|---|
| 运维 / 开发者 | 看日志排障的人 | 看终端结构化日志；用 `RUST_LOG` 调级别 |
| IDE 扩展 / 编辑器插件 | view/select/dismiss 事件的生产者 | 用户查看、选中或放弃补全后，扩展 POST `/v1/events` |
| 服务端补全/对话流程 | completion/chat_completion 等事件的生产者 | `CompletionService`、chat 路由和 EE `AnswerService` 直接调用 `logger.log` |
| 数据/分析人员 | 事件日志的消费者 | 读 `<TABBY_ROOT>/events/*.json` 或查 EE 表 |
| Prometheus 抓取器 | 指标消费者 | 周期性 GET `/metrics` |
| 外部遥测服务 | 匿名用量消费者 | `https://app.tabbyml.com/api/usage` |
| `llama-server` 子进程 | 被监控进程 | 其 stderr 由主进程收集，用于诊断 |
| 下载器 | 进度条消费者 | 下载模型时 stderr 绘制进度 |

**真实入口**：

- **结构化日志**：进程启动即写（无需触发）；级别由 `RUST_LOG` / 构建决定。
- **事件日志**：view/select/dismiss 由客户端 `POST /v1/events`，`Content-Type: application/json`，体为 `{ "type": "view"|"select"|"dismiss", "completion_id": "...", "choice_index": 0, ... }`，`x-tabby-user` 请求头可选；completion/chat_completion 由服务端流程直接调用 `EventLogger::log`，不经过这个 HTTP 路由。
- **指标**：`GET /metrics`（Prometheus 文本格式）。
- **遥测**：进程启动时自动上报一次；之后 `start_heartbeat` 每 3000s（约 50 分钟）上报一次 `ServeHealth`。
- **子进程 stderr**：`llama-server` 运行时自动被收集，异常退出时展示。
- **下载进度**：`tabby download` 或 `serve` 首次拉模型时，stderr 显示进度条。

**前置条件**：

1. 进程已启动（`tabby serve` / `tabby download`），且 `init_tracing_subscriber` 已执行（`serve`/`download` 的 `main` 开头）。
2. 事件日志：`TABBY_ROOT` 可写（OSS 要建 `events/` 目录）；EE 要 DB 可用。
3. OTLP：`--otlp-endpoint` 有值且采集器可达（不可达不阻塞启动，只是丢 trace）。
4. `/metrics`：无需权限，`GET` 即取。
5. 遥测：`TABBY_DISABLE_USAGE_COLLECTION` 非空才关闭；默认开（无外网时静默失败）。

### 1.2 生产主流程图

```mermaid
flowchart TB
    S1["① 进程启动<br/>tabby serve / tabby download"] --> S2["② init_tracing_subscriber<br/>fmt layer（文件+行号）+ 可选 OTLP layer<br/>级别：prod=info / 非prod=debug，RUST_LOG 追加覆盖"]
    S2 --> S3["③ 各组件运行时打 tracing 日志<br/>info / warn / error / debug"]
    S3 --> C1["Config 缺失 → debug &quot;using default config&quot;"]
    S3 --> C2["覆盖模型 → warn &quot;Overriding completion model...&quot;"]
    S3 --> C3["embedding 关闭 → warn &quot;Embedding service is disabled...&quot;"]
    S3 --> C4["无仓库 → warn &quot;No repositories configured...&quot;"]
    S3 --> C5["子进程重启 → warn &quot;llama-server ... exited ...&quot;"]
    S3 --> S4["④ 事件日志：POST /v1/events<br/>view / select / dismiss"]
    S3 --> S5["⑤ 指标：/metrics<br/>匿名遥测：usage::capture"]
    S3 --> S6["⑥ 进程退出：OtelGuard drop → OTLP flush"]
```
① 进程启动 (tabby serve / tabby download)
   │
   ▼
② init_tracing_subscriber: 装 fmt layer(文件+行号) + 可选 OTLP layer
   │  级别: prod=info / 非prod=debug,  RUST_LOG 追加覆盖
   ▼
③ 各组件跑起来时打 tracing 日志 (info/warn/error/debug)
   │  ├─ Config 缺失 → debug "using default config"
   │  ├─ 覆盖模型 → warn "Overriding completion model from config.toml"
   │  ├─ embedding 关闭 → warn "Embedding service is disabled..."
   │  ├─ 无仓库 → warn "No repositories configured..."
   │  └─ 子进程重启 → warn "llama-server ... exited ..."
   ▼
④ 用户操作 (编辑器补全/对话)
   │
   ▼
⑤ IDE 扩展 POST /v1/events  {type, completion_id, choice_index, ...}
   │  头 x-tabby-user(可选) → user
   │
   ▼
⑥ log_event handler: 按 type 构造 Event
   │  ├─ type=view/select/dismiss → Event::View/Select/Dismiss
   │  └─ type 未知 → 400 BAD_REQUEST
   ▼
⑦ logger.write(LogEntry{user, ts, event})
   │  ├─ (OSS) EventService → 写 <TABBY_ROOT>/events/<date>.json (5s 批量 flush)
   │  └─ (EE) DbEventLogger → UPDATE user_completions 计数 + INSERT user_events
   ▼
⑧ 指标 / 遥测 (后台, 与④⑦并行)
   │  ├─ /metrics → Prometheus 文本
   │  └─ usage::capture → POST https://app.tabbyml.com/api/usage
   ▼
⑨ 进程异常时
   │  ├─ fatal!(...) → tracing::error + exit(1)
   │  ├─ llama-server 退出 → 收 stderr 100行 → 诊断 → 重启/exit(1)
   │  └─ OTelGuard::drop → tracer_provider.shutdown()

### 1.3 输入、处理环节、输出与接收方

| 环节 | 输入 | 处理 | 输出 | 接收方 |
|---|---|---|---|---|
| ② 日志初始化 | `--otlp-endpoint`(隐藏)、`RUST_LOG`、构建 feature | 建 fmt layer + 可选 OTel layer；`EnvFilter` | 结构化日志流 | 终端 / OTLP 采集器 |
| ③ 运行日志 | 各组件 | `tracing::info!/warn!/error!/debug!` | 带级别/文件/行号文本 | 终端 |
| ⑤ 事件上报 | HTTP POST `/v1/events` | `log_event` 解析 + 构造 `Event` | 200 / 400 | IDE 扩展 |
| ⑦ 事件落盘/入库 | `LogEntry` | OSS：JSONL 文件；EE：SQLite 两表 | 文件 / 行 | 分析人员 / DB |
| ⑧ 指标 | 中间件 + handler 计数器 | `PrometheusMetricLayer` | `/metrics` 文本 | Prometheus |
| ⑧ 遥测 | `UsageTracker` | POST JSON | HTTP 200 | 遥测服务 |
| ⑨ 子进程诊断 | `llama-server` stderr | 收 100 行 + 关键词分析 | 建议文本 + 退出 | 终端 |

### 1.4 业务分支、异常表现、重复操作与边界

| 场景 | 行为 | 表现 |
|---|---|---|
| `RUST_LOG` 未设 | 用构建默认级别 | prod=info / 非prod=debug |
| `RUST_LOG` 有值 | `{dirs},{env}` 追加 | 原默认 + 自定义，二者共存 |
| `--otlp-endpoint` 未给 | 无 OTel layer | 只打终端日志 |
| OTLP 采集器不可达 | batch exporter 导出失败被忽略 | 服务正常，只是丢 trace |
| `OtelGuard` drop | `tracer_provider.shutdown()` | 进程退出前 flush（失败仅 eprintln） |
| `POST /v1/events` type 未知 | `StatusCode::BAD_REQUEST` | 400，不写任何日志 |
| `POST /v1/events` 正常 | 构造 Event + write | 200；OSS 投递写文件队列 / EE 投递后台写库任务 |
| 事件序列化失败（OSS） | `error!("Failed to serialize event into json")` | 该事件丢弃，进程不崩 |
| 写文件失败（OSS） | `error!("Failed to write event to file")` | 该事件丢弃，进程不崩 |
| `x-tabby-user` 缺失 | `user=None` | OSS：仍写文件（user 字段 null）；EE：`Completion`/`ChatCompletion` 直接 return 不写库 |
| EE 事件 JSON 序列化失败 | `warn!("Failed to convert event {:?} to JSON")` | 事件丢弃 |
| EE `Completion` 且无用户 | `return` | 不写 `user_completions`/`user_events` |
| EE `get_user` 查不到 | `bail` | 该事件不写库（用户已被删） |
| `llama-server` 退出非 0 | 收集 stderr 100 行 + 诊断 | 打印建议；`<60s` 且 5 次 → `exit(1)`；否则重启 |
| `llama-server` stderr 含 `GET /health` | 该行被过滤 | 不混入诊断输出 |
| 下载文件 <1MiB | `WrappedBar` 静默 | 无进度条，直接完成 |
| 下载完整性校验失败 | `warn!("Checksum doesn't match ...")` | 重下该分片 |
| `TABBY_DISABLE_USAGE_COLLECTION` 非空 | 不建 `UsageTracker` | 无遥测 |
| 遥测 POST 失败 | `.send().await.ok()` 忽略 | 静默，不影响服务 |
| `usage_id_file` 首次生成 | 写 UUID + `InfoMessage` | 打印 TELEMETRY 说明 |

**重复操作**：`RUST_LOG` 改动需重启进程（无热加载）；`/v1/events` 同 `completion_id` 重复上报会在 EE `add_to_user_completion` 里**累加** `views/selects/dismisses` 计数（幂等是「每事件一次」，不按 id 去重）；重复启动第二个实例写同一 `events/<date>.json` 会**追加混写**（无锁，跨进程不互斥）。

### 1.5 一次真实操作示例

**例 1：排障看结构化日志**


```bash
RUST_LOG=tabby=trace tabby serve --model Qwen2.5-Coder-1.5B --port 9080
```


输出（终端，含文件+行号）：

DEBUG tabby::serve: Starting server, this might take a few minutes...
INFO  llama_cpp_server::supervisor: ... Waiting for llama-server to start...
DEBUG tabby::services::completion: ...

`RUST_LOG=tabby=trace` 把 `tabby` 前缀模块提到 trace，其余仍按默认。进程退出前 `OtelGuard` 触发 `shutdown`（无 OTLP 时为空操作）。

**例 2：看事件日志文件（OSS）**

IDE 扩展上报一个 `view` 事件后，`<TABBY_ROOT>/events/2026-12-08.json` 追加一行：


```json
{"user":null,"ts":1733642400000,"event":{"view":{"completion_id":"abc123","choice_index":0}}}
```


`ts` 是毫秒时间戳（`timestamp()`），`user` 取 `x-tabby-user` 头（缺失为 null）。落盘后的 `event` 不再保留 HTTP 请求里的平级 `type` 字符串，而是使用枚举的外部标记形态，例如 `{"view":{"completion_id":"abc123","choice_index":0}}`。文件按天分片（`YYYY-MM-DD.json`），主进程每 5s 批量 flush。

**例 3：查 EE 表（企业版）**

EE 下同一 `view` 事件会：`UPDATE user_completions SET views=views+1, updated_at=? WHERE completion_id='abc123'`；若 `x-tabby-user` 能解析成有效用户 rowid，计数更新成功后另 `INSERT INTO user_events(user_id, kind, created_at, payload) VALUES(...)`（kind=`View`，payload 是事件 JSON 的 pretty 文本）。无 `x-tabby-user` 或用户 ID 无效时，`view` 仍尝试更新计数，但**不写** `user_events`；`completion`/`chat_completion` 无有效用户则整个事件丢弃。

**例 4：看指标**


```bash
curl -s http://127.0.0.1:9080/metrics
```


返回 Prometheus 文本（`http_requests_total`、补全相关 counter 等）。**例 5：llama-server 崩溃诊断**——子进程因 CUDA 显存不足退出，主进程收集 stderr，打印 `Recent llama-cpp errors:` + 最近 100 行 + `analyze_error_message` 命中 `cudaMalloc` 给出的 CUDA 建议；若在启动 60s 内已重启 5 次，`exit(1)`。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

**入口与注册点**：

| 层 | 符号 | 位置 |
|---|---|---|
| tracing/OTel 初始化 | `otel::init_tracing_subscriber` | `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+0` |
| OTel exporter | `otel::init_tracer_provider` | `crates/tabby/src/otel.rs` · `init_tracer_provider` `+0` |
| Resource（service name/version/env） | `otel::resource` | `crates/tabby/src/otel.rs` · `resource` `+0` |
| OtelGuard drop（shutdown） | `OtelGuard` | `crates/tabby/src/otel.rs` · `struct OtelGuard` `+0` |
| `fatal!` 宏 | `main.rs` | `crates/tabby/src/main.rs` · `macro fatal` `+0` |
| 事件路由 | `routes::events::log_event` | `crates/tabby/src/routes/events.rs` · `log_event` `+0` |
| OSS 事件日志器 | `services::event::create_event_logger` | `crates/tabby/src/services/event.rs` · `create_event_logger` `+0` |
| OSS 事件日志器 | `services::event::EventService::write` | `crates/tabby/src/services/event.rs` · `impl EventLogger` · `write` `+0` |
| 事件协议（Event/LogEntry/EventLogger） | `api::event` | `crates/tabby-common/src/api/event.rs` |
| EE 事件入库 | `service::event_logger::create_event_logger` | `ee/tabby-webserver/src/service/event_logger.rs` · `create_event_logger` `+0` |
| user_events 表 | `UserEventDAO` | `ee/tabby-db/src/user_events.rs` |
| user_completions 表 | `UserCompletionDAO` | `ee/tabby-db/src/user_completions.rs` |
| /metrics 路由 | `routes::metrics::metrics` | `crates/tabby/src/routes/metrics.rs` · `metrics` `+0` |
| Prometheus 层装配 | `routes::mod::run_app` | `crates/tabby/src/routes/mod.rs` · `run_app` `+0` |
| 遥测 | `usage::capture` | `crates/tabby-common/src/usage.rs` · `capture` `+0` |
| 子进程 stderr 收集 | `LlamaCppSupervisor` | `crates/llama-cpp-server/src/supervisor.rs` |
| 下载进度条 | `WrappedBar` | `crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `new` `+0` |
| 终端提示 | `InfoMessage` | `crates/tabby-common/src/terminal.rs` |

**测试**：`event.rs` 无单测；`routes/events.rs` 无单测；`user_events.rs`/`user_completions.rs` 有 DAO 层 `#[cfg(test)]`（内存/测试 DB）；`usage.rs` 无单测。结构化日志与指标靠运行时验证。

### 2.2 技术前置条件：配置、依赖、初始化、权限与数据

**初始化顺序**（`crates/tabby/src/main.rs` · `main` `+0`）：`color_eyre::install().expect` → `Cli::parse` → `_guard = otel::init_tracing_subscriber(cli.otlp_endpoint)` → `Config::load().expect` → 建 TABBY_ROOT（chmod 0700，unix）→ 分派 `Serve`/`Download`。**`_guard` 必须在整个生命周期存活**（否则 drop 即 shutdown）。

**配置与开关**：

| 键/变量 | 默认 | 作用 | 锚点 |
|---|---|---|---|
| `RUST_LOG` | 无 | 追加到默认级别 | `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+24` |
| `--otlp-endpoint` | None（隐藏） | 有值→建 OTel exporter | `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+3` |
| `TABBY_DISABLE_USAGE_COLLECTION` | 空（启用） | 非空→不建 `UsageTracker` | `crates/tabby-common/src/usage.rs` · `TRACKER` `+1` |
| `TABBY_ROOT` | `~/.tabby` | 事件日志目录根 | `path.rs` |
| `TABBY_DOWNLOAD_HOST` / `TABBY_HUGGINGFACE_HOST_OVERRIDE` | huggingface.co / 无 | 下载源 | `crates/tabby-download/src/lib.rs` · `get_download_host` `+0` |
| `AIM_PROGRESSBAR_MESSAGE_FORMAT` 等 | 见代码 | 进度条格式 | `crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `new` `+0` + |
| `TABBY_MCP_TOKEN` | 无 | 非空才挂 MCP | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+2` |

**依赖**：`tracing`/`tracing-subscriber`/`tracing-opentelemetry`/`opentelemetry`/`opentelemetry_sdk`/`opentelemetry-otlp`/`opentelemetry-semantic-conventions`（`crates/tabby/Cargo.toml:40-46`）。**无 `tracing_appender`**（无文件 sink）。

### 2.3 真实调用链与关键源码锚点

#### 2.3.1 结构化日志初始化（`otel.rs`）


```rust
// `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+0` (核心顺序)
let mut layers: Vec<Box<dyn Layer<Registry> + Send + Sync>> = Vec::new();
let tracer_provider = if let Some(endpoint) = otlp_endpoint {
    let tracer_provider = init_tracer_provider(endpoint);   // 55
    let tracer = tracer_provider.tracer("tracing-otel-subscriber");
    layers.push(Box::new(OpenTelemetryLayer::new(tracer))); // 58
    Some(tracer_provider)
} else { None };
let fmt_layer = tracing_subscriber::fmt::layer()
    .with_file(true).with_line_number(true).boxed();         // 64-67
layers.push(fmt_layer);
let mut dirs = if cfg!(feature = "prod") {
    "tabby=info,otel=debug,http_api_bindings=info,llama_cpp_server=info"
} else { "tabby=debug,otel=debug,http_api_bindings=debug,llama_cpp_server=debug" };
if let Ok(env) = std::env::var(EnvFilter::DEFAULT_ENV) {      // 76
    dirs = format!("{dirs},{env}");
};
let env_filter = EnvFilter::builder().with_default_directive(LevelFilter::WARN.into())
    .parse_lossy(dirs);                                       // 80-82
tracing_subscriber::registry().with(layers).with(env_filter).init();  // 84-87
```


**关键点**：fmt layer **恒在**（终端日志永远有，与 OTLP 无关）；`with_file`/`with_line_number` 让日志带源码位置；`EnvFilter::DEFAULT_ENV` = `RUST_LOG`，**追加**而非覆盖（`{dirs},{env}`）；默认兜底 `WARN`（`with_default_directive`，但 parse_lossy 后的 dirs 已含各 crate 级别，所以兜底只在未匹配前缀时生效）。

**`init_tracer_provider`**（`crates/tabby/src/otel.rs` · `init_tracer_provider` `+0`）：`SpanExporter::builder().with_tonic().with_endpoint(endpoint).with_timeout(3s).build().unwrap()`；采样 `ParentBased(TraceIdRatioBased(1.0))`（全部采样）；`RandomIdGenerator`；`Resource{SERVICE_NAME=CARGO_PKG_NAME, SERVICE_VERSION=CARGO_PKG_VERSION, DEPLOYMENT_ENVIRONMENT_NAME="develop"}`；`with_batch_exporter(exporter, runtime::Tokio)`。

**`OtelGuard::drop`**（`crates/tabby/src/otel.rs` · `impl Drop` · `drop` `+0`）：`tracer_provider.shutdown()`，Err → `eprintln!("{err:?}")`。

#### 2.3.2 `fatal!` 宏（`crates/tabby/src/main.rs` · `macro fatal` `+0`）


```rust
macro_rules! fatal {
    ($msg:literal $(,)?) => { tracing::error!($msg); std::process::exit(1) };
    ($msg:literal, $($arg:tt)*) => { tracing::error!($msg, $($arg)*); std::process::exit(1) };
}
```


**用途**：`serve` 期不可恢复错误（如 `axum::serve` 返回 Err）走 `fatal!`，先 `error!` 再退出，保证「日志有记录、进程不残留」。

#### 2.3.3 事件日志——OSS 文件链路

**事件协议**（`crates/tabby-common/src/api/event.rs`）：


```rust
// `crates/tabby-common/src/api/event.rs` · `struct LogEventRequest` `+0`  LogEventRequest (POST /v1/events 请求体)
pub struct LogEventRequest {
    #[serde(rename = "type")] pub event_type: String,  // "view"|"select"|"dismiss"
    pub completion_id: String,
    pub choice_index: u32,
    pub view_id: Option<String>,
    pub elapsed: Option<u32>,
}

// `crates/tabby-common/src/api/event.rs` · `struct LogEntry` `+0`  LogEntry（写盘/入库的记录单元）
pub struct LogEntry { pub user: Option<String>, pub ts: u128, pub event: Event }
// `crates/tabby-common/src/api/event.rs` · `timestamp` `+0`  timestamp() -> UNIX_EPOCH 毫秒

// `crates/tabby-common/src/api/event.rs` · `trait EventLogger` `+0`  EventLogger trait
pub trait EventLogger: Send + Sync {
    fn log(&self, user: Option<String>, event: Event) {
        self.write(LogEntry { user, ts: timestamp(), event });
    }
    fn write(&self, x: LogEntry);
}

// `crates/tabby-common/src/api/event.rs` · `struct ComposedLogger` `+0`  ComposedLogger { logger1, logger2 }  → write 依次调两个
```


`Event` 枚举（`crates/tabby-common/src/api/event.rs` · `enum Event` `+0`，serde snake_case；只有显式标注 `skip_serializing_if` 的 Option 字段会在 `None` 时省略）：

| 变体 | 字段 | 语义 |
|---|---|---|
| `View` | completion_id, choice_index, view_id? | 补全结果被查看 |
| `Select` | completion_id, choice_index, kind?, view_id?, elapsed? | 选中；kind=Line 时 Some(Line) |
| `Dismiss` | completion_id, choice_index, view_id?, elapsed? | 放弃 |
| `Completion` | completion_id, language, prompt, segments?, choices, user_agent（Option，None 仍保留为 null） | 补全产生 |
| `ChatCompletion` | （空） | 对话完成 |

`Choice`（`crates/tabby-common/src/api/event.rs` · `struct Choice` `+0`）`{index, text}`；`Segments`（`crates/tabby-common/src/api/event.rs` · `struct Segments` `+0`）`{prefix, suffix?, clipboard?, git_url?, declarations?, filepath?}`；`Declaration`（`crates/tabby-common/src/api/event.rs` · `struct Declaration` `+0`）`{filepath, body}`；`Message`（`crates/tabby-common/src/api/event.rs` · `struct Message` `+0`）`{role, content}`。

##### EventLogger 深入：接口契约、时间戳、分发与实现

这一节回答四个问题：`log` 和 `write` 分别由谁负责、一条事件记录里到底有什么、`Arc<dyn EventLogger>` 为什么能在多线程和 Axum 状态里共享、以及事件交给不同实现后会发生什么。它是理解 OSS 文件链路、EE 入库链路和 Hub 转发的公共基础。

**接口原文**（`crates/tabby-common/src/api/event.rs` · `trait EventLogger` `+0`）：

```rust
pub trait EventLogger: Send + Sync {
    fn log(&self, user: Option<String>, event: Event) {
        self.write(LogEntry {
            user,
            ts: timestamp(),
            event,
        })
    }
    fn write(&self, x: LogEntry);
}
```

逐部分拆开看：

| 语法或成员 | 当前含义 | 设计上的作用 |
|---|---|---|
| `pub trait EventLogger` | 公共事件日志接口，定义在 `tabby-common`，调用方与实现方都能依赖 | 把“产生什么事件”和“事件写到哪里”分开；补全、对话、HTTP 路由不必依赖具体文件或数据库 |
| `: Send + Sync` | 实现类型必须可跨线程转移，并可被多个线程通过 `&T` 共享 | 它能作为 Axum `State` 和多个 service 的共享依赖；实现内部可用 channel、`DbConn`、可克隆客户端等完成同步 |
| `fn log(&self, user, event)` | 有默认实现的便捷方法：补 `ts`，构造完整 `LogEntry`，再调用 `write` | 给“刚刚发生的新事件”使用；调用方不需要自己取时间 |
| `fn write(&self, x: LogEntry)` | 没有默认实现，是实现者唯一必须实现的方法；消费完整记录 | 给“已经带时间戳的记录”使用，尤其是组合分发、远程转发、重放和测试捕获 |
| `ts: timestamp()` | 在 `log` 调用时由本进程生成 Unix epoch 毫秒 | 同一条事件经过 `ComposedLogger` 或 Hub 时沿用同一个时间戳，不会因二次转发而变成两个时间 |
| 返回类型省略为 `()` | 不同步返回写入结果，也没有 `Result` 或 `async` | 调用方无法凭返回值知道文件写入、数据库提交或 RPC 是否成功；失败只能由实现自行记录、忽略或处理 |

这两个方法都没有泛型参数，也没有 `Self: Sized` 限制，因此 `EventLogger` 可以作为 trait object 使用。`Arc<dyn EventLogger>` 因而能在装配期选择 OSS、EE、组合或 Hub 实现，并在多个 service 与 Axum state 之间共享。`Send + Sync` 只保证类型可以安全共享，不会自动把内部的文件、数据库或网络操作变成非阻塞操作。

`timestamp`（`crates/tabby-common/src/api/event.rs` · `timestamp` `+0`）使用 `SystemTime::now().duration_since(UNIX_EPOCH)`，再取 `as_millis()`。因此 `ts` 是**从 1970-01-01 起算的毫秒数**，不是格式化日期字符串。它不是单调时钟，不保证严格递增或唯一；系统时钟回拨到 epoch 之前时，`expect("Time went backwards")` 会触发 panic。事件文件按天分区时使用的是另一个时间来源：`EventWriter` 用 `Utc::now()` 生成 `YYYY-MM-DD.json` 文件名，不能把 `ts` 与文件名日期当成同一套格式化逻辑。

**`LogEntry` 是 write 边界上的完整记录**（`crates/tabby-common/src/api/event.rs` · `struct LogEntry` `+0`）：

| 字段 | 类型 | 来源与语义 |
|---|---|---|
| `user` | `Option<String>` | 公共层只把它当可空字符串；HTTP 入口来自 `x-tabby-user` 请求头，补全/对话服务也可以显式传入。EE 入库时才尝试解析为数据库用户 rowid，解析失败等同于无有效用户 |
| `ts` | `u128` | 通常由 `log` 生成；直接调用 `write` 时由调用方提供。EE 把它写入 `user_events.created_at` 和补全统计的更新时间等字段 |
| `event` | `Event` | 结构化事件体，包含 `View`、`Select`、`Dismiss`、`Completion`、`ChatCompletion` 五种变体；不同变体决定后续写哪张表、更新哪些计数 |

`LogEntry` 派生了 `Serialize`、`Deserialize`、`Debug`、`Clone`，所以可以 JSON 序列化、调试输出，也可以在 `ComposedLogger` 中克隆后分发给两个实现。`Event` 使用 `#[serde(rename_all = "snake_case")]`，默认是外部标记枚举；一条没有 `view_id` 的 `View` 记录序列化后形态如下（示例时间和 ID 均为演示值）：

```json
{"user":null,"ts":1766000000000,"event":{"view":{"completion_id":"cmpl_demo","choice_index":0}}}
```

`Option` 字段上的 `skip_serializing_if = "Option::is_none"` 只作用于标了该属性的字段；`LogEntry.user` 没有这个属性，所以 `user=None` 仍会序列化为 `"user": null`，不会直接消失。

**`log` 与 `write` 的选择规则**：

| 场景 | 应调用 | 原因 |
|---|---|---|
| 路由或业务服务刚产生一条新事件 | `logger.log(user, event)` | 自动生成当前时间戳并构造 `LogEntry` |
| 实现一个新的日志目的地 | 实现 `write` | 这是 trait 唯一的必需方法；可同时接收新事件和已有时间戳的转发记录 |
| 包装器把同一记录复制给多个后端 | 在 `write` 中调用各后端的 `write` | 只保留一个 `ts`；若分别调用 `log`，每个后端会重新取时间，且包装器可能改变事件语义 |
| Hub/RPC 转发、消息重放、从旧记录恢复 | `write(entry)` | 保留原始 `user`、`ts` 和 `event`，避免把“转发时间”误记成“事件发生时间” |
| 测试只想验证业务是否记录了某事件 | 实现 `write` 并捕获 `LogEntry` | 能同时断言用户、事件体和调用方给出的时间戳；测试 double 不需要实现 `log` |

`log` 的默认实现只调用一次 `write`，不存在“`log` 自动落盘”或“`write` 再回调 `log`”的隐藏循环。实现者理论上可以覆盖 `log`，但常规扩展不应这样做，否则会破坏统一的时间戳和包装语义。

**运行时调用链**：

```mermaid
flowchart LR
    A["/v1/events 路由"] --> L["EventLogger::log<br/>生成 ts 并构造 LogEntry"]
    COMP["CompletionService"] --> L
    CHAT["Chat 路由 / EE AnswerService"] --> L
    L --> W["动态分发到 write(LogEntry)"]
    W --> F["EventService<br/>序列化并投递文件 channel"]
    W --> D["DbEventLogger<br/>按 Event 分支后台写 SQLite"]
    W --> COMBO["ComposedLogger<br/>同一 entry 顺序双写"]
    COMBO --> F
    COMBO --> D
    W --> H["WorkerClient<br/>后台发起 Hub write_log RPC"]
```

图中是不同装配形态下的可能路径，不表示每个进程都会同时经过所有实现。OSS 通常使用 `EventService`；EE 启用 Webserver 时，`serve` 会取得 Webserver 的 logger，而 `Webserver::new` 用 `ComposedLogger` 把传入的 OSS logger 与 `DbEventLogger` 组合起来。

**当前仓库中的实现**：

| 实现 | 位置 | `write` 的实际行为 | 用户与失败语义 |
|---|---|---|---|
| `EventService` | `crates/tabby/src/services/event.rs` · `impl EventLogger` · `write` `+0` | 先把完整 `LogEntry` 序列化成 JSON，再通过全局无界 channel 发给后台文件任务；后台按 UTC 日期打开/追加文件，约每 5 秒 flush | 序列化失败或 channel 发送失败只记录 `error!` 并丢弃；调用方不会收到错误。后台文件 I/O 的多处 `unwrap` 若失败会使该后台任务 panic |
| `DbEventLogger` | `ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger for DbEventLogger` · `write` `+0` | 先序列化 `entry.event`，再按五种事件分支；`View`/`Select`/`Dismiss` 后台累加 `user_completions`，有有效用户时再写 `user_events`；`Completion`/`ChatCompletion` 还要求必须有有效用户 | JSON 序列化失败只 `warn!` 后返回；数据库任务通过 `run_in_background` 启动，不 await、不重试，返回的 `anyhow::Result` 也不向调用方传播。无效用户 ID 会被 `get_user_id` 转成 `None` |
| `ComposedLogger<T1,T2>` | `crates/tabby-common/src/api/event.rs` · `impl EventLogger for ComposedLogger` · `write` `+0` | `logger1.write(x.clone())` 后 `logger2.write(x)`；只接收一次 `LogEntry`，两个后端共享同一 `ts` | 没有事务和错误聚合；普通内部错误由各实现自行处理。若第一个实现 panic，第二个实现不会执行 |
| `WorkerClient` | `ee/tabby-webserver/src/hub.rs` · `impl EventLogger` · `write` `+0` | 克隆 tarpc client，`tokio::spawn` 异步调用 `client.write_log(context, x)` | 不等待 RPC 结果；JoinHandle 和 RPC 返回值均被丢弃，没有调用方回执、重试或死信 |
| 测试 Mock | 例如 `ee/tabby-webserver/src/service/event_logger.rs` 的 `test_utils::MockEventLogger` | `write` 为空，不产生外部副作用 | 只用于测试装配；不能用它验证真实文件或数据库行为 |

EE 的用户规则需要特别区分，不能笼统说成“无用户全部丢弃”：

- `View`、`Select`、`Dismiss`：无论有没有有效用户，都会先尝试按 `completion_id` 更新补全统计；计数更新成功后，只有解析出有效用户 ID 时才额外插入 `user_events` 原始事件。
- `Completion`、`ChatCompletion`：解析不到有效用户时在 `write` 的同步阶段直接 `return`，连后台数据库任务都不会创建。
- `get_user_id`（`ee/tabby-webserver/src/service/event_logger.rs` · `get_user_id` `+0`）通过 `ID::new(id).as_rowid().ok()` 解析；`Some("invalid")` 与 `None` 在“无法得到用户”这一点上效果相同。

**一次 `view` 事件的完整路径**：

1. 客户端 POST `/v1/events`，请求头带可选 `x-tabby-user`，JSON 体包含 `"type":"view"`、`completion_id` 和 `choice_index`。
2. `log_event`（`crates/tabby/src/routes/events.rs` · `log_event` `+0`）把请求转换成 `Event::View`，随后调用 `logger.log(user, event)`。未知 `type` 不会进入 `log`，直接返回 `400 BAD_REQUEST`；已知类型成功调用后返回 `200 OK`。
3. 默认 `log` 生成一次 `ts`，得到 `LogEntry { user, ts, event }`，再调用当前 logger 的 `write`。
4. OSS 文件实现把整条记录序列化为一行 JSON 并送入 channel；EE 组合实现还会把同一条记录克隆给 DB 实现。
5. DB 实现为该 `completion_id` 增加 `views` 计数；计数更新成功且用户有效时，再向 `user_events` 插入 `kind=view` 的原始 JSON。
6. 路由在 `log` 返回后即返回 200。此时 OSS 可能仍在 channel/BufWriter 中，EE 数据库任务可能尚未被调度执行，因此 200 的准确含义是“事件已交给 logger 接口”，不是“已持久化并核验”。

**自定义实现示例**：下面的 `PrintLogger` 是零大小类型，自动满足 `Send + Sync`；只实现 `write` 即可同时支持 `log` 和直接转发已有 `LogEntry`。

```rust
use tabby_common::api::event::{Event, EventLogger, LogEntry};

struct PrintLogger;

impl EventLogger for PrintLogger {
    fn write(&self, entry: LogEntry) {
        println!("{} {:?}", entry.ts, entry.event);
    }
}

let logger = PrintLogger;
logger.log(Some("42".to_string()), Event::ChatCompletion {});
```

若把它放进 Axum state 或多个 service，通常再包一层 `Arc<dyn EventLogger>`；若实现内部需要可变状态，应使用 `Mutex`、channel 或其他并发安全结构，因为接口拿到的是 `&self`，不是 `&mut self`。`write` 会在 async handler 和补全流程中被同步调用，实现里不宜直接做长时间阻塞 I/O；现有实现采用“快速入队/后台任务”正是为了避免把磁盘或数据库延迟直接传给业务调用方。

**边界与修改时必须保持的语义**：

1. `log` 负责“新事件时间”，`write` 负责“接收完整记录”。转发已有记录时必须调用 `write`，不要重新 `log`，否则原始 `ts` 会丢失。
2. `ComposedLogger` 的两个后端共享同一 `LogEntry` 值和 `ts`；这是克隆字段而不是重新生成事件。
3. `EventLogger` 不是 `tracing` 的结构化日志接口：它记录的是补全、对话等业务事件，不负责日志级别、终端格式、OTLP 或 `RUST_LOG`。
4. 接口没有 `Result`，所以不能用 `logger.log(...)` 的正常返回证明文件、数据库或远端写入成功；需要可靠送达时必须另加确认、重试、死信和关闭时 drain，当前实现没有这些保证。
5. OSS 的无界 channel 在磁盘持续变慢时可能积压；EE/Hub 的后台任务没有统一的并发上限和优雅等待。进程退出时，未 flush 的 OSS 缓冲和未完成的 EE/Hub 任务不保证全部完成。
6. `Completion.prompt`、`segments.prefix/suffix/clipboard`、`Choice.text` 等字段可能包含源代码、剪贴板内容或生成文本。EventLogger 不做脱敏；新增后端、导出文件或外部分析系统时必须继续按敏感数据处理。
7. 新增 `Event` 变体时，除了公共枚举和 Serde 契约，还要同步检查 `DbEventLogger::write` 的穷尽匹配、事件类型映射、前端/客户端协议、统计口径、测试和本文档；只加枚举变体会在编译期或运行期暴露未处理分支。

**OSS 日志器**（`crates/tabby/src/services/event.rs`）：


```rust
// `crates/tabby/src/services/event.rs` · `create_event_logger` `+0`
pub fn create_event_logger() -> impl EventLogger + 'static { EventService }
// `crates/tabby/src/services/event.rs` · `impl EventLogger` · `write` `+0`
impl EventLogger for EventService {
    fn write(&self, x: LogEntry) {
        let json = match serdeconv::to_json_string(&x) {
            Ok(j) => j,
            Err(err) => { error!("Failed to serialize event into json {err}"); return; }
        };
        if let Err(err) = WRITER.send(json) {
            error!("Failed to write event to file: {err}");
        }
    }
}
// `crates/tabby/src/services/event.rs` · `WRITER`（lazy_static，UnboundedSender<String>）
//   tokio::spawn: loop { rx.recv → writer.write_line(content); None→break }
//   + interval 5s → writer.flush()
// `crates/tabby/src/services/event.rs` · `impl EventWriter` · `write_line` `+0`
//   write_line: fname = "%Y-%m-%d.json" (Utc::now)
//   文件名变 → flush 旧 → OpenOptions::new().create(true).append(true).open(dir.join(fname))
//   → BufWriter; write_all(format!("{content}\n"))
// `crates/tabby/src/services/event.rs` · `impl EventWriter` · `flush` `+0`：刷 BufWriter
```


**关键点**：写盘是**异步批量**（channel + 5s flush），不是每事件 fsync；`write_line` 按天分片、追加写；目录 `<TABBY_ROOT>/events`（`crates/tabby-common/src/path.rs` · `events_dir` `+0` `events_dir()`）。

**补全事件记录点**（`crates/tabby/src/services/completion.rs`）：


```rust
// `crates/tabby/src/services/completion.rs` · `impl CompletionService` · `generate` `+0`  generate 内
self.logger.log(request.user.clone(), Event::Completion {
    completion_id, language, prompt, segments: segments.cloned().map(into),
    choices: vec![Choice { index: 0, text: generated_text }],
    user_agent,
});
// `crates/tabby/src/services/completion.rs` · `impl CompletionService` · `generate_next_edit_suggestion` `+0`  generate_next_edit_suggestion 内 同，segments: None
// `crates/tabby/src/services/completion.rs` · `struct CompletionService` `+3`  CompletionService 字段 logger: Arc<dyn EventLogger>
```


**对话日志点**（`crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`）：


```rust
// `crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`  #[instrument(skip(state, request))]  chat_completions
// 流错误: warn!("Error happens during chat completion: {}") + 500
// OpenAIError::StreamError(content=="Stream ended") → break，否则 error!(...) + yield Err
// `crates/tabby/src/routes/chat.rs` · `chat_completions` `+39`  state.logger.log(user, LoggerEvent::ChatCompletion{});
```


`ChatState`（`crates/tabby/src/routes/chat.rs` · `struct ChatState` `+0`）`{ chat_completion, logger }`。

#### 2.3.4 事件日志——EE SQLite 链路

`create_event_logger(db)`（`ee/tabby-webserver/src/service/event_logger.rs` · `create_event_logger` `+0`）→ `DbEventLogger { db }`：

下面保留分支结构与关键执行顺序；为控制篇幅，`Select`/`Dismiss` 中与 `View` 重复的数据库调用以注释代替，逐行实现以源码为准。


```rust
// `ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger for DbEventLogger` · `write` `+0`
let Ok(event_json) = serde_json::to_string_pretty(&entry.event) else {
    warn!("Failed to convert event {entry:?} to JSON");
    return;
};
match entry.event {
    Event::View { completion_id, .. } => {
        let db = self.db.clone();
        run_in_background(async move {
            db.add_to_user_completion(entry.ts, &completion_id, 1, 0, 0).await?;
            if let Some(user) = get_user_id(entry.user) {
                db.create_user_event(user, EventKind::View.as_enum_str().into(), entry.ts, event_json).await?;
            }
            Ok(())
        });
    }
    Event::Select { completion_id, .. } => { /* views=0, selects=1, dismisses=0；用户事件可选 */ }
    Event::Dismiss { completion_id, .. } => { /* views=0, selects=0, dismisses=1；用户事件可选 */ }
    Event::Completion { completion_id, language, .. } => {
        let Some(user) = get_user_id(entry.user) else { return };
        let db = self.db.clone();
        run_in_background(async move {
            let user_db = db.get_user(user).await;
            let Ok(Some(user_db)) = user_db else {
                bail!("Failed to retrieve user for {user}")
            };
            db.create_user_completion(entry.ts, user_db.id, completion_id, language).await?;
            db.create_user_event(user, EventKind::Completion.as_enum_str().into(), entry.ts, event_json).await?;
            Ok(())
        });
    }
    Event::ChatCompletion { .. } => {
        let Some(user) = get_user_id(entry.user) else { return };
        let db = self.db.clone();
        run_in_background(async move {
            db.create_user_event(user, EventKind::ChatCompletion.as_enum_str().into(), entry.ts, event_json).await?;
            Ok(())
        });
    }
}
// `run_in_background`（同文件 `+0`）= tokio::spawn(future)，不 await JoinHandle。
// `get_user_id`（同文件 `+0`）= user.and_then(|id| ID::new(id).as_rowid().ok())。
```


**user_events 表**（`ee/tabby-db/src/user_events.rs`）：`UserEventDAO { id, user_id, kind, created_at: DateTime<Utc>, payload: Vec<u8> }`；`create_user_event` L20 `INSERT INTO user_events(user_id, kind, created_at, payload)`；`list_user_events` L44（created_at 范围 + user_id IN，paged）；`delete_user_events_before_three_months` L77 `DELETE WHERE created_at < now-3months`。

**user_completions 表**（`ee/tabby-db/src/user_completions.rs`）：`UserCompletionDAO { user_id, completion_id, language, views, selects, dismisses, created_at, updated_at }`；`create_user_completion` L34 `INSERT(user_id, completion_id, language, created_at)`；`add_to_user_completion` L58 `UPDATE SET views=views+?, selects=..., dismisses=..., updated_at=? WHERE completion_id=?`。

**EventKind**（`ee/tabby-schema/src/schema/user_event.rs` · `enum EventKind` `+0`）：`Completion, ChatCompletion, Select, View, Dismiss`。

#### 2.3.5 `/v1/events` 路由

`log_event`（`crates/tabby/src/routes/events.rs` · `log_event` `+0`）：


```rust
pub async fn log_event(
    State(logger): State<Arc<dyn EventLogger>>,
    TypedHeader(user): TypedHeader<MaybeUser>,      // x-tabby-user
    Query(params): Query<HashMap<String, String>>,
    Json(req): Json<LogEventRequest>,
) -> StatusCode {
    let event = match req.event_type.as_str() {
        "view" => Event::View { completion_id, choice_index, view_id },
        "select" => Event::Select { completion_id, choice_index,
            kind: params.get("select_kind").and_then(|k| if k=="line" {Some(Line)} else {None}),
            view_id, elapsed },
        "dismiss" => Event::Dismiss { ... },
        _ => return StatusCode::BAD_REQUEST,      // 未知 type → 400
    };
    logger.log(user.0, event);
    StatusCode::OK
}
```


**`MaybeUser`**（`crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0`）：`impl FromRequestParts` 读 `x-tabby-user`（`USER_HEADER_FIELD_NAME`，`crates/tabby-common/src/constants.rs` · `Const:USER_HEADER_FIELD_NAME` `+0`），无头→`None`；header 值不是合法 UTF-8 时会触发 `expect("User email is always a valid string")`，不是返回普通鉴权错误。

#### 2.3.6 指标 `/metrics`

`routes::metrics::metrics`（`crates/tabby/src/routes/metrics.rs` · `metrics` `+0`）：`state.render()`。装配（`crates/tabby/src/routes/mod.rs` · `run_app` `+0` `run_app`）：`PrometheusMetricLayer::pair()` L15 → `api.layer(CorsLayer::permissive()).layer(prometheus_layer).route("/metrics", GET metrics)`。由 `axum::serve` 提供。

#### 2.3.7 匿名遥测

`usage.rs`：`USAGE_API_ENDPOINT` L13 `"https://app.tabbyml.com/api/usage"`；`UsageTracker::new` L21 首启写 `usage_anonymous_id`（`crates/tabby-common/src/path.rs` · `usage_id_file` `+1` `usage_id_file()`=TABBY_ROOT/usage_anonymous_id）+ `InfoMessage` TELEMETRY + Welcome；`capture` L48 `POST {distinct_id, event, properties}.send().await.ok()`（错误忽略）；`TRACKER` lazy L74：`TABBY_DISABLE_USAGE_COLLECTION` 存在→None else Some；`pub capture` L84。`start_heartbeat`（`crates/tabby/src/serve.rs` · `start_heartbeat` `+0`）`tokio::spawn` loop `capture("ServeHealth", &state)` + `sleep(3000s)`。

#### 2.3.8 llama-server stderr 收集

`supervisor.rs`：spawn 循环读 stderr 行（跳过含 `GET /health`），`error_lines: VecDeque` cap 100；进程退出非 0 → `warn!("llama-server <{}> exited with status code {}, args: `{}`")`；`retry_count==0` → `eprintln` `Recent llama-cpp errors:` + 逐行；`analyze_error_message` 命中 → `InfoMessage("ERROR", BoldRed, solution).print()` + break。`retry_count>=5 && initial_time<60s` → `eprintln` fatal + `exit(1)`；否则 `retry_count+=1`、`warn!("Attempting to restart the llama-server...")`、sleep 1s、重启。`start()` L177：no_proxy 客户端 GET `/health` timeout 1s 循环直到成功。

**`analyze_error_message`**（`crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0`）：`cudaMalloc` → CUDA 建议；`x86/x86_64` + `Illegal instruction` + 无 AVX2 → 下载兼容二进制建议。

#### 2.3.9 下载进度条与完整性日志

`tabby-download/src/lib.rs`：`download_model_impl` L70 全片存在+`prefer_local_file`→Ok；存在→`info!("Checking model integrity..")` L99 + HashChecker 逐片，全过→Ok，否则 `warn!("Checksum doesn't match for <{}/{}>, re-downloading...")` L115；URL None→`bail!("No download URLs available for <{}/{}>")`；重试 `ExponentialBackoff::from_millis(100).map(jitter).take(2)` L147；`download_file` L166 `WrappedBar::new` + `HTTPSHandler::get`；HttpError→`bail!("Fetching '{name}' failed: Server returned {code} HTTP status")`；`fs::rename(tmp, fullpath)`。`download_model` L199 `handler=|err| panic!("Failed to fetch model '{model_id}' due to '{err}'")`。

`aim-downloader/src/bar.rs`：`WrappedBar::new(total, url, silent)` L64 读 env `AIM_PROGRESSBAR_MESSAGE_FORMAT`/`PROGRESS_CHARS`/`TEMPLATE`/`DOWNLOADED_MESSAGE`/`UPLOADED_MESSAGE`（默认 `"🎯 Transferring {url}"`、`"{msg}\n{spinner:.cyan} {elapsed_precise} ▕{bar:.white}▏ {bytes}/{total_bytes} {bytes_per_sec} ETA {eta}."`、`"🎯 Downloaded {input} to {output}"`）；`silent=false`→`construct_progress_bar(ProgressBar, ProgressDrawTarget::hidden)`；`set_length` L94：len<1MiB→`silent=true`；`!silent`→`set_draw_target(stderr)`+`set_length`；`finish_download` L113 / `finish_upload` L130。

#### 2.3.10 终端提示与 spinner

`terminal.rs`：`HeaderFormat`（BoldWhite/BoldBlue/BoldYellow/BoldRed/Blue）ANSI 前缀；`InfoMessage::new(header, fmt, lines)`；`print()`→`eprintln("\n{}\n")`；`to_string` 拼 `"  {header}\n\n" + "  " + lines`。`crates/tabby/src/serve.rs` · `try_run_spinner` `+0` `try_run_spinner`：prod→`Spinner Dots "Starting..."` stdout `stop_on(rx)`；非 prod→`debug!("Starting server, this might take a few minutes...")`。`run_app`（`crates/tabby/src/routes/mod.rs` · `run_app` `+0`）打印 banner `📄 Version {env!("CARGO_PKG_VERSION")}` + `🚀 Listening at http://{address}`（`println!`）。

### 2.4 字段、转换、状态、持久化与响应

| 数据 | 类型/格式 | 转换与持久化 | 锚点 |
|---|---|---|---|
| `LogEntry` | `{user: Option<String>, ts: u128, event: Event}` | OSS：`serdeconv::to_json_string`（JSONL）；EE：`event` 单独 `serde_json::to_string_pretty` | `crates/tabby-common/src/api/event.rs` · `struct LogEntry` `+0` |
| `ts` | u128 毫秒 | `SystemTime::now().duration_since(UNIX_EPOCH).as_millis()` | `crates/tabby-common/src/api/event.rs` · `timestamp` `+0` |
| `user` | Option<String> | 来自 `x-tabby-user` 头；EE 转 rowid（`ID::new().as_rowid()`），无效→None | `crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0`, `ee/tabby-webserver/src/service/event_logger.rs` · `get_user_id` `+0` |
| `Event` 序列化 | snake_case + Option skip | 写文件/库时序列化；EE 存 `payload: Vec<u8>` | `crates/tabby-common/src/api/event.rs` · `enum Event` `+0` |
| `user_events.payload` | `Vec<u8>` | 事件 JSON pretty 字节 | `user_events.rs` |
| `user_completions` 计数 | i32 | `views/selects/dismisses` 递增 | `ee/tabby-db/src/user_completions.rs` · `impl DbConn` · `add_to_user_completion` `+0` |
| `/metrics` | Prometheus 文本 | `PrometheusHandle.render()` | `crates/tabby/src/routes/metrics.rs` · `metrics` `+0` |
| 遥测 payload | JSON | `{distinct_id, event, properties}` POST | `crates/tabby-common/src/usage.rs` · `capture` `+0` |

### 2.5 开发图：日志系统结构（mermaid）


```mermaid
flowchart TD
    subgraph P["进程"]
        MAIN[main.rs::main]
        TRACER[otel::init_tracing_subscriber]
        FMT[fmt layer 文件+行号]
        OTLP[OpenTelemetry layer]
        RUSTLOG[RUST_LOG 追加]
    end
    subgraph E["事件日志"]
        ROUTE[routes::events::log_event]
        EVENT[api::event LogEntry]
        OSS[services::event::EventService]
        EE[ee service::event_logger::DbEventLogger]
        FILE[(events/&lt;date&gt;.json)]
        DB[(SQLite user_events / user_completions)]
    end
    subgraph M["指标与遥测"]
        METRICS[routes::metrics::metrics]
        USAGE[usage::capture]
        HEART[serve::start_heartbeat]
    end
    subgraph S["子进程与下载"]
        LLAMA[LlamaCppSupervisor 收 stderr]
        BAR[WrappedBar 进度条]
    end

    MAIN --> TRACER --> FMT & OTLP
    RUSTLOG --> FMT
    ROUTE --> EVENT
    EVENT --> OSS --> FILE
    EVENT --> EE --> DB
    METRICS -->|Prometheus| /metrics
    USAGE -->|POST| app.tabbyml.com
    HEART --> USAGE
    LLAMA -->|诊断+重启| analyze_error_message
    BAR -->|stderr| 终端
```


### 2.6 分支、失败处理与必须保持的规则

**必须保持的规则**（改动时不可破坏）：

1. **`init_tracing_subscriber` 必须在任何日志之前**——否则日志不出现；返回的 `OtelGuard` 必须保持存活（绑定到 `_guard`）。
2. **fmt layer 恒开**——去掉会导致无终端日志，排障靠不住；`with_file/with_line_number` 是刻意的（可跳源码）。
3. **`RUST_LOG` 是追加不是覆盖**——`{dirs},{env}`；别改成覆盖，否则非 prod 的 debug 日志会丢。
4. **默认级别随 `prod` feature 变**——OSS 构建默认 debug、生产构建默认 info；改级别必须同时考虑两臂。
5. **`fatal!` 用于一切不可恢复错误**——`error!` + `exit(1)`，保证日志有记录、进程不带病退出。
6. **事件 `type` 白名单是硬约束**——未知 type 返回 400，不要静默吞。
7. **EE 链路 `Completion`/`ChatCompletion` 必须要求用户**——无用户就丢弃，别「宽松处理」写匿名事件（会污染用户维度分析）。
8. **事件写盘是异步批量、5s flush**——不要改成每事件 fsync（会显著拖慢 `/v1/events`）；但知道 flush 延迟，分析时按分钟粒度。
9. **`llama-server` stderr 只保留 100 行**——`VecDeque` cap，防止内存无限增长。
10. **下载进度条 <1MiB 静默**——保持，否则小文件刷屏。
11. **转发已有事件必须走 `write(LogEntry)`**——`log` 只用于新事件；Hub、ComposedLogger 和重放场景不能重新生成 `ts`。
12. **不要把 `write` 的正常返回当成持久化成功**——它没有 `Result`；OSS channel、EE/Hub 后台任务都可能在调用返回后失败或尚未完成，改变可靠性语义时必须同时修改调用方与文档。

**失败处理汇总**：

| 失败点 | 处理 | 结果 |
|---|---|---|
| `color_eyre::install` | `expect` | 崩溃 |
| OTel exporter build | `unwrap` | 崩溃（`--otlp-endpoint` 非法） |
| OTel 导出失败 | batch exporter 忽略 | 丢 trace，服务正常 |
| OTel shutdown 失败 | `eprintln` | 仅提示 |
| 事件序列化失败（OSS） | `error!` + return | 该事件丢弃 |
| 事件写 channel 失败 | `error!` + return | 该事件丢弃 |
| 事件 JSON 失败（EE） | `warn!` + return | 该事件丢弃 |
| EE `get_user` 失败 | `bail` | 事件不写库 |
| EE/Hub 后台任务失败 | `tokio::spawn` 的 JoinHandle 被丢弃 | 调用方无感知，无重试、无死信；进程退出时也不等待任务排空 |
| `/v1/events` 未知 type | `BAD_REQUEST` | 400 |
| `llama-server` 退出 | 收 stderr + 诊断 + 重启 | 5 次/60s → `exit(1)` |
| 下载校验失败 | `warn!` + 重下 | 重下该分片 |
| 下载失败 | `bail!`/`panic!` | 启动失败 |
| 遥测 POST 失败 | `.ok()` 忽略 | 静默 |
| `axum::serve` 错误 | `fatal!` | `error!` + `exit(1)` |

### 2.7 配置表与对照表

**级别配置**：

| 场景 | 默认级别 | 覆盖方式 |
|---|---|---|
| `prod` feature 构建 | `tabby=info,otel=debug,http_api_bindings=info,llama_cpp_server=info` | `RUST_LOG` |
| 非 prod 构建 | `tabby=debug,otel=debug,http_api_bindings=debug,llama_cpp_server=debug` | `RUST_LOG` |
| 未匹配前缀 | `WARN`（`with_default_directive`） | 同 |

**通道对照**：

| 通道 | 生产者 | 消费者 | 持久化 | 是否默认开 |
|---|---|---|---|---|
| 结构化日志 | `tracing` | 终端 / OTLP | 无（需重定向） | 是（级别随构建） |
| 事件日志 | IDE 扩展 → `/v1/events` | 文件 / SQLite | OSS 文件 / EE 表 | 是 |
| 指标 | Prometheus 中间件 | `/metrics` | 无 | 是 |
| 遥测 | `usage::capture` | app.tabbyml.com | 外部 | 是（可关） |
| llama stderr | `llama-server` | 主进程收集 | 无（只诊断） | 是 |
| 下载进度 | 下载器 | stderr | 无 | 条件（交互） |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|---|---|---|
| fmt layer 恒开、无文件 sink | 读 `otel.rs` + grep `tracing_appender` | ✅ 无 `tracing_appender` |
| `RUST_LOG` 追加逻辑 | 读 `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+24` | ✅ |
| 默认级别两臂 | 读 `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+18` | ✅ |
| 事件 `type` 白名单 + 400 | 读 `routes/events.rs` | ✅ |
| `log` 默认生成一次 `ts`，`write` 是唯一必需方法；`ComposedLogger` 顺序双写 | 读 `crates/tabby-common/src/api/event.rs` · `trait EventLogger`、`timestamp`、`impl EventLogger for ComposedLogger` · `write` | ✅ 源码核对；未做故障注入 |
| EE 用户分支与后台写入 | 读 `ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger` · `write` | ✅ 源码核对；未跑真实 SQLite |
| OSS JSONL 5s flush 批量 | 读 `services/event.rs` | ✅ |
| EE 两表写入 | 读 `ee/tabby-webserver/src/service/event_logger.rs` | ✅ |
| `user_completions` 计数递增 | 读 `ee/tabby-db/src/user_completions.rs` · `impl DbConn` · `add_to_user_completion` `+0` | ✅ |
| `x-tabby-user` 头 | 读 `crates/tabby-common/src/constants.rs` · `Const:USER_HEADER_FIELD_NAME` `+0` + `crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0` | ✅ |
| llama stderr 100 行 + 诊断 | 读 `supervisor.rs` | ✅ |
| 下载进度条 <1MiB 静默 | 读 `crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `set_length` `+0` | ✅ |
| 遥测端点 + 可关闭 | 读 `crates/tabby-common/src/usage.rs` · `Const:USAGE_API_ENDPOINT` `+0` | ✅ |

> 注：事件日志文件与 `/metrics` 的**运行期行为**本机已通过 `curl /v1/health` 与 `curl /metrics` 验证（`docs/readme.md` 记录端口 9080 实例）；事件文件本机 `~/data/tabby/data/events/` 存在。未在本机验证 EE 分支（本机是 OSS 构建）。

### 3.2 已知缺口和待验证事项

- [ ] **无请求访问日志中间件**：`run_app` 无 access-log layer；HTTP 请求的「谁、何时、什么 URL、多少 ms」没有独立日志，只能靠 `/metrics` 看聚合。是否要加取决于运维需求。
- [ ] **结构化日志不落文件**：需 `tracing_appender`（或重定向 stdout/stderr）才能持久化；当前终端日志随进程销毁。
- [ ] **EE 分支未实测**：本机 OSS 构建，`DbEventLogger` 写入行为只回源码，未跑真实 SQLite。
- [ ] **`RUST_LOG` 与 `otlp_endpoint` 组合未实测**：OTLP 导出未接真实采集器验证 trace 上报。
- [ ] **`select_kind` 只认 `line`**：其它值静默变 `None`（`kind` 缺失），无告警——可能掩盖前端传错值。
- [ ] **遥测关闭开关只在构建期判断**：`TABBY_DISABLE_USAGE_COLLECTION` 在 `TRACKER` lazy 初始化时读一次，运行中改无效。

### 3.3 修改联动清单、源码索引与关联文档

**改动任一源码需同步考虑**：

| 改动点 | 联动 |
|---|---|
| 改日志级别默认 | `otel.rs` 两臂 + `RUST_LOG` 文档 |
| 加日志文件 sink | `otel.rs` + `Cargo.toml`（`tracing_appender`）+ 发布产物 |
| 改事件 `type` 白名单 | `routes/events.rs` + `api/event.rs` + 客户端契约 |
| 改事件落盘 | `services/event.rs` + `event_logger.rs`（EE）+ DB 迁移 |
| 改 `EventLogger` 契约、时间戳或新增 `Event` 变体 | `api/event.rs` + OSS/EE/Hub/测试实现 + 所有 `match Event` 分支 + 事件产生点与客户端协议 + 统计口径 + 本文档 |
| 改事件转发或双写 | `ComposedLogger`、`WorkerClient`、Hub `write_log` 服务端；保留原始 `LogEntry.ts`，并检查失败与关闭时排空语义 |
| 改 `user_completions` 计数语义 | `user_completions.rs` + 数据分析口径 |
| 改遥测 | `usage.rs` + `start_heartbeat` |
| 改 llama 诊断规则 | `supervisor.rs` `analyze_error_message` |

**源码索引**（`文件:函数:绝对行号`）：

| 文件 | 函数/项 | 行号 |
|---|---|---|
| `crates/tabby/src/main.rs` | `main` | `:53` |
| `crates/tabby/src/main.rs` | `fatal!` 宏 | `:77` |
| `crates/tabby/src/otel.rs` | `resource` | `:19` |
| `crates/tabby/src/otel.rs` | `init_tracer_provider` | `:31` |
| `crates/tabby/src/otel.rs` | `init_tracing_subscriber` | `:52` |
| `crates/tabby/src/otel.rs` | `OtelGuard` | `:92` |
| `crates/tabby/src/routes/events.rs` | `log_event` | `:28` |
| `crates/tabby/src/routes/metrics.rs` | `metrics` | `:6` |
| `crates/tabby/src/routes/mod.rs` | `run_app` | `:14` |
| `crates/tabby/src/services/event.rs` | `EventWriter` | `:50` |
| `crates/tabby/src/services/event.rs` | `EventService::write` | `:105` |
| `crates/tabby/src/services/event.rs` | `create_event_logger` | `:121` |
| `crates/tabby/src/services/completion.rs` | `generate` | `:358` |
| `crates/tabby/src/services/completion.rs` | `generate_next_edit_suggestion` | `:441` |
| `crates/tabby/src/routes/chat.rs` | `chat_completions` | `:44` |
| `crates/tabby-common/src/api/event.rs` | `LogEventRequest` | `:5` |
| `crates/tabby-common/src/api/event.rs` | `Event` | `:34` |
| `crates/tabby-common/src/api/event.rs` | `LogEntry` | `:107` |
| `crates/tabby-common/src/api/event.rs` | `timestamp` | `:113` |
| `crates/tabby-common/src/api/event.rs` | `EventLogger` trait | `:122` |
| `crates/tabby-common/src/api/event.rs` | `ComposedLogger` | `:133` |
| `crates/tabby-common/src/constants.rs` | `USER_HEADER_FIELD_NAME` | `:1` |
| `crates/tabby-common/src/axum.rs` | `MaybeUser` | `:7` |
| `crates/tabby-common/src/usage.rs` | `USAGE_API_ENDPOINT` | `:13` |
| `crates/tabby-common/src/usage.rs` | `UsageTracker::new` | `:21` |
| `crates/tabby-common/src/usage.rs` | `capture` | `:84` |
| `crates/tabby-common/src/usage.rs` | `TRACKER` lazy | `:74` |
| `crates/tabby-common/src/path.rs` | `events_dir` | `:52` |
| `crates/tabby-common/src/path.rs` | `usage_id_file` | `:33` |
| `crates/tabby-common/src/terminal.rs` | `InfoMessage` | — |
| `crates/tabby/src/serve.rs` | `start_heartbeat` | `:370` |
| `crates/tabby/src/serve.rs` | `try_run_spinner` | `:428` |
| `crates/llama-cpp-server/src/supervisor.rs` | `start` | `:177` |
| `crates/llama-cpp-server/src/supervisor.rs` | `analyze_error_message` | `:200` |
| `crates/tabby-download/src/lib.rs` | `download_model_impl` | `:70` |
| `crates/tabby-download/src/lib.rs` | `download_model` | `:196` |
| `crates/aim-downloader/src/bar.rs` | `WrappedBar::new` | `:64` |
| `crates/aim-downloader/src/bar.rs` | `set_length` | `:94` |
| `ee/tabby-webserver/src/service/event_logger.rs` | `create_event_logger` | `:12` |
| `ee/tabby-webserver/src/service/event_logger.rs` | `DbEventLogger::write` | `:21` |
| `ee/tabby-db/src/user_events.rs` | `UserEventDAO` | `:11` |
| `ee/tabby-db/src/user_events.rs` | `create_user_event` | `:20` |
| `ee/tabby-db/src/user_completions.rs` | `UserCompletionDAO` | `:11` |
| `ee/tabby-db/src/user_completions.rs` | `add_to_user_completion` | `:58` |
| `ee/tabby-schema/src/schema/user_event.rs` | `EventKind` | `:9` |

**关联文档**：

- `docs/topics/topic-serve-startup.md` —— 启动链路（`init_tracing_subscriber` 是启动第 ② 步；事件路由是启动装配的 `/v1/events`）。
- `docs/topics/topic-model-download.md` —— 下载的进度条与完整性日志（`download_model_impl`/`WrappedBar`）。
- `docs/readme.md` —— 本机安装/运维/端口实测（含 `curl /metrics` 与 `events/` 目录）。

---

## 4. 加深门禁自检（成稿前四维）

- **新手能学会**：§0.1 用一张「四通道」表先讲清这个项目有哪几类日志、各自记什么、怎么读；§1 用生产流程与真实例子（终端日志、事件 JSONL、EE 表、`/metrics`、llama 诊断）展示「怎么用、会得到什么」。
- **高手能参考**：§2.3 逐条给符号+偏移锚点到函数体（`crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+0` 初始化、`crates/tabby-common/src/api/event.rs` · `trait EventLogger` `+0` 与 `struct LogEntry` `+0`、`ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger for DbEventLogger` · `write` `+0` 五分支入库、`supervisor.rs` stderr 收集、`crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `set_length` `+0` 静默）；§2.6 给 12 条「必须保持的规则」。
- **业务讲得细**：§1.1-1.4 讲清事件日志的真实入口（`/v1/events` + `x-tabby-user`）、三种 type 的行为与失败表现（未知 type→400）、无有效用户时 `Completion`/`ChatCompletion` 丢弃而 `View`/`Select`/`Dismiss` 只跳过用户事件、重复上报累加计数、5s flush 延迟。
- **技术讲得细**：§2.4 字段表（`LogEntry`/`ts`/`user`/`payload`/计数）、§2.7 通道对照表；§2.3 讲清 OSS 与 EE 两条链路的差异、`RUST_LOG` 追加 vs 覆盖、默认级别两臂。
