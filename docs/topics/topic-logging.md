# 专题：日志相关（这个项目里记录日志的内容与机制）

> **代码基准**：`adrian@7d7bf73`（2026-12-17 复核；相对 `3424897` 无日志通道相关改动，仅把代码基准推进到当前 HEAD）。
> **范围**：覆盖 Tabby 主进程与各子进程**产生的全部日志**——① Rust 结构化日志（`tracing`，含文件/行号、级别、`RUST_LOG` 控制、OTLP 导出）；② 事件日志（`/v1/events` 上报的补全/对话用户行为事件，走「OSS 文件 JSONL」或「EE SQLite」两条链路）；③ Prometheus `/metrics`；④ 匿名用量遥测（`usage`）；⑤ `llama-server` 子进程 stderr 的收集、诊断与重试；⑥ 模型下载的进度条与完整性日志；⑦ 启动/下载子命令的用户可见提示（banner、InfoMessage、spinner）。**不覆盖**：HTTP 请求的访问日志中间件（项目无独立的 access-log 中间件，见 §3.2）、LLM 推理服务自身（`http_api_bindings` 等）的内部日志细节、前端 IDE 扩展的日志、数据库表内容的业务含义。
> **术语约定**：OSS = 开源构建（`cargo build`，无 `ee` feature）；EE = 企业版（`cargo build --features ee`，对应 `tabby_webserver` crate）；`prod` feature = 生产构建特性（`cfg!(feature = "prod")`，影响默认日志级别与启动 spinner）；TABBY_ROOT = 数据根目录（默认 `~/.tabby`，可用 `TABBY_ROOT` 覆盖）；事件日志 = 由客户端（IDE 扩展）主动 POST 到 `/v1/events` 的行为事件，与「服务端结构化日志」是两套东西。

---

## 0. 结论速览

### 0.1 这个项目现在会记录哪些日志

这个项目不是「一套日志」，而是**四条并行、互不相同的记录通道**，各自服务不同对象：

| 通道 | 记录什么 | 谁写 | 写到哪 | 怎么读 |
|---|---|---|---|---|
| **① 结构化日志** | 服务运行状态：错误、警告、调试信息（含文件+行号） | Tabby 主进程（`tracing`） | 标准输出/错误（终端），可选 OTLP 导出 | 看终端，或接 OTLP 采集器 |
| **② 事件日志** | 用户行为：补全被查看/选中/放弃、对话完成 | IDE 扩展 POST `/v1/events` | OSS：`<TABBY_ROOT>/events/YYYY-MM-DD.json`；EE：SQLite 表 | 读 JSONL 文件 / 查 `user_events`、`user_completions` 表 |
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

**适用范围**：所有 `tabby serve` / `tabby download` 运行形态（OSS 与 EE）。**不做什么**：不实现请求访问日志（无中间件）；不持久化结构化日志到文件；不记录 LLM 推理服务内部日志；不做日志脱敏或审计（匿名遥测仅统计事件名，不含用户输入）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 说明 |
|---|---|---|
| 运维 / 开发者 | 看日志排障的人 | 看终端结构化日志；用 `RUST_LOG` 调级别 |
| IDE 扩展 / 编辑器插件 | 事件日志的生产者 | 用户在编辑器里补全/对话，扩展 POST `/v1/events` |
| 数据/分析人员 | 事件日志的消费者 | 读 `<TABBY_ROOT>/events/*.json` 或查 EE 表 |
| Prometheus 抓取器 | 指标消费者 | 周期性 GET `/metrics` |
| 外部遥测服务 | 匿名用量消费者 | `https://app.tabbyml.com/api/usage` |
| `llama-server` 子进程 | 被监控进程 | 其 stderr 由主进程收集，用于诊断 |
| 下载器 | 进度条消费者 | 下载模型时 stderr 绘制进度 |

**真实入口**：

- **结构化日志**：进程启动即写（无需触发）；级别由 `RUST_LOG` / 构建决定。
- **事件日志**：客户端 `POST /v1/events`，`Content-Type: application/json`，体为 `{ "type": "view"|"select"|"dismiss", "completion_id": "...", "choice_index": 0, ... }`；`x-tabby-user` 请求头可选。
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

### 1.3 输入、处理环节、输出与接收方

