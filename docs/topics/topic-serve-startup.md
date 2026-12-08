# 专题：`serve` 启动过程（从命令行参数到 HTTP 服务监听）

> **代码基准**：`adrian@fa25b1cf252330ac5fc18b338886e388c858f514`；工作区干净（`git status --short` 为空）；核实日期：2026-12-08。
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
| `config.toml` | 输入 | 位于 `TABBY_ROOT/config.toml`；不存在则用默认配置 |
| IDE/编辑器扩展、MCP 客户端、curl | 调用方 | 服务起来后打 `/v1/...` 与 `/mcp/*` |

**真实入口**（唯一）：命令行 `tabby serve [OPTIONS]`。子命令解析在 `crates/tabby/src/main.rs:27-33`，`ServeArgs` 在 `crates/tabby/src/serve.rs:83-115`。

**前置条件**：

1. `tabby` 可执行文件存在（含 `llama-server` 在**同一目录或 PATH** 上，仅当用到 Local 模型时）。
2. `TABBY_ROOT`（或默认 `~/.tabby`）可写——启动会 `create_dir_all` 并设权限 `0700`。
3. 用 Local 模型时，权重要么已下载，要么网络可拉到注册表（`https://raw.githubusercontent.com/<registry>/registry-tabby/main/models.json`）。
4. 端口可绑定（默认 `0.0.0.0:8080`）；若同时有多个 Local 模型，需要 `30888..40000` 里有足够多空闲端口。

**命令参数**（`serve.rs:84-115`）：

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
⑨ create_completion_service_and_chat ── 起 llama-server 子进程(补全/对话/embedding)
   │                                      └─ 子进程挂→自动重启; 连续5次&<60s→exit(1)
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
| ③ 配置 | `TABBY_ROOT/config.toml` | `serdeconv::from_toml_file` + 目录/模型校验 | `Config` 结构 | 后续所有装配 |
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
| 主入口 | `main` | `crates/tabby/src/main.rs:53` |
| 子命令分发 | `Commands::Serve` | `crates/tabby/src/main.rs:71` |
| serve 编排 | `serve::main` | `crates/tabby/src/serve.rs:117` |
| 日志/OTel | `otel::init_tracing_subscriber` | `crates/tabby/src/otel.rs:52` |
| 配置加载 | `Config::load` | `crates/tabby-common/src/config.rs:42` |
| 模型下载 | `download_model_if_needed` | `crates/tabby/src/services/model/mod.rs:83` |
| llama 子进程 | `LlamaCppSupervisor::new` | `crates/llama-cpp-server/src/supervisor.rs:24` |
| 补全/对话装配 | `create_completion_service_and_chat` | `crates/tabby/src/services/completion.rs:538` |
| 路由装配 | `api_router` | `crates/tabby/src/serve.rs:251` |
| 心跳 | `start_heartbeat` | `crates/tabby/src/serve.rs:370` |
| HTTP 启动 | `run_app` | `crates/tabby/src/routes/mod.rs:14` |

**测试**：`completion.rs:567+` 有 `#[cfg(test)]` 模块（请求解析/语言检测等单测）；启动主链路本身无集成测试（`serve.rs` 无 `#[test]`），靠 `health` 与 `models` 的 handler 单测覆盖。

### 2.2 技术前置条件：配置、依赖、初始化、权限与数据

**配置来源**（按优先级从高到低）：

1. CLI 参数：`--model`/`--chat-model`/`--host`/`--port`/`--device`/`--chat-device`/`--parallelism`/`--no-webserver`。
2. `config.toml`（`TABBY_ROOT/config.toml`）：`repositories`/`server`/`model`/`completion`/`embedding`/`answer`/`additional_languages`。
3. 默认值（`Default` impl）：`completion_timeout=30`、`parallelism=4`、`num_gpu_layers=9999`、`context_size=4096`、embedding 默认 `Nomic-Embed-Text`。

