# 专题：命令行参数与子命令（`tabby` 与 `tabby-index-cli` 两个二进制、5 个子命令、11 个参数）

> **代码基准**：`adrian@d48ed8f35`（核实日期 2026-12-17；工作区相对该提交**无源码改动**，仅有 `docs/` 下的未提交文档改动，不影响本篇结论）。版本号 `0.33.0-dev.0`。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：覆盖仓库里**全部**通过命令行接收参数的可执行程序：`crates/tabby`（`tabby serve` / `tabby download`，含两个隐藏参数）、`crates/tabby-index-cli`（`inspect` / `bench` / `head`）。逐个写清：参数名与取值类型、默认值、必填与依赖关系、参数在哪个符号里被消费、参数如何变成运行时配置、解析失败时的退出码与输出、以及参数与 `config.toml`/环境变量之间的**优先级与冲突**。
> **不覆盖**：`serve` 之后的请求处理链路（见 [API 服务](topic-api-server.md) 与 [serve 启动流程](topic-serve-startup.md)）；模型下载的重试与校验细节（见 [模型下载](topic-model-download.md)）；`llama-server` 自身的命令行（它是子进程，参数由 `LlamaCppSupervisor` 拼，不是用户参数，见 [llama-server](topic-llama-server.md)）；IDE 扩展侧的 CLI（不在本仓库）。
> **术语约定**：子命令（subcommand，写在 `tabby` 后面的第一个词，如 `serve`）；位置参数（positional，不带 `--` 的裸值）；参数解析器（clap，Rust 的库，把 `argv` 变成结构体）；隐藏参数（`hide = true`，能被使用但不出现在 `--help` 里）；feature（Cargo 的编译期开关，决定某段代码/某个参数是否被编译进二进制）；TABBY_ROOT（数据根目录，默认 `~/.tabby`，用环境变量 `TABBY_ROOT` 覆盖）。

---

## 0. 结论速览

### 0.1 这项能力现在能做什么

Tabby 在命令行层面只有**两件事**：把 Tabby 起成一个常驻 HTTP 服务（`tabby serve`），或者提前把模型权重拉到本地（`tabby download`）。另有一个**给开发者用的**离线索引查看工具（`tabby-index-cli`，三个子命令，只读 tantivy 索引目录）。三者的共同点：**参数只能来自命令行**——没有任何一个参数绑定了环境变量，也没有 `--config` 这类开关去指向另一份配置文件。配置文件路径是写死的 `$TABBY_ROOT/config.toml`，模型、端口之外的绝大部分行为都只能改这个文件，不能从命令行改。

用户可见的结果：`serve` 成功后进程常驻并打印 banner + `🚀 Listening at http://<host>:<port>`；`download` 成功后打印一行 `model '<id>' is ready` 并退出；`tabby-index-cli` 把索引的段/字段占用或文档内容打到 stdout。**失败时用户看到的不是友好报错，而是三类退出码**：参数写错是 `2`（clap 的用法错误），配置校验失败是 `1`，代码里 `unwrap`/`panic!` 撞上是 `101`（Rust panic）。这三类退出码的区别是排障时的第一判据。

### 0.2 关键结论、适用范围与不做什么

| # | 结论 | 证据 |
|---|---|---|
| 1 | 全仓只有 **2 个二进制 target**：`tabby`（2 个子命令）与 `tabby-index-cli`（3 个子命令）；`aim-downloader` 是**库**不是 CLI（唯一 clap 用法是 `crate_version!` 拼字符串） | `crates/tabby/src/main.rs` · `enum Commands` `+0`；`crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0`；`crates/aim-downloader/src/consts.rs` · `crate_version` 调用点 |
| 2 | 子命令是**必填**的：裸跑 `tabby` 不打印帮助、直接报用法错误退出 `2` | `crates/tabby/src/main.rs` · `struct Cli` `+1`（`command: Commands` 无 `Option`、无 `default_subcommand`） |
| 3 | **没有任何参数绑定环境变量**（全仓 clap 属性只有 `requires`/`hide`/`default_value*`，无 `env =`）——`TABBY_PORT` 这类变量**不存在**，端口只能 `--port` 或默认 8080 | `crates/tabby/src/serve.rs` · `struct ServeArgs` `+0~+30`；`crates/tabby-index-cli/src/main.rs` · `struct Cli` `+0~+7` |
| 4 | **没有 `--config` 参数**：配置路径恒为 `$TABBY_ROOT/config.toml`，想换配置只能换 `TABBY_ROOT` | `crates/tabby-common/src/path.rs` · `config_file` `+0`；`crates/tabby-common/src/config.rs` · `load` `+1` |
| 5 | 两个参数是**隐藏**的：`--otlp-endpoint`（顶层）与 `--no-webserver`（`serve` 子命令），`--help` 里都看不到 | `crates/tabby/src/main.rs` · `struct Cli` `+4`；`crates/tabby/src/serve.rs` · `struct ServeArgs` `+28` |
| 6 | `--otlp-endpoint` 是**顶层**参数，必须写在子命令**前面**；写在 `serve` 后面直接报 `unexpected argument` 退出 `2` | `crates/tabby/src/main.rs` · `struct Cli` `+4`（不在 `ServeArgs` 里）；实测 `tabby serve --otlp-endpoint http://x` → `exit=2` |
| 7 | `--no-webserver` 只在 `feature = "ee"` 下存在（`#[cfg(feature = "ee")]`）；`--no-default-features` 且不带 `ee` 编译出来的二进制**没有这个参数** | `crates/tabby/src/serve.rs` · `struct ServeArgs` `+27~+30`；`crates/tabby/Cargo.toml` · `[features] default = ["ee", ...]` |
| 8 | `--chat-device` **依赖** `--chat-model`：只给 `--chat-device` 会报 `required arguments were not provided: --chat-model` | `crates/tabby/src/serve.rs` · `struct ServeArgs` `+19`（`requires("chat_model")`）；实测 `exit=2` |
| 9 | `--device` **不选择推理后端**，只决定 `num_gpu_layers` 是 `0` 还是 `9999`；真正的 GPU 后端是**编译期**由 llama.cpp 的 CMake 开关定的 | `crates/tabby/src/main.rs` · `to_local_config` `+1~+9`；`crates/llama-cpp-server/build.rs` · `main` `+15`、`+24`、`+35`、`+62` |
| 10 | 同一字段在两条入口上默认值**不同**：CLI 给的 `parallelism` 默认 `1`，`config.toml` 里 `LocalModelConfig.parallelism` 默认 `4` | `crates/tabby/src/serve.rs` · `struct ServeArgs` `+26`（`default_value_t = 1`）；`crates/tabby-common/src/config.rs` · `default_parallelism` `+0`（返回 4） |
| 11 | `--model`/`--chat-model` **覆盖** `config.toml` 的同名槽位，覆盖时会打 `warn!`；不覆盖的槽位（如 `embedding`）仍按配置文件走 | `crates/tabby/src/serve.rs` · `merge_args` `+2~+18` |
| 12 | 配置加载发生在**分派之前**，所以 `tabby download` 也会因为 `config.toml` 非法而**起不来**（哪怕下载跟配置无关） | `crates/tabby/src/main.rs` · `main` `+6`（`Config::load` 在 `match cli.command` 之前） |
| 13 | `tabby-index-cli` 的 `--index-dir` 是**顶层**参数，必须写在子命令**前面**；写在子命令后面报 `unexpected argument` 退出 `2` | `crates/tabby-index-cli/src/main.rs` · `struct Cli` `+4~+7`；实测 `inspect --index-dir /tmp/x` → `exit=2` |
| 14 | 退出码三分：`2` = 参数/用法错误（clap），`1` = 配置校验失败或 `anyhow` 错误返回，`101` = panic（含 `unwrap` 失败、模型 id 非法、端口被占） | 实测矩阵见 §1.7 |
| 15 | `--port 0` **能起**，但 banner 打印的是 `Listening at http://0.0.0.0:0`（不是真实分配到的端口），日志会骗人 | `crates/tabby/src/routes/mod.rs` · `run_app` `+16`（打印的是入参 `port`，不是 `listener.local_addr()`） |

