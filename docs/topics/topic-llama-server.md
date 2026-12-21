# 专题：`llama-server`（生成 / 编译 / 使用 / 代码调用）

> **代码基准**：`adrian@0f096c276`（2026-12-17 复核）；llama.cpp 子模块 `952a47f455fbd92e2659b98b9b6317a2dafeb532`（`gguf-v0.17.1-337-g952a47f45`）。相对 `3424897` 无源码改动（`build.rs` 在 macOS + `cuda` feature 下显式跳过 CUDA 后端：`crates/llama-cpp-server/build.rs` · `main` `+21`，warn 后回落 Metal），本文 §2.2 与 §3.1 已覆盖该分支。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff。
> **范围**：讲清 Tabby 里 `llama-server` 这个二进制**从哪来**（源码归属 + 构建期 CMake 编译 + CI 打包）、**怎么被用起来**（运行时 Tabby 拉起子进程、封装成 trait 对象）、以及**完整代码调用链**（从 `serve.rs::main` 到 `LlamaCppSupervisor` 到子进程，再到释放）。**不覆盖**：`tabby serve` 启动全流程的其它环节（见 `topic-serve-startup`）、模型权重的下载（见 `topic-model-download`）、单个推理请求内部的 token 生成算法（那是 llama.cpp 的事）。
> **术语**：`llama-server` = 上游 llama.cpp 提供的推理服务可执行文件；Supervisor = `LlamaCppSupervisor`（Tabby 侧的看护结构）；Local 模型 = `ModelConfig::Local`（本地 GGUF，需要 llama-server）；Http 模型 = `ModelConfig::Http`（外接 OpenAI 兼容 API，**不用** llama-server）。

---

## 0. 结论速览

### 0.1 一句话总览

`llama-server` **不是 Tabby 的 Rust 代码**——它是上游 llama.cpp（C/C++）用 CMake 编译出来的独立可执行文件。Tabby 在**构建期**通过 build script 从 vendored 子模块现编译它、并复制到 `tabby` 同目录；在**运行期**通过 `LlamaCppSupervisor` 把它作为子进程拉起、经本地 HTTP 调用、并看护（自动重启）与释放（随主进程退出）。

### 0.2 关键结论

| # | 结论 | 依据 |
|---|---|---|
| 1 | 源码归属：llama.cpp 是 **git submodule**，vendor 在 `crates/llama-cpp-server/llama.cpp/` | `.gitmodules` |
| 2 | 编译由 **Cargo build script 驱动 CMake** 完成，产物是 C++ 二进制 | `crates/llama-cpp-server/build.rs` · `main` `+5` `Config::new("./llama.cpp")` |
| 3 | **默认 `cargo build` 不编译 llama-server**——必须带 `binary` feature（cuda/rocm/vulkan 隐含它） | `crates/llama-cpp-server/build.rs` · `main` `+1` 门控 + `Cargo.toml [features]` |
| 4 | 产物被复制到 `target/<profile>/`，**与 `tabby` 同目录**——这是运行期能被找到的前提 | `crates/llama-cpp-server/build.rs` · `main` `+73` `copy_to_output` |
| 5 | 运行期 llama-server 跑在**子进程**，Tabby 只当**本地 HTTP 客户端**（`http://127.0.0.1:<port>`） | `crates/llama-cpp-server/src/lib.rs` · `api_endpoint` `+0` `api_endpoint` |
| 6 | 进程数量由配置决定：同模型时补全/对话**共享 1 个**，embedding 单独 1 个，Http 槽位**不起** | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` `create_completion_and_chat` |
| 7 | 崩溃自愈：子进程挂了**自动重启**；「启动 60s 内连续失败 5 次」才整体退出 | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+130` |
| 8 | 释放是**被动两级**：`Drop` → `handle.abort()` → `kill_on_drop` 杀子进程；随主进程退出 | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` + `:65` |

---

## 1. 生产视角：llama-server 的完整生命周期

### 1.1 它是什么、为什么是子进程

- **身份**：`llama-server` 是 llama.cpp 项目 `tools/server/` 编译出的推理服务二进制（入口 `tools/server/server.cpp`）。它自带一套 HTTP API（`/health`、补全、对话、向量），Tabby 直接复用，不重写推理逻辑。
- **为什么用子进程而不是进程内链接**：
  1. **隔离**：GGUF 推理崩溃（显存越界、非法指令）不拖垮 Tabby 主进程；
  2. **复用上游**：llama.cpp 迭代快，vendor 子模块 + 编译即可跟进，无需移植成 Rust；
  3. **解耦 GPU 后端**：CPU/Metal/CUDA/ROCm/Vulkan 由 CMake 开关在编译期决定，运行期 Tabby 不感知差异。
- **通信**：Tabby ↔ llama-server **只走本地 HTTP**（`http://127.0.0.1:<port>`，`crates/llama-cpp-server/src/lib.rs` · `api_endpoint` `+0`）；唯一的额外管道是 stderr（抓错误日志）。