**环境变量**（启动路径读到的）：

| 变量 | 作用 | 位置 |
|---|---|---|
| `TABBY_ROOT` | 数据根目录（默认 `~/.tabby`） | `path.rs:5-11` |
| `TABBY_MODEL_CACHE_ROOT` | 模型缓存根（默认 `TABBY_ROOT/models`） | `path.rs:12-13` |
| `TABBY_EMBEDDING_ENABLED` | `yes` 才启用 embedding 服务 | `config.rs:156-161` |
| `TABBY_DISABLE_USAGE_COLLECTION` | 非空即关闭匿名用量上报 | `usage.rs:75-80` |
| `RUST_LOG` | 追加到默认日志级别（`{dirs},{env}`） | `otel.rs:76-78` |
| `LLAMA_CPP_N_THREADS` | 传给 llama-server `-t` | `supervisor.rs:69-71` |
| `LLAMA_CPP_N_GPU_LAYERS` | 覆盖 GPU 层数（否则 9999/0） | `main.rs:94-99` |
| `LLAMA_CPP_FAST_ATTENTION` | 存在即 `-fa` | `main.rs:104` |
| `LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE` | embedding ubatch（默认 4096） | `supervisor.rs:80-82` |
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

主链路（`serve.rs::main`，`serve.rs:117-233`）逐行：

```rust
// serve.rs:117-233  (核心顺序，非逐字)
let config = merge_args(config, args);                 // 118 参数覆盖配置
load_model(&config).await;                             // 120 模型下载前置
let tx = try_run_spinner();                            // 122 生产构建才显示 spinner
let mut webserver = None;                              // 125 (EE 才有值)
#[cfg(feature="ee")] webserver = Some(!args.no_webserver);   // 127-130
let embedding = if is_embedding_service_enabled() {    // 132
    embedding::create(&config.model.embedding).await   // 133 起 embedding llama-server
} else { None };
#[cfg(feature="ee")] let ws = ... Webserver::new(...)  // 138-145 打开 DB
let mut logger = Arc::new(create_event_logger());      // 147 事件日志器
#[cfg(feature="ee")] if let Some(ws)=&ws { logger = ws.logger(); }  // 149-152
let index_reader_provider = embedding.is_some().then(|| Arc::new(IndexReaderProvider::default()));  // 154-156
let docsearch = embedding.zip(index_reader_provider.clone()).map(...); // 158-165
let code = embedding.zip(index_reader_provider).map(...);              // 167-174
let (completion, completion_stream, chat) = create_completion_service_and_chat(...).await;  // 177-184
let chat_state = chat.as_ref().map(|c| Arc::new(ChatState{...}));      // 186-191
let mut api = api_router(...).await;                                   // 192-201
let mut doc = ApiDoc::openapi();  // 202 (EE 合并 EEApiDoc)
let mut ui = Router::new().merge(SwaggerUi::new("/swagger-ui").url("/api-docs/openapi.json", doc))
    .fallback(|| async { Redirect::temporary("/swagger-ui") });        // 205-207
#[cfg(feature="ee")] if let Some(ws)=&ws { (api, ui) = ws.attach(...).await; }  // 209-225
if let Some(tx) = tx { tx.send(()).unwrap_or_else(|_| warn!(...)); }    // 227-230 停 spinner
start_heartbeat(args, &config, webserver);                              // 231
run_app(api, Some(ui), args.host, args.port).await                      // 232
```

各关键函数：

**`Config::load`**（`config.rs:42-89`）：文件不存在→`Ok(Default)`；解析失败→`context("Config file '{}' is not valid")` 由 `main` 的 `expect` 炸掉；`validate_dirs` 失败→警告+回退默认；`validate_config` 失败→警告+`exit(1)`。

**`merge_args`**（`serve.rs:405-426`）：`--model` 覆盖 `model.completion`（若原来有则 `warn "Overriding completion model from config.toml..."`）；`--chat-model` 同理。都用 `to_local_config(model, parallelism, device)` 构造 `ModelConfig::Local`。