**适用范围**：任何直接敲 `tabby ...` / `tabby-index-cli ...` 的场景——本机开发、Docker 容器 `command:`、CI 里的 golden test、`docker-compose`。**不做什么**：不定义任何"业务开关"参数；不做参数级鉴权；不做参数热更新（改了只能重启进程）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 说明 |
|---|---|---|
| 操作者 | 敲命令的人或脚本 | 决定子命令与参数；只看 stdout/stderr 与退出码 |
| `tabby` 主进程 | 编排者 | 解析参数 → 初始化日志 → 加载配置 → 建数据目录 → 分派到 `serve`/`download` |
| `tabby-index-cli` | 只读工具 | 直接打开 tantivy 索引目录，把结果打到 stdout；不参与服务 |
| `llama-server` 子进程 | 推理引擎 | 由 `serve` 间接拉起，其参数**不由用户提供**，由 `LlamaCppSupervisor` 拼 |
| 外部依赖 | 模型注册表 / OTLP 采集器 | `download` 与本地模型启动需要 `raw.githubusercontent.com` 可达；`--otlp-endpoint` 需要采集器可达 |

**前置条件**（不满足时的表现逐条给在 §1.7）：① `TABBY_ROOT` 指向的目录可写（进程会 `create_dir_all` 并 `chmod 0700`）；② `$TABBY_ROOT/config.toml` 存在且合法（不存在走默认配置，存在但不合法则按两种错误分别退出 `1` 或 `101`）；③ 端口未被占用；④ 用 `--device` 走 GPU 时，二进制必须是**带对应 feature 编译**的，否则参数照收但后端仍是 CPU。

### 1.2 两个 CLI 二进制与一个 schema example

| 程序 | 二进制名 | 子命令 | 参数个数 | 典型调用者 | 是否常驻 |
|---|---|---|---|---|---|
| `tabby` | `tabby` | `serve`、`download` | 顶层 1（隐藏）+ `serve` 8（含 1 隐藏）+ `download` 2 | 人、Docker `command:`、golden test、`evaluator.py` | `serve` 常驻，`download` 一次性 |
| `tabby-index-cli` | `tabby-index-cli` | `inspect`、`bench`、`head` | 顶层 1 + `bench` 2 + `head` 2 | 开发者手工排障 | 全部一次性 |
| `tabby-schema`（example，非 CLI） | 无独立 CLI 入口 | 无 | 0 | `make update-graphql-schema` | 一次性 |

`tabby` 的版本输出能反证子命令是 clap 的独立命令：顶层 `-V` 打印 `tabby 0.33.0-dev.0`，而 `tabby serve -V` 打印 `tabby-serve 0.33.0-dev.0`、`tabby-index-cli head -V` 打印 `tabby-index-cli-head 0.33.0-dev.0`（因为 `#[command(propagate_version = true)]` 让每个子命令都带版本，名字由「父名-子名」拼出）。

### 1.3 生产主流程图

```mermaid
flowchart TD
    A["操作者敲命令<br/>tabby serve / tabby download / tabby-index-cli ..."] --> B{"clap 解析 argv"}
    B -- "参数非法/缺必填/子命令缺失" --> B1["打印 error + Usage 到 stderr<br/>exit 2"]
    B -- "解析成功" --> C["tabby: Cli::parse 得到 Cli 结构体<br/>index-cli: 得到 Cli 结构体"]
    C --> D["tabby: otel::init_tracing_subscriber(otlp_endpoint)"]
    D --> E["Config::load()<br/>读 $TABBY_ROOT/config.toml"]
    E -- "TOML 语法/类型错" --> E1["panic Must be able to load config<br/>exit 101"]
    E -- "validate_dirs 失败" --> E2["红字 Parsing config failed<br/>回落默认配置后继续"]
    E -- "validate_config 失败" --> E3["红字 Parsing config failed<br/>process::exit(1)"]
    E -- "成功或无配置文件" --> F["create_dir_all(TABBY_ROOT) + chmod 0700"]
    E2 --> F
    F --> G{"match cli.command"}
    G -- "Serve" --> H["merge_args: --model/--chat-model 覆盖 config 槽位"]
    H --> I["load_model: 按槽位下载缺失权重"]
    I --> J["装配服务 + 路由（no_webserver 决定挂不挂 EE 管理面）"]
    J --> K["run_app: TcpListener::bind(host, port)"]
    K -- "端口被占" --> K1["unwrap panic: AddrInUse<br/>exit 101"]
    K -- "绑定成功" --> K2["打印 banner + Listening at<br/>进程常驻"]
    G -- "Download" --> L["download_model(model, prefer_local_file, None)"]
    L -- "model_id 非法/查不到" --> L1["panic Invalid model id<br/>exit 101"]
    L -- "下载失败重试耗尽" --> L2["panic Failed to fetch model<br/>exit 101"]
    L -- "成功或本地已齐" --> L3["info model is ready<br/>exit 0"]
    C --> M["index-cli: index_dir = -i 或 $TABBY_ROOT/index"]
    M --> N{"match Commands"}
    N -- "Inspect" --> N1["run_inspect_cli 打印段/字段占用"]
    N -- "Bench" --> N2["run_bench_cli 读 queries 文件打表"]
    N -- "Head" --> N3["run_head_cli 打 num_docs 条文档 JSON"]
    N1 -- "目录不存在" --> N4["Error: Directory does not exist<br/>exit 1"]
```

图上的每个判定点在 §1.7 的异常矩阵里都能查到具体报错文本与退出码；`exit 2` 的分支全部发生在 `main` 之前（clap 自己退出），所以**参数错误永远不会留下半初始化的进程**。

### 1.4 参数总表：`tabby`

**顶层（`tabby` 与子命令之间）**

| 参数 | 取值类型 | 默认 | 必填 | 是否出现在 `--help` | 生效位置 |
|---|---|---|---|---|---|
| `--otlp-endpoint <OTLP_ENDPOINT>` | `String` | 无 | 否 | **否**（`hide = true`） | `main` 传给 `init_tracing_subscriber`，建 OTLP span 导出器 |
| `-h, --help` | 开关 | — | 否 | 是 | clap 自动 |
| `-V, --version` | 开关 | — | 否 | 是 | clap 自动（`propagate_version = true` 使子命令也带） |

**`tabby serve`**