| 环节 | 输入 | 处理 | 输出 | 接收方 |
|---|---|---|---|---|
| ② 日志初始化 | `--otlp-endpoint`(隐藏)、`RUST_LOG`、构建 feature | 建 fmt layer + 可选 OTel layer；`EnvFilter` | 结构化日志流 | 终端 / OTLP 采集器 |
| ③ 运行日志 | 各组件 | `tracing::info!/warn!/error!/debug!` | 带级别/文件/行号文本 | 终端 |
| ⑤ 事件上报 | HTTP POST `/v1/events` | `log_event` 解析 + 构造 `Event` | 201 / 400 | IDE 扩展 |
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
| `POST /v1/events` 正常 | 构造 Event + write | 201；OSS 写文件 / EE 写库 |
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
```bash
RUST_LOG=tabby=trace tabby serve --model Qwen2.5-Coder-1.5B --port 9080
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

输出（终端，含文件+行号）：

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
DEBUG tabby::serve: Starting server, this might take a few minutes...
INFO  llama_cpp_server::supervisor: ... Waiting for llama-server to start...
DEBUG tabby::services::completion: ...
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

`RUST_LOG=tabby=trace` 把 `tabby` 前缀模块提到 trace，其余仍按默认。进程退出前 `OtelGuard` 触发 `shutdown`（无 OTLP 时为空操作）。

**例 2：看事件日志文件（OSS）**

IDE 扩展上报一个 `view` 事件后，`<TABBY_ROOT>/events/2026-12-08.json` 追加一行：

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
```json
{"user":null,"ts":1733642400000,"event":{"type":"view","completion_id":"abc123","choice_index":0}}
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

`ts` 是毫秒时间戳（`timestamp()`），`user` 取 `x-tabby-user` 头（缺失为 null），`event.type` 是原始上报的 type。文件按天分片（`YYYY-MM-DD.json`），主进程每 5s 批量 flush。

**例 3：查 EE 表（企业版）**

EE 下同一 `view` 事件会：`UPDATE user_completions SET views=views+1, updated_at=? WHERE completion_id='abc123'`；若带 `x-tabby-user: alice`，另 `INSERT INTO user_events(user_id, kind, created_at, payload) VALUES(...)`（kind=`View`，payload 是事件 JSON 的 pretty 文本）。无 `x-tabby-user` 时 `view` 仍更新计数，但**不写** `user_events`；`completion`/`chat_completion` 无用户则整个事件丢弃。

**例 4：看指标**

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
```bash
curl -s http://127.0.0.1:9080/metrics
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
| `TABBY_DISABLE_USAGE_COLLECTION` | 空（启用） | 非空→不建 `UsageTracker` | `crates/tabby-common/src/usage.rs` · `struct Payload` `+6` |
| `TABBY_ROOT` | `~/.tabby` | 事件日志目录根 | `path.rs` |
| `TABBY_DOWNLOAD_HOST` / `TABBY_HUGGINGFACE_HOST_OVERRIDE` | huggingface.co / 无 | 下载源 | `crates/tabby-download/src/lib.rs` · `get_download_host` `+0` |
| `AIM_PROGRESSBAR_MESSAGE_FORMAT` 等 | 见代码 | 进度条格式 | `crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `new` `+0` + |
| `TABBY_MCP_TOKEN` | 无 | 非空才挂 MCP | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+2` |

**依赖**：`tracing`/`tracing-subscriber`/`tracing-opentelemetry`/`opentelemetry`/`opentelemetry_sdk`/`opentelemetry-otlp`/`opentelemetry-semantic-conventions`（`crates/tabby/Cargo.toml:40-46`）。**无 `tracing_appender`**（无文件 sink）。

### 2.3 真实调用链与关键源码锚点

#### 2.3.1 结构化日志初始化（`otel.rs`）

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

**关键点**：fmt layer **恒在**（终端日志永远有，与 OTLP 无关）；`with_file`/`with_line_number` 让日志带源码位置；`EnvFilter::DEFAULT_ENV` = `RUST_LOG`，**追加**而非覆盖（`{dirs},{env}`）；默认兜底 `WARN`（`with_default_directive`，但 parse_lossy 后的 dirs 已含各 crate 级别，所以兜底只在未匹配前缀时生效）。

**`init_tracer_provider`**（`crates/tabby/src/otel.rs` · `init_tracer_provider` `+0`）：`SpanExporter::builder().with_tonic().with_endpoint(endpoint).with_timeout(3s).build().unwrap()`；采样 `ParentBased(TraceIdRatioBased(1.0))`（全部采样）；`RandomIdGenerator`；`Resource{SERVICE_NAME=CARGO_PKG_NAME, SERVICE_VERSION=CARGO_PKG_VERSION, DEPLOYMENT_ENVIRONMENT_NAME="develop"}`；`with_batch_exporter(exporter, runtime::Tokio)`。

**`OtelGuard::drop`**（`crates/tabby/src/otel.rs` · `impl Drop` · `drop` `+0`）：`tracer_provider.shutdown()`，Err → `eprintln!("{err:?}")`。

#### 2.3.2 `fatal!` 宏（`crates/tabby/src/main.rs` · `macro fatal` `+0`）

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
```rust
macro_rules! fatal {
    ($msg:literal $(,)?) => { tracing::error!($msg); std::process::exit(1) };
    ($msg:literal, $($arg:tt)*) => { tracing::error!($msg, $($arg)*); std::process::exit(1) };
}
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