### 1.2 生命周期四阶段总览

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3 源码索引）"]
```

```text
[构建期·编译]                    [发布期·打包]              [运行期·使用]                 [退出期·释放]
cargo build                      CI 分别编译                tabby serve                   主进程退出
--features binary          →     llama-server + tabby  →    Supervisor 拉起子进程    →    Drop→abort→kill
build.rs 驱动 CMake               打成同一目录的发布包        经 127.0.0.1:<port> 调用      子进程被回收
  ↓                               ↓                          ↓                            ↓
target/release/llama-server      tabby_<ver>.tar.gz         补全/对话/embedding 就绪       孤儿进程风险（见 §3.3）
```

---

## 2. 开发视角：当前代码怎样实现
### 2.1 构建期：生成与编译

#### 2.1.1 源码在哪

| 项 | 位置 | 说明 |
|---|---|---|
| 上游源码（vendored 子模块） | `crates/llama-cpp-server/llama.cpp/` | git submodule，`url = https://github.com/ggml-org/llama.cpp.git`（`.gitmodules`）。整个 llama.cpp 仓库 vendor 进来 |
| llama-server 入口源码 | `crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` | 真正的服务 main；由 llama.cpp 自己的 `tools/server/CMakeLists.txt` 构建目标 |
| 构建驱动脚本 | `crates/llama-cpp-server/build.rs` | Cargo build script，用 `cmake` crate configure + build |
| feature 门控 | `crates/llama-cpp-server/Cargo.toml` | `[features] binary=[]; cuda=["binary"]; rocm=["binary"]; vulkan=["binary"]` |
| 构建依赖 | `Cargo.toml [build-dependencies]` | `cmake = "0.1"`、`omnicopy_to_output = "0.1.1"` |
| CI 构建环境准备 | `ci/prepare_build_environment.sh` / `.ps1` | 装编译依赖（protobuf、openblas、CUDA toolkit 等） |

#### 2.1.2 编译逻辑（`crates/llama-cpp-server/build.rs` · `main` `+0`）

```rust
// `crates/llama-cpp-server/build.rs` · `main` `+0`  门控 + CMake configure（节选）
fn main() {
    if !cfg!(feature = "binary") || env::var("CI_COVERAGE").is_ok() {
        return;                                  // :7-9  无 binary feature → 不编译
    }
    let mut config = Config::new("./llama.cpp"); // :11  对 vendored 子模块
    config.profile("Release");                   // :12
    config.define("LLAMA_CURL", "OFF");          // :15  关 llama.cpp 自带下载（Tabby 自己管）
    ...
}
```

按顺序做三件事：

1. **门控**（`crates/llama-cpp-server/build.rs` · `main` `+1`）：只有 `binary` feature 开启才往下走；`CI_COVERAGE` 存在时也跳过（覆盖率构建不编译 C++）。
2. **CMake configure**（`crates/llama-cpp-server/build.rs` · `main` `+5`）：定义一批开关，决定产物形态与 GPU 后端：

| CMake 开关 | 值 | 作用 |
|---|---|---|
| `LLAMA_CURL` | `OFF` | 关掉 llama.cpp 的模型下载（下载归 Tabby） |
| `GGML_NATIVE` / `GGML_NATIVE_DEFAULT` | `OFF` | 不按本机 CPU 指令集编译 → 产物可跨机分发 |
| `BUILD_SHARED_LIBS` | `OFF` | 静态链接 |
| `LLAMA_METAL` / `LLAMA_METAL_EMBED_LIBRARY` | `ON`（仅 macOS） | Metal 后端 + 内嵌 Metal 库；链 Foundation/Accelerate/Metal/MetalKit |
| `GGML_CUDA` | `ON`（`cuda` feature，非 macOS） | CUDA 后端 + `CMAKE_POSITION_INDEPENDENT_CODE=ON`；macOS 上无 toolkit，warn 后 `OFF` 回落 Metal |
| `GGML_HIPBLAS` | `ON`（`rocm` feature） | ROCm；用 `$ROCM_ROOT/llvm/bin/clang`，`AMDGPU_TARGETS` 填 gfx 列表 |
| `GGML_VULKAN` | `ON`（`vulkan` feature） | Vulkan 后端 |