| 参数 | 取值类型 | 默认 | 必填 | 说明与生效位置 |
|---|---|---|---|---|
| `--model <MODEL>` | `String` | 无 | 否 | 覆盖 `config.model.completion`，走 `to_local_config`；原值存在时打 `warn!` |
| `--chat-model <CHAT_MODEL>` | `String` | 无 | 否 | 覆盖 `config.model.chat`，原值存在时同样打 `warn!`；与 `--model` 各自独立合并，互不影响 |
| `--host <HOST>` | `IpAddr` | `0.0.0.0` | 否 | 直接传给 `TcpListener::bind`；非法 IP 字面量由 clap 拒（`invalid IP address syntax`） |
| `--port <PORT>` | `u16` | `8080` | 否 | 与 `--host` 一起拼成监听地址交给 `TcpListener::bind`；`>65535` 由 clap 拒（`not in 0..=65535`） |
| `--device <DEVICE>` | 枚举 `cpu/cuda/rocm/metal/vulkan` | `cpu` | 否 | 只决定 `num_gpu_layers`（`cpu`→0，其他→`9999` 或环境变量 `LLAMA_CPP_N_GPU_LAYERS`），并写入健康状态 |
| `--chat-device <CHAT_DEVICE>` | 枚举 `cpu/cuda/rocm/metal/vulkan` | 无（缺省等于 `--device`） | 否，但**要求 `--chat-model`** | 只对 chat 槽位的 `num_gpu_layers` 生效 |
| `--parallelism <PARALLELISM>` | `u8` | `1` | 否 | 传给 `ModelConfig::new_local`，最终成为 `llama-server` 的 `-np` |
| `--no-webserver` | 开关（布尔标志，不接受值） | `false` | 否 | **隐藏**；仅 `feature = "ee"` 下存在；置真时不建 EE 库、不挂管理面、`/v1beta/server_setting` 才由 OSS 路由提供 |

**`tabby download`**

| 参数 | 取值类型 | 默认 | 必填 | 说明 |
|---|---|---|---|---|
| `--model <MODEL>` | `String` | 无 | **是** | 必填；缺失时 clap 报 `required arguments were not provided` |
| `--prefer-local-file` | 开关 | `false` | 否 | 本地文件齐了就直接返回，不再去注册表比对版本 |

**实机帮助原文**（`./target/debug/tabby serve --help`，2026-12-17 实测）：

```text
Options:
      --model <MODEL>              Model id for `/completions` API endpoint
      --chat-model <CHAT_MODEL>    Model id for `/chat/completions` API endpoints
      --host <HOST>                [default: 0.0.0.0]
      --port <PORT>                [default: 8080]
      --device <DEVICE>            Device to run model inference [default: cpu] [possible values: cpu, cuda, rocm, metal, vulkan]
      --chat-device <CHAT_DEVICE>  Device to run chat model [default equals --device arg] [possible values: cpu, cuda, rocm, metal, vulkan]
      --parallelism <PARALLELISM>  Parallelism for model serving - increasing this number will have a significant impact on the memory requirement e.g., GPU vRAM [default: 1]
  -h, --help                       Print help
  -V, --version                    Print version
```

注意 `--help` 里**没有** `--otlp-endpoint`（顶层隐藏）也**没有** `--no-webserver`（子命令隐藏）——这两个参数只能靠读源码或 CHANGELOG 得知，这是本篇最容易被踩到的发现性缺口。

### 1.5 参数总表：`tabby-index-cli`

**顶层**

| 参数 | 取值类型 | 默认 | 必填 | 生效位置 |
|---|---|---|---|---|
| `-i, --index-dir <INDEX_DIR>` | `PathBuf` | 无（缺省用 `$TABBY_ROOT/index`） | 否 | `crates/tabby/src/main.rs` · `main` `+2` 处 `unwrap_or(tabby_common::path::index_dir())`，之后传给三个子命令 |

**`inspect`**：无参数。**`bench`**：`-q, --queries <QUERIES>`（`PathBuf`，必填）、`-n, --num-repeat <NUM_REPEAT>`（`usize`，默认 1）。**`head`**：`-n, --num-docs <NUM_DOCS>`（`usize`，默认 1）、`-c, --corpus <CORPUS>`（`String`，默认 `code`）。

三个子命令都**不接受**位置参数，且 `-i` 不是 `global`：写在子命令后面会被判为未知参数（实测 `exit=2`）。

### 1.6 输入、处理环节、输出与接收方

| 环节 | 输入 | 处理 | 输出 | 接收方 |
|---|---|---|---|---|
| ① 解析 | `argv` | clap derive 生成的 `Parser::parse` | `Cli` 结构体 | `main` |
| ② 日志初始化 | `--otlp-endpoint`、`RUST_LOG` | 建 tracer provider（有端点时）+ fmt 层；默认 directive 按 `prod` feature 分档 | tracing subscriber | 终端 / OTLP 采集器 |
| ③ 配置 | `$TABBY_ROOT/config.toml` | `serdeconv::from_toml_file` + `validate_dirs` + `validate_config` | `Config` | 后续装配 |
| ④ 目录 | `TABBY_ROOT` | 建目录、`chmod 0700` | 目录就绪 | 模型/索引/事件/DB |
| ⑤ 分派 | `Cli.command` | `match` 到 `serve::main` 或 `download::main` | 进入对应流程 | — |
| ⑥ 参数合并 | `ServeArgs` + `Config` | `merge_args` 用 CLI 覆盖 `model.completion`/`model.chat` | 新 `Config` | 下载与装配 |
| ⑦ 监听 | `--host` + `--port` | `SocketAddr::from` + `TcpListener::bind` | 监听套接字 | 操作系统 |
| ⑧ 索引工具 | `-i` + 子命令参数 | 打开 tantivy 索引、遍历段 | stdout 文本/JSON | 开发者 |

### 1.7 业务分支、异常表现、重复操作与边界

**退出码矩阵（全部为 2026-12-17 在本机 `target/debug` 二进制上的实测）**

| 命令 | 退出码 | 关键输出 |
|---|---|---|
| `tabby --help` / `tabby -V` | `0` | 用法 / `tabby 0.33.0-dev.0` |
| `tabby`（裸跑） | `2` | `Usage: tabby <COMMAND>`（不打印帮助正文） |
| `tabby bogus` | `2` | `error: unrecognized subcommand 'bogus'` |
| `tabby serve --port abc` | `2` | `invalid value 'abc' for '--port <PORT>'` |
| `tabby serve --port 70000` | `2` | `70000 is not in 0..=65535` |
| `tabby serve --parallelism 256` | `2` | `256 is not in 0..=255` |
| `tabby serve --host notanip` | `2` | `invalid IP address syntax` |
| `tabby serve --device CPU` | `2` | `invalid value 'CPU'`，附 `[possible values: ...]` |
| `tabby serve --device tpu` | `2` | `invalid value 'tpu'`，附 `[possible values: ...]` |
| `tabby serve --model a --model b` | `2` | `cannot be used multiple times`（同名参数不可重复） |
| `tabby serve --chat-device cpu` | `2` | `required arguments were not provided: --chat-model` |
| `tabby serve --otlp-endpoint http://x` | `2` | `unexpected argument '--otlp-endpoint'` |
| `tabby serve --webserver` | `2` | `unexpected argument`，附 `tip: a similar argument exists: '--no-webserver'` |
| `tabby serve --no-webserver=false` | `2` | `unexpected value 'false' ... no more were expected` |
| `tabby serve help` | `2` | `unexpected argument 'help'`（`help` 只能作 `tabby help serve`） |
| `tabby --otlp-endpoint`（缺值） | `2` | `a value is required for '--otlp-endpoint <OTLP_ENDPOINT>'` |
| `tabby download`（缺 `--model`） | `2` | `required arguments were not provided: --model` |
| `tabby download --model a/b/c` | `101` | panic `Invalid model id a/b/c` |
| `tabby download --model TabbyML/NoSuchModel` | `101` | panic `Invalid model_id <TabbyML/NoSuchModel>` |
| `tabby download --model /tmp/fakemodel` | `101` | panic `Invalid model id /tmp/fakemodel`（**本地路径不能给 `download`**） |
| 配置 TOML 语法错 | `101` | `Must be able to load config: ... TOML parse error` |
| 配置 `validate_config` 失败 | `1` | 红字 `Parsing config failed` + `Reason: Suppported model list does not contain model: x` |
| 配置 `validate_dirs` 失败（重复仓库目录） | `0`（继续跑） | 红字 `Parsing config failed` + `Falling back to default config` |
| 端口被占（第二个 `serve` 抢同一端口） | `101` | panic `AddrInUse`，`Location: crates/tabby/src/routes/mod.rs:45` |
| `tabby-index-cli`（裸跑） | `2` | 用法 |
| `tabby-index-cli inspect --index-dir /tmp/x` | `2` | `unexpected argument '--index-dir'` |
| `tabby-index-cli -i /tmp/no-such inspect` | `1` | `Error: Failed to open the directory: 'DoesNotExist(...)'` |
| `tabby-index-cli -i /tmp/no-such bench -q /tmp/q.txt` | `1` | `Error: Failed to open index.\nOpenDirectoryError(DoesNotExist(...))` |
| `tabby-index-cli bench`（缺 `-q`） | `2` | `required arguments were not provided: --queries` |

