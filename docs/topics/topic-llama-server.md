# 专题：`llama-server`（生成 / 编译 / 使用 / 代码调用）

> **代码基准**：`adrian@0f096c276`（2026-12-17 复核）；llama.cpp 子模块 `952a47f455fbd92e2659b98b9b6317a2dafeb532`（`gguf-v0.17.1-337-g952a47f45`）。相对 `3424897` 无源码改动（`build.rs` 在 macOS + `cuda` feature 下显式跳过 CUDA 后端：`crates/llama-cpp-server/build.rs` · `main` `+21`，warn 后回落 Metal），本文 §2.2 与 §3.1 已覆盖该分支。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff。**本次新增 §2.3**：`create_completion_and_chat` 函数级详解（这是整条启动链上唯一真正 spawn 子进程的入口）——A 主流程图 / B 白话讲解 / C 单一锚点表，另含六配置字段→命令行映射、进程数量矩阵、引用计数与失败口径。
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

## 2.3 `create_completion_and_chat` 详解：一个函数把 llama-server 真正起起来

**小结**（本节只讲这一个函数，讲够为止）：

1. 它是整条启动链上**唯一真正 `spawn` 子进程的那一步**：上层两个函数（`load_completion_and_chat`、`create_completion_service_and_chat`）只做选路与包装，二进制定位、端口分配、命令行拼装、spawn、等就绪、看护重启，全部发生在它调用的 `LlamaCppSupervisor::new` 里。
2. 它的职责是「**用两份本地模型配置，换回三个可调用对象**」：一个补全流、一份补全的 prompt 模板信息、一个对话流。返回值类型是三元组，不是四元组。
3. 它固定**先起对话进程**，再按「两份配置是否逐字段全等」决定补全是否复用这个进程。所以「对话进程总是先占端口、补全进程总是后占端口」是由代码顺序写死的，不是配置决定的。
4. 进程数量只有三种结局：**1 个**（两槽配置全等，共享）、**2 个**（两槽配置不等，各起各的）、**0 个**（压根进不到这个函数——任一槽是 Http 时走 per-slot 分支）。
5. 它内部有三处**硬 panic**（对话缺模板）和两处**继承下来的硬约束**（补全缺模板、二进制找不到），全部发生在「axum 开始监听端口」之前。

> **与 §2.2 的关系**：§2.2 的 ⑪⑫⑬⑭ 四步就是本函数内部的 5 个动作在整条链上的投影。本节把这 5 个动作**函数级**摊开：每个字段从哪来、每个参数怎么变成 llama-server 的命令行、每条分支的可见结果是什么。§2.2 回答「启动会起几个进程」，本节回答「为什么是这几个、以及每一步失败会长什么样」。

### 2.3.1 函数签名与它在链路上的位置