3. **build + 取产物**（`crates/llama-cpp-server/build.rs` · `main` `+67`）：

```rust
let out = config.build();                                    // :74  触发 CMake 编译
let server_binary = make_output_binary(&out, "llama-server"); // :75  <out>/bin/llama-server<EXE_SUFFIX>
copy_to_output(&server_binary).expect(...);                   // :79  复制进 target/<profile>/
```

#### 2.1.3 编译命令

**本地手动**（产物落 `target/release/llama-server`）：

```bash
cargo build --features binary --release --package llama-cpp-server         # CPU（macOS 含 Metal）
cargo build --features binary,cuda --release --package llama-cpp-server    # CUDA
cargo build --features binary,rocm --release --package llama-cpp-server    # ROCm（需 ROCM_ROOT）
cargo build --features binary,vulkan --release --package llama-cpp-server  # Vulkan
```

**CI**（`release.yml` `release-llama-server-binary` job，`.github/workflows/release.yml:27-123`）：checkout 带 `submodules: recursive`（拉子模块源码）→ 跑 `ci/prepare_build_environment.sh` 装依赖 → 按平台矩阵编译（`.github/workflows/release.yml:113`）：

```bash
cargo build <build_args> --release --target <target> --package llama-cpp-server
# build_args 例：--features binary（CPU）/ --features binary,cuda（CUDA）
```

然后改名上传 artifact（`.github/workflows/release.yml:115-123`）：`mv target/<target>/release/llama-server llama-server_<binary>`。

#### 2.1.4 发布打包（与 `tabby` 合并）

llama-server 和 `tabby` 是**两个独立 job** 分别编译的（`release-llama-server-binary` vs `release-binary`），最后在 `package-from-upstream` job（`.github/workflows/release.yml:215+`）里按版本号配对、`cp` 进同一目录打成发布包（`.github/workflows/release.yml:283-314`）：

- `cp $llama_server $release_dir/llama-server` + `cp $tabby $release_dir/tabby`；
- Windows 打 `.zip`，macOS/Linux 打 `.tar.gz`。

**这决定了发布包里 `llama-server` 与 `tabby` 同目录**，正对应运行期的二进制定位规则（§3.2 第二步）。

#### 2.1.5 编译期关键坑

- **默认构建没有 llama-server**：不带 `--features binary` 编出的 `tabby serve`，一旦配 Local 模型，运行时会在 `find_binary_name` 处 `panic`。本地调试要么带 feature 编译，要么把官方发布的 `llama-server` 放到 `tabby` 同目录/`PATH`。
- **macOS 无 CUDA**：`cuda` feature 在 macOS 上被显式忽略并 warn（`build.rs` 内 `if cfg!(target_os="macos")` 分支），不会编译失败但也没 GPU 加速。
- **`GGML_NATIVE=OFF`**：产物不绑定编译机的 CPU 指令集，跨机分发才安全；若自己改开 NATIVE，换机器可能遇 `Illegal instruction`（运行期对应 §3.3 的 AVX2 建议）。

---

### 2.2 运行期：使用与代码调用

> **本节读法**：先看 2.2.2 的主流程图拿到全局，再按图上每一步读讲解。想知道某一步落在哪个文件、哪个符号，只在 2.2.2 末尾那张「编号 ↔ 源码锚点」表里查一次即可——正文按编号讲，不再逐句重复代码位置。

#### 2.2.1 一次 `tabby serve` 到底会起几个 llama-server

**小结**：`serve` 的主函数自己从不 spawn 子进程。它只在两处装配调用里间接把二进制拉起来，两处互不相干、各起各的。

| 谁在什么条件下拉起 | 起几个 | 进程名 |
|---|---|---|
| 向量（embedding）槽：开关打开且该槽配置为 Local | 1 个 | `embedding` |
| 补全/对话槽：装配函数返回之前 | 1 个或 2 个 | `chat`（必起）、`completion`（仅当两槽不是同一个模型） |

下载权重那一步只下载、不起进程——它是 spawn 的前置条件，不是调用方。这一区分很关键：看到日志里出现下载进度，说明还没进入起进程的阶段；看到 `Loading model from local path`，说明权重已经就位、接下来才轮到 spawn。

#### 2.2.2 生产主流程：一条 `tabby serve` 命令到子进程就绪

##### A 段 · 启动主流程图