**重复操作与边界**

| 场景 | 行为 |
|---|---|
| 连续两次 `tabby download --model X` | 幂等：文件齐则直接返回；`--prefer-local-file` 时跳过完整性校验；否则按 sha256 比对，不匹配会 `warn! Checksum doesn't match ... re-downloading` 后重下 |
| 连续两次 `tabby serve` 同端口 | 第二个 panic `AddrInUse` 退出 `101`（不是优雅提示） |
| `--parallelism 0` | **被接受**（`u8` 合法值），服务照常起；`llama-server` 会收到 `-np 0`，语义上等于关掉并行槽位——属于「参数合法但语义未定义」的边界 |
| `--port 0` | 被接受，`TcpListener` 分配随机端口，但 banner 仍打印 `http://0.0.0.0:0`，操作者无从得知真实端口 |
| `--host ::1` | 被接受（`IpAddr` 支持 IPv6），banner 打印 `http://[::1]:<port>` 形式由 `SocketAddr` 的 `Display` 决定 |
| `--no-webserver` 在非 `ee` 构建里 | 参数不存在，`exit 2`；`ci` 里 `cargo test --bin tabby --no-default-features` 就是这种构建 |

### 1.8 一次真实操作示例（本机实测，2026-12-17）

**成功例子（`serve`）**：

```bash
export TABBY_ROOT=/tmp/tabby-cli-probe TABBY_DISABLE_USAGE_COLLECTION=1
timeout 15 ./target/debug/tabby serve --port 18099 --no-webserver
```

真实输出（顺序即真实顺序，只截关键行）：

```text
DEBUG tabby_common::config: Config file /tmp/tabby-cli-probe/config.toml not found, apply default configuration
DEBUG tabby::serve: Starting server, this might take a few minutes...
 WARN tabby::serve: Embedding service is disabled: MCP `semantic_search` is not available
 WARN tabby::serve: No repositories configured: MCP code search endpoints are not mounted
 WARN tabby_mcp_server: TABBY_MCP_TOKEN is unset: MCP code search endpoints are disabled

████████╗ █████╗ ██████╗ ██████╗ ██╗   ██╗
📄 Version 0.33.0-dev.0
🚀 Listening at http://0.0.0.0:18099
```

`exit=124` 是因为外面套了 `timeout`——服务本身不会退出。**每个参数的效果都能在这段输出里对上**：`--port 18099` → banner 里的端口；`--no-webserver` → 没有 EE 库初始化日志；没有 `--model` → 没有下载日志、没有 llama-server 子进程；`TABBY_ROOT` → 第一行 debug 里的配置路径。

**失败对照例子（同一条命令，只改一个参数）**：

```bash
./target/debug/tabby serve --port 18099      # 已有实例在跑
```

```text
📄 Version 0.33.0-dev.0
🚀 Listening at http://0.0.0.0:18099
The application panicked (crashed).
Message: called `Result::unwrap()` on an `Err` value: Os { code: 48, kind: AddrInUse, ... }
Location: crates/tabby/src/routes/mod.rs:45
```

关键差别：banner **先打印**、绑定**后失败**——所以只看日志里的 `Listening at` 不能判定服务起来了；判活必须看进程是否还活着或探 `/v1/health`。这条在容器编排里尤其容易误判。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：入口、注册点、核心源码

| 层 | 文件 | 符号 | 职责 |
|---|---|---|---|
| 入口 | `crates/tabby/src/main.rs` | `struct Cli` | 顶层参数：子命令 + 隐藏 `otlp_endpoint` |
| 子命令枚举 | `crates/tabby/src/main.rs` | `enum Commands` | `Serve` / `Download`，各带自己的 `Args` |
| 设备枚举 | `crates/tabby/src/main.rs` | `enum Device` | `ValueEnum` + `strum::Display`，决定帮助里的候选值 |
| 主流程 | `crates/tabby/src/main.rs` | `main` | `Cli::parse` → 日志 → 配置 → 目录 → `match` 分派 |
| 致命退出宏 | `crates/tabby/src/main.rs` | `macro_rules! fatal` | `tracing::error!` + `exit(1)` |
| 参数→模型配置 | `crates/tabby/src/main.rs` | `to_local_config` | 把 `--model/--parallelism/--device` 变成 `ModelConfig::Local` |
| `serve` 参数 | `crates/tabby/src/serve.rs` | `struct ServeArgs` | 8 个参数 + 1 个隐藏 |
| `serve` 主流程 | `crates/tabby/src/serve.rs` | `main` | 合并参数 → 下载 → 装配 → 监听 |
| 参数合并 | `crates/tabby/src/serve.rs` | `merge_args` | CLI 覆盖 `config.toml` 槽位 |
| 模型准备 | `crates/tabby/src/serve.rs` | `load_model` | 三个槽位按需下载 |
| 路由装配 | `crates/tabby/src/serve.rs` | `api_router` | 依 `no_webserver`/模型有无决定挂 501 还是真实路由 |
| 心跳 | `crates/tabby/src/serve.rs` | `start_heartbeat` | 每 3000 秒上报一次健康快照 |
| 开发期提示 | `crates/tabby/src/serve.rs` | `try_run_spinner` | `prod` feature 下转圈，否则 `debug!` |
| `download` 参数 | `crates/tabby/src/download.rs` | `struct DownloadArgs` | 2 个参数 |
| `download` 主流程 | `crates/tabby/src/download.rs` | `main` | 调 `download_model` 后打一行 `info!` |
| 索引 CLI 入口 | `crates/tabby-index-cli/src/main.rs` | `struct Cli` / `enum Commands` / `main` | 顶层 `index_dir` + 三子命令分派 |
| 三个子命令 | `crates/tabby-index-cli/src/commands/{inspect,bench,head}.rs` | `run_inspect_cli` / `run_bench_cli` / `run_head_cli` | 各自打开索引并输出 |

### 2.2 从 argv 到分支：解析 → 初始化 → 分派

