# 专题：`serve` 启动过程（从命令行参数到 HTTP 服务监听）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-17；相对 `3424897` 无源码改动，仅推进基准；MCP 挂载带 `TABBY_MCP_TOKEN` 门禁，见 §2.3 与 [MCP 代码搜索服务](topic-mcp-server.md)）。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：覆盖 `tabby serve` 从进程启动、配置加载、日志/OTel 初始化、模型权重下载与 llama.cpp 子进程拉起、embedding/代码检索/补全/对话各服务装配、路由挂载、到 HTTP 服务开始监听的**完整顺序**，以及其中每一步的前置条件、分支、失败表现与重试/退出策略。**不覆盖**：`tabby download` 子命令（见 `topic-model-download`）、请求到达后的推理路径（补全/对话/事件日志如何被处理）、索引与代码检索的增量更新、Web UI 与 `/mcp/*` 各端点内部逻辑。
> **术语约定**：EE = 企业版（`cargo build --features ee`，对应 `tabby_webserver` crate）；Local 模型 = `ModelConfig::Local`（本地 GGUF）；Http 模型 = `ModelConfig::Http`（外接 OpenAI 兼容 API）；llama-server = llama.cpp 提供的推理子进程；`prod` feature = 生产构建特性（`cfg!(feature = "prod")`），影响日志级别与启动 spinner；TABBY_ROOT = 数据根目录（默认 `~/.tabby`，可用 `TABBY_ROOT` 环境变量覆盖）。

---

## 0. 结论速览

### 0.1 这项能力现在能做什么

`tabby serve` 把 Tabby 从一个命令行程序变成一个**常驻 HTTP 服务**：它先做一批**只做一次、必须成功**的准备（加载配置、准备数据目录、拉取模型权重、启动推理子进程），再装配好**补全 / 对话 / 事件 / 健康 / 模型列表 / MCP 代码检索**等路由，最后把 HTTP 监听器绑到 `host:port` 上并开始服务。启动完成后进程不退出，一直等待请求；任何阶段出错会**立即失败退出**（`exit(1)`），不会带病监听。

### 0.2 关键结论、适用范围与不做什么

| # | 结论 | 说明 |
|---|---|---|
| 1 | 启动是**严格顺序**的：配置→OTel/日志→模型→推理进程→服务装配→路由→监听 | `serve.rs::main` 内是顺序 `await`，前一步失败就退出，不会走到监听 |
| 2 | 模型权重下载是**启动前置**，不是懒加载 | `load_model` 在装配前把 Local 模型的权重拉齐（本地已有则跳过） |
| 3 | llama.cpp 推理跑在**子进程**里，由 Supervisor 拉起 | 端口在 `30888..40000` 找一个空闲；子进程退出会**自动重启**，连续失败 5 次且在启动 60 秒内则整个服务退出 |
| 4 | 推理子进程与 Tabby 主进程**同目录/同 PATH** 找 `llama-server` | 找不到直接 `panic`；所以发布产物必须带着这个二进制 |
| 5 | 没有 `completion` 或 `chat` 模型时，对应端点返回 **501 NOT_IMPLEMENTED**，服务仍可起 | `serve` 允许只配对话模型或只配补全模型（乃至都不配） |
| 6 | embedding 是**开关控制**的，不是默认开 | 环境变量 `TABBY_EMBEDDING_ENABLED=yes` 才启用；关闭时 MCP 语义检索不可用，启动时会打 `warn` |
| 7 | 健康检查 `/v1/health` 在启动早期就能用 | 它只反映配置状态（device/模型/webserver），不等模型加载完 |
| 8 | 生产构建（`prod` feature）会显示一个 spinner | 非生产构建只打 `debug` 日志；`RUST_LOG` 可追加覆盖默认日志级别 |

**适用范围**：所有 `tabby serve` 场景——本地 GGUF 推理（`--model`/`--chat-model`）、外接 Http 模型（`config.toml` 里 `model.*.kind` 为 `openai-chat` 等）、以及不带补全/对话模型只挂其他 API 的形态。**不做什么**：不做模型推理的实际计算（那是 llama.cpp / Http 服务的事）；不做请求级限流/鉴权（那是各路由层的事）；不做索引数据的后台爬取（`repositories` 的代码索引由 EE webserver 的 job 系统异步做，不在启动路径里）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 说明 |
|---|---|---|
| 操作者 | 运行 `tabby serve ...` 的人 | 用命令行参数或 `config.toml` 指定模型/端口/设备 |
| `tabby` 主进程 | 编排者 | 做配置、下载、装配、监听；失败即退出 |
| `llama-server` 子进程 | 推理引擎 | 被 Supervisor 拉起，监听本地 `127.0.0.1:<随机端口>`，提供 `/completion` `/health` 等 |
| 模型权重文件 | 输入 | GGUF 文件（含分片），在 `<TABBY_ROOT>/models/<registry>/<name>/ggml/` |
| `config.toml` | 输入 | 位于 `$TABBY_ROOT/config.toml`；不存在则用默认配置 |
| IDE/编辑器扩展、MCP 客户端、curl | 调用方 | 服务起来后打 `/v1/...` 与 `/mcp/*` |

**真实入口**（唯一）：命令行 `tabby serve [OPTIONS]`。子命令解析在 `crates/tabby/src/main.rs` · `Commands` `+0`，`ServeArgs` 在 `crates/tabby/src/serve.rs` · `ServeArgs` `+0`。

**前置条件**：

1. `tabby` 可执行文件存在（含 `llama-server` 在**同一目录或 PATH** 上，仅当用到 Local 模型时）。
2. `TABBY_ROOT`（或默认 `~/.tabby`）可写——启动会 `create_dir_all` 并设权限 `0700`。
3. 用 Local 模型时，权重要么已下载，要么网络可拉到注册表（`https://raw.githubusercontent.com/<registry>/registry-tabby/main/models.json`）。
4. 端口可绑定（默认 `0.0.0.0:8080`）；若同时有多个 Local 模型，需要 `30888..40000` 里有足够多空闲端口。

**命令参数**（`crates/tabby/src/serve.rs` · `ServeArgs` `+0`）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--model <id>` | 无 | 补全模型；覆盖 `config.toml` 的 `model.completion` |
| `--chat-model <id>` | 无 | 对话模型；覆盖 `config.toml` 的 `model.chat` |
| `--host <ip>` | `0.0.0.0` | HTTP 监听地址 |
| `--port <u16>` | `8080` | HTTP 监听端口 |
| `--device <cpu\|cuda\|rocm\|metal\|vulkan>` | `cpu` | 推理设备（补全用） |
| `--chat-device <device>` | 无 | 对话设备；**必须同时给 `--chat-model`**，否则 clap 报错 |
| `--parallelism <u8>` | `1` | 推理并行度（影响显存） |
| `--no-webserver` | `false` | 仅 EE 构建；隐藏参数，关闭内置 webserver |

### 1.2 生产主流程图

```
[用户] tabby serve --model Qwen --chat-model Qwen-Chat --device metal --port 9080
   │
   ▼
① 解析 CLI (clap) ──失败──▶ 打印 usage 并退出(非0)
   │
   ▼
② 初始化 tracing/OTel ──(otlp_endpoint 有值才连 OTLP，3s 超时)
   │
   ▼
③ 加载 config.toml ──文件缺失▶ 用默认配置 (Debug 日志)
   │            └──TOML 解析失败▶ expect 退出 (color_eyre)
   │            └──校验失败(如 supported_models 不含 model_name)▶ exit(1)
   │
   ▼
④ 建 TABBY_ROOT (create_dir_all, chmod 0700)
   │
   ▼
⑤ merge_args: --model/--chat-model 覆盖 config (若已有则 warn)
   │
   ▼
⑥ load_model: 逐个 Local 槽位 download_model_if_needed
   │            ├─本地文件已存在▶ 跳过 (info "Loading model from local path")
   │            └─不存在▶ 下载 (注册表 URL + SHA256 校验; 失败重试后 panic)
   │
   ▼