**用途**：`serve` 期不可恢复错误（如 `axum::serve` 返回 Err）走 `fatal!`，先 `error!` 再退出，保证「日志有记录、进程不残留」。

#### 2.3.3 事件日志——OSS 文件链路

**事件协议**（`crates/tabby-common/src/api/event.rs`）：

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
```rust
// `crates/tabby-common/src/api/event.rs` · `struct LogEventRequest` `+0`  LogEventRequest (POST /v1/events 请求体)
pub struct LogEventRequest {
    #[serde(rename = "type")] pub event_type: String,  // "view"|"select"|"dismiss"
    pub completion_id: String,
    pub choice_index: usize,
    #[serde(skip_serializing_if = "Option::is_none")] pub view_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")] pub elapsed: Option<u128>,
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

`Event` 枚举（`crates/tabby-common/src/api/event.rs` · `enum Event` `+0`，serde snake_case + Option skip）：

| 变体 | 字段 | 语义 |
|---|---|---|
| `View` | completion_id, choice_index, view_id? | 补全结果被查看 |
| `Select` | completion_id, choice_index, kind?, view_id?, elapsed? | 选中；kind=Line 时 Some(Line) |
| `Dismiss` | completion_id, choice_index, view_id?, elapsed? | 放弃 |
| `Completion` | completion_id, language, prompt, segments?, choices, user_agent? | 补全产生 |
| `ChatCompletion` | （空） | 对话完成 |

`Choice`（`crates/tabby-common/src/api/event.rs` · `struct Choice` `+0`）`{index, text}`；`Segments`（`crates/tabby-common/src/api/event.rs` · `struct Segments` `+0`）`{prefix, suffix?, clipboard?, git_url?, declarations?, filepath?}`；`Declaration`（`crates/tabby-common/src/api/event.rs` · `struct Declaration` `+0`）`{filepath, body}`；`Message`（`crates/tabby-common/src/api/event.rs` · `struct Message` `+0`）`{role, content}`。

**OSS 日志器**（`crates/tabby/src/services/event.rs`）：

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
```rust
// `crates/tabby-common/src/api/event.rs` · `trait EventLogger` `+0`  create_event_logger() -> EventService
pub fn create_event_logger() -> impl EventLogger + 'static { EventService }
// `crates/tabby-common/src/api/event.rs` · `struct Declaration` `+1`  EventService (unit struct)
impl EventLogger for EventService {
    fn write(&self, x: LogEntry) {
        let json = match serdeconv::to_json_string(&x) {   // 104
            Ok(j) => j,
            Err(err) => { error!("Failed to serialize event into json {err}"); return; }
        };
        if let Err(err) = WRITER.send(json) {              // 108
            error!("Failed to write event to file: {err}");
        }
    }
}
// `crates/tabby-common/src/api/event.rs` · `struct LogEventRequest` `+11`  lazy_static WRITER: unbounded_channel<String>
//   tokio::spawn: loop { rx.recv → writer.write_line(content); None→break }
//   + interval 5s → writer.flush()
// `crates/tabby-common/src/api/event.rs` · `enum Event` `+16`  impl EventWriter
// `crates/tabby-common/src/api/event.rs` · `enum Event` `+34`  write_line: fname = "%Y-%m-%d.json" (Utc::now)
//   文件名变 → flush 旧 → OpenOptions::new().create(true).append(true).open(dir.join(fname))
//   → BufWriter; write_all(format!("{content}\n"))
// `crates/tabby-common/src/api/event.rs` · `struct Segments` `+14`  flush: 刷 BufWriter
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

**关键点**：写盘是**异步批量**（channel + 5s flush），不是每事件 fsync；`write_line` 按天分片、追加写；目录 `<TABBY_ROOT>/events`（`crates/tabby-common/src/path.rs` · `events_dir` `+0` `events_dir()`）。

**补全事件记录点**（`crates/tabby/src/services/completion.rs`）：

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
```rust
// `crates/tabby/src/services/completion.rs` · `impl CompletionService` · `generate` `+0`  generate 内
self.logger.log(request.user.clone(), Event::Completion {
    completion_id, language, prompt, segments: segments.cloned().map(into),
    choices: vec![Choice { index: 0, text: generated_text }],
    user_agent,
});
// `crates/tabby/src/services/completion.rs` · `impl CompletionService` · `generate_next_edit_suggestion` `+0`  generate_next_edit_suggestion 内 同，segments: None
// `crates/tabby/src/services/completion.rs` · `struct CompletionService` `+3`  CompletionService 字段 logger: Arc<dyn EventLogger>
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

**对话日志点**（`crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`）：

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
```rust
// `crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`  #[instrument(skip(state, request))]  chat_completions
// 流错误: warn!("Error happens during chat completion: {}") + 500
// OpenAIError::StreamError(content=="Stream ended") → break，否则 error!(...) + yield Err
// `crates/tabby/src/routes/chat.rs` · `chat_completions` `+39`  state.logger.log(user, LoggerEvent::ChatCompletion{});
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