```mermaid
sequenceDiagram
    participant OS as 操作系统
    participant Main as tabby::main
    participant Clap as Clap(Cli::parse)
    participant OTel as otel::init_tracing_subscriber
    participant Cfg as Config::load
    participant Serve as serve::main
    participant Dl as download::main
    OS->>Main: argv
    Main->>Clap: Cli::parse()
    alt 参数非法
        Clap-->>OS: stderr 打印 error+Usage, exit 2
    else 解析成功
        Clap-->>Main: Cli { command, otlp_endpoint }
        Main->>OTel: init_tracing_subscriber(otlp_endpoint)
        Main->>Cfg: Config::load()
        alt config 语法错
            Cfg-->>OS: panic exit 101
        else validate_config 失败
            Cfg-->>OS: exit 1
        else 成功
            Cfg-->>Main: Config
            Main->>Main: create_dir_all(root) + chmod 0700
            alt Commands::Serve
                Main->>Serve: serve::main(&config, args)
            else Commands::Download
                Main->>Dl: download::main(args)
            end
        end
    end
```

`main` 的顺序是**固定**的（`crates/tabby/src/main.rs` · `main` `+3` 到 `+16`）：

1. `color_eyre::install()` `+1`——把 panic 渲染成带 `Message`/`Location` 的可读块，这也是为什么所有 panic 都长得一样。
2. `Cli::parse()` `+3`——clap 在这里可能直接 `exit(2)`。
3. `otel::init_tracing_subscriber(cli.otlp_endpoint)` `+4`——**日志在配置之前**，所以配置读取失败时的 `debug!`（`Config file ... not found`）能被看到。
4. `Config::load().expect("Must be able to load config")` `+6`——TOML 解析失败走 panic（`101`），校验失败走 `process::exit(1)`。
5. `create_dir_all(tabby_root())` `+8` + `chmod 0700` `+9~+14`——**副作用在分派之前**，所以 `download` 也会建目录、改权限。
6. `match cli.command` `+16`。

### 2.3 参数如何变成配置：`merge_args` 与 `to_local_config`

`merge_args`（`crates/tabby/src/serve.rs` · `merge_args` `+0`）的语义是「**CLI 覆盖、不删除**」：

| 输入 | 分支 | 结果 |
|---|---|---|
| `args.model = Some(id)` 且 `config.model.completion` 已有值 | `+4` 打 `warn! Overriding completion model from config.toml...` | `config.model.completion = Some(Local{...})`，**原 Http 配置被整体丢弃** |
| `args.model = Some(id)` 且原槽位为空 | 无 warn | `config.model.completion = Some(Local{...})`，原槽位本就为空故无丢失 |
| `args.model = None` | 不进入分支 | `config.model.completion` 原样保留（可能是 `Http`） |
| `args.chat_model = Some(id)` | `+11` 同逻辑，设备取 `chat_device` 或回退 `device` | 覆盖 `config.model.chat` |
| `args.chat_model = None` | 不进入分支 | 原样保留 |

**这条规则带来的实际后果**：`config.toml` 里配了 `model.completion.kind = "openai-chat"`（外接 API），只要命令行多写一个 `--model`，就会被**换成**本地 GGUF 模型——不是"两个都留"，也不是"CLI 优先但配置仍可回退"。`warn!` 的文案（"The overriding behavior might surprise you"）就是作者自己承认这点容易踩。

`to_local_config`（`crates/tabby/src/main.rs` · `to_local_config` `+0`）负责把三个 CLI 值变成一个 `LocalModelConfig`：

| 字段 | 取值来源 | 依据 |
|---|---|---|
| `model_id` | `--model` / `--chat-model` 原样 | `+0` 参数 `model: &str` |
| `parallelism` | `--parallelism` | `+0` 参数 `parallelism: u8` |
| `num_gpu_layers` | `device == Cpu` → `0`；否则读环境变量 `LLAMA_CPP_N_GPU_LAYERS`，解析失败或未设 → `9999` | `+1~+9` |
| `enable_fast_attention` | `Some(std::env::var("LLAMA_CPP_FAST_ATTENTION").is_ok())`，即**变量存在即 true，值是什么都行** | `+11` |
| `context_size` | `default_context_size()` = `4096`，CLI **无法设置** | `crates/tabby-common/src/config.rs` · `new_local` `+11` |

`new_local`（`crates/tabby-common/src/config.rs` · `ModelConfig::new_local` `+0`）填完 `context_size` 与 `additional_stop_words: None` 后返回 `ModelConfig::Local`。**命令行没有 `--context-size`、没有 `--num-gpu-layers`、没有 `--stop-word`**——这三个只能写 `config.toml`，或者靠环境变量。

### 2.4 `--device` 到底做了什么（最常见误解）

`--device` 出现在三个地方：`merge_args` 造 `LocalModelConfig`、`HealthState::new` 填健康字段、`start_heartbeat` 上报。它**没有**被传给 `llama-server` 作为 `--device` 之类的参数。真正的后端选择在**编译期**：

| 后端 | 编译期开关 | 运行时 `llama-server` 参数 |
|---|---|---|
| CPU | `--no-default-features`（无 GPU feature） | 不带 `-ngl`（`num_gpu_layers == 0`） |
| Metal | macOS 下恒开（`LLAMA_METAL=ON`） | `-ngl <n>` |
| CUDA | `--features cuda` | `-ngl <n>` |
| ROCm | `--features rocm` | `-ngl <n>` |
| Vulkan | `--features vulkan` | `-ngl <n>` |

`build.rs` 里对应分支：macOS 的 Metal `+15`、CUDA 的 `GGML_CUDA`（在 macOS 上被显式关掉并打 `cargo:warning=Ignoring 'cuda' feature on macOS`）、ROCm 的 `GGML_HIPBLAS`、Vulkan 的 `GGML_VULKAN`。`LlamaCppSupervisor::new` 里 `-ngl` 只在 `num_gpu_layers > 0` 时追加（`+55`），`-fa` 只在 `enable_fast_attention` 为真时追加（`+70`）。

所以：**用 CPU-only 编译出来的二进制，`--device cuda` 不会报错、不会失败，只是把 `-ngl 9999` 传给一个没有 CUDA 的 llama-server**，表现为推理跑在 CPU 上或直接子进程起不来。这是「参数被接受 ≠ 参数生效」的典型例子，也是唯一需要看编译方式才能解释的参数。

### 2.5 隐藏参数与 feature 门禁

| 参数 | 隐藏方式 | 门禁 | 为什么隐藏（由代码事实可确认的部分） |
|---|---|---|---|
| `--otlp-endpoint` | `#[clap(hide = true, long)]` | 无 | 面向内部部署；它只决定是否建 OTLP 导出器（`otel.rs` · `init_tracing_subscriber` `+3~+10`），不面向普通用户 |
| `--no-webserver` | `#[clap(hide = true, long, default_value_t = false)]` | `#[cfg(feature = "ee")]` | 语义是「关掉默认开启的管理面」；CHANGELOG 记载它曾以 `--webserver` 形式存在并被改为默认开启，因此正参数被移除、只留反向开关 |

`--no-webserver` 的 feature 门禁有一个**连带后果**：它同时决定 `ServeArgs` 结构体里有没有这个字段（`+27~+30`），所以非 `ee` 构建里引用 `args.no_webserver` 的代码也必须一起被 `#[cfg(feature = "ee")]` 包住——`serve.rs` 里 `+13`、`+23`、`+97` 三处都是这么做的，漏掉任何一处，`--no-default-features` 就编译不过。

`--no-webserver` 的实际影响面（`crates/tabby/src/serve.rs` · `api_router` 内）：

| 影响点 | 开管理面（默认） | `--no-webserver` |
|---|---|---|
| EE 库初始化 | `Webserver::new` 建 SQLite（`crates/tabby/src/serve.rs` · `main` `+24`） | 跳过 |
| 事件日志 | `ws.logger()`（双写库） | 只有文件路 |
| `/v1beta/server_setting` | 由 EE 路由提供 | 由 OSS 路由提供（`api_router` `+96`） |
| `/v1/completions` 的仓库白名单扩展 | 不加 `AllowedCodeRepository` 扩展 | 加（`api_router` `+48`） |
| Swagger/管理面 | 合并 EE 路由 | 只有 OSS 路由 |