```mermaid
flowchart TD
    A0["用户: tabby serve（--model / --chat-model / --device / --port）"] --> S1{"① 解析 CLI"}
    S1 -->|"参数错"| E1["打印 usage 并以非 0 退出"]
    S1 -->|"通过"| S2["② 初始化 tracing / OTel（otlp_endpoint 有值才连，3s 超时）"]
    S2 --> S3{"③ 加载 config.toml"}
    S3 -->|"文件缺失"| S3a["用默认配置继续（Debug 一行日志）"]
    S3 -->|"TOML 语法错"| E2["context 报错 → expect panic 退出"]
    S3 -->|"目录校验失败"| S3b["警告 + 回退默认配置 + 继续跑"]
    S3 -->|"模型名校验失败"| E3["警告 + exit(1)"]
    S3a --> S4["④ 建 TABBY_ROOT（0700）"]
    S3b --> S4
    S4 --> S5["⑤ CLI 覆盖配置（已有值则 warn）"]
    S5 --> S6["⑥ 逐槽准备权重（download_model_impl）"]
    S6 -->|"/prefer-local-file 且本地已存在"| S6a["跳过下载"]
    S6 -->|"下载"| S6b["逐分片 Retry（100ms×2）+ Range 续传 + sha256"]
    S6b -->|"退避 2 次仍失败"| E4["panic：Failed to fetch model"]
    S6b -->|"成功"| S7["⑦ 向量槽：开关开且 Local？"]
    S6a --> S7
    S7 -->|"否"| S9["⑨ 装配补全/对话（本节主线）"]
    S7 -->|"是"| S8["起第 1 个 llama-server（name=embedding）"]
    S8 --> S9
    S9 --> S10{"⑩ 两槽都 Local？"}
    S10 -->|"否"| S10b["分流：Http 连外部 API（0 进程）；单槽 Local 各起 1 个"]
    S10b --> S14["⑭ 封装 trait 对象"]
    S10 -->|"是"| S11{"⑪ 解析 GGUF 入口 + 对话模板"}
    S11 -->|"模板缺失"| E5["panic，此时一个进程都还没起"]
    S11 -->|"通过"| S12["⑫ 先起对话进程（name=chat）"]
    S12 --> S13{"⑬ 两槽配置逐字段全等？"}
    S13 -->|"是"| S13a["复用同一进程（共 1 个）"]
    S13 -->|"否"| S13b["再起第 2 个（name=completion）"]
    S13a --> S14
    S13b --> S14
    S14 --> S15["⑮ 回到主函数 → axum::serve 常驻"]
    S12 -.-> PROC["[子进程] llama-server ×1~3<br/>各自占用启动时扫到的空闲端口<br/>/health 通过后开始接请求"]
    S14 -.-> PROC
```


##### B 段 · 逐步讲解（图上一行一段）

**① 解析命令行**：`tabby serve` 后面能跟什么参数，由 clap 声明的参数结构决定（字段定义见 C 段 ① 的 `ServeArgs` 行）。参数写错不会启动任何东西——直接打用法说明、以非 0 退出码结束，所以脚本里判断「起没起来」看退出码最快。

**② 初始化日志与链路追踪**：先装 tracing 订阅器，让后续所有日志有统一格式；只有当配置里填了 OTLP 端点时才去连追踪后端，并且只等 3 秒——连不上不影响启动，只是没有远端 Trace。这一步的意义在于：它保证从第③步开始的所有失败都能被记下来，否则后面崩了会一片空白。

**③ 加载配置**：读 `config.toml`。**它有四种结局，差别极大**——①文件根本不存在：用一份默认配置继续跑，只在 Debug 级别留一行日志，几乎不可能被注意到；②TOML 语法写错：整份配置被拒，panic 退出；③目录校验失败：打印一段红色警告后**回退到默认配置继续跑**（注意：不退出！）；④模型名校验失败：打印警告后 `exit(1)`，而且只在 HTTP 类型的槽同时配了支持列表和模型名、模型名却不在列表里时才触发。**这四种结局正是「改了配置没生效」的全部来源**：文件放错位置走了默认配置、缩进写错整份被拒、路径写错被静默回退、模型名拼错被拦下退出。

**④ 准备数据根目录**：确保模型、索引、数据库要落的目录存在，并在 Unix 上把权限收紧到 `0700`（只有属主可读写）。它不做业务，但缺了它后面下载、建索引、开数据库都会失败。

**⑤ 命令行覆盖配置**：同一个项 CLI 和配置文件都给了值时，以 CLI 为准，并打一条 warn 提醒你「你配置里写的那个被忽略了」。这是排查「配置文件明明改了行为却没变」的第一现场。