**`to_local_config`**（`main.rs:93-106`）：`num_gpu_layers = device!=Cpu ? (env LLAMA_CPP_N_GPU_LAYERS 或 9999) : 0`；`enable_fast_attention = Some(LLAMA_CPP_FAST_ATTENTION 是否存在)`。

**`load_model`**（`serve.rs:235-249`）：completion/chat 槽位若 `Local` → `download_model_if_needed(model_id, kind)`；embedding 若启用且 `Local` → 同样。

**`download_model_if_needed`**（`model/mod.rs:83-89`）：`fs::metadata(model)` 成功→`info "Loading model from local path {model}"` 跳过；否则 `download_model(model, true, Some(kind))`（详见 `topic-model-download`）。

**`create_completion_service_and_chat`**（`completion.rs:538-565`）：`model::load_code_generation_and_chat(completion, chat)` → 得到 `code_generation/completion_stream/chat/prompt`；`code_generation` 有值才建 `CompletionService::new(config, code_generation, code, logger, prompt.unwrap_or_else(panic "Prompt template is required for code completion").prompt_template)`。注意：**Http 补全模型没有 prompt_template 会 panic**。

**`model::load_code_generation_and_chat`**（`model/mod.rs:13-28`）→ **`load_completion_and_chat`**（`model/mod.rs:30-81`）：
- 补全+对话**都是 Local** → `llama_cpp_server::create_completion_and_chat(completion, chat)`（两者共享同一个 llama-server 实例，`llama-cpp-server/src/lib.rs:220-265`）。
- 否则 per-slot：`Http` → `http_api_bindings::create/create_chat`；`Local` → `create_completion/create_chat_completion`。

**`LlamaCppSupervisor`**（`supervisor.rs:24-171`）关键点：
- `new`：`find_binary_name()`（`supervisor.rs:224-245`：先看当前 exe 同目录 `llama-server*`，再看 `which("llama-server")`；找不到→`panic "Failed to locate llama-server binary..."`）；`get_available_port()`（`supervisor.rs:247-251`：`30888..40000` 找可 bind 的端口）。
- spawn 循环：`Command(llama-server) -m <model> --cont-batching --port <port> -np <parallelism> --ctx-size <ctx_size>`，`kill_on_drop(true)`，stderr piped、stdout null；`LLAMA_CPP_N_THREADS`→`-t`；`num_gpu_layers>0`→`-ngl`；embedding→`--embedding --ubatch-size`；`chat_template`→`--chat-template`；`enable_fast_attention`→`-fa`。
- 读 stderr 收集最近 100 行（排除 `GET /health` 行）；进程退出非 0 → 打印警告 +（首轮）`Recent llama-cpp errors:` + 建议（`analyze_error_message`，`supervisor.rs:200-222`：`cudaMalloc`→CUDA 建议；x86 无 AVX2 + `Illegal instruction`→下载兼容二进制建议）；若 `retry_count>=5 && initial_time<60s` → `eprintln` 致命错误 + `exit(1)`；否则 `retry_count++`、sleep 1s、重启。
- `start()`（`supervisor.rs:177-197`）：`reqwest` `no_proxy` 客户端 GET `http://127.0.0.1:<port>/health`，超时 1s，未成功每 1s 重试直到成功。
- `Drop`：`handle.abort()`（`supervisor.rs:257-261`）。

**事件日志器**（`services/event.rs`）：`create_event_logger`（`event.rs:121`）→ `EventService::new(events_dir)`（`event.rs:51`，写 `TABBY_ROOT/events/`）。

**`api_router`**（`serve.rs:251-368`）路由装配表：