### 2.6 `tabby-index-cli` 的三个子命令（函数级）

| 子命令 | 入口 | 打开方式 | 关键分支 | 输出 |
|---|---|---|---|---|
| `inspect` | `run_inspect_cli` `+0` | `Index::open_in_dir` `+1` | 无参数分支；目录不存在 → `tantivy::Result` 的 Err → `main` 的 `?` → `anyhow` 打印 `Error: ...` 退出 1 | 段数、总字节、每段的 store/termdict/fast field/postings/positions 占用 |
| `bench` | `run_bench_cli` `+0` → `run_bench` `+0` | `Index::open_in_dir` `+5`（失败被包成 `String` 再转 `anyhow`） | 先打三行头（Index/Query/分隔线）；`read_query_file` 逐行读；`QueryParser::parse_query` 失败直接 `panic!` `+23`；`TopDocs::with_limit(10)` 固定 10 | `SEARCH` 表（query/num hits/微秒）与 `FETCH STORE` 表 |
| `head` | `run_head_cli` `+0` | `Index::open_in_dir` `+1` | 按 `corpus` 字段的 term 遍历 postings `+12~+36`；跳过已删除文档 `+21`；达到 `num_docs` 即 `break 'outer` `+31` | 每篇一行 JSON（`to_json_value` 把单元素数组拆成标量 `+52~+58`） |

三者共同点：**都只读**，都不写索引；`-i` 缺省落到 `$TABBY_ROOT/index`（`crates/tabby/src/main.rs` · `main` `+2`），所以不传 `-i` 时它看的是**当前服务正在用的那份索引**。这点很关键：服务运行中索引目录被 tantivy 加了写锁，`inspect/head` 打开时会尝试拿读锁，在受限环境（沙箱、只读挂载）下会看到 `Failed to acquire Lockfile: ... PermissionDenied`——这是**环境限制**而不是索引损坏，实测见 §3.1。

### 2.7 开发实现图

```mermaid
flowchart LR
    subgraph bin_tabby["crates/tabby (bin tabby)"]
        CLI["struct Cli<br/>otlp_endpoint + command"]
        CMDS["enum Commands<br/>Serve / Download"]
        DEV["enum Device<br/>cpu/cuda/rocm/metal/vulkan"]
        MAINF["main<br/>parse→otel→config→dirs→match"]
        TOL["to_local_config"]
        SA["struct ServeArgs<br/>8 参数 + no_webserver"]
        SM["serve::main"]
        MA["merge_args"]
        LM["load_model"]
        AR["api_router"]
        RA["run_app"]
        DA["struct DownloadArgs<br/>model + prefer_local_file"]
        DM["download::main"]
    end
    subgraph bin_idx["crates/tabby-index-cli (bin tabby-index-cli)"]
        ICLI["struct Cli<br/>index_dir + command"]
        ICMDS["enum Commands<br/>Inspect / Bench / Head"]
        IMAIN["main<br/>index_dir 缺省→index_dir()"]
        RI["run_inspect_cli"]
        RB["run_bench_cli"]
        RH["run_head_cli"]
    end
    subgraph libs["被 CLI 驱动的库"]
        CFG["tabby-common::config::Config::load"]
        REG["tabby-common::registry<br/>parse_model_id / get_model_info"]
        DL["tabby-download::download_model"]
        SUP["llama-cpp-server::LlamaCppSupervisor"]
        IDX["tabby-common::path::index_dir"]
    end
    CLI --> CMDS
    CMDS --> SA
    CMDS --> DA
    SA --> DEV
    MAINF --> SA
    MAINF --> DA
    MAINF --> CFG
    SA --> MA
    MA --> TOL
    SM --> LM
    LM --> DL
    SM --> AR
    AR --> SUP
    SM --> RA
    DM --> DL
    DL --> REG
    ICLI --> ICMDS
    ICLI --> IMAIN
    ICMDS --> RI
    ICMDS --> RB
    ICMDS --> RH
    IMAIN --> IDX
```

图里实线箭头就是真实调用方向：`to_local_config` 只被 `merge_args` 调，`parse_model_id` 只被下载/解析路径调，`LlamaCppSupervisor` 只被 `api_router` 之后的装配链拉起。**`tabby-index-cli` 与 `tabby` 之间没有任何代码依赖**，它们只共享 `tabby-common`（配置与路径）这一层。

### 2.8 配置表：CLI 默认值 vs `config.toml` 默认值

| 语义 | CLI 参数（默认） | `config.toml` 字段（默认） | 冲突时谁赢 |
|---|---|---|---|
| 监听地址 | `--host`（`0.0.0.0`） | 无此字段 | CLI 唯一来源 |
| 监听端口 | `--port`（`8080`） | 无此字段 | CLI 唯一来源 |
| 补全模型 | `--model`（无） | `model.completion`（无） | CLI 有值时**整体覆盖**（含 Http→Local 的类型切换） |
| 对话模型 | `--chat-model`（无） | `model.chat`（无） | CLI 有值时**整体覆盖**（含 Http→Local 的类型切换） |
| 向量模型 | 无参数 | `model.embedding`（默认 `Nomic-Embed-Text`） | CLI 无法影响 |
| 并行度 | `--parallelism`（`1`） | `model.*.parallelism`（`4`） | CLI 值覆盖（两条入口默认值不同） |
| GPU 层数 | 由 `--device` 推导（`0` / `9999`） | `model.*.num_gpu_layers`（`9999`） | CLI 值覆盖 |
| 上下文长度 | 无参数（恒 `4096`） | `model.*.context_size`（`4096`） | CLI 无法影响 |
| fast attention | 无参数（`LLAMA_CPP_FAST_ATTENTION` 存在即真） | `model.*.enable_fast_attention`（无默认） | CLI 覆盖 |
| 管理面开关 | `--no-webserver`（`false`） | 无此字段 | CLI 唯一来源 |
| OTLP 端点 | `--otlp-endpoint`（无） | 无此字段 | CLI 唯一来源 |
| 配置文件路径 | **无参数** | 恒 `$TABBY_ROOT/config.toml` | 只能改 `TABBY_ROOT` |
| 索引目录 | `tabby-index-cli -i`（缺省 `$TABBY_ROOT/index`） | 无此字段 | CLI 唯一来源 |

这张表的用途是回答「这个行为到底改哪里」：**只有 6 项能纯靠命令行改**，其余都在 `config.toml` 或编译期。

### 2.9 异常对照表（代码位置）