**⑥ 准备权重**：每个模型槽分别判断——已经是本地目录就直接用，并打一行「从本地路径加载」；是注册表 ID 且没下载过就先下载、再校验完整性。**下载只发生在这里**，起进程是下一步的事。下载实现走 `download_model_impl`：先解析模型 ID 出 registry+name、建 `ModelRegistry`（远端 `models.json` 失败回落本地），校验类型（Completion 缺 prompt / Chat 缺 chat_template 即 panic），逐分片看本地是否已存在（`prefer_local_file` 则直接返回，否则逐片 sha256 一致也返回），再生成下载地址、清旧目录、写 `model_info.json`、逐分片 `Retry`（指数退避 100ms×2）下载并校验。完整展开见 [模型下载与准备](topic-model-download.md)。

**⑦ 向量槽**：只有「开关打开 + 该槽配成本地模型」两个条件同时成立才起进程。它走的是完全独立的一条装配路径，和补全/对话槽不共享任何判定——所以你会看到向量进程通常最先起来、也最先占端口。

**⑨ 进入补全/对话装配**：主函数把两份模型配置、代码检索能力、事件日志器一起交给装配函数，换回三个东西：补全服务、补全流、对话流。**注意装配函数本身不碰二进制**，它只负责选路，真正起进程在它下面一层。这条链就是 `create_completion_service_and_chat` —— `load_code_generation_and_chat` → `load_completion_and_chat` →（都 Local 时）`create_completion_and_chat`，后者先起对话进程（`LlamaCppSupervisor::new("chat")`）、再按「补全配置是否与对话逐字段全等」决定共享还是另起补全进程；per-slot 时走 `create_completion` / `create_chat_completion`。

**⑩ 第一次分流：起不起、起几个**：只有当补全和对话两个槽都配成本地模型时才走「快路径」直接起进程；其余组合各走各的——配成 HTTP 的槽一个进程都不起（连外部 API），只有单个槽是本地的就只起那一个。

**⑪ 解析模型入口与模板**：真正开始起进程之前的最后一道准备——把「模型 ID」翻译成磁盘上的 GGUF 入口文件，并把对话模板取出来。这里有个硬约束：**对话模型必须带模板**，缺了直接 panic，而且是在任何子进程启动之前就崩，所以你不会看到「起了又崩」的假象。模型入口找不到同样是 panic，报文是 `Model not found`。

**⑫ 起对话进程**：这是「启动二进制」真正发生的地方，拆成五小步——
- **a 定位二进制**：在当前可执行文件**同级目录**里找文件名以 `llama-server` 开头的项（所以 `llama-server`、`llama-server-metal` 这类都算），找不到再回退 `which("llama-server")` 查 PATH；都没有就 panic「Failed to locate llama-server binary…」。安装包把 llama-server 和 tabby 放在同一目录，所以这一步失败通常是安装不完整或用了没带 llama-server 的精简构建。
- **b 选空闲端口**：在 `30888..40000` 里从低到高找第一个能 `TcpListener::bind` 成功的端口；每个 Supervisor 实例独立扫一次，所以多进程天然错开。全部占满会 `expect("Failed to find available port")` panic。
- **c 拼命令行并 spawn**：把模型路径、上下文长度、GPU 层数、并行数、模板等拼成 llama-server 的参数数组，`stdout/stderr` 重定向到管道以便解析，然后 spawn。
- **d 等就绪**：轮询 `/health` 直到返回 2xx，每次 1 秒超时、失败隔 1 秒再试，**期间主线程是阻塞的**。所以启动阶段看起来「卡住」是正常的——它在等子进程把权重加载进显存。
- **e 起看护循环**：单独一个任务盯着子进程退出。异常退出会先解析 stderr 抓出可读原因，然后重启；但 **60 秒窗口内失败 5 次就认定不可恢复，直接让整个 Tabby 退出**——这是为了避免「反复崩溃—反复重启」把机器拖死。

**⑬ 第二次分流：补全要不要再起一个**：拿两个槽的配置做**逐字段全等**比较，相等就复用刚才那个进程，不等就为补全再起一个。**这里是最容易被误解的一点**：比较的不是「模型 ID 是否相同」，而是整份本地模型配置是否完全一致。两个槽写同一个模型名，但上下文长度或并行数不同，依然会被判成「不同模型」而起两个进程——各自按自己槽位的参数跑。

**⑭ 封装成可调用的流**：把子进程包装成上层认识的两个接口（补全流、对话流），附上模板信息、接口地址、模型名和本地限流配置。上层从此只见接口、不见进程。