| 项 | 内容 |
|---|---|
| 函数 | `create_completion_and_chat`（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0`，函数体 `+0`~`+45`） |
| 输入 | `completion_model: &LocalModelConfig`、`chat_model: &LocalModelConfig`（两个**引用**，不消费配置） |
| 输出 | `(Arc<dyn CompletionStream>, PromptInfo, Arc<dyn ChatCompletionStream>)` —— 三元组 |
| 异步 | `async fn`，`await` 点 4 处（两次解析模型路径、两次取模板信息、起进程、封装两次） |
| 上游调用者（唯一） | `load_completion_and_chat`（`crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+12`），**只在两槽都是 `Local` 时**调用它 |
| 再上一层 | `load_code_generation_and_chat`（`crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+10`）→ `create_completion_service_and_chat`（`crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+11`）→ `serve::main`（`crates/tabby/src/serve.rs` · `main` `+60`） |
| 谁不进这个函数 | `ModelConfig::Http` 槽：走 `http_api_bindings::create` / `create_chat`（`crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+19`、`+41`），**一个二进制都不起** |

**前置条件（进函数之前必须已经成立）**：两份 `LocalModelConfig` 的 `model_id` 所指权重**已经在磁盘上**（`download_model_if_needed` 跑完了），否则 `resolve_model_path` 会 `expect("Model not found")` panic。函数本身**不负责下载**。

### 2.3.2 A 段 · 函数内部主流程图

> 第一行写「谁发起了什么」：`load_completion_and_chat` 在判定「两槽都是 Local」之后，把两份配置交给本函数。其余一行一步，分支与结局全部画出。

```mermaid
flowchart TD
    IN["load_completion_and_chat 判定两槽均 Local<br/>把两份 LocalModelConfig 交给 create_completion_and_chat"] --> P1{"① 解析对话模型的 GGUF 入口"}
    P1 -->|"路径不存在且注册表也查不到"| EP1["panic：Model not found"]
    P1 -->|"解析成功"| P2{"② 对话模型的 chat_template 有值？"}
    P2 -->|"None"| EP2["panic：Chat model requires specifying prompt template<br/>（此时一个子进程都还没起）"]
    P2 -->|"有值"| P3["③ 解析补全模型的 GGUF 入口 + 取其 prompt 信息<br/>（补全的 prompt_template 允许为 None，不在此处拦）"]
    P3 -->|"入口查不到"| EP3["panic：Model not found"]
    P3 -->|"通过"| S4["④ 构造并启动对话进程 Supervisor<br/>name=chat / embedding=false / 挂 chat_template"]
    S4 -->|"二进制找不到"| EP4["panic：Failed to locate llama-server binary"]
    S4 -->|"端口区间全占"| EP5["panic：Failed to find available port"]
    S4 -->|"spawn 失败"| EP6["panic：Failed to start llama-server chat"]
    S4 -->|"就绪轮询"| S5["⑤ 阻塞轮询 /health 直到 2xx<br/>（权重加载期间主线程卡在这里）"]
    S5 --> S6["⑥ 把对话进程封装成 ChatCompletionServer<br/>kind=openai/chat / model_name=local"]
    S6 --> D7{"⑦ 两份 LocalModelConfig 逐字段全等？"}
    D7 -->|"全等"| S8a["⑧-a 复用同一个 Supervisor（引用计数 +1）<br/>共 1 个 llama-server 进程"]
    D7 -->|"任一字段的值不同"| S8b["⑧-b 另起第 2 个进程<br/>name=completion / 无 chat_template<br/>共 2 个进程"]
    S8a --> S9["⑨ 封装成 CompletionServer"]
    S8b --> S9
    S9 --> OUT["⑩ 返回三元组：补全流 / 补全 prompt 信息 / 对话流<br/>上层从此只见 trait 对象、不见进程"]
    S4 -.-> SUB["[子进程] llama-server<br/>-m 模型 -cont-batching --port 端口<br/>-np 并行 --ctx-size 上下文<br/>（-ngl 仅当 GPU 层数 > 0）"]
    S8b -.-> SUB