`ChatState`（`crates/tabby/src/routes/chat.rs` · `struct ChatState` `+0`）`{ chat_completion, logger }`。

#### 2.3.4 事件日志——EE SQLite 链路

`create_event_logger(db)`（`ee/tabby-webserver/src/service/event_logger.rs` · `create_event_logger` `+0`）→ `DbEventLogger { db }`：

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
```rust
// `ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger` · `write` `+0`  write
let event_json = serde_json::to_string_pretty(&entry.event)
    .unwrap_or_else(|_| { warn!("Failed to convert event {:?} to JSON", entry.event); return; });
let user_id = entry.user.clone().map(get_user_id).unwrap_or(None);
match &entry.event {
    View => { add_to_user_completion(ts, completion_id, 1,0,0);
              if user_id.is_some() { create_user_event(user_id, View, ts, event_json) } }
    Select => { add_to_user_completion(ts, completion_id, 0,1,0); ... }
    Dismiss => { add_to_user_completion(ts, completion_id, 0,0,1); ... }
    Completion => {
        let Some(user_id) = user_id else { return };           // 无用户直接丢弃
        let Some(user) = db.get_user(user_id).await else { return };  // 查不到丢弃
        create_user_completion(ts, user.id, completion_id, language);
        create_user_event(user_id, Completion, ts, event_json);
    }
    ChatCompletion => { let Some(user_id) = user_id else { return }; create_user_event(...); }
}
// run_in_background = tokio::spawn
// get_user_id (`ee/tabby-webserver/src/service/event_logger.rs` · `get_user_id` `+0`): ID::new(id).as_rowid().ok()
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

**user_events 表**（`ee/tabby-db/src/user_events.rs`）：`UserEventDAO { id, user_id, kind, created_at: DateTime<Utc>, payload: Vec<u8> }`；`create_user_event` L20 `INSERT INTO user_events(user_id, kind, created_at, payload)`；`list_user_events` L44（created_at 范围 + user_id IN，paged）；`delete_user_events_before_three_months` L77 `DELETE WHERE created_at < now-3months`。

**user_completions 表**（`ee/tabby-db/src/user_completions.rs`）：`UserCompletionDAO { user_id, completion_id, language, views, selects, dismisses, created_at, updated_at }`；`create_user_completion` L34 `INSERT(user_id, completion_id, language, created_at)`；`add_to_user_completion` L58 `UPDATE SET views=views+?, selects=..., dismisses=..., updated_at=? WHERE completion_id=?`。

**EventKind**（`ee/tabby-schema/src/schema/user_event.rs` · `enum EventKind` `+0`）：`Completion, ChatCompletion, Select, View, Dismiss`。

#### 2.3.5 `/v1/events` 路由

`log_event`（`crates/tabby/src/routes/events.rs` · `log_event` `+0`）：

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

**`MaybeUser`**（`crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0`）：`impl FromRequestParts` 读 `x-tabby-user`（`USER_HEADER_FIELD_NAME`，`crates/tabby-common/src/constants.rs` · `Const:USER_HEADER_FIELD_NAME` `+0`），无头→`None`，非 UTF-8→`Err`。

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
- **高手能参考**：§2.3 逐条给符号+偏移锚点到函数体（`crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+0` 初始化、`crates/tabby-common/src/api/event.rs` · `struct LogEntry` `+0` 序列化、`ee/tabby-webserver/src/service/event_logger.rs` · `impl EventLogger` · `write` `+0` 四分支入库、`supervisor.rs` stderr 收集、`crates/aim-downloader/src/bar.rs` · `impl WrappedBar` · `set_length` `+0` 静默）；§2.6 给 10 条「必须保持的规则」。
- **业务讲得细**：§1.1-1.4 讲清事件日志的真实入口（`/v1/events` + `x-tabby-user`）、三种 type 的行为与失败表现（未知 type→400）、无用户时 EE 丢弃、重复上报累加计数、5s flush 延迟。
- **技术讲得细**：§2.4 字段表（`LogEntry`/`ts`/`user`/`payload`/计数）、§2.7 通道对照表；§2.3 讲清 OSS 与 EE 两条链路的差异、`RUST_LOG` 追加 vs 覆盖、默认级别两臂。