| 路径 | 方法 | 有值时 | 无值时 |
|---|---|---|---|
| `/v1/events` | POST | `routes::log_event` | — |
| `/v1/health` | POST/GET | `routes::health` | — |
| `/v1beta/models` | GET | `routes::models` | — |
| `/v1/completions` | POST | `routes::completions`（`TimeoutLayer(completion_timeout)`；非 EE 或 `no_webserver` 时加 `AllowedCodeRepository`） | 501 |
| `/v1/chat/completions` | POST | `routes::chat_completions` | 501 |
| `/v1beta/chat/completions` | POST | `routes::chat_completions` | 501 |
| `/v1beta/server_setting` | GET | EE 且 `no_webserver` 时挂 / 非 EE 总挂 | — |
| `/mcp/*` | 各种 | `tabby_mcp_server::routes(config, code)` | 仍挂（code=None 时部分端点无） |
| `/metrics` | GET | Prometheus | — |

挂载前的两个 `warn`（`serve.rs:355-360`）：`code.is_none()` → "Embedding service is disabled: MCP `semantic_search` is not available"；`config.repositories.is_empty()` → "No repositories configured: MCP code search endpoints are not mounted"。

**`run_app`**（`routes/mod.rs:14-53`）：`PrometheusMetricLayer::pair` → `api.layer(CorsLayer::permissive()).layer(prometheus).route("/metrics", ...)` → 合并 `ui` → 打印 banner（`📄 Version {env!("CARGO_PKG_VERSION")}`、`🚀 Listening at http://{address}`）→ `TcpListener::bind(address).await.unwrap()` → `axum::serve(listener, app.into_make_service_with_connect_info::<SocketAddr>()).await.unwrap_or_else(|err| fatal!("Error happens during serving: {err}"))`。

**`start_heartbeat`**（`serve.rs:370-385`）：新建 `HealthState`，`tokio::spawn` 循环 `usage::capture("ServeHealth", &state)` + `sleep(3000s)`（约 50 分钟一次）。

### 2.4 健康检查的模型状态如何构成

`health::HealthState::new`（`services/health.rs:102-143`）：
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

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|---|---|---|
| 启动顺序与源码一致 | 读 `serve.rs:117-233` | ✅ 逐行比对 |
| `llama-server` 在 `30888..40000` 选端口 | 读 `supervisor.rs:247-251` | ✅ |
| `TABBY_EMBEDDING_ENABLED` 控制 embedding | 读 `config.rs:156-161` | ✅ |
| 无模型时端点返回 501 | 读 `serve.rs:304-342` | ✅ |
| 本机 `serve` 实际启动 | `docs/readme.md` + 实测 curl `/v1/health` | ✅ 端口 9080 起 3 个 llama-server |

### 3.2 已知缺口和待验证事项

- [ ] **启动期耗时未做定量测量**：本机实测只记录"秒级"，未计时各阶段（下载/子进程就绪/embedding 加载）。
- [ ] **`--no-webserver` 分支未实测**：EE 构建的隐藏参数，本机是 OSS 构建，未验证其行为。
- [ ] **`SERPER_API_KEY` 分支**：仅当 EE + 环境变量存在时启用，本机未验证。
- [ ] **llama-server 自动重启**：未人为 kill 子进程验证重启与"5 次/60s 退出"边界。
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
| `crates/llama-cpp-server/src/lib.rs` | `create_completion_and_chat` | `:220` |
| `crates/tabby/src/services/health.rs` | `HealthState::new` | `:102` |
| `ee/tabby-webserver/src/webserver.rs` | `Webserver::new` | `:34` |
| `ee/tabby-webserver/src/webserver.rs` | `Webserver::attach` | `:59` |
| `ee/tabby-webserver/src/path.rs` | `db_file` | `:9` |

**关联文档**：

- `docs/topics/topic-model-download.md` —— 模型下载的详细流程（`load_model` 调用的 `download_model` 全链路）。
- `docs/sourceReader/`（四层文档库）—— 各模块的通用读法。
- `docs/readme.md` —— 本机安装/运维/端口实测（含 `tabby serve` 实际命令）。