```

### 2.3.3 B 段 · 逐步白话讲解

**① 先把对话模型的「模型 ID」翻译成磁盘上的权重入口文件**。模型 ID 有两种形态：一个已存在的本地目录（走 `<目录>/ggml/` 下找分片入口），或一个注册表 ID（走模型注册表查）。分片模型只认 `model-00001-of-` 开头那个文件作为入口——llama-server 需要的是一个明确文件路径，不是一个目录。查不到就直接崩，这是本函数第一处硬失败，而且发生在任何子进程启动之前。

**② 立刻校验对话模型必须带对话模板**。这是本函数唯一一处「当场就炸」的模板校验。为什么对话模型必须有模板？因为 llama-server 要用 `--chat-template` 把「一轮轮的用户/助手消息」拼成模型真正看得懂的输入序列；没有模板，本地对话就没有可工作的输入格式。注意这次校验**发生在起进程之前**，所以你绝不会出现「起了个进程又崩」的中间态。

**③ 再解析补全模型的路径与 prompt 信息，但这一侧的模板校验被故意推迟**。补全模型缺 `prompt_template` 时本函数**不 panic**——它把整份信息原样塞进返回值，真正的拦截在上层（`CompletionService::new` 里 `panic!("Prompt template is required for code completion")`）。这是一个有意的分层：模板的「存在性」对下游包装层才有意义，本函数只负责拿到信息。**但请注意代价**：即便最终两槽配置全等、只起一个进程，这一步对补全模型的入口解析**照样执行一次**（解析结果在共享路径下被丢弃、没人消费）——它是无副作用的读目录操作，但确实白跑一次。

**④ 真正起进程的地方**：用对话模型的配置构造一个看护器（Supervisor），名字固定叫 `chat`，`embedding` 标志传 `false`（这是它与向量进程的**唯一**命令行差别，见 2.3.6），把 chat 模板包成 `Some` 传进去。构造这个看护器本身就是「把配置变成一条命令」的过程——二进制定位、端口分配、参数拼装、`spawn`、看护任务注册全在这里面。所以图里 ④ 下挂的四个 panic 分支（二进制找不到 / 端口全占 / spawn 失败）都是这一小步内部的。

**⑤ 等它就绪**：看护器构造完只是「进程被拉起」，**还不代表能接请求**。这里阻塞轮询本地健康检查端点，每次 1 秒超时、失败隔 1 秒重试，直到返回 2xx 才返回。这段时间主线程是卡住的——加载大模型时「启动像卡住十几秒」完全正常，不是死锁。

**⑥ 把进程包装成上层认识的对话流**：封装时写死三样东西——接口类型标记 `openai/chat`、模型名固定 `local`、本地限流每分钟 6000 次。从此上层只拿 trait 对象，不知道背后是本地二进制还是远端 API，这正是同一份代码能跑本地模型也能连 OpenAI 兼容服务的根。

**⑦⑧ 第二次分流：补全要不要再起一个进程**。判定条件是**两份 `LocalModelConfig` 逐字段全等**（该结构体派生了 `PartialEq`，所以六个字段一个都不放过）。全等就复用刚才那个进程（引用计数 +1，最终仍是 1 个 `llama-server`）；只要任一字段值不同，就为补全另起一个进程，名字叫 `completion`、不挂对话模板。

**⑨⑩ 收尾**：把补全引擎同样封装成 `CompletionServer`，然后连同补全的 prompt 信息、对话流一起返回三元组。注意返回的补全 prompt 信息是**整个函数只有这一份对外输出**，上层拿它去构造补全服务。

### 2.3.4 C 段 · 步骤 ↔ 源码锚点

> 本节所有代码位置只在这张表出现。偏移 = 符号定义行 + 数字。

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| 函数体 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` | 函数签名（两入参、三元组返回） |
| ① | 同上 · `+8` | `resolve_model_path(&chat_model.model_id)` 取对话模型 GGUF 入口 |
| ② | 同上 · `+9` | `resolve_prompt_info(&chat_model.model_id)` 取对话 prompt 信息 |
| ② | 同上 · `+12` | `.chat_template.unwrap_or_else(\|\| panic!(...))` 对话缺模板即崩 |
| ③ | 同上 · `+14` | `resolve_model_path(&completion_model.model_id)` 取补全模型入口 |
| ③ | 同上 · `+15` | `resolve_prompt_info(&completion_model.model_id)` 取补全 prompt 信息（**不**在此处校验模板） |
| ④ | 同上 · `+17` | `Arc::new(LlamaCppSupervisor::new("chat", ...))` 八参全列，`embedding` 位传 `false` |
| ⑤ | 同上 · `+27` | `server.start().await` 阻塞等就绪 |
| ⑥ | 同上 · `+29` | `ChatCompletionServer::new_with_supervisor(server.clone())` |
| ⑦ | 同上 · `+31` | `if completion_model == chat_model` 逐字段全等比较 |
| ⑧-a | 同上 · `+32` | `CompletionServer::new_with_supervisor(server)` **移动**原 `Arc`（不是 clone） |
| ⑧-b | 同上 · `+34` | `CompletionServer::new(...)` 另起 `name="completion"` 的第 2 个进程 |
| ⑩ | 同上 · `+44` | 返回 `(Arc::new(completion), prompt_info, Arc::new(chat))` |
| ①③ 解析 | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` | 本地目录 → `<dir>/ggml/` 找入口；注册表 ID → `parse_model_id` + `ModelRegistry` |
| ①③ 入口 | 同上 · `resolve_model_path` `+3` | `path.exists()` 分派本地路径分支 |
| ①③ 入口 | 同上 · `resolve_model_path` `+6` | `get_model_entry_path(&ggml_path)`，失败回退 `model-00001-of-00001.gguf` |
| ①③ 入口 | 同上 · `resolve_model_path` `+16` | 注册表分支 `registry.get_model_entry_path(name).expect("Model not found")` |
| ①③ 入口 | `crates/llama-cpp-server/src/lib.rs` · `get_model_entry_path` `+0` | 遍历目录找 `model-00001-of-` 前缀文件 |
| ②③ 模板 | 同上 · `resolve_prompt_info` `+0` | 本地 → 读 `tabby.json`；注册表 → 取 `ModelInfo` 的两个模板字段 |
| ②③ 模板 | 同上 · `PromptInfo.read` `+2` | `tabby.json` 解析失败即 `panic!("Invalid metadata file: ...")` |
| ⑥ 封装 | 同上 · `ChatCompletionServer.new_with_supervisor` `+0` | kind `openai/chat`、model_name `local`、本地限流 |
| ⑥ 封装 | 同上 · `ChatCompletionServer.new_with_supervisor` `+7` | `.kind("openai/chat".to_string())` 决定请求体格式 |
| ⑧-a/b 封装 | 同上 · `CompletionServer.new_with_supervisor` `+0` | kind `llama.cpp/completion`；不写 `model_name` |
| ⑧-a/b 封装 | 同上 · `CompletionServer.new` `+0` | 双模型分支：自己 `LlamaCppSupervisor::new("completion", ...)` 再 `start()` |
| 限流 | 同上 · `build_rate_limit_config` `+0` | 每分钟 6000 次（本地服务自用上限，与 HTTP 层 120 次/分无关） |
| 地址 | 同上 · `api_endpoint` `+0` | `http://127.0.0.1:<port>` |
| 上游选路 | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+8` | 「两槽都 Local」判定与快路径 |
| 上游选路 | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+12` | 调用 `create_completion_and_chat(completion, chat)` |
| 上游选路 | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+31` | per-slot 分支：单槽 Local 补全走 `create_completion` |
| 上游选路 | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+43` | per-slot 分支：单槽 Local 对话走 `create_chat_completion` |
| 模板延后拦截 | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+21` | `panic!("Prompt template is required for code completion")` |
| ④ 定位二进制 | `crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0` | 同级目录找 `llama-server` 前缀项，`.next()` 取第一个 |
| ④ 定位二进制 | 同上 · `find_binary_name` `+6` | 回退 `which("llama-server")` 查 PATH |
| ④ 定位二进制 | 同上 · `LlamaCppSupervisor.new` `+10` | `let Some(binary_name) = find_binary_name() else { panic!(...) }` |
| ④ 选端口 | 同上 · `LlamaCppSupervisor.new` `+15` | `get_available_port()` |
| 端口区间 | 同上 · `get_available_port` `+0` | `(30888..40000).find(...)` 全占即 `expect("Failed to find available port")` |
| 端口探测 | 同上 · `port_is_available` `+0` | `TcpListener::bind(("127.0.0.1", port)).is_ok()` |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+28` | `Command::new(server_binary)`，路径 = 当前可执行文件同级目录 + 二进制名 |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+30` | `-m <model_path> --cont-batching --port <port> -np <n> --ctx-size <n>` |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+40` | `.kill_on_drop(true)`（子进程随任务被回收） |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+44` | `LLAMA_CPP_N_THREADS` 环境变量存在时追加 `-t` |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+48` | `num_gpu_layers > 0` 才追加 `-ngl`（0 表示全 CPU） |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+52` | `embedding` 为真才加 `--embedding` + `--ubatch-size`（本函数恒为假，故走不到） |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+59` | `chat_template` 为 `Some` 才加 `--chat-template`（补全进程因此没有该参数） |
| ④ 拼命令 | 同上 · `LlamaCppSupervisor.new` `+63` | `enable_fast_attention` 为真才加 `-fa` |
| ④ spawn | 同上 · `LlamaCppSupervisor.new` `+69` | `command.spawn()` 失败即 `panic!("Failed to start llama-server <{}> ...")` |
| ⑤ 等就绪 | 同上 · `LlamaCppSupervisor.start` `+2` | `no_proxy()` 客户端（**不走**本机代理，否则 `/health` 会被代理拦） |
| ⑤ 等就绪 | 同上 · `LlamaCppSupervisor.start` `+4` | `GET /health`，`.timeout(1s)` |
| ⑤ 等就绪 | 同上 · `LlamaCppSupervisor.start` `+15` | `resp.status().is_success()` 才返回 |
| 看护重启 | 同上 · `LlamaCppSupervisor.new` `+85` | `process.wait()` 等待子进程退出 |
| 看护重启 | 同上 · `LlamaCppSupervisor.new` `+98` | 退出码非 0 → `warn!` 打印状态码与完整参数 |
| 看护重启 | 同上 · `LlamaCppSupervisor.new` `+130` | `retry_count >= 5 && elapsed < 60s` → `std::process::exit(1)`（整进程退） |
| 看护重启 | 同上 · `LlamaCppSupervisor.new` `+140` | 重试前 `sleep(1s)` |
| stderr 采集 | 同上 · `LlamaCppSupervisor.new` `+83` | `VecDeque::with_capacity(100)`，`GET /health` 行被过滤（否则刷屏） |
| 可读原因 | 同上 · `analyze_error_message` `+1` | 命中 `cudaMalloc` → 建议换小模型 / 降 GPU 占用 |
| 可读原因 | 同上 · `analyze_error_message` `+11` | x86 且无 AVX2 → 建议去 llama.cpp releases 下兼容二进制 |
| 释放 | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` | `handle.abort()`；`kill_on_drop` 连带杀子进程 |

### 2.3.5 六个配置字段怎么变成 llama-server 命令行

`LocalModelConfig`（`crates/tabby-common/src/config.rs` · `LocalModelConfig` `+0`）共 6 个字段，`#[derive(..., PartialEq)]` 决定了它就是⑦的判定依据。逐字段去向如下——这张表回答「我改了配置里的哪个值，llama-server 会看到什么变化」：