**⑮ 回到主函数并常驻**：三个产物分别交给会话状态和路由，最后 axum 开始监听端口。到这一步，`/v1/completions`、`/v1/chat/completions` 才真正可被调用；此前的任何时刻请求都会失败。

##### C 段 · 编号 ↔ 源码锚点

> 全节所有代码位置只在这张表出现一次。偏移 = 函数签名行 + 数字，符号定义行由校验器从当前工作区解析。

| 编号 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① | `crates/tabby/src/main.rs` · `main` `+3` | `Cli::parse()` 解析子命令与参数 |
| ① | `crates/tabby/src/serve.rs` · `ServeArgs` `+0` | `serve` 子命令的参数结构体声明 |
| ② | `crates/tabby/src/main.rs` · `main` `+4` | 装 tracing 订阅器并探测 OTLP |
| ③ | `crates/tabby/src/main.rs` · `main` `+6` | `Config::load()` 读配置并校验 |
| ③ | `crates/tabby-common/src/config.rs` · `Config.load` `+2` | 文件缺失即返回默认配置 |
| ③ | `crates/tabby-common/src/config.rs` · `Config.load` `+9` | TOML 解析失败的报错点 |
| ③ | `crates/tabby-common/src/config.rs` · `Config.load` `+12` | 目录校验失败即静默回退默认 |
| ③ | `crates/tabby-common/src/config.rs` · `Config.load` `+29` | 模型名校验失败即 `exit(1)` |
| ④ | `crates/tabby/src/main.rs` · `main` `+8` | 建数据根目录 |
| ④ | `crates/tabby/src/main.rs` · `main` `+9` | 权限收紧到 `0700` |
| ⑤ | `crates/tabby/src/serve.rs` · `merge_args` `+0` | CLI 覆盖配置文件 |
| ⑥ | `crates/tabby/src/serve.rs` · `main` `+3` | `load_model` 逐槽准备权重 |
| ⑥ | `crates/tabby/src/services/model/mod.rs` · `download_model_if_needed` `+0` | 本地存在即跳过，否则下载 |
| ⑦ | `crates/tabby/src/serve.rs` · `main` `+15` | 向量槽装配与起进程 |
| ⑨ | `crates/tabby/src/serve.rs` · `main` `+60` | 调用装配函数（三元组返回处） |
| ⑩ | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+8` | 「两槽都 Local」的判定与快路径 |
| ⑪ | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` | 模型 ID → GGUF 入口路径 |
| ⑪ | `crates/llama-cpp-server/src/lib.rs` · `resolve_prompt_info` `+0` | 取 `prompt_template` / `chat_template` |
| ⑪ | `crates/llama-cpp-server/src/lib.rs` · `PromptInfo.read` `+2` | `tabby.json` 解析失败即 panic |
| ⑫ a | `crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0` | 同级目录找 `llama-server` 前缀 → `which("llama-server")`；都没有 → panic |
| ⑫ b | `crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0` | `30888..40000` 逐端口 `TcpListener::bind`（`port_is_available`） |
| ⑫ c~e | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+0` | 拼参数、spawn、起看护循环 |
| ⑫ d | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.start` `+0` | 阻塞轮询 `/health` |
| ⑫ e | `crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0` | 从 stderr 抓可读失败原因 |
| ⑬ | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+31` | 两槽配置逐字段全等比较 |
| ⑬ | `crates/llama-cpp-server/src/lib.rs` · `CompletionServer.new_with_supervisor` `+0` | 相等时复用同一 Supervisor |
| ⑬ | `crates/llama-cpp-server/src/lib.rs` · `CompletionServer.new` `+0` | 不等时另起第 2 个进程 |
| ⑭ | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+14` | 补全服务包装（模板缺失即 panic） |
| ⑭ | `crates/llama-cpp-server/src/lib.rs` · `build_rate_limit_config` `+0` | 本地限流参数 |
| ⑮ | `crates/tabby/src/serve.rs` · `api_router` `+0` | 组路由并挂 Swagger UI / OpenAPI |
| ⑮ | `crates/tabby/src/serve.rs` · `main` `+115` | `run_app` 真正开始监听端口 |

#### 2.2.3 ⑫ 的五小步拆开讲

**小结**：⑫ 是整个「启动二进制」的核心，它把「一个配置对象」变成「一个活着、能接请求的子进程」。五小步按固定顺序执行，任何一步失败都会让整个启动停在原地。