| 异常 | 触发点 | 代码 | 退出码 |
|---|---|---|---|
| 用法/取值非法 | clap 解析期 | derive 生成，无手写代码 | `2` |
| 配置文件 TOML 语法或类型错 | `serdeconv::from_toml_file` | `config.rs` · `load` `+9~+10`（`?` 后 `expect`） | `101` |
| `repositories` 目录重复 | `validate_dirs` | `config.rs` · `load` `+12~+27`（回落默认配置，**不退出**） | `0` |
| `supported_models` 不含 `model_name` | `validate_config` | `config.rs` · `load` `+29~+44`（`process::exit(1)`） | `1` |
| `TABBY_ROOT` 建不出来 | `create_dir_all` | `crates/tabby/src/main.rs` · `main` `+8`（`expect`） | `101` |
| 端口被占 | `TcpListener::bind` | `crates/tabby/src/routes/mod.rs` · `run_app` `+31`（`unwrap`） | `101` |
| 服务运行期错误 | `axum::serve` 返回 Err | `crates/tabby/src/routes/mod.rs` · `run_app` `+38`（`fatal!`） | `1` |
| `llama-server` 找不到 | `find_binary_name` 返回 None | `supervisor.rs` · `LlamaCppSupervisor::new` `+12~+14`（`panic!`） | `101` |
| 无可用本地端口（30888..40000 全占） | `get_available_port` | `supervisor.rs` · `get_available_port` `+0`（`expect`） | `101` |
| 模型 id 段数不对 | `parse_model_id` | `registry.rs` · `parse_model_id` `+7`（`panic!`） | `101` |
| 模型名不在注册表 | `get_model_info` | `registry.rs` · `get_model_info` `+3~+7`（`panic!`） | `101` |
| 下载失败重试耗尽 | `download_model` 的 handler | `crates/tabby-download/src/lib.rs` · `download_model` `+14`（`panic!`） | `101` |
| 模型能力与用途不匹配（如给 chat 槽位一个无 chat template 的模型） | `validate_model_kind` | `tabby-download/src/lib.rs` · `download_model` `+6~+12`（`unwrap`） | `101` |
| 索引目录不存在 | `Index::open_in_dir` | `inspect.rs` · `run_inspect_cli` `+1` | `1` |
| bench 查询文件读不了 | `read_query_file` | `bench.rs` · `run_bench` `+9~+10` | `1` |
| bench 查询串解析不了 | `parse_query` | `bench.rs` · `run_bench` `+23`（`panic!`） | `101` |

### 2.10 隐式知识显式化

**硬编码值（不在配置文件里）**

| 值 | 位置 | 该不该外置 |
|---|---|---|
| 默认端口 `8080`、默认 host `0.0.0.0` | `serve.rs` · `struct ServeArgs` `+9`、`+12` | 已是 CLI 默认值，可接受 |
| `llama-server` 端口区间 `30888..40000` | `supervisor.rs` · `get_available_port` `+0` | 不暴露给用户，端口冲突时无法指定，属于风险点 |
| `num_gpu_layers` 兜底 `9999` | `crates/tabby/src/main.rs` · `to_local_config` `+6` | 有环境变量可改，但**只能改数值、不能改"是否用 GPU"** |
| `context_size` `4096` | `config.rs` · `default_context_size` `+0` | 建议外置为 `--context-size`（长上下文模型需要） |
| OTLP 导出超时 `3s` | `otel.rs` · `init_tracer_provider` `+3` | 可接受 |
| 心跳周期 `3000s` | `serve.rs` · `start_heartbeat` `+11` | 可接受 |
| 模型下载源 `huggingface.co` | `crates/tabby-download/src/lib.rs` · `get_download_host` `+1` | 有环境变量 `TABBY_DOWNLOAD_HOST` 可改，但**没有 CLI 参数** |
| 每个 HTTP 模型实例的限流 `6000/min` | `crates/llama-cpp-server/src/lib.rs` · `build_rate_limit_config` `+0` | 写死，不暴露 |

**未处理的失败模式**

| 现象 | 位置 | 后果 |
|---|---|---|
| `usage::capture` 的请求 `.send().await.ok()` 吞掉错误 | `tabby-common/src/usage.rs` · `UsageTracker::capture` | 遥测失败静默，不影响主流程（有意为之） |
| `run_app` 用 `unwrap` 处理 bind 失败 | `crates/tabby/src/routes/mod.rs` · `run_app` `+31` | 端口冲突只给 panic，不给"请换端口"的提示 |
| `save_model_info` 里两处 `unwrap` | `registry.rs` · `save_model_info` | 磁盘满/权限不足时 panic，错误信息不含路径上下文 |
| `--parallelism 0` 无下界校验 | `serve.rs` · `struct ServeArgs` `+26` | 合法但语义未定义，会把 `-np 0` 传给子进程 |
| `--port 0` 无提示 | `crates/tabby/src/routes/mod.rs` · `run_app` `+16` | banner 打印的端口不是真实端口，误导排障 |

**隐含前提**

| 前提 | 不满足时 |
|---|---|
| 二进制与 `llama-server` **同目录**（先找同目录，再回退 PATH） | `find_binary_name` 返回 None → panic `Failed to locate llama-server binary` |
| `--device` 的 GPU 后端必须在**编译期**带上 | 参数照收，推理退化/子进程异常，无明确报错 |
| `download` 的 `--model` 必须是 `Org/Name` 或裸名（不能是本地路径） | `parse_model_id` panic；而 `serve --model <本地路径>` 是**可以**的（`download_model_if_needed` 先 `fs::metadata` 判断） |
| `tabby-index-cli` 与服务共享同一索引目录 | 服务运行时可能拿不到锁，工具报 Lockfile 错误 |

**死代码/退役痕迹**

| 痕迹 | 事实 |
|---|---|
| CHANGELOG 示例里的 `TABBY_REGISTRY=modelscope` | 全仓 `TABBY_REGISTRY` 零命中，环境变量已不存在；当前只有 `TABBY_DOWNLOAD_HOST` / `TABBY_HUGGINGFACE_HOST_OVERRIDE` |
| `--webserver` | 已被 `--no-webserver` 取代，clap 会在报错时提示「a similar argument exists: '--no-webserver'」 |
| `clients/tabby-agent` 的 `bin` 声明 | `package.json` 声明了 `tabby-agent` 可执行文件，但 `src/index.ts` 只做 `new Server().listen()`，**不读 `process.argv`**；README 里的 `--stdio` 由 `vscode-languageserver` 的 `createConnection` 自行消费，不属于本仓库的参数 |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与实测记录

| 项 | 方式 | 结果 |
|---|---|---|
| 帮助文本、默认值、候选枚举 | 直接运行 `target/debug/tabby --help` / `serve --help` / `download --help` / `tabby-index-cli --help` | 与 §1.4、§1.5 表格逐字一致 |
| 退出码矩阵 | 逐条执行并记录 `$?`（见 §1.7） | 22 条全部实测 |
| 配置三条失败路径 | 用 `TABBY_ROOT=/tmp/tabby-cli-probe*` 造非法 TOML、重复 `repositories`、`supported_models` 不含 `model_name` | 分别得到 `101` / `0 且回落默认` / `1` |
| 端口冲突 | 先起一个 `serve --port 18099`，再起第二个 | 第二个 panic `AddrInUse`，`exit=101` |
| `--otlp-endpoint` 位置 | `tabby --otlp-endpoint http://127.0.0.1:1 serve --help` 与 `tabby serve --otlp-endpoint http://x` | 前者 `0`，后者 `2` |
| `tabby-index-cli` 错误路径 | 对不存在目录跑 `inspect` / `bench`，并测 `-i` 位置 | `1` / `1` / `2` |
| 真实索引只读打开 | 对 `~/data/tabby/data/index`（122M）跑 `head -n 0` | **未能成功**：沙箱下 `Failed to acquire Lockfile: PermissionDenied`，属环境限制，`[待运行验证]` |
| 非 `ee` 构建下 `--no-webserver` 不存在 | 读 `#[cfg(feature = "ee")]` + `ci` 里 `cargo test --bin tabby --no-default-features` | 代码事实确认，未另跑该构建 `[待运行验证]` |

### 3.2 已知缺口和待验证事项