| 配置字段 | 默认值 | 是否进 llama-server 命令行 | 命令行形态 | 参与⑦全等比较 |
|---|---|---|---|---|
| `model_id` | 无（必填） | 是，但**经解析后** | `-m <GGUF 入口路径>`（不是 ID 原文） | 是 |
| `parallelism` | `4`（`default_parallelism`） | 是 | `-np 4` | 是 |
| `num_gpu_layers` | `9999`（`default_num_gpu_layers`） | **条件**：`> 0` 才出现 | `-ngl 9999`；为 `0` 时**整个参数缺失**（全 CPU 跑） | 是 |
| `enable_fast_attention` | `None` → `false` | **条件** | `-fa`（仅真值出现，假值不出现参数） | 是 |
| `context_size` | `4096`（`default_context_size`） | 是 | `--ctx-size 4096` | 是 |
| `additional_stop_words` | `None` | **否，完全不影响命令行** | 由推理侧另用（`crates/tabby-inference/src/code.rs` · `CodeGeneration` 构造里取 `additional_stop_words` 喂 `StopConditionFactory::with_stop_words`） | 是 |

**两张由这张表直接推出的推论（都是反直觉的）：**

1. **`num_gpu_layers` 为 `0` 和「没写这个字段」结果不同**：字段缺省时 serde 走 `default_num_gpu_layers()` 得 `9999`（全层上 GPU）；显式写 `0` 才真正去掉 `-ngl`、落到纯 CPU。所以「不写」≠「写 0」。
2. **`additional_stop_words` 是⑦的隐形陷阱**：它影响进程数量判定（六个字段之一），却**完全不影响子进程的命令行**。于是两份配置只要这一项不同，就会起 2 个 `llama-server`，而这两个进程的实际运行参数一模一样——多起了一个纯属白占显存。反过来，其余五个字段任何一项不同，起 2 个进程都是「必要」的（各槽参数确实不一样）。