**a 定位二进制**——在当前可执行文件**同级目录**找文件名以 `llama-server` 开头的项（安装包把 llama-server 放在 Tabby 一起），找不到再回退 `which("llama-server")` 查 PATH；都没有就 panic「Failed to locate llama-server binary…」。这一步失败通常是安装不完整，或用了没带 llama-server 的精简构建。

**b 选空闲端口**——在 `30888..40000` 里从低到高找第一个能 `TcpListener::bind` 成功的端口。每个 Supervisor 实例独立扫一次，所以多进程天然错开、不会与向量进程撞端口；全部占满会 `expect("Failed to find available port")` panic。

**c 拼命令行并 spawn**——命令行由模型路径、上下文长度、GPU 层数、并行数、模板、是否 Flash Attention 等组成，**全部取自当前这个槽位的配置**；`stdout` 与 `stderr` 都接管道，供看护循环解析失败原因。spawn 成功不代表可用——此刻权重还没加载进显存。

**d 等就绪**——轮询 `/health`：每次请求 1 秒超时，失败后隔 1 秒重试，直到返回 2xx 才返回。**这段时间主线程阻塞**，所以「启动卡住十几秒」在加载大模型时是正常现象，不要误判成死锁。

**e 起看护循环**——一个独立任务盯着子进程退出：正常退出就结束；异常退出先解析 stderr 给出可读原因，然后重启。但**60 秒内累计失败 5 次就放弃**，直接让整个 Tabby 进程退出。为什么这么设计：反复崩溃重启会让显存碎片化、把机器拖死，不如快速失败把问题暴露给人。

#### 2.2.4 看护与自愈：什么时候会重启、什么时候会整体退出

**小结**：子进程的生死由看护循环统一管理，判定规则只有两条——「同一个窗口内失败够不够 5 次」和「是不是正常退出」。

| 情形 | 看护循环的动作 | 用户可见现象 |
|---|---|---|
| 子进程正常退出（收到终止信号） | 不重启，任务结束 | 服务跟着停 |
| 子进程异常退出，60 秒窗口内失败次数 < 5 | 记录原因后重启 | 日志出现重启记录，服务短暂不可用后恢复 |
| 子进程异常退出，60 秒窗口内失败次数 ≥ 5 | 打印最后原因，整个 Tabby 退出 | 进程消失、端口不再监听 |
| 权重加载失败（如显存不足） | 属于异常退出，会先重试到上限再整体退出 | 日志给出 stderr 里抓到的可读原因（如显存不足） |

**为什么用「次数」而不是「立即退出」**：单次崩溃常是瞬时问题（端口竞争、临时内存压力），直接退出会让用户频繁手工重启；但无限重启又会掩盖真实故障，所以用「窗口 + 次数」两个阈值同时兜住两端。

#### 2.2.5 释放：最后一个持有者才真正停进程

**小结**：子进程的句柄用引用计数共享，补全与对话复用同一个进程时，两边各持一份；只有最后一份被丢弃时才真正终止子进程、回收端口。

这在实践中体现为两个可见结论：

- **单模型配置**下，关停时只会看到一次子进程退出——因为补全侧只是多持了一份引用。
- **双模型配置**下，两个进程各自独立回收，关停日志里能看到两次退出。

#### 2.2.6 ⑭ 封装成 trait 对象：上层为什么看不见进程

**小结**：装配的最后一步是把「子进程」抽成两个接口——补全流与对话流。上层只调接口，不知道背后是本地二进制还是远端 HTTP API，这正是同一份代码既能跑本地模型、又能连 OpenAI 兼容服务的原因。

封装时写入的关键信息：

| 信息 | 取值 | 作用 |
|---|---|---|
| 接口地址 | 子进程实际端口拼出的本地地址 | 调用方据此发 HTTP 请求 |
| 接口类型标记 | 对话用 `openai/chat` | 决定请求体格式 |
| 模型名 | 固定 `local` | 供上游按名分发 |
| 限流 | 本地每分钟 6000 次 | 防止本地服务被自家调用压垮 |

#### 2.2.7 关键判定与失败口径（按编号）

**小结**：这一节把「起几个进程」和「什么时候会失败」两件事讲清。前者由两个判定决定（⑩与⑬），后者按发生顺序共 7 处，任何一处都发生在「子进程可用」之前或之后有明确分界。

**判定一：起不起、起几个（⑩）**

| 两个槽的配置 | 走哪条路 | 进程数 |
|---|---|---|
| 补全 Local + 对话 Local | 快路径，一次调用接管两个槽 | 1 或 2（由⑬决定） |
| 补全 Http + 对话 Http | 全走外部 API，不碰二进制 | 0 |
| 补全 Local + 对话 Http | 只为补全起进程 | 1 |
| 补全 Http + 对话 Local | 只为对话起进程 | 1 |