| # | 缺口 | 性质 | 建议 |
|---|---|---|---|
| 1 | 隐藏参数发现性差：`--otlp-endpoint`、`--no-webserver` 都不在 `--help` | 设计特性（有意隐藏） | 至少在 README 或部署文档里列一次 |
| 2 | `--device` 与编译期后端解耦，用户无法从参数判断是否真走了 GPU | 风险 | 启动时把「实际生效后端」打进日志或健康接口 |
| 3 | `--parallelism` 两条入口默认值不一致（CLI `1` vs 配置 `4`） | 风险（易误解） | 统一默认值，或在 help 文案里点明差异 |
| 4 | `--port 0` 打印的端口不是真实端口 | 小瑕疵 | 改用 `listener.local_addr()` 打印 |
| 5 | 端口冲突直接 panic 而不是可读报错 | 小瑕疵 | 在 `run_app` 把 `AddrInUse` 转成 `fatal!` + 提示换端口 |
| 6 | 没有 `--config` / `--context-size` / `--num-gpu-layers` | 设计特性（配置走文件） | 若确有需求再评估，不要为个别场景加参数 |
| 7 | `download` 不接受本地路径，而 `serve --model` 接受 | 设计特性（下载语义只对注册表 id 有意义） | 文档明确写出这条差异 |
| 8 | `tabby-index-cli` 无 `gc` / 无 `--json` 输出 | 设计特性 | 索引维护的实际能力面见 [代码索引与检索](../sourceReader/11-代码索引与检索.md) §3.2 已知缺口 |
| 9 | 真实索引上的只读打开未实测成功 | `[待运行验证]` | 在有写权限的环境下重跑 `inspect` |

### 3.3 修改联动清单、源码索引与关联文档

**动这块之前必须同步检查的地方**

| 改动 | 必须连带改 |
|---|---|
| 新增 `tabby` 子命令 | `enum Commands` 加变体 + `main` 的 `match` 加分支（`match` 是穷尽匹配，漏了直接编译错） |
| 新增 `serve` 参数 | `struct ServeArgs` + 该参数在 `merge_args`/`api_router`/`health::HealthState::new` 里的消费点；若影响健康上报，同步 `start_heartbeat` |
| 给 `serve` 加参数且带 `#[cfg(feature)]` | 所有引用处都要同样 `#[cfg]`，否则 `--no-default-features` 编译失败（CI 有这条任务） |
| 改默认端口/地址 | `website/docs` 里的示例、`Makefile` 的 `update-openapi-doc`（写死 `localhost:8080`）、golden test 的 `--port 9090` 互不影响，但要检查文档一致性 |
| 改 `--device` 语义 | `to_local_config`、`health::HealthState::new`、`build.rs` 的 feature 分支三处联动 |
| 新增/改 `tabby-index-cli` 子命令 | `enum Commands` + `main` 的 `match` + `commands/` 下新文件；`crates/tabby-index-cli/Cargo.toml` 一般无需改 |

**源码索引（文件 : 符号 : 绝对行号，便于跳转复核）**

| 文件 | 符号 | 行 |
|---|---|---|
| `crates/tabby/src/main.rs` | `struct Cli` | 17 |
| `crates/tabby/src/main.rs` | `enum Commands` | 27 |
| `crates/tabby/src/main.rs` | `enum Device` | 36 |
| `crates/tabby/src/main.rs` | `main` | 54 |
| `crates/tabby/src/main.rs` | `macro_rules! fatal` | 77 |
| `crates/tabby/src/main.rs` | `to_local_config` | 93 |
| `crates/tabby/src/serve.rs` | `struct ServeArgs` | 84 |
| `crates/tabby/src/serve.rs` | `main` | 117 |
| `crates/tabby/src/serve.rs` | `load_model` | 235 |
| `crates/tabby/src/serve.rs` | `api_router` | 251 |
| `crates/tabby/src/serve.rs` | `start_heartbeat` | 370 |
| `crates/tabby/src/serve.rs` | `merge_args` | 405 |
| `crates/tabby/src/serve.rs` | `try_run_spinner` | 428 |
| `crates/tabby/src/download.rs` | `struct DownloadArgs` | 6 |
| `crates/tabby/src/download.rs` | `main` | 16 |
| `crates/tabby/src/otel.rs` | `init_tracing_subscriber` | 52 |
| `crates/tabby/src/routes/mod.rs` | `run_app` | 14 |
| `crates/tabby-index-cli/src/main.rs` | `struct Cli` | 12 |
| `crates/tabby-index-cli/src/main.rs` | `enum Commands` | 22 |
| `crates/tabby-index-cli/src/main.rs` | `main` | 28 |
| `crates/tabby-index-cli/src/commands/head.rs` | `struct HeadArgs` | 8 |
| `crates/tabby-index-cli/src/commands/head.rs` | `run_head_cli` | 17 |
| `crates/tabby-index-cli/src/commands/bench.rs` | `struct BenchArgs` | 19 |
| `crates/tabby-index-cli/src/commands/bench.rs` | `run_bench_cli` | 29 |
| `crates/tabby-index-cli/src/commands/bench.rs` | `run_bench` | 51 |
| `crates/tabby-index-cli/src/commands/inspect.rs` | `run_inspect_cli` | 5 |
| `crates/tabby-common/src/config.rs` | `load` | 42 |
| `crates/tabby-common/src/config.rs` | `validate_dirs` | 97 |
| `crates/tabby-common/src/config.rs` | `validate_config` | 108 |
| `crates/tabby-common/src/config.rs` | `is_embedding_service_enabled` | 156 |
| `crates/tabby-common/src/config.rs` | `ModelConfig::new_local` | 290 |
| `crates/tabby-common/src/config.rs` | `default_parallelism` | 366 |
| `crates/tabby-common/src/config.rs` | `default_num_gpu_layers` | 370 |
| `crates/tabby-common/src/config.rs` | `default_context_size` | 374 |
| `crates/tabby-common/src/registry.rs` | `parse_model_id` | 183 |
| `crates/tabby-common/src/registry.rs` | `get_model_info` | 172 |
| `crates/tabby-common/src/path.rs` | `tabby_root` | 23 |
| `crates/tabby-common/src/path.rs` | `config_file` | 28 |
| `crates/tabby-common/src/path.rs` | `index_dir` | 40 |
| `crates/tabby-download/src/lib.rs` | `get_download_host` | 13 |
| `crates/tabby-download/src/lib.rs` | `download_model` | 196 |
| `crates/tabby-download/src/lib.rs` | `validate_model_kind` | 216 |
| `crates/llama-cpp-server/src/supervisor.rs` | `LlamaCppSupervisor::new` | 25 |
| `crates/llama-cpp-server/src/supervisor.rs` | `find_binary_name` | 224 |
| `crates/llama-cpp-server/src/supervisor.rs` | `get_available_port` | 247 |
| `crates/llama-cpp-server/build.rs` | `main` | 5 |

**关联专题**

- [serve 启动流程](topic-serve-startup.md)——本篇之后发生的事：参数变成配置后如何装配、监听。
- [模型下载](topic-model-download.md)——`--model` 的 `download_model` 全链路、sha256 与分片。
- [API 服务](topic-api-server.md)——`--no-webserver` 对路由集合的实际影响、`/v1/*` 鉴权。
- [llama-server](topic-llama-server.md)——`-ngl`/`-np`/`-fa` 这些由 CLI 参数间接决定的子进程参数。
- [代码索引与检索](../sourceReader/11-代码索引与检索.md)——`tabby-index-cli` 的离线重建入口与索引维护能力面（含「无 `gc` 子命令」这类常见误解的落点）。