另外两个字段不进这张表，因为它们不是配置字段而是**硬编码**：`name`（本函数里写死 `"chat"`；补全另起时写死 `"completion"`）与 `embedding`（本函数两处都传 `false`；只有向量槽 `create_embedding` 传 `true`）。`name` 只用于日志与端口归属，不影响行为；`embedding` 决定 `--embedding` + `--ubatch-size` 是否出现。

### 2.3.6 进程数量与返回值的完整矩阵

| 补全槽 | 对话槽 | 是否进本函数 | llama-server 进程数 | 名字 | 返回三元组 |
|---|---|---|---|---|---|
| Local | Local | **是** | **1**（两配置全等） | 仅 `chat` | 补全流与对话流**指向同一端口** |
| Local | Local | **是** | **2**（任一字段不同） | `chat` + `completion` | 两者各自端口 |
| Local | Http | 否 | 1（per-slot） | `chat` | 对话流走外部 API |
| Http | Local | 否 | 1（per-slot） | `completion` | 补全流走外部 API |
| Http | Http | 否 | **0** | — | 两者都走外部 API，一个二进制都不起 |
| 任一槽 `None` | — | 否 | 相应少 1 | — | 对应位置返回 `None` |

> 注意第一行的**同端口**结论：两配置全等时，补全流与对话流的 `api_endpoint` 是同一个 `http://127.0.0.1:<同一端口>`，只是 `kind` 标记不同（`llama.cpp/completion` vs `openai/chat`）。同一个 llama-server 因此同时对外提供补全与对话两类接口。