**判定二：补全要不要再起一个（⑬）**

比较的是**整份本地模型配置逐字段全等**，不是模型 ID 相同。由此有两个反直觉结论：

- 同一个模型名、但上下文长度不同 → 判成不同模型 → 起 2 个进程，各自按自己的上下文窗口跑。
- 同一个模型名、所有字段都相同 → 共 1 个进程，两个接口指向同一个端口。

**失败口径，按发生顺序**

| 序 | 什么时候 | 表现 | 说明 |
|---|---|---|---|
| 1 | ⑥ 权重下载失败 | 启动中断 | 网络或磁盘问题，见 [模型下载与准备](topic-model-download.md) |
| 2 | ⑪ 模型入口找不到 | panic，报文 `Model not found` | 注册表里有该模型但本地没下过 |
| 3 | ⑪ 对话模型没有模板 | panic，报文提示需指定 prompt template | **发生在任何子进程启动之前** |
| 4 | ⑪ `tabby.json` 损坏 | panic，报文 `Invalid metadata file` | 本地模型目录里的元数据坏了 |
| 5 | ⑫ a 二进制找不到 | panic，列出尝试过的名字 | 安装不完整或精简构建 |
| 6 | ⑫ e 反复崩溃 | 到阈值后整个 Tabby 退出 | 见 2.2.4 |
| 7 | ⑭ 补全引擎存在但模板为 `None` | panic，报文提示补全需要模板 | 补全没有模板就无法拼 prompt |

**与向量槽的关系**：向量走完全独立的装配路径，判定条件只有「开关是否打开」，并且在补全/对话这条链**之前**执行。所以本机实测的端口分配顺序通常是向量最先、对话其次、补全（仅双模型时）最后。

---


## 3. 验证、缺口与关联

### 3.1 代码回核

| 结论 | 核验方式 | 结果 |
|---|---|---|
| 编译门控 + CMake 开关 | 读 `crates/llama-cpp-server/build.rs` · `main` `+0` | ✅ |
| 子模块来源 | 读 `.gitmodules` | ✅ |
| CI 编译/打包 | 读 `.github/workflows/release.yml` · `release-llama-server-binary` `+0` 与 `package-from-upstream` `+0` | ✅ |
| 运行期调用链 | 读 `crates/tabby/src/serve.rs` · `main` `+0` + `lib.rs` + `supervisor.rs` | ✅ |

### 3.2 已知缺口（均为读码推断，未做进程级实测）

- [ ] **释放路径**：`Drop`→`abort`→`kill_on_drop` 的实际回收、主进程被 `SIGKILL` 时子进程是否残留为孤儿——未实测。
- [ ] **崩溃自愈边界**：未人为 kill 子进程验证重启与「5 次/60s 退出」。
- [ ] **各 GPU 后端（cuda/rocm/vulkan）实际编译**：本机 Apple Silicon 只能验 Metal 路径。
- [ ] **`GGML_NATIVE=OFF` 跨机分发**：未在异构机器上验证产物可移植性。

### 3.3 源码索引

| 符号 | 位置 |
|---|---|
| `main`（CMake 驱动 + 复制产物） | `crates/llama-cpp-server/build.rs` · `main` `+0` |
| `make_output_binary` | `crates/llama-cpp-server/build.rs` · `make_output_binary` `+0` |
| `api_endpoint` | `crates/llama-cpp-server/src/lib.rs` · `api_endpoint` `+0` |
| `create_completion_and_chat` | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` |
| `create_embedding` | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0` |
| `LlamaCppSupervisor::new` | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0` |
| `start` | `crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `start` `+0` |
| `find_binary_name` | `crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0` |
| `get_available_port` | `crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0` |
| `Drop` | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` |
| `main`（两处起进程：向量槽 `+15`、补全/对话槽 `+60`） | `crates/tabby/src/serve.rs` · `main` `+0` |
| `load_completion_and_chat` | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0` |
| `release-llama-server-binary` / `package-from-upstream` | `.github/workflows/release.yml` · `release-llama-server-binary` `+0` / `package-from-upstream` `+0` |

### 3.4 关联文档

- `docs/topics/topic-serve-startup.md` —— `tabby serve` 启动全流程（llama-server 调用是其中第 ⑩ 步的展开）。
- `docs/topics/topic-model-download.md` —— 模型权重下载（llama-server 加载的 GGUF 从哪来）。
- `docs/readme.md` —— 本机安装/运维/端口实测。