⑦ embedding: TABBY_EMBEDDING_ENABLED=yes 才 create；否则 None
   │
   ▼
⑧ (EE) Webserver::new ── DB 打开+老 job 置 stale+event logger
   │
   ▼
⑨ create_completion_service_and_chat ── 起 llama-server 子进程(对话必起; 补全槽与对话槽
   │                                      参数全等则复用, 否则再起 1 个 ⇒ 共 1~2 个)
   │                                      └─ 子进程挂→自动重启; 连续5次&<60s→exit(1)
   │                                      细节见 [llama-server](topic-llama-server.md) §2.2.2
   │
   ▼
⑩ api_router: 挂 /v1/events /v1/health /v1beta/models /v1/completions
   │           /v1/chat/completions(+beta) /v1beta/server_setting /mcp/* /metrics
   │
   ▼
⑪ (EE) ws.attach: 注入 DB/鉴权/检索/answer 等，返回增强后的 api+ui
   │
   ▼
⑫ start_heartbeat: 后台 3000s 循环上报 ServeHealth usage
   │
   ▼
⑬ run_app: 打印 TABBY banner → TcpListener::bind → axum::serve
              └─bind 失败▶ panic; serve 错误▶ fatal!(exit 1)
   │
   ▼
[HTTP] 0.0.0.0:9080 开始接受请求 (进程常驻)
```

### 1.3 输入、处理环节、输出与接收方

| 环节 | 输入 | 处理 | 输出 | 接收方 |
|---|---|---|---|---|
| ② 日志/OTel | `--otlp-endpoint`(隐藏)、`RUST_LOG` | 建 tracer provider（若有端点）；fmt 层总开；默认级别 prod=info / 非prod=debug | 结构化/文本日志 | 终端 / OTLP 采集器 |
| ③ 配置 | `$TABBY_ROOT/config.toml` | `serdeconv::from_toml_file` + 目录/模型校验 | `Config` 结构 | 后续所有装配 |
| ④ 目录 | `TABBY_ROOT` | 建目录、设 `0700` | 目录就绪 | 模型/索引/事件/EE DB 的落盘点 |
| ⑥ 下载 | 模型 id、`ModelKind` | 本地有→跳过；无→注册表取 URL→分片下载+SHA256 | GGUF 文件在 `models/` | llama-server 加载 |
| ⑦/⑨ 推理引擎 | Local 模型配置 | Supervisor 找端口、起子进程、轮询 `/health` | 子进程就绪(端口) | `http_api_bindings` 封装的客户端 |
| ⑨ 补全服务 | `CompletionConfig`+模型 | 组 `CompletionService` | 补全句柄 | `/v1/completions` 路由 |
| ⑩ 路由 | 各服务句柄 | 按"有值/无值"决定挂真实路由或 501 | `Router` | axum 服务器 |
| ⑬ 监听 | `host:port` | `TcpListener::bind` | 监听套接字 | 操作系统 |

### 1.4 业务分支、异常表现、重复操作与边界

| 场景 | 行为 | 表现 |
|---|---|---|
| `config.toml` 不存在 | 用默认配置，`debug!` 日志 | 正常启动，无模型、无仓库 |
| `config.toml` TOML 解析失败 | `expect("Must be able to load config")` | 启动即崩溃退出，color_eyre 打印 |
| `config.toml` 校验失败（`supported_models` 不含 model_name） | `process::exit(1)` | 红字 `Parsing config failed` 提示后退出 |
| `config.toml` 目录校验失败（`validate_dirs`） | 打印红字警告后**回退整份默认配置**，继续启动 | 最易误判的一种：不退出、不报错到退出码，行为却变成「无模型、无仓库」的默认态 |
| `--chat-model` 给了但没给 `--chat-device` | `chat_device` 回退为 `device` | 正常启动，对话用补全设备 |
| 补全模型本地已有 | 跳过下载，`info "Loading model from local path"` | 启动快 |
| 补全模型本地没有 | 走注册表下载 | 启动慢，打印下载进度 |
| 下载失败且重试耗尽 | `panic`（download_model 内） | 启动失败退出 |
| `llama-server` 找不到 | `panic "Failed to locate llama-server binary..."` | 启动失败退出 |
| `llama-server` 子进程退出非 0 | 收集最近 100 行 stderr、打印建议、sleep 1s 重启 | 若 `<60s` 且已重启 5 次 → `exit(1)`；否则持续自动重启 |
| `llama-server` 不健康 | `start()` 每 1s GET `/health` 轮询 | 一直等，直到就绪 |
| `completion` 模型未配 | `/v1/completions` 挂 501 | 端点可访问但返回 `501 Not Implemented` |
| `chat` 模型未配 | `/v1/chat/completions` 挂 501 | 同上（含 `/v1beta` 变体） |
| `TABBY_EMBEDDING_ENABLED` 非 `yes` | embedding=None，MCP `semantic_search` 不挂 | 启动打 `warn "Embedding service is disabled..."` |
| `repositories` 为空 | MCP 代码检索端点不挂 | 启动打 `warn "No repositories configured..."` |
| 端口被占 | `TcpListener::bind` 失败 | `unwrap` panic，启动失败 |
| serve 期间错误 | `fatal!` | `tracing::error` + `exit(1)` |
| 重复启动同一端口 | 第二个进程 bind 失败 panic | 已有一个在跑的实例 |
| 重复运行 `serve`（无模型冲突） | 每实例各自起 llama-server 子进程 | 多实例可并存（端口不同） |

### 1.5 一次真实操作示例（本机实测，2026-12-08）

本机部署（`docs/readme.md` 记录）：二进制 `/opt/homebrew/bin/tabby`，版本 `0.33.0-dev.0`；`TABBY_ROOT=~/data/tabby/data`；`config.toml` 含 `model` 槽位；服务端口 `9080`；llama-server 端口 `30888-30890`。

**启动命令**：

```bash
TABBY_ROOT=~/data/tabby/data tabby serve \
  --device metal --model Qwen2.5-Coder-1.5B \
  --chat-model Qwen2.5-Coder-1.5B-Instruct --port 9080
```

**成功表现**（顺序即真实输出）：

1. 日志初始化（无 `--otlp-endpoint`，不连 OTLP）。
2. 读 `config.toml`；三个模型槽位均已在本地（`~/data/tabby/data/models/TabbyML/.../ggml/*.gguf`），`load_model` 全部跳过下载。
3. 起 `llama-server` 子进程：embedding 用一个端口、补全用另一个、对话用第三个（本机 `30888`/`30889`/`30890`），各自等待 `/health` 就绪。
4. 打印 TABBY banner，`📄 Version 0.33.0-dev.0`，`🚀 Listening at http://0.0.0.0:9080`。
5. 进程常驻。验证：

```bash
curl -s http://127.0.0.1:9080/v1/health   # → 200，返回 models 数组
curl -s http://127.0.0.1:9080/v1beta/models  # → 模型列表
curl -s http://127.0.0.1:9080/metrics       # → Prometheus 指标
```

**失败表现示例**（构造）：把 `config.toml` 改成非法 TOML（如 `model = [`）再启动，进程在 `Config::load` 处崩溃，终端打印 color_eyre 错误，**不进入监听**；改回合法后正常。

**启动期耗时**：无下载时约几秒（取决于 llama-server 子进程初始化 + embedding 加载）；有下载时额外加下载时长。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

**进程与二进制**：

| 进程 | 二进制 | 谁拉起 | 生命周期 |
|---|---|---|---|
| Tabby 主进程 | `tabby` | 操作者 | 从 `main` 到 `axum::serve` 常驻 |
| llama-server（可多个） | `llama-server` | `LlamaCppSupervisor`（tokio::spawn） | 随主进程；异常自动重启 |

**入口与注册点**：

| 层 | 符号 | 位置 |
|---|---|---|
| 主入口 | `main` | `crates/tabby/src/main.rs` · `main` `+0` |
| 子命令分发 | `Commands::Serve` | `crates/tabby/src/main.rs` · `main` `+17` |
| serve 编排 | `serve::main` | `crates/tabby/src/serve.rs` · `main` `+0` |
| 日志/OTel | `otel::init_tracing_subscriber` | `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+0` |
| 配置加载 | `Config::load` | `crates/tabby-common/src/config.rs` · `impl Config` · `load` `+0` |
| 模型下载 | `download_model_if_needed` | `crates/tabby/src/services/model/mod.rs` · `download_model_if_needed` `+0` |
| llama 子进程 | `LlamaCppSupervisor::new` | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0` |
| 补全/对话装配 | `create_completion_service_and_chat` | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+0` |
| 路由装配 | `api_router` | `crates/tabby/src/serve.rs` · `api_router` `+0` |
| 心跳 | `start_heartbeat` | `crates/tabby/src/serve.rs` · `start_heartbeat` `+0` |
| HTTP 启动 | `run_app` | `crates/tabby/src/routes/mod.rs` · `run_app` `+0` |

**测试**：`crates/tabby/src/services/completion.rs` · `#[cfg(test)]` 模块（`mod tests` 在 :568）`+0`（请求解析/语言检测等单测）；启动主链路本身无集成测试（`serve.rs` 无 `#[test]`），靠 `health` 与 `models` 的 handler 单测覆盖。

### 2.2 技术前置条件：配置、依赖、初始化、权限与数据

**配置来源**（按优先级从高到低）：

1. CLI 参数：`--model`/`--chat-model`/`--host`/`--port`/`--device`/`--chat-device`/`--parallelism`/`--no-webserver`。
2. `config.toml`（`$TABBY_ROOT/config.toml`）：`repositories`/`server`/`model`/`completion`/`embedding`/`answer`/`additional_languages`。
3. 默认值（`Default` impl）：`completion_timeout=30`、`parallelism=4`、`num_gpu_layers=9999`、`context_size=4096`、embedding 默认 `Nomic-Embed-Text`。

**环境变量**（启动路径读到的）：

| 变量 | 作用 | 位置 |
|---|---|---|
| `TABBY_ROOT` | 数据根目录（默认 `~/.tabby`） | `ee/tabby-webserver/src/path.rs` · `tabby_ee_root` `+0` |
| `TABBY_MODEL_CACHE_ROOT` | 模型缓存根（默认 `TABBY_ROOT/models`） | `ee/tabby-webserver/src/path.rs` · `db_file` `+3` |
| `TABBY_EMBEDDING_ENABLED` | `yes` 才启用 embedding 服务 | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` |
| `TABBY_DISABLE_USAGE_COLLECTION` | 非空即关闭匿名用量上报 | `crates/tabby-common/src/usage.rs` · `capture` `+0`（lazy_static 里 `TRACKER` 在读它，`capture` def 84） |
| `RUST_LOG` | 追加到默认日志级别（`{dirs},{env}`） | `crates/tabby/src/otel.rs` · `init_tracing_subscriber` `+24` |
| `LLAMA_CPP_N_THREADS` | 传给 llama-server `-t` | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+44` |
| `LLAMA_CPP_N_GPU_LAYERS` | 覆盖 GPU 层数（否则 9999/0） | `crates/tabby/src/main.rs` · `to_local_config` `+1` |
| `LLAMA_CPP_FAST_ATTENTION` | 存在即 `-fa` | `crates/tabby/src/main.rs` · `to_local_config` `+11` |
| `LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE` | embedding ubatch（默认 4096） | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+55` |
| `SERPER_API_KEY` | (EE) 启用 Serper 搜索 | `webserver.rs` |

**目录结构**（启动时建立/使用）：

```
TABBY_ROOT/
├── config.toml          # 配置（缺失→默认）
├── models/<registry>/<name>/ggml/*.gguf   # 模型权重
├── index/               # 代码索引
├── events/              # 事件日志
├── repositories/        # 仓库克隆
└── ee/                  # (EE) db.sqlite / jobs
```

**权限**：启动会对 `TABBY_ROOT` 设 `0o700`（仅 unix）。**数据**：`usage_anonymous_id` 首次生成 UUID 并打印 TELEMETRY 说明。

### 2.3 真实调用链与关键源码锚点

本节读法：**先看主流程图 → 按编号读白话讲解（不含行号，避免误导）→ 最后用一张锚点表回代码**。参与者视角的时序图在 §2.6，两张图讲的是同一条链路，一张按"步骤"、一张按"谁调谁"。

```mermaid
flowchart TD
    A["tabby serve ...<br/>（或 tabby serve --model ...）"] --> B["载入配置 config.toml<br/>缺失/损坏各有固定表现"]
    B --> C["命令行参数覆盖配置<br/>--model / --chat-model / --device ..."]
    C --> D["逐个模型槽位就绪权重<br/>已有文件直接用，没有才下载"]
    D --> E{"补全与对话<br/>是否都是本地模型？"}
    E -->|都是 Local| F["起一个 llama-server 子进程<br/>两块模型共享同一个实例"]
    E -->|有 Http 槽位| G["按槽位分别建客户端<br/>不碰子进程"]
    F --> H["等 /health 通过<br/>之后才有服务可用"]
    G --> I["装配补全服务 / 对话服务<br/>缺 prompt_template 的 Http 补全会 panic"]
    H --> I
    I --> J["装配事件日志器<br/>文件 JSONL +（EE）服务端库"]
    J --> K["装配 HTTP 路由 api + Swagger ui<br/>补全/对话/健康/模型/MCP/metrics"]
    K --> L["监听端口并常驻<br/>banner 打出 Listening at http://..."]
    L --> M["后台心跳<br/>约 50 分钟上报一次 ServeHealth"]
```

**逐步讲解**

1. **载入配置**。先读 `~/.tabby/config.toml`（或 `TABBY_ROOT` 指定目录下的同名文件）。文件不存在 → 用全套默认值继续跑；文件存在但解析失败 → 启动直接报错退出（错误信息会引用配置文件路径）；目录校验失败 → 打警告并回退默认；配置校验（比如模型槽位写了不存在的模型名）→ 打警告后退出。
2. **命令行参数覆盖配置**。`--model` / `--chat-model` 会覆盖 `config.toml` 里对应槽位，并打一条 "Overriding ... from config.toml" 的警告；两者都会被就地改写成"本地模型"形态，附带并行数、设备、GPU 层数、快速注意力等派生参数。
3. **准备模型权重**。只对"本地模型"槽位动手：路径已存在 → 直接打印 "Loading model from local path" 跳过；否则按模型 id 去下载（下载细节见 [模型下载](topic-model-download.md)）。这一步失败启动就停在原地，后面的子进程不会起。
4. **决定是否起 llama-server 子进程**。补全与对话**都是**本地模型时，两者共享同一个子进程实例；只要有一侧是 HTTP 模型，就退化成"按槽位分别建客户端"，不起子进程。子进程启动前要先定位可执行文件（先看当前 exe 同目录，再看 `PATH`，都找不到即 panic）和挑一个可用端口（从 30888 往上找能 bind 的）。
5. **等子进程可用**。子进程拉起后不会立刻能服务：要轮询 `/health` 直到通过（超时 1 秒、每秒重试）。子进程异常退出时，会读它的 stderr（保留最近 100 行，过滤掉健康检查噪音），非 0 退出先给诊断建议（CUDA 显存分配失败、x86 缺 AVX2 导致非法指令等）；**60 秒内连挂 5 次**则判定为无法自愈，打印致命错误并 `exit(1)`，否则加一次重试计数、睡 1 秒重启。进程随父进程退出而回收（kill-on-drop），显式释放时 abort 监督任务。
6. **装配补全服务与对话服务**。统一入口只做两件事：先把两块模型（补全、对话）加载出来，再在"补全模型存在"时创建补全服务。这里有个硬约束：**HTTP 形态的补全模型必须自带 prompt 模板，否则直接 panic**——配置里只填了模型 id、没填模板时，报错信息是 "Prompt template is required for code completion"。
7. **装配事件日志器**。默认写本地 `TABBY_ROOT/events/` 下的 JSONL；EE 且带 Web 服务时，换成服务端注入的日志器（同时写库）。
8. **装配路由**。按"有值才挂、无值退化"的规则挂：补全/对话在无服务时返回 501；`/mcp/*` 需要 token 与仓库都齐；`/metrics` 始终可用。挂载前会打两条提示（embedding 关闭导致 MCP 语义搜索不可用、未配置仓库导致 MCP 端点不挂），但**端点是否真的能访问还取决于 token**，详见 [MCP 代码搜索服务](topic-mcp-server.md)。
9. **合并 UI 与文档**。Swagger UI 挂在 `/swagger-ui`，`/api-docs/openapi.json` 给规范，根路径 302 到 Swagger；EE 会在这里把企业版路由与文档合并进来。
10. **监听端口并常驻**。绑定失败会直接把错误打到日志并退出（端口占用是最常见的失败原因）；成功后打印版本号与 `Listening at http://host:port`，随后进入 axum 的事件循环。
11. **起心跳**。后台任务每约 50 分钟上报一次 `ServeHealth`，与请求链路无关，失败也不影响服务。

**关键源码锚点**

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1 | 载入配置（四种结局：默认/报错/回退/退出） | `crates/tabby-common/src/config.rs` · `impl Config` · `load` `+0` |
| 2 | 参数覆盖配置 | `crates/tabby/src/serve.rs` · `merge_args` `+0` |
| 2 | 由设备/并行数派生本地模型配置 | `crates/tabby/src/main.rs` · `to_local_config` `+0` |
| 3 | 按槽位检查/下载权重 | `crates/tabby/src/serve.rs` · `load_model` `+0` |
| 3 | 已有文件即跳过、否则下载 | `crates/tabby/src/services/model/mod.rs` · `download_model_if_needed` `+0` |
| 4 | 选本地/HTTP 形态并装配 | `crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+0` → `load_completion_and_chat` `+0` |
| 4 | 两块本地模型共享一个 llama-server | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` |
| 4 | 子进程监督者（定位二进制、挑端口、spawn、重启） | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0` |
| 4 | 定位 `llama-server` 可执行文件 | `crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0` |
| 4 | 挑选可用端口（30888 起） | `crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0` |
| 5 | 轮询 `/health` 直到就绪 | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `start` `+0` |
| 5 | 崩溃诊断建议 | `crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0` |
| 5 | 显式释放（abort 监督任务） | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` |
| 6 | 装配补全服务（Http 补全缺模板即 panic） | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+0` |
| 7 | 事件日志器 | `crates/tabby/src/services/event.rs` · `create_event_logger` `+0` |
| 7 | 文件 JSONL 写入器 | `crates/tabby/src/services/event.rs` · `impl EventWriter` · `new` `+0` |
| 8 | 路由装配（有值才挂、无值 501） | `crates/tabby/src/serve.rs` · `api_router` `+0` |
| 8 | MCP 端点注册（token/仓库双门禁） | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` |
| 10 | 绑定端口、banner、axum 常驻 | `crates/tabby/src/routes/mod.rs` · `run_app` `+0` |
| 11 | 心跳上报 `ServeHealth` | `crates/tabby/src/serve.rs` · `start_heartbeat` `+0` |

> 路由的逐条挂载表（路径 × 方法 × 有值/无值时行为）见 §2.5 的装配依赖图与下表之后的补充说明；`create_completion_service_and_chat` 内部还牵出 `model::load_code_generation_and_chat` → `load_completion_and_chat` 两层，已在表中按调用顺序列出。


### 2.4 健康检查的模型状态如何构成

`health::HealthState::new`（`crates/tabby/src/services/health.rs` · `HealthState.new` `+0`）：
- 读 `sysinfo` 的 CPU 信息；`nvml` 初始化失败→空（无 GPU 信息）。
- `models = ModelsHealth::from(model_config)`：遍历 `completion`/`chat`/`embedding` 槽位；`Local` 则填 `device`（补全用 `args.device`，对话用 `chat_device`，embedding 固定 `Cpu`）+ `cuda_devices`（若 `device!=Cpu` 且 nvml 有值）。
- `Version` 来自 `VERGEN_*` 编译时环境变量（`rustc_version`/`git_sha`）。

### 2.5 服务装配的依赖图（真实对象依赖）

```
serve::main
├── config (Config)                          # 全链路共享
├── embedding (Option<Arc<dyn Embedding>>)   # TABBY_EMBEDDING_ENABLED=yes 才有
├── index_reader_provider (Option<Arc<IndexReaderProvider>>)  # embedding 存在才有
├── code (Option<Arc<dyn CodeSearch>>)       # embedding+provider → CodeSearchService
├── docsearch (Option<Arc<dyn DocSearch>>)   # embedding+provider → DocSearchService (EE 用)
├── completion (Option<CompletionService>)   # code_generation+code+logger+prompt_template
├── completion_stream (Option<Arc<dyn CompletionStream>>)   # → /v1/completions
├── chat (Option<Arc<dyn ChatCompletionStream>>)            # → /v1/chat/completions
├── chat_state (Option<Arc<ChatState>>)      # chat+logger
├── logger (Arc<dyn EventLogger>)            # 无 EE: EventService; 有 EE: ComposedLogger
└── webserver (Option<Webserver>, EE)        # DB + 鉴权 + 检索 + answer
```

### 2.6 开发图：启动时序（mermaid）

```mermaid
sequenceDiagram
    participant U as 用户
    participant M as main.rs::main
    participant C as Config::load
    participant S as serve::main
    participant D as download_model_if_needed
    participant L as LlamaCppSupervisor
    participant R as run_app

    U->>M: tabby serve ...
    M->>C: Config::load()
    C-->>M: Config (或默认)
    M->>S: serve::main(config, args)
    S->>S: merge_args
    S->>D: load_model (各 Local 槽位)
    D-->>S: 权重就绪
    S->>L: new(...) 起 llama-server 子进程
    L-->>S: 子进程 /health 就绪
    S->>S: create_completion_service_and_chat
    S->>S: api_router 挂路由
    S->>R: run_app(api, ui, host, port)
    R->>R: TcpListener::bind
    R-->>U: banner + Listening at http://...
    R->>R: axum::serve (常驻)
```

### 2.7 分支、失败处理与必须保持的规则

**必须保持的规则**（改动时不可破坏）：

1. **顺序不可打乱**：模型下载/推理进程必须在路由挂载之前完成——否则 `/v1/completions` 会拿到未就绪的句柄。
2. **`load_model` 只处理 `Local`**：`Http` 模型永远不走下载路径（它由外部服务管理）。
3. **`create_completion_service_and_chat` 的 prompt_template 是硬要求**：`Http` 补全模型缺 `prompt_template` 会 `panic`；这是故意的，防止静默用错模板。
4. **`llama-server` 二进制必须随发布**：找不到就 `panic`，因为 `find_binary_name` 只认同目录/PATH。
5. **端口冲突用 `30888..40000` 扫描**：不要写死端口，多个模型实例共存靠这个。
6. **子进程自动重启是特性不是缺陷**：但「启动 60 秒内连续失败 5 次」是硬上限，防无限循环刷屏。
7. **`TABBY_EMBEDDING_ENABLED` 必须显式 `yes`**：不要改成默认开，会显著增加启动时间与显存。
8. **`fatal!` 宏用于一切不可恢复错误**：`tracing::error` + `exit(1)`，保证服务不带病运行。

**失败处理汇总**：

| 失败点 | 处理 | 结果 |
|---|---|---|
| CLI 解析 | clap | 打印 usage，非 0 退出 |
| color_eyre 安装 | `expect` | 崩溃 |
| OTel 端点连接 | 超时 3s，导出失败被忽略（batch exporter） | 服务仍起，只是丢 trace |
| `Config::load` 解析 | `expect("Must be able to load config")` | 退出 |
| `validate_config` | `InfoMessage` + `exit(1)` | 退出 |
| 建 `TABBY_ROOT` | `expect("Must be able to create tabby root")` | 退出 |
| 下载 | `download_model` 内部重试，耗尽 panic | 退出 |
| llama-server 找不到 | `panic` | 退出 |
| llama-server 启动失败 | spawn `unwrap_or_else(panic)` | 退出 |
| llama-server 运行中退出 | 收集 stderr + 重启 | 退出（仅 5 次/60s 内）或重启 |
| `prompt_template` 缺失 | `panic "Prompt template is required for code completion"` | 退出 |
| bind 失败 | `unwrap` | panic 退出 |
| serve 错误 | `fatal!` | `error`+`exit(1)` |

### 2.8 配置表与异常对照表

**配置表**（`config.toml` 顶层键）：

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `repositories` | 数组 | 空 | 仓库列表（git_url/name/refs） |
| `server.completion_timeout` | u64 | 30 | `/v1/completions` 超时（秒） |
| `model.completion` | ModelConfig | None | 补全模型 |
| `model.chat` | ModelConfig | None | 对话模型 |
| `model.embedding` | ModelConfig | `Nomic-Embed-Text` | 向量模型 |
| `completion.max_input_length` | usize | 1536 | 补全输入上限 |
| `completion.max_decoding_tokens` | usize | 64 | 解码 token 上限 |
| `completion.code_search_params` | CodeSearchParams | 默认 | 代码检索参数 |
| `embedding` | EmbeddingConfig | 默认 | 向量化配置 |
| `answer` | AnswerConfig | 默认 | (EE) 回答功能配置 |
| `additional_languages` | 数组 | 空 | 附加语言 |

**`ModelConfig` 两形态**：

| 形态 | 字段 | 走哪条路 |
|---|---|---|
| `Local` | `model_id, parallelism(4), num_gpu_layers(9999), enable_fast_attention(None), context_size(4096), additional_stop_words(None)` | 下载 + llama-server 子进程 |
| `Http` | `kind, api_endpoint, api_key, rate_limit(1200/min), model_name, prompt_template, chat_template, supported_models, additional_stop_words` | `http_api_bindings` 直接调外部 API |

---

### 2.9 专题：llama-server 子进程（调用 / 功能 / 释放）

> 本节只讲**与启动链路相关**的部分（谁来起、怎么等就绪、崩了怎么自愈、怎么释放）。构建期怎么编出二进制、llama.cpp 参数逐项含义、以及运行期的完整生命周期，见 [llama-server 专题](topic-llama-server.md)，两边不重复。

> 本节把散落在 ⑨ 装配、`supervisor.rs`、`llama-cpp-server/src/lib.rs` 里的 llama-server 相关逻辑集中成篇，回答三个问题：**怎么被调起来的**、**它到底提供什么能力**、**进程与任务怎么被回收**。所有行为按当前工作区代码（`crates/llama-cpp-server/`）核实。
>
> **另见独立专题 [`topic-llama-server.md`](./topic-llama-server.md)** —— 把 llama-server 的**生成 / 编译（构建期 CMake）/ 发布打包 / 使用 / 完整代码调用链 / 释放**单独成篇讲透。本节聚焦它在启动流程中的位置，二进制怎么编译出来的见该专题 §2。

#### 2.9.0 llama-server 是什么、为什么用子进程

- **身份**：`llama-server` 是上游 llama.cpp 项目提供的独立可执行文件，Tabby **不自带推理实现**，只负责把它作为子进程拉起并当 HTTP 客户端调用。
- **为什么是子进程**：GGUF 推理跑在独立进程里，崩溃不会拖垮 Tabby 主进程；Tabby 通过 `LlamaCppSupervisor` 监督它（自动重启、收集 stderr、健康轮询），对上层暴露成 `CompletionStream`/`ChatCompletionStream`/`Embedding` trait 对象。
- **通信方式**：Tabby 主进程与 llama-server 之间**只走本地 HTTP**（`http://127.0.0.1:<port>`，见 `crates/llama-cpp-server/src/lib.rs` · `api_endpoint` `+0` `api_endpoint`），没有共享内存/管道传数据；唯一额外的管道是 stderr（用来抓错误日志）。

#### 2.9.1 调用过程：从配置到子进程就绪的完整步骤

> 调用链三段式：A 主流程图 → B 编号白话讲解（无路径/函数名/行号）→ C 单一锚点表（本节的唯一代码位置出口）。

**A 段 · 主流程图**（谁发起了什么 → 每步做什么 → 分支与结局）：

```mermaid
flowchart TD
    A["serve.rs::main<br/>装配阶段：merge_args → load_model（只下载权重）→ spinner"] --> E0{"is_embedding_service_enabled()?"}
    E0 -->|"否（默认）"| ENONE["embedding = None<br/>不起 embedding 进程"]
    E0 -->|"是"| E1["embedding::create → load_embedding<br/>→ create_embedding"]
    E1 --> E2{"embedding 槽位是 Local？"}
    E2 -->|"Http"| EHTTP["http_api_bindings::create_embedding<br/>调外部 API，不起子进程"]
    E2 -->|"Local"| ESUP["EmbeddingServer::new → Supervisor::new(name='embedding')"]
    A --> C0["create_completion_service_and_chat<br/>（补全/对话，main 的第 2 个 llama-server 触发点）"]
    C0 --> C1["load_code_generation_and_chat → load_completion_and_chat"]
    C1 --> C2{"补全与对话都是 Local？"}
    C2 -->|"否（含 Http 或缺槽位）"| PERSLOT{"补全 / 对话各自槽位"}
    PERSLOT -->|"Http"| PHTTP["http_api_bindings::create / create_chat<br/>不起子进程"]
    PERSLOT -->|"Local 补全"| PC["create_completion → Supervisor::new(name='completion')"]
    PERSLOT -->|"Local 对话"| PCH["create_chat_completion → Supervisor::new(name='chat')"]
    C2 -->|"是（都 Local）"| CG4["create_completion_and_chat<br/>对话先起（Supervisor::new(name='chat')）"]
    CG4 --> CG5{"completion_model == chat_model？"}
    CG5 -->|"是（同一模型）"| SHARED["CompletionServer::new_with_supervisor(server)<br/>共享同一个 Supervisor，不再起第二个进程"]
    CG5 -->|"否（模型不同）"| SEC["CompletionServer::new<br/>→ Supervisor::new（第 2 个，补全进程）"]
    ESUP --> SUP
    CG4 --> SUP
    SEC --> SUP
    PC --> SUP
    PCH --> SUP
    subgraph SUP["LlamaCppSupervisor::new（每个 llama-server 实例一套）"]
        S1["find_binary_name<br/>找不到 → panic，启动失败"]
        S2["get_available_port（30888..40000）<br/>全占满 → panic"]
        S3["tokio::spawn 看护循环<br/>拼命令行 spawn llama-server"]
        S4["start()：GET /health 轮询到 2xx"]
        S1 --> S2 --> S3 --> S4
    end
    S3 -.-> PROC["[子进程] llama-server<br/>-m <gguf> --cont-batching --port <p><br/>-np <parallelism> --ctx-size <n><br/>监听 127.0.0.1:<p>"]
    S4 -.->|"HTTP /health、补全、对话、向量"| PROC
```

**B 段 · 逐步讲解**（图上每行一段；只说干什么 / 为什么这样设计 / 失败时看到什么）：

1. **两条独立入口**：`serve::main` 里**没有直接出现** `LlamaCppSupervisor`——它只调用两个装配函数，llama-server 是在这两个调用**内部**被拉起的。第一条是 embedding（条件成立才起），第二条是补全/对话（本专题核心）。
2. **embedding 入口**：仅当 `TABBY_EMBEDDING_ENABLED=yes` 且 embedding 槽位是 Local 时才走 `create_embedding`；槽位是 Http 或开关关闭就**不起** embedding 子进程。
3. **补全/对话入口**：`create_completion_service_and_chat` 先经 `load_code_generation_and_chat` 再进 `load_completion_and_chat`，按补全与对话两个槽位是 Local 还是 Http 分流。
4. **都 Local 时**：走 `create_completion_and_chat`，**对话进程先起**（`Supervisor::new(name="chat")`）。随后比较补全与对话是否同一模型：同一模型则补全**共享**这个 Supervisor，不再起第二个；不同模型则补全另起一个 Supervisor。
5. **per-slot 分流**：只要有一个槽位是 Http，就走 `create_completion`/`create_chat_completion` 各自起（Local 槽位才起子进程，Http 槽位直接调外部 API）。
6. **Supervisor 内部 4 步串行**：定位二进制 → 分配端口 → spawn 看护循环 → `/health` 等就绪。`start()` 返回才算这个进程可用；`create_*` 系列函数返回时对应 llama-server 已经能接请求了。
7. **进程数量由两个菱形决定**：`load_completion_and_chat` 的「是否都 Local」与 `create_completion_and_chat` 的「补全==对话是否同模型」。同一模型时补全/对话共享一个 llama-server。
8. **失败时看到什么**：找不到二进制 → panic「Failed to locate llama-server binary…」；端口全占满 → panic「Failed to find available port」；spawn 失败 → panic「Failed to start llama-server…」；`/health` 一直不 2xx → 卡在 start()（看护循环会继续读 stderr、按 5 次/60s 决定退出）。

**C 段 · 步骤 ↔ 源码锚点表**：

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① embedding 入口 | `crates/tabby/src/serve.rs` · `main` `+16` | `embedding::create(&config.model.embedding).await`（条件 `is_embedding_service_enabled()`，`crates/tabby/src/serve.rs` · `main` `+15`） |
| ② embedding 转发 | `crates/tabby/src/services/embedding.rs` · `create` `+0` → `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+0` | `create` 调 `load_embedding`，后者再进 `llama_cpp_server::create_embedding` |
| ③ embedding 分流 | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0` | Local → `EmbeddingServer::new`（`+10`）→ `LlamaCppSupervisor::new(name="embedding")`；Http → `http_api_bindings::create_embedding` |
| ④ 补全/对话入口 | `crates/tabby/src/serve.rs` · `main` `+60` → `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+0` | `create_completion_service_and_chat(&config.completion, code, logger, model.completion, model.chat).await` |
| ⑤ 补全/对话转发 | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+11` → `crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+0` | 先 `load_code_generation_and_chat`，内部再 `load_completion_and_chat` |
| ⑥ 都 Local 分流 | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+8` | 都 Local → `create_completion_and_chat`；否则 per-slot 分流（`+16`） |
| ⑦ 对话先起 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+17` | `LlamaCppSupervisor::new("chat", …)`；`start()` 在 `+27` |
| ⑧ 同模型判断 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+31` | `completion_model == chat_model` → `CompletionServer::new_with_supervisor`（`+32`，共享）；否则 `CompletionServer::new`（`+34`）→ 第二个 `LlamaCppSupervisor::new` |
| ⑨ per-slot 起子进程 | `crates/llama-cpp-server/src/lib.rs` · `create_completion` `+0` / `create_chat_completion` `+0` | Local 槽位各自 `LlamaCppSupervisor::new`（name='completion'/'chat'） |
| ⑩ 定位二进制 | `crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0` | 同目录找 `llama-server` 前缀 → `which("llama-server")`；都没有 → `panic!`（调用点 `impl LlamaCppSupervisor` · `new` `+11`） |
| ⑪ 分配端口 | `crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0` | `30888..40000` 逐端口 `TcpListener::bind`，`port_is_available` `+0`；全占满 `expect("Failed to find available port")` |
| ⑫ spawn 看护循环 | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+20` | `tokio::spawn`：`--cont-batching +34`/`--port +35`/`-np +37`/`--ctx-size +39`；`kill_on_drop +40`/`stderr piped +41`/`stdout null +42`；`LLAMA_CPP_N_THREADS +44`、`-ngl +49`、`--embedding +53`（ubatch 默认 4096 `+56`）、`--chat-template +60`、`-fa +64`；`spawn` 失败 `panic +69` |
| ⑬ 等就绪 | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `start` `+0` | `reqwest` no_proxy GET `http://127.0.0.1:<port>/health`，单次超时 1s，失败 `sleep(1s)` 重试，2xx 才返回 |
| ⑭ 参数来源 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` | `resolve_model_path` 出 GGUF 路径（`+8`/`+14`），`resolve_prompt_info` 出 chat_template（`+9`，无模板 panic）；参数来自 `LocalModelConfig` 字段 |
#### 2.9.2 llama-server 的功能：它对外提供什么

llama-server 自身是一个 OpenAI 兼容的本地推理服务，Tabby 只用到其中一部分端点：

| 端点 | 谁在用 | 说明 |
|---|---|---|
| `GET /health` | Supervisor `start()` + spawn 循环 | 健康探针；spawn 循环读 stderr 时还会**过滤掉含 `GET /health` 的行**，不污染错误日志（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+88`） |
| 补全接口 | `CompletionServer.completion`（`http_api_bindings::create`） | `/v1/completions`，封装成 `CompletionStream::generate`（`crates/llama-cpp-server/src/lib.rs` · `impl CompletionStream` · `generate` `+0`） |
| 对话接口 | `ChatCompletionServer.chat_completion`（`http_api_bindings::create_chat`） | 封装成 `ChatCompletionStream::chat` / `chat_stream`（`crates/llama-cpp-server/src/lib.rs` · `impl ChatCompletionStream` · `chat` `+0`） |
| 向量接口 | `EmbeddingServer.embedding`（`http_api_bindings::create_embedding`） | 封装成 `Embedding::embed`（`crates/llama-cpp-server/src/lib.rs` · `impl Embedding` · `embed` `+0`），供代码检索/语义搜索用 |

封装时的两个固定口径（`crates/llama-cpp-server/src/lib.rs` · `CompletionServer.new_with_supervisor` `+0` / `ChatCompletionServer.new_with_supervisor` `+0`）：`api_endpoint` 指向子进程端口；本地限流 `request_per_minute = 6000`（`build_rate_limit_config`，`crates/llama-cpp-server/src/lib.rs` · `build_rate_limit_config` `+0`）；对话的 `kind` 标成 `openai/chat`、`model_name` 固定为 `"local"`。

对 Tabby 的调用方而言，这些细节被 trait 抽象隐藏：`/v1/completions`、`/v1/chat/completions` 路由拿到的是 `Arc<dyn CompletionStream>` / `Arc<dyn ChatCompletionStream>`，底层是本地 llama-server 还是外接 Http API 对路由层透明。

#### 2.9.3 监督与自愈：spawn 循环在做什么

`LlamaCppSupervisor::new` 里 `tokio::spawn` 的那个 `loop`（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+19`）是子进程的看护逻辑：

1. **stderr 收集**：逐行读 stderr，维护一个容量 100 的 `VecDeque` 滚动窗口（满了 `pop_front`），**跳过 `GET /health` 行**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+87`）。
2. **退出码判定**：`process.wait()` 拿退出码；非 0 视为异常（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+96`）。
3. **打印诊断（仅首轮）**：`retry_count == 0` 时打印 `Recent llama-cpp errors:` + 窗口里的错误行，并对每行跑 `analyze_error_message`（`crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0`）给建议——`cudaMalloc` → 显存不足建议；x86 且 CPU 不支持 AVX2 时遇 `Illegal instruction` → 换兼容二进制建议。首轮之后只静默计数，不刷屏。
4. **退出 or 重启**：
   - 若 `retry_count >= 5` **且** `initial_time.elapsed() < 60s` → 打印致命错误 + `std::process::exit(1)`，**整个 Tabby 服务退出**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+130`）。
   - 否则 `retry_count += 1`、`sleep(1s)`、回到循环顶部**重新 spawn 同一条命令**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+138`）。
5. **健康时**：进程正常退出码为 0 也会走到循环顶重新 spawn（比如被外部 kill 但退出码恰好 0），但正常情况下进程常驻、循环体停在 `wait_handle.await` 上不动。

**判据**：这条「启动 60 秒内连续失败 5 次才整体退出，否则无限重启」是硬上限，防止端口被占/模型损坏时无限刷屏（对齐 2.7 节规则 6）。

#### 2.9.4 释放：进程与任务如何被回收

llama-server 的释放是**两级、被动触发**的，Tabby 没有「主动停某个 llama-server」的接口：

**第一级：Drop 掉 Supervisor 的 JoinHandle**（`crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0`）

```rust
impl Drop for LlamaCppSupervisor {
    fn drop(&mut self) {
        self.handle.abort();   // abort 掉 tokio::spawn 的看护 loop
    }
}
```

`handle.abort()` 只取消那个**看护循环任务**，不会直接杀子进程。

**第二级：子进程随 `Command` 的 `kill_on_drop(true)` 被杀**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+40`）

spawn 循环体内创建的 `tokio::process::Command` 设了 `kill_on_drop(true)`：当持有 `process`（`Child`）的看护任务被 abort / 结束、其栈上的 `Child` 被 drop 时，tokio 会向子进程发 `kill`。所以**看护任务被 abort → Child drop → 子进程被 kill**，两级串起来才真正释放 llama-server 进程。

**触发时机（谁持有 Supervisor、什么时候 drop）**：

| Supervisor 形态 | 持有者 | 释放时机 |
|---|---|---|
| 补全/对话进程 | `CompletionServer.server` / `ChatCompletionServer.server`，均为 `Arc<LlamaCppSupervisor>`（`crates/llama-cpp-server/src/lib.rs` · `CompletionServer` `+2` / `ChatCompletionServer` `+2`） | 这些 `*Server` 被 drop、且 `Arc` 强引用计数归零时 |
| 共享进程（补全==对话） | 同一个 `Arc<LlamaCppSupervisor>` 被 chat 和 completion 两个 `*Server` 各 clone 一份（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+29`） | **最后一个** `*Server` drop、计数归零时才释放——只要还有一个服务在用，进程就不退 |
| embedding 进程 | `EmbeddingServer.server`，是**非 Arc 的值字段** `LlamaCppSupervisor`（`crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer` `+2`） | `EmbeddingServer` drop 时直接 drop Supervisor → abort |

**整体生命周期**：这些服务对象都活在 `serve::main` 的栈/`Router` 状态里，`axum::serve` 常驻期间一直存活；**只有 Tabby 主进程收到终止信号、`main` 返回、栈展开时**，`Router` 及其 state 才 drop，进而逐级触发 Supervisor Drop → 子进程 kill。也就是说：

- **正常情况**：llama-server 随 Tabby 主进程一起退出，主进程不死它不死。
- **崩溃自愈**：子进程自己挂了 → 看护循环负责重启（2.9.3），**不是**走释放路径。
- **没有单独「重启模型/换模型不重启主进程」的热替换**：换模型 = 改配置重启整个 `tabby serve`。

> **注意**：`Drop` 依赖 `handle.abort()` + `kill_on_drop` 的组合，没有发 SIGTERM 做优雅停机的逻辑。若主进程被 `SIGKILL`（无法栈展开），llama-server 子进程会成为孤儿进程残留——这是当前实现的行为边界，不是本节推导，运维上若遇「主进程没了但 llama-server 还占着端口」需手动清理。

### 2.9.5 llama-server 二进制是怎么生成的

> 2.9.1 讲的是**运行时**怎么调 llama-server；本节讲**构建期**这个二进制从哪来。关键结论：`llama-server` **不是 Tabby 的 Rust 代码**，而是上游 llama.cpp 用 C/C++ 写的，Tabby 通过 **CMake 从 vendored 子模块现编译**出来，再由构建脚本复制到 `tabby` 同目录。完整展开见 [`topic-llama-server.md`](./topic-llama-server.md) §2。

#### 源码在哪

| 项 | 位置 | 说明 |
|---|---|---|
| 上游源码（vendored 子模块） | `crates/llama-cpp-server/llama.cpp/` | git submodule，`url = https://github.com/ggml-org/llama.cpp.git`（`.gitmodules`）。整个 llama.cpp 仓库被 vendor 进来 |
| 构建驱动脚本 | `crates/llama-cpp-server/build.rs` | Cargo build script，调 `cmake` crate 去 configure + build llama.cpp |
| feature 门控 | `crates/llama-cpp-server/Cargo.toml` | `[features] binary / cuda / rocm / vulkan` |
| CI 构建与打包 | `.github/workflows/release.yml` | `release-llama-server-binary` job（单独编译 llama-server）+ `package-from-upstream` job（和 `tabby` 打成发布包） |

#### 生成逻辑（build.rs，`crates/llama-cpp-server/build.rs` · `main` `+0`）

1. **门控**（`crates/llama-cpp-server/build.rs` · `main` `+0`）：只有开了 `binary` feature 才编译（`if !cfg!(feature="binary") ... return`）；`CI_COVERAGE` 环境变量存在时也跳过。所以 `cargo build` 默认（不带 feature）**不编译 llama-server**，只有 `--features binary`（或 `cuda`/`rocm`/`vulkan`，它们都隐含 `binary`）才会。
2. **CMake configure**（`crates/llama-cpp-server/build.rs` · `main` `+4` -...）：`Config::new("./llama.cpp")` + `profile("Release")`，并定义一批 CMake 开关：
   - `LLAMA_CURL=OFF` —— 关掉 llama.cpp 自己的模型下载（Tabby 自己管下载，见 `topic-model-download`）。
   - `GGML_NATIVE=OFF` / `GGML_NATIVE_DEFAULT=OFF` —— 不按本机 CPU 指令集编译，保证产物可跨机器分发。
   - `BUILD_SHARED_LIBS=OFF` —— 静态链接。
   - **macOS**：`LLAMA_METAL=ON` + `LLAMA_METAL_EMBED_LIBRARY=ON`（Metal 后端，链接 Foundation/Accelerate/Metal/MetalKit framework）。
   - **`cuda` feature**：非 macOS 时 `GGML_CUDA=ON` + `CMAKE_POSITION_INDEPENDENT_CODE=ON`；macOS 上无 CUDA toolkit，打印 warning 并 `GGML_CUDA=OFF`（回落 Metal）。
   - **`rocm` feature**：`GGML_HIPBLAS=ON`，用 `ROCM_ROOT`（默认 `/opt/rocm`）下的 clang/clang++，`AMDGPU_TARGETS` 填一长串 gfx 目标。
   - **`vulkan` feature**：`GGML_VULKAN=ON`。
3. **build + 取产物**（`crates/llama-cpp-server/build.rs` · `main` `+67`）：`config.build()` 触发 CMake 编译；`make_output_binary(&out, "llama-server")` 拼出 `<out>/bin/llama-server<EXE_SUFFIX>`；`copy_to_output(...)`（`omnicopy_to_output` crate）把二进制复制进 Cargo 的输出目录 `target/<profile>/llama-server`——**这就是它最终和 `tabby` 落在同一目录、从而能被 `find_binary_name`（2.9.1 ⑩）找到的原因**。

#### 生成命令

**本地手动编译**（产物落在 `target/release/llama-server`）：

```bash
# CPU 版（macOS 上含 Metal）
cargo build --features binary --release --package llama-cpp-server
# CUDA 版
cargo build --features binary,cuda --release --package llama-cpp-server
```

**CI 里**（`release.yml` `release-llama-server-binary` job）按矩阵逐平台编译，命令形如（`.github/workflows/release.yml:113`）：

```bash
cargo build <build_args> --release --target <target> --package llama-cpp-server
# build_args 例：--features binary（CPU）/ --features binary,cuda（CUDA）
```

然后改名并上传 artifact（`.github/workflows/release.yml:115-123`）：`mv target/<target>/release/llama-server llama-server_<binary>`。

> 注意：llama-server 和 `tabby` 是**两个独立 job** 分别编译的（`release-llama-server-binary` vs `release-binary`），最后在 `package-from-upstream` job 里按版本号配对、`cp` 进同一个目录打成 `tabby_<ver>.tar.gz` / `.zip`（`.github/workflows/release.yml:283-314`）。所以发布包里 `llama-server` 与 `tabby` **同目录**，正对应运行时的二进制定位规则。

#### 与运行时的衔接

- `build.rs` 把 `llama-server` 复制到 `tabby` 同目录 → 运行时 `find_binary_name`（`crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0`）先扫当前 exe 同目录 → 命中 → spawn。**构建期的「放哪」决定了运行期能不能被找到**（2.7 节规则 4）。
- 默认 `cargo build`（无 feature）不产 `llama-server`，这种构建起的 `tabby serve` 一旦配了 Local 模型就会在 `find_binary_name` 处 `panic`——只有带 `--features binary`（或 cuda/rocm/vulkan）的构建才自带推理进程能力。

### 2.9.6 快速排障对照

| 现象 | 大概率原因 | 去哪核实 |
|---|---|---|
| 启动即 `Failed to locate llama-server binary...` | 二进制不在 `tabby` 同目录、`PATH` 也没有 | `find_binary_name`（`crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0`）；检查发布产物是否带 `llama-server` |
| `Failed to find available port` | `30888..40000` 全被占 | `get_available_port`（`crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0`）；`lsof -i` 查占用 |
| 反复打印 `Recent llama-cpp errors:` 后退出 | 启动 60s 内连续失败 5 次 | 看首轮错误行 + `analyze_error_message` 的建议（显存/AVX2） |
| `CUDA memory allocation error` 建议 | 模型太大 / 显存不足 | `analyze_error_message`（`crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0`）；调小模型或 `-ngl` |
| `Illegal instruction`（无 AVX2 的 x86） | CPU 不支持 AVX2 | 换 llama.cpp 兼容二进制 |
| 端点 200 但 `semantic_search` 不可用 | embedding 进程没起（`TABBY_EMBEDDING_ENABLED != yes`） | 2.1 节 embedding 开关；`create_embedding`（`crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0`） |
| 主进程停了但 llama-server 还在 | 主进程被 `SIGKILL`，没走 Drop | 2.9.4 行为边界；手动 kill 残留进程 |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|---|---|---|
| 启动顺序与源码一致 | 读 `crates/tabby/src/serve.rs` · `main` `+0` | ✅ 逐行比对 |
| `llama-server` 在 `30888..40000` 选端口 | 读 `crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0` | ✅ |
| `TABBY_EMBEDDING_ENABLED` 控制 embedding | 读 `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` | ✅ |
| 无模型时端点返回 501 | 读 `crates/tabby/src/serve.rs` · `api_router` `+53` | ✅ |
| 本机 `serve` 实际启动 | `docs/readme.md` + 实测 curl `/v1/health` | ✅ 端口 9080 起 3 个 llama-server |

### 3.2 已知缺口和待验证事项

- [ ] **启动期耗时未做定量测量**：本机实测只记录"秒级"，未计时各阶段（下载/子进程就绪/embedding 加载）。
- [ ] **`--no-webserver` 分支未实测**：EE 构建的隐藏参数，本机是 OSS 构建，未验证其行为。
- [ ] **`SERPER_API_KEY` 分支**：仅当 EE + 环境变量存在时启用，本机未验证。
- [ ] **llama-server 自动重启**：未人为 kill 子进程验证重启与"5 次/60s 退出"边界。
- [ ] **llama-server 释放路径（2.9.4）**：`Drop` → `handle.abort()` → `kill_on_drop` 的实际回收、以及主进程被 `SIGKILL` 时子进程是否残留为孤儿，均为**读码推断**，未做进程级实测。
- [ ] **`otlp_endpoint` 链路**：未接真实 OTLP 采集器验证 trace 上报。

### 3.3 修改联动清单、源码索引与关联文档

**改动任一源码需同步考虑**：

| 改动点 | 联动 |
|---|---|
| 新增 CLI 参数 | `ServeArgs` + `merge_args` + 文档 |
| 改启动顺序 | `serve::main` + 所有服务初始化 |
| 改 llama-server 参数 | `supervisor.rs::new` + `docs/readme.md`（本机端口） |
| 改 `TABBY_EMBEDDING_ENABLED` 语义 | `config.rs` + MCP 路由 + 文档 |
| 改路由挂载 | `api_router` + Swagger UI |
| 改日志级别 | `otel.rs` + `RUST_LOG` 文档 |

**源码索引**（`文件:函数:绝对行号`）：

| 文件 | 函数/项 | 行号 |
|---|---|---|
| `crates/tabby/src/main.rs` | `main` | `:53` |
| `crates/tabby/src/main.rs` | `to_local_config` | `:93` |
| `crates/tabby/src/main.rs` | `fatal!` 宏 | `:76` |
| `crates/tabby/src/otel.rs` | `init_tracing_subscriber` | `:52` |
| `crates/tabby/src/serve.rs` | `ServeArgs` | `:83` |
| `crates/tabby/src/serve.rs` | `main` | `:117` |
| `crates/tabby/src/serve.rs` | `load_model` | `:235` |
| `crates/tabby/src/serve.rs` | `api_router` | `:251` |
| `crates/tabby/src/serve.rs` | `start_heartbeat` | `:370` |
| `crates/tabby/src/serve.rs` | `merge_args` | `:405` |
| `crates/tabby/src/serve.rs` | `try_run_spinner` | `:428` |
| `crates/tabby/src/routes/mod.rs` | `run_app` | `:14` |
| `crates/tabby-common/src/config.rs` | `Config::load` | `:42` |
| `crates/tabby-common/src/config.rs` | `is_embedding_service_enabled` | `:156` |
| `crates/tabby-common/src/config.rs` | `ModelConfig` | `:282` |
| `crates/tabby-common/src/path.rs` | `tabby_root` | `:23` |
| `crates/tabby/src/services/model/mod.rs` | `download_model_if_needed` | `:83` |
| `crates/tabby/src/services/model/mod.rs` | `load_completion_and_chat` | `:30` |
| `crates/tabby/src/services/completion.rs` | `create_completion_service_and_chat` | `:538` |
| `crates/llama-cpp-server/src/supervisor.rs` | `LlamaCppSupervisor::new` | `:24` |
| `crates/llama-cpp-server/src/supervisor.rs` | `start` | `:177` |
| `crates/llama-cpp-server/src/supervisor.rs` | `analyze_error_message` | `:200` |
| `crates/llama-cpp-server/src/supervisor.rs` | `find_binary_name` | `:224` |
| `crates/llama-cpp-server/src/lib.rs` | `api_endpoint` | `:17` |
| `crates/llama-cpp-server/src/lib.rs` | `create_completion_and_chat` | `:220` |
| `crates/llama-cpp-server/src/lib.rs` | `create_embedding` | `:267` |
| `crates/llama-cpp-server/src/lib.rs` | `resolve_model_path` | `:290` |
| `crates/llama-cpp-server/src/supervisor.rs` | `get_available_port` | `:247` |
| `crates/llama-cpp-server/src/supervisor.rs` | `Drop` | `:257` |
| `crates/llama-cpp-server/build.rs` | `main`（CMake 驱动 + 复制产物） | `:6` |
| `crates/llama-cpp-server/build.rs` | `make_output_binary` | `:78` |
| `crates/tabby/src/services/health.rs` | `HealthState::new` | `:102` |
| `ee/tabby-webserver/src/webserver.rs` | `Webserver::new` | `:34` |
| `ee/tabby-webserver/src/webserver.rs` | `Webserver::attach` | `:59` |
| `ee/tabby-webserver/src/path.rs` | `db_file` | `:9` |

**关联文档**：

- `docs/topics/topic-model-download.md` —— 模型下载的详细流程（`load_model` 调用的 `download_model` 全链路）。
- `docs/topics/topic-llama-server.md` —— `llama-server` 专题（二进制的生成/编译/发布打包 + 运行期使用/调用/释放，本篇 2.9 的展开）。
- `docs/sourceReader/`（四层文档库）—— 各模块的通用读法。
- `docs/readme.md` —— 本机安装/运维/端口实测（含 `tabby serve` 实际命令）。