### 2.3.7 引用计数：为什么「最后一个持有者」才停进程

`LlamaCppSupervisor` 实例被 `Arc` 包住，④构造时 `Arc::new(...)` 记 1 次；⑥ 封装对话流时 `server.clone()` 记 2 次；⑧-a 共享分支把**原 `Arc` 移动**进 `CompletionServer`（仍是 2 次，不是 3 次——`clone` 之后那次是 `move`）。两条路径的终态不同：

| 分支 | 对话 Supervisor 的 `Arc` 引用数 | 补全侧 | 关停时可见现象 |
|---|---|---|---|
| ⑧-a 共享 | 2（对话流 1 + 补全流 1） | 复用同一进程 | 只看到**一次**子进程退出 |
| ⑧-b 独立 | 1（函数末尾局部变量 `server` 落出作用域被 drop） | 另有自己独立的进程 | 看到**两次**子进程退出 |

**为什么这样设计**：单模型配置下补全侧只是多持了一份引用，`Drop` 触发 `handle.abort()`、`kill_on_drop` 杀子进程的路径只走一次；双模型配置下两个进程生命周期完全独立，互不影响。这条机制解释了 §2.2.5 的「最后一个持有者才真正停进程」，也解释了为什么**关停顺序无所谓**——无论先丢谁，最后一个丢的那一刻才真正停。

### 2.3.8 失败口径（按发生顺序）

| 序 | 触发点 | 失败形态 | 关键差别 |
|---|---|---|---|
| 1 | ① 对话模型入口查不到 | `panic: Model not found` | 注册表里查得到该模型，但本地没下载/路径不存在 |
| 2 | ② 对话 `chat_template` 为 `None` | `panic: Chat model requires specifying prompt template` | **任何子进程启动之前**，无残留进程 |
| 3 | ②/③ `tabby.json` 损坏 | `panic: Invalid metadata file: <path>` | 只发生在 `model_id` 是本地目录的情形 |
| 4 | ③ 补全模型入口查不到 | `panic: Model not found` | 与 1 同源，对象换成补全模型 |
| 5 | ④ 二进制找不到 | `panic: Failed to locate llama-server binary, ...` | 安装不完整或没带 `binary` feature 的精简构建 |
| 6 | ④ 端口区间全占 | `panic: Failed to find available port` | `30888..40000` 每个端口都 bind 失败 |
| 7 | ④ spawn 失败 | `panic: Failed to start llama-server <chat> with command ...` | 二进制存在但不可执行 / 权限问题 |
| 8 | ⑤ 就绪轮询永不返回 2xx | **不 panic**，无限 `sleep(1s)` 循环 | 子进程反复崩 → 看护循环累计 5 次/60s → `exit(1)` 带走整个 Tabby |
| 9 | ⑧ 补全侧起第 2 个进程失败 | 同 5/6/7，但 `name` 打成 `completion` | 此时**对话进程已经起来了**，退出会留下已就绪的对话侧——这是与 1~7 最大的差别 |

> **序 8 与序 9 是两处最容易被误判的地方**：序 8 看起来像「启动卡死」，实际是健康检查永远过不了（常见于模型加载失败、显存不足，子进程在崩、看护循环在重启）；序 9 的失败发生在链的中段，日志里会有两个名字不同的 `llama-server` 条目，别当成同一个进程的问题。

### 2.3.9 一次真实配置走一遍

设 `config.toml` 里补全与对话都填 `Qwen2.5-Coder-1.5B-Instruct`，其余字段都用默认值（即 `parallelism=4`、`num_gpu_layers=9999`、`enable_fast_attention=None`、`context_size=4096`、`additional_stop_words=None`）：

| 步骤 | 发生了什么 | 可观察结果 |
|---|---|---|
| ① ② ③ | 两次 `resolve_model_path` 落到 `<TABBY_ROOT>/model/.../ggml/model-00001-of-00001.gguf`；两次 `resolve_prompt_info` 读 `tabby.json`，对话模板非空、补全模板非空 | 无任何失败输出 |
| ④ ⑤ | 起 `chat` 进程，命令行含 `-m ...model-00001-of-00001.gguf --cont-batching --port 30888 -np 4 --ctx-size 4096 -ngl 9999 --chat-template <模板>`；阻塞等 `/health` | 日志出现 `Waiting for llama-server <chat> to start...` → `llama-server <chat> started successfully` |
| ⑥ | 封装为 kind `openai/chat`、model_name `local` | — |
| ⑦ | 两份配置逐字段全等 → **真** | 不再起第二个进程 |
| ⑧-a | 复用同一 `Arc`，引用计数 2 | 全程只有**一个** `llama-server` 进程 |
| ⑨ ⑩ | 返回三元组；上层用补全模板构造 `CompletionService` | `tabby serve` 监听 `--port` 指定的端口，补全与对话接口同时可用 |

**反例（把 `context_size` 改成不同值）**：补全写 `8192`、对话写 `4096`。其余字段全等。此时 ⑦ 判定为**假**，走 ⑧-b：先起 `chat`（`--ctx-size 4096`，占 `30888`），再起 `completion`（`--ctx-size 8192`，占 `30889`）。两个进程各按各的上下文窗口跑，显存占用约为单进程的 2 倍——这是「同名模型却起了两个 llama-server」最常见的原因。

### 2.3.10 易错点与边界

1. **⑦ 比的是字段值，不是模型名**：同名模型 + 任一字段不同 → 2 个进程。判断「为什么起了两个」先比配置字段，别先怀疑模型下载。
2. **② 的 panic 在起进程之前，⑨ 的失败在起进程之后**：前者的报错干净利落；后者会出现「对话进程已就绪、补全起不来」的半就绪态。
3. **补全模板的校验不在本函数里**：本函数只把 `PromptInfo` 传出去；真正拦截在上层 `CompletionService::new`。所以「补全缺模板」的 panic 堆栈里看不到 `create_completion_and_chat`。
4. **⑤ 是主线程阻塞点**：`start()` 是 `pub async fn`，但在本函数里被 `.await` 且**不并发**——它期间不会去起补全进程。所以补全进程的启动**严格晚于**对话进程就绪。
5. **④ 内部的 `start()` 由调用方触发**：`LlamaCppSupervisor::new` 本身只 `tokio::spawn` 一个看护任务、立即返回；真正等就绪是 ⑤ 那一句 `server.start().await`。看护任务与就绪等待是**两条独立路径**。
6. **`stdout` 被置空、`stderr` 被接管**：`stdout(Stdio::null())` 意味着 llama-server 的标准输出被丢弃，所有可读信息只走 stderr（且过滤掉 `GET /health` 行）。排查时看 stderr，别找 stdout 日志。
7. **`num_gpu_layers` 的 `0` 与缺省不等价**：缺省 = `9999`（全 GPU），显式 `0` 才是纯 CPU。配置里「删掉这行」和「写成 0」是两个结果。
8. **本地健康检查特意绕过代理**：`start()` 用 `no_proxy()` 客户端。若本机 `HTTP_PROXY` 指向上游，普通客户端会把 `/health` 发给代理导致永远失败——这是「就绪轮询卡住」的一类隐蔽根因。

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
