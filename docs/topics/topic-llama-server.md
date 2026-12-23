# 专题：`llama-server`（生成 / 编译 / 使用 / 代码调用）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核）；llama.cpp 子模块 `952a47f455fbd92e2659b98b9b6317a2dafeb532`（`gguf-v0.17.1-337-g952a47f45`）。相对 `0f096c276` 无源码改动（`build.rs` 在 macOS + `cuda` feature 下显式跳过 CUDA 后端：`crates/llama-cpp-server/build.rs` · `main` `+21`，warn 后回落 Metal），本文 §2.2 与 §3.1 已覆盖该分支；`crates/`、`ee/` 相对 `0f096c276` 零 diff（2026-12-23 复核）。 本次（2026-12-22）按最新 skill 复核并重排：**新增 §2.3**（`create_embedding` 向量进程的完整链路——开关门控、`EmbeddingServer`、`embedding=true` 的命令行差异、HTTP `/embeddings` 客户端、失败口径与全链路函数调用过程）；**原 §2.3 顺延为 §2.4**（`create_completion_and_chat` 函数级详解）；两节末尾各补一张「全链路函数调用过程」顺序表，把调用链细化到每个函数。两节均按「A 主流程图 / B 编号白话讲解 / C 单一锚点表」三段式组织。**本轮再补 §2.5**（`LlamaCppSupervisor::new` 详解）——原文档只把它当「一个锚点」引用，从未摊开讲过：八参逐个的去向、命令行如何逐项叠加、同步段与看护任务的边界、以及「退出闸门只护启动期」「正常退出反而变成紧循环」「spawn 失败的 panic 调用方收不到」三条反直觉行为；并据此订正了 §0.2 第 7 行与 §2.2.4 两处与源码矛盾的旧结论；**另新增 §4**（设计推演：若不用 HTTP 而用「管道」与 llama-server 交互——四种「管道」含义逐一实测判定、Unix socket 的优缺点与本机实测数字、最小改动的代码实现；Windows 无 UDS，仅 Unix 类平台可用）。2026-12-23 全库锚点复验通过，基准由旧值推进至 `adrian@d48ed8f35`，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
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
| 7 | 崩溃自愈：子进程挂了**自动重启**；退出判定是「启动后 **60 秒内**、且失败计数已到 **5**」→ 在**第 6 次失败**时整体退出；**超过 60 秒后永不退出**，只无限重启 | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+130` |
| 8 | 释放是**被动两级**：`Drop` → `handle.abort()` → `kill_on_drop` 杀子进程；随主进程退出 | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` + `LlamaCppSupervisor.new` `+40` |
| 9 | `LlamaCppSupervisor::new` **不同步启动任何进程**：它只起一个看护任务就返回；真正 `spawn` 发生在那个任务里，因此「spawn 失败」的 panic **不会传给调用方**，调用方的就绪轮询会永远转下去 | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+19` `+69`；详见 §2.5 |
| 10 | 「管道」替代 HTTP **不是** stdin/FIFO（llama-server 完全不读 stdin，实测），而是 **Unix socket**：`--host x.sock` 原生支持、进程零 TCP 端口；但 SIGTERM 后 socket 文件**残留**、同路径重起 `couldn't bind`，重启循环必须先 unlink；Windows 无 UDS 需回落 TCP（详见 §4） | `crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `main` `+1229~+1236`；2026-12-22 本机实测 |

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
- **d 等就绪**：轮询 `/health` 直到返回 2xx，每次请求 1 秒超时，**期间主线程是阻塞的**。所以启动阶段看起来「卡住」是正常的——它在等子进程把权重加载进显存。注意重试间隔分两种：**连接失败**（端口还没监听）才 `sleep(1s)`；**拿到 503**（端口已监听、模型正在加载）则**不 sleep、直接下一轮**，是紧循环（见 §2.5.4）。
- **e 起看护循环**：单独一个任务盯着子进程退出。异常退出会先解析 stderr 抓出可读原因，然后重启；但**只要还在启动后的前 60 秒内、且已经失败过 5 次，就认定不可恢复，直接让整个 Tabby 退出**——这是为了避免「启动期反复崩溃—反复重启」把机器拖死。**注意时间窗的边界**：`Instant` 从进 `new` 那一刻开始计，进程稳定跑过 60 秒后再崩，这个退出条件就永远不成立，只会无限重启（详见 §2.5.7）。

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

**d 等就绪**——轮询 `/health`：每次请求 1 秒超时，直到返回 2xx 才返回。**这段时间主线程阻塞**，所以「启动卡住十几秒」在加载大模型时是正常现象，不要误判成死锁。重试间隔有两种，差别很大：请求**根本没发出去/连不上**（端口未监听）→ 打一行 debug 并 `sleep(1s)`；请求**拿到了非 2xx 响应**（模型加载期的 `503`）→ **既不打日志也不 sleep，立刻下一轮**。也就是说加载权重的那几十秒里，它是**全速紧循环**（§2.5.4）。

**e 起看护循环**——一个独立任务盯着子进程退出：正常退出就结束；异常退出先解析 stderr 给出可读原因，然后重启。但**60 秒内累计失败 5 次就放弃**，直接让整个 Tabby 进程退出。为什么这么设计：反复崩溃重启会让显存碎片化、把机器拖死，不如快速失败把问题暴露给人。

#### 2.2.4 看护与自愈：什么时候会重启、什么时候会整体退出

**小结**：子进程的生死由看护循环统一管理，判定规则只有两条——「**启动后前 60 秒内**、失败计数是否已到 5」和「是不是正常退出」。**60 秒是一个一次性闸门，不是滚动窗口**——过闸之后不再有任何「失败太多就退出」的保护。本节是速览，逐条机理（计数在什么时机 +1、`exit(1)` 到底在第几次失败时触发）见 §2.5.7。

| 情形 | 看护循环的动作 | 用户可见现象 |
|---|---|---|
| 子进程正常退出（退出码 `0`） | 不重启，**直接再进下一轮循环**（不是「任务结束」） | 死循环空转：反复 spawn→立刻退出→反复记日志，见 §2.5.7 |
| 异常退出，启动后 < 60s 且计数 < 5 | 记录原因、计数 +1、隔 1 秒重启 | 日志出现重启记录，服务短暂不可用后恢复 |
| 异常退出，启动后 < 60s 且计数已 = 5 | 打印最后原因后 `exit(1)` | 进程消失、端口不再监听 |
| 异常退出，启动后 ≥ 60s | **不退出**，只无限重启（每次隔 1 秒） | 日志被重启记录刷屏，服务始终不可用 |
| 权重加载失败（如显存不足） | 属于异常退出，按上面三行走 | 日志给出 stderr 里抓到的可读原因（如显存不足） |

**为什么用「次数」而不是「立即退出」**：单次崩溃常是瞬时问题（端口竞争、临时内存压力），直接退出会让用户频繁手工重启；但无限重启又会掩盖真实故障，所以用「时间窗 + 次数」两个阈值同时兜住两端。**但这套设计有一个非对称的缺口**：时间窗只覆盖启动期，运行期崩溃没有上限——理由与后果见 §2.5.7 末尾。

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

## 2.3 `create_embedding` 详解：向量（embedding）进程的完整链路

**小结**（本节讲向量进程怎么被拉起、怎么把「一次向量化」落到 HTTP 请求，讲够为止）：

1. 它是补全/对话之外**第二条、也独立的一条 llama-server 启动路径**：由 `TABBY_EMBEDDING_ENABLED=yes` 开关门控，默认**关闭**，开启后经 `serve::main` → `embedding::create` → `load_embedding` → `create_embedding` 四级转发才真正进到 `create_embedding`。
2. 与 `create_completion_and_chat`（§2.4）不同，它**没有「同模型复用」的合并逻辑**——向量槽固定一个进程，名字固定 `embedding`，`embedding` 标志**恒为 `true`**（这是它与补全/对话进程在命令行上的唯一差异：多了 `--embedding --ubatch-size <n>`）。
3. 它**不做「下载」也不做「模板解析」**：模型路径由 `resolve_model_path` 解析（同补全/对话共用同一函数），但**不需要 chat_template**（向量化没有对话模板概念），进函数前权重必须已就位（`load_model` 里对 embedding 槽单独 `download_model_if_needed`）。
4. 它对上层暴露的是 `Embedding` trait（`embed(prompt) -> Vec<f32>`），封装在 `EmbeddingServer` 里；真正发 HTTP 请求的是 `http_api_bindings` 的 `LlamaCppEngine`，走 `/embeddings`（或旧版 `/embedding`）。
5. **开关关闭时整个函数直接返回 `None`**，不碰二进制、不占端口、不起进程——这是「MCP 语义搜索不可用」的唯一原因，也是最容易被误判的一处。

> **与 §2.2 的关系**：§2.2 的 ⑦⑧ 两步就是这条向量链在启动主流程上的投影。本节把这两步**函数级**摊开：开关在哪判定、四个配置字段怎么变成命令行、`embedding=true` 与 `false` 到底差在哪、HTTP 客户端如何解析响应、失败会是什么样。§2.4 处理补全/对话进程，本节处理向量进程，两节不共享任何代码路径。

### 2.3.1 函数签名与它在链路上的位置

| 项 | 内容 |
|---|---|
| 函数 | `create_embedding`（`crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0`，函数体 `+0`~`+21`） |
| 输入 | `config: &ModelConfig`（一个**引用**，不消费；`ModelConfig` 是 `Local`/`Http` 的枚举） |
| 输出 | `Option<Arc<dyn Embedding>>` —— 开关关或槽位无配置时为 `None` |
| 异步 | `async fn`；`await` 点 3 处（`resolve_model_path`、`EmbeddingServer::new`、Http 分支的 `http_api_bindings::create_embedding`） |
| 上游调用者（唯一） | `load_embedding`（`crates/tabby/src/services/model/mod.rs` · `load_embedding` `+0`） |
| 再上一层 | `embedding::create`（`crates/tabby/src/services/embedding.rs` · `create` `+0`）→ `serve::main`（`crates/tabby/src/serve.rs` · `main` `+16`，条件 `is_embedding_service_enabled()`） |
| 开关门控 | `is_embedding_service_enabled`（`crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0`）判 `TABBY_EMBEDDING_ENABLED=yes` |

**前置条件（进函数之前必须已经成立）**：

1. **开关已开**：`TABBY_EMBEDDING_ENABLED=yes`。否则 `serve::main` 根本不调 `embedding::create`，本函数也不会被调用。
2. **权重已在磁盘**：`serve::main` 在 `load_model` 里对 `config.model.embedding` 槽（若是 `Local`）单独跑过 `download_model_if_needed`（`crates/tabby/src/serve.rs` · `main` `+17`，`ModelKind::Embedding`）。函数本身**不负责下载**。

### 2.3.2 全链路函数调用过程（从 `serve::main` 到子进程就绪）

> 这条链与 §2.4 的补全/对话链**完全独立**，只在 `serve::main` 这一层分叉。表内步骤按实际执行顺序编号；`embedding` 槽为 `Http` 时在第 ⑥ 步走右侧分支，**不起任何子进程**。

| 步 | 调用者（文件 · 符号 +偏移） | 被调者（文件 · 符号 +偏移） | 这一步在代码里是什么 | 失败表现 |
|---|---|---|---|---|
| ① | `crates/tabby/src/serve.rs` · `main` `+16` | `crates/tabby/src/services/embedding.rs` · `create` `+0` | `embedding::create(&config.model.embedding).await`，外面包 `if is_embedding_service_enabled()` | 开关关 → 不调用 |
| ② | `crates/tabby/src/services/embedding.rs` · `create` `+1` | `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+0` | `model::load_embedding(config).await` | — |
| ③ | `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+1` | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0` | `llama_cpp_server::create_embedding(config).await` | — |
| ④ | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+1` | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` | 再次判 `TABBY_EMBEDDING_ENABLED=yes`（双保险） | `false` → 直接 `return None` |
| ⑤ | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+5` | — | `match config` 分 `ModelConfig::Local` / `Http` | — |
| ⑥-L | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+8` | `resolve_model_path` `+0` | 槽位 Local：`resolve_model_path(&llama.model_id).await` 得 GGUF 入口 | 入口查不到 → `panic: Model not found` |
| ⑥-L | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+10` | `EmbeddingServer.new` `+0` | `EmbeddingServer::new(...)` 起向量进程并等就绪 | 见 2.3.8 |
| ⑥-H | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+6` | `crates/http-api-bindings/src/embedding/mod.rs` · `create` `+0` | 槽位 Http：`http_api_bindings::create_embedding(http).await`，**不起子进程** | 外部 API 失败 → 由调用方处理 |
| ⑦ | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+21` | — | `Some(Arc::new(EmbeddingServer))` 或 `Some(Arc<dyn Embedding>)` 返回 | — |

**为什么这条链要穿过三层才到函数体？** 表面上看第 ②③ 步是两层「什么都不做的纯转发」（`embedding::create` 只调 `model::load_embedding`，`load_embedding` 只调 `llama_cpp_server::create_embedding`）。真正的设计意图是**分层边界**：`embedding::create` 是服务层对启动入口（`serve::main`）暴露的门面，只暴露 `&ModelConfig → Option<Arc<dyn Embedding>>` 这一个签名，使启动代码不必知道底层实现细节。中间的 `load_embedding` 是模型加载层的统一收口点——补全与对话侧有对应的 `load_completion_and_chat`，向量侧有 `load_embedding`，未来若需要在加载前做统一的槽位预处理（比如校验、日志、指标），只需改这一层，不需要触碰 `serve::main` 或 `llama_cpp_server`。这种「转发层看似冗余、实为扩展点」的结构在 Tabby 里成对出现，读到时不要急着删。

**开关为什么判两次？** 第 ① 步在 `serve::main` 判一次，第 ④ 步在 `create_embedding` 内部又判一次。这不是笔误：两处判定的**责任不同**。`serve::main` 那一次负责「要不要进入整条向量装配（含 `download_model_if_needed`）」；`create_embedding` 内部那一次负责「库函数自身在被其它调用方直接调用时仍然安全」——`create_embedding` 是 `pub` 的，理论上可被本 crate 外的代码调用，若它不自行检查开关，调用方就会绕过启动层拿到一个不该存在的进程。代价是多判一次环境变量（`std::env::var` 有极小开销），换来的是这条 API 无论被谁调用都语义一致。

### 2.3.3 `EmbeddingServer::new`：把配置变成一条 `embedding=true` 的 llama-server 命令

`EmbeddingServer`（`crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer` `+0`）是一个**非 `Arc` 值字段**持有的结构体——这与补全/对话侧的 `Arc<LlamaCppSupervisor>` 不同，向量进程没有「共享引用」概念，只有一个持有者。

`EmbeddingServer::new`（`crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer.new` `+0`，函数体 `+0`~`+30`）做的事，按顺序：

1. **构造 Supervisor**：`LlamaCppSupervisor::new("embedding", num_gpu_layers, true, model_path, parallelism, None, enable_fast_attention, context_size)`。参数里**只有第二个 `embedding` 标志是 `true`**，`name` 写死 `"embedding"`，`chat_template` 传 `None`。这是它和 §2.4 进程在 `new` 调用上的**唯一差别**（除了名字）。
2. **等就绪**：`server.start().await`——阻塞轮询 `/health` 直到 2xx（同 §2.4 ⑤，代码路径完全相同，只是名字不同）。
3. **封装**：用 `server.port()` 拼 `HttpModelConfig`（`api_endpoint`、`rate_limit` 6000/分、`kind="llama.cpp/embedding"`），再 `http_api_bindings::create_embedding(&config).await` 得 `Arc<dyn Embedding>`。
4. **返回 `Self { server, embedding }`**：`server` 字段标 `#[allow(unused)]`，意味着它只用来在 drop 时触发 `abort`（见 2.3.7）。

> **关键差异**：`EmbeddingServer::new` 内部**没有** `if completion == chat` 那类合并判断（§2.4 ⑦）——向量槽永远单进程。也不存在「补全缺模板」这层校验（向量化不需要模板）。

**为什么向量槽不需要「合并」？** 合并（§2.4 ⑦）要回答的问题是「补全与对话**两份配置**能不能共享一个进程」。向量侧**根本没有两份配置**——`create_embedding` 收到的是一个 `ModelConfig`，只对应一个槽。单槽就单进程，合并判断在这里没有输入、无从谈起。这与 §2.4 的对比是理解两者的关键：**合并判断不是「要不要复用进程」的技术细节，而是「配置有冗余」才有的问题**。向量链路天然无冗余（一个 embedding 槽 = 一个进程），所以整条链路从根上就没有这个分支。

**`EmbeddingServer::new` 的 5 个参数逐个看（为什么是这 5 个、缺了会怎样）**：

| 参数 | 来源 | 为什么需要 | 若缺失/错误的后果 |
|---|---|---|---|
| `num_gpu_layers` | `llama.num_gpu_layers` | 决定 `-ngl` 是否出现；`>0` 才上 GPU | 为 `0` 时整个参数缺失，进程纯 CPU 跑，速度骤降但不报错 |
| `model_path` | `resolve_model_path` 的结果 | `-m` 指向 GGUF 入口文件 | 传错路径 → llama-server 启动即崩 → 看护循环在启动后 60s 内第 6 次失败时 `exit(1)` → 整个 Tabby 退出 |
| `parallelism` | `llama.parallelism` | `-np` 并发槽位数，决定同时处理几个请求 | 过小 → 排队；过大 → 显存翻倍 |
| `enable_fast_attention` | `llama.enable_fast_attention.unwrap_or_default()` | `-fa` 快速注意力 | 默认 `false`，不开也正确只是慢 |
| `context_size` | `llama.context_size` | `--ctx-size` 上下文窗口 | 过小 → 长输入被截断；过大 → 显存翻倍 |

**注意 `enable_fast_attention` 与补全/对话侧的取值方式完全一致**（都是 `unwrap_or_default()`），这说明向量进程复用同一套 Supervisor 参数语义，只是 `name`/`embedding`/`chat_template` 三个槽位不同。

**为什么 `server` 字段标 `#[allow(unused)]` 还能起作用？** `EmbeddingServer` 的 `server` 字段在 `new` 之后**从不被读取**——封装完成后所有请求都走 `embedding`（HTTP 客户端）而非直接操作子进程。`#[allow(unused)]` 是「确实没用、但必须存在」的显式声明：`server` 的存在性唯一目的是**延长子进程生命周期**。一旦 `EmbeddingServer` 被 drop，`server` 随之 drop → `LlamaCppSupervisor` 的 `Drop` 触发 `handle.abort()` → `kill_on_drop` 连带杀子进程。所以这个字段是「活着的理由」不是「死代码」——删掉它，向量进程会在 `new` 返回后立刻被回收，`/embeddings` 瞬间失效。

### 2.3.4 A 段 · 函数内部主流程图

> 第一行写「谁发起了什么」：`load_embedding` 拿到 `&ModelConfig` 后交给本函数。其余一行一步，分支与结局全部画出。

```mermaid
flowchart TD
    IN["load_embedding 把 &ModelConfig 交给 create_embedding"] --> S1{"① 开关 is_embedding_service_enabled()?<br/>（TABBY_EMBEDDING_ENABLED=yes）"}
    S1 -->|"no（默认）"| OUTN["② return None<br/>不起进程、不占端口、MCP 语义搜索不挂"]
    S1 -->|"yes"| S3{"③ config 是 Local 还是 Http？"}
    S3 -->|"Http"| OUTE["④ http_api_bindings::create_embedding(http)<br/>调外部 API，零子进程"]
    S3 -->|"Local"| S4["⑤ resolve_model_path(&llama.model_id)<br/>模型 ID → GGUF 入口路径"]
    S4 -->|"入口查不到"| E4["panic：Model not found"]
    S4 -->|"解析成功"| S5["⑥ EmbeddingServer::new(...)<br/>Supervisor::new(name=embedding, embedding=true)"]
    S5 -->|"二进制找不到"| E5["panic：Failed to locate llama-server binary"]
    S5 -->|"端口区间全占"| E6["panic：Failed to find available port"]
    S5 -->|"spawn 失败"| E7["panic：Failed to start llama-server &lt;embedding&gt;"]
    S5 -->|"就绪轮询"| S6["⑦ server.start().await 阻塞等 /health 2xx<br/>（权重加载期间主线程卡在这里）"]
    S6 --> S7["⑧ 拼 HttpModelConfig：kind=llama.cpp/embedding<br/>rate_limit=6000/分 / api_endpoint=127.0.0.1:&lt;port&gt;"]
    S7 --> S8["⑨ http_api_bindings::create_embedding(config)<br/>得 Arc&lt;dyn Embedding&gt;"]
    S8 --> OUT["⑩ return Some(Arc::new(EmbeddingServer))<br/>上层只见 Embedding trait"]
    S5 -.-> SUB["[子进程] llama-server<br/>-m 模型 --embedding --ubatch-size 4096<br/>--cont-batching --port 端口 -np 并行 --ctx-size 上下文<br/>（-ngl 仅 GPU 层数 &gt; 0）"]
```

### 2.3.5 B 段 · 逐步白话讲解

**① 开关门控**：向量服务不是默认开的——环境变量 `TABBY_EMBEDDING_ENABLED` 必须精确等于 `yes` 才会走到这里。任何其它值（包括不设置）都算关。为什么这么做：语义检索/向量化是有代价的（要起一个独立 llama-server、占显存），默认关能让只做补全/对话的用户不背这个成本。

**② 开关关的直接后果**：直接返回 `None`，一个二进制都不起、一个端口都不占。上层 `serve::main` 拿到 `None` 后，`code` 与 `docsearch` 都是 `None`，`/mcp/*` 的 `semantic_search` 工具不挂——这就是「MCP 语义搜索不可用」的根因，不是索引坏了，是开关没开。

**③ 槽位分派**：`config.model.embedding` 是个 `ModelConfig` 枚举。`Http` 走外部 API（`http_api_bindings`，零子进程），`Local` 才走本函数后半段（起本地 llama-server）。所以「配了 `embedding.model` 指向本地 GGUF」不是充分条件，还得开关开。

**⑤ 解析模型入口**：和补全/对话共用同一个 `resolve_model_path`——本地目录找 `ggml/` 下 `model-00001-of-` 前缀分片，注册表 ID 走 `ModelRegistry` 查。查不到直接 panic，发生在起进程之前。

**⑥ 构造向量 Supervisor**：`name="embedding"`、`embedding=true` 是**与补全/对话进程唯一的命令行差别**——多了 `--embedding` 和 `--ubatch-size <n>` 两个参数（`n` 默认 4096，可用 `LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE` 覆盖）。其它参数（`-m`/`--cont-batching`/`--port`/`-np`/`--ctx-size`/`-ngl`/`-fa`）与补全/对话完全一致。

**⑦ 等就绪**：同 §2.4 ⑤，阻塞轮询 `/health`。向量进程通常最先被拉起（`serve::main` 里它在补全/对话装配之前执行），所以本机端口顺序是向量最先、对话其次、补全最后（仅双模型时）。

**⑧⑨ 封装**：用实际端口拼 `HttpModelConfig`，`kind` 写死 `llama.cpp/embedding`，然后交给 `http_api_bindings` 的 `create_embedding` 拿到真正的 HTTP 客户端引擎。`EmbeddingServer` 把「子进程 + HTTP 客户端」打包成一个 `Embedding` trait 对象。

**⑩ 返回**：上层从此只拿 `Arc<dyn Embedding>`，不知道背后是本地二进制还是外部 API。

### 2.3.6 C 段 · 步骤 ↔ 源码锚点

> 本节所有代码位置只在这张表出现。偏移 = 符号定义行 + 数字。

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 开关 | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` | `std::env::var("TABBY_EMBEDDING_ENABLED") == "yes"` |
| ① 开关 | `crates/tabby/src/serve.rs` · `main` `+15` | `if is_embedding_service_enabled()` 包住调用 |
| ① 调用 | `crates/tabby/src/serve.rs` · `main` `+16` | `embedding::create(&config.model.embedding).await` |
| ② 转发 | `crates/tabby/src/services/embedding.rs` · `create` `+1` | `model::load_embedding(config).await` |
| ③ 转发 | `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+1` | `llama_cpp_server::create_embedding(config).await` |
| ③ 函数体 | `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0` | 签名（`&ModelConfig` → `Option<Arc<dyn Embedding>>`） |
| ① 再判 | 同上 · `create_embedding` `+1` | `if !is_embedding_service_enabled() { return None; }` |
| ③ 分派 | 同上 · `create_embedding` `+5` | `match config` 分 `Local`/`Http` |
| ⑥-H | 同上 · `create_embedding` `+6` | `ModelConfig::Http(http) => http_api_bindings::create_embedding(http).await` |
| ⑤ 路径 | 同上 · `create_embedding` `+8` | `resolve_model_path(&llama.model_id).await` |
| ⑥ 构造 | 同上 · `create_embedding` `+10` | `EmbeddingServer::new(...)`（`num_gpu_layers`/`model_path`/`parallelism`/`enable_fast_attention`/`context_size` 五参） |
| ⑩ 返回 | 同上 · `create_embedding` `+21` | `Some(Arc::new(EmbeddingServer))` |
| ⑥ 构造 | `crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer.new` `+0` | 签名（5 参） |
| ⑥ 构造 | 同上 · `EmbeddingServer.new` `+7` | `LlamaCppSupervisor::new("embedding", ..., true, ..., None, ...)`——`embedding=true` |
| ⑦ 就绪 | 同上 · `EmbeddingServer.new` `+17` | `server.start().await` |
| ⑧ 封装 | 同上 · `EmbeddingServer.new` `+19` | `HttpModelConfigBuilder`：`api_endpoint`/`rate_limit`/`kind="llama.cpp/embedding"` |
| ⑨ 引擎 | 同上 · `EmbeddingServer.new` `+28` | `http_api_bindings::create_embedding(&config).await` |
| ⑨ 引擎 | 同上 · `EmbeddingServer` `+2` | 字段 `server: LlamaCppSupervisor`（非 Arc，`#[allow(unused)]`） |
| ⑩ trait | `crates/llama-cpp-server/src/lib.rs` · `impl Embedding` · `embed` `+1` | `self.embedding.embed(prompt).await` 委托 |
| ⑤ 路径 | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` | 本地目录 → `ggml/` 找入口；注册表 ID → `ModelRegistry` |
| ⑤ 入口 | 同上 · `resolve_model_path` `+16` | 注册表分支 `registry.get_model_entry_path(name).expect("Model not found")` |
| ④ spawn | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+0` | 签名（8 参） |
| ④ spawn | 同上 · `LlamaCppSupervisor.new` `+10` | `find_binary_name()` 找不到即 panic |
| ④ spawn | 同上 · `LlamaCppSupervisor.new` `+15` | `get_available_port()` |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+50` | `-m/--cont-batching/--port/-np/--ctx-size` 基础参数 |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+52` | `num_gpu_layers > 0` 才加 `-ngl` |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+54` | **`embedding` 为真才加 `--embedding --ubatch-size`**（本函数恒为真，故**会**出现） |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+57` | `LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE` 覆盖 ubatch，默认 `4096` |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+60` | `chat_template` 为 `Some` 才加 `--chat-template`（本函数传 `None`，故**不**出现） |
| ④ 命令 | 同上 · `LlamaCppSupervisor.new` `+63` | `enable_fast_attention` 为真才加 `-fa` |
| ④ spawn | 同上 · `LlamaCppSupervisor.new` `+69` | `command.spawn()` 失败即 panic |
| ⑦ 就绪 | 同上 · `LlamaCppSupervisor.start` `+2` | `no_proxy()` 客户端（不走本机代理） |
| ⑦ 就绪 | 同上 · `LlamaCppSupervisor.start` `+4` | `GET /health`，`.timeout(1s)` |
| ⑦ 就绪 | 同上 · `LlamaCppSupervisor.start` `+15` | `resp.status().is_success()` 才返回 |
| 看护 | 同上 · `LlamaCppSupervisor.new` `+85` | `process.wait()` 等待子进程退出 |
| 看护 | 同上 · `LlamaCppSupervisor.new` `+106` | `retry_count >= 5 && elapsed < 60s` → `exit(1)` |
| 释放 | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0` | `handle.abort()`；`kill_on_drop` 连带杀子进程 |

### 2.3.7 引用计数：向量进程只有一个持有者

`EmbeddingServer` 的 `server` 字段是**非 `Arc` 的 `LlamaCppSupervisor` 值**（`crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer` `+2`），不像 §2.4 那样把 `Arc` clone 分给两个接口。所以：

- 向量进程的引用计数**恒为 1**，不存在「最后一个持有者」的问题——`EmbeddingServer` drop 时直接 drop `server` → `Drop` 触发 `handle.abort()`。
- 与 §2.4 的差别：§2.4 的单模型共享分支会把一个 `Arc` 拆给补全与对话两个流（计数 2）；向量侧只有一个流（`Embedding`），计数 1。

### 2.3.8 失败口径（按发生顺序）

| 序 | 触发点 | 失败形态 | 关键差别 |
|---|---|---|---|
| 1 | ① 开关没开 | **不失败**，`return None` | 静默；上层 `code`/`docsearch` 为 `None`，MCP `semantic_search` 不挂 |
| 2 | ⑤ 模型入口查不到 | `panic: Model not found` | 发生在起进程之前 |
| 3 | ⑥ 二进制找不到 | `panic: Failed to locate llama-server binary` | 安装不完整或没带 `binary` feature |
| 4 | ⑥ 端口区间全占 | `panic: Failed to find available port` | `30888..40000` 全占 |
| 5 | ⑥ spawn 失败 | **不向调用方报错**：panic 发生在看护任务里，`new` 已经返回了 | 二进制存在但不可执行；`start()` 会无限等下去，直到看护循环 `exit(1)`（§2.5.7） |
| 6 | ⑦ 就绪轮询永不返回 2xx | **不 panic**，无限重试（连不上 `sleep(1s)`；收到 503 不 sleep） | 子进程反复崩 → 启动后 60s 内第 6 次失败时 `exit(1)` |

> **为什么「就绪轮询」是无限重试而不是有限重试？** 看护循环（`crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+85`~`+140`）负责的是「进程**起来了但反复崩溃**」的自愈；`start()` 负责的是「进程**还没起来**就持续等」。两者分工明确：`start()` 只在 `GET /health` 未返回 2xx 时**继续等**，不计数；真正计数的是子进程崩溃后的看护重启。所以「权重加载要十几秒」不会触发「5 次/60s 退出」——那是**崩溃自愈**的阈值，不是**启动等待**的阈值。只有子进程真正崩了（加载失败、显存不足等），看护循环才会在**启动后 60 秒内**累计 5 次崩溃、并在第 6 次崩溃时 `exit(1)` 带走整个 Tabby（判定细节见 §2.5.7）。这个区分是排查「启动卡住」与「启动后整体退出」两类现象的分水岭。

> **与 §2.4 失败口径最大的不同**：向量链**没有**「模板缺失」这类失败（2.3.1 第 4 点）——`EmbeddingServer::new` 不传 `chat_template`，`create_embedding` 也不校验 `prompt_template`。向量化不需要模板，所以「向量进程起不来」只可能是开关/入口/二进制/端口/spawn/健康六类原因之一。这六类里，**除第 1 类（开关没开，静默返回 `None`）外，其余五类都是 panic**，且全部发生在 `serve::main` 的向量装配阶段——所以「向量进程起不来」绝不会表现为「服务起来了但语义搜索报错」，而是**启动即失败**（第 2~5 类）或**启动挂住**（第 6 类）。

### 2.3.9 一次真实配置走一遍

设 `config.toml` 里 `[model] embedding = { model = "Nomic-Embed-Text" }`（默认值即 `Nomic-Embed-Text`），且 `TABBY_EMBEDDING_ENABLED=yes`：

| 步骤 | 发生了什么 | 可观察结果 |
|---|---|---|
| ① | `is_embedding_service_enabled()` 为真 | 进入向量装配 |
| ③ | `config.model.embedding` 是 `ModelConfig::Local` | 走本地进程分支 |
| ⑤ | `resolve_model_path` 落到 `<TABBY_ROOT>/model/Nomic-Embed-Text/ggml/model-00001-of-00001.gguf` | 无失败输出 |
| ⑥ ⑦ | 起 `embedding` 进程，命令行含 `-m ... --embedding --ubatch-size 4096 --cont-batching --port 30888 -np 1 --ctx-size 4096 -ngl 9999`；阻塞等 `/health` | 日志 `Waiting for llama-server <embedding> to start...` → `llama-server <embedding> started successfully` |
| ⑧ ⑨ | 拼 `kind=llama.cpp/embedding` 的 `HttpModelConfig`，交给 `http_api_bindings::create_embedding` | — |
| ⑩ | `serve::main` 得 `Some(Arc<dyn Embedding>)`，据此建 `code`/`docsearch`/`index_reader_provider` | MCP `semantic_search` 可调用 |

**反例（开关没开）**：`TABBY_EMBEDDING_ENABLED` 未设或非 `yes`。`serve::main` 里 `embedding` 直接是 `None`，`code`/`docsearch` 全为 `None`，`/mcp/*` 的 `semantic_search` 不挂——启动日志有 `warn "Embedding service is disabled..."`。

### 2.3.10 易错点与边界

1. **开关值必须精确 `yes`**：`TABBY_EMBEDDING_ENABLED=1`、`=true`、`=Yes` 都不算开（`filter(|x| x == "yes")`）。写错大小写或值会导致「配置了模型却不生效」。
2. **`embedding=true` 是命令行唯一差异**：补全/对话进程不带 `--embedding`。所以判断「这个 llama-server 是向量进程」看命令行有没有 `--embedding` 即可。
3. **向量进程不需要模板**：`chat_template=None` 且无模板校验——不要拿补全/对话的「缺模板 panic」经验来套向量。
4. **`EmbeddingServer.server` 非 Arc**：与补全/对话的 `Arc<LlamaCppSupervisor>` 不同，向量侧没有共享，drop 即 abort。别在文档里写「向量进程引用计数 2」。
5. **`ubatch-size` 与 `max_input_length` 的关系**：`EmbeddingConfig.max_input_length` 默认 5120 字符（`default_embedding_max_input_length`），`--ubatch-size` 默认 4096 token——这是两个不同维度的上限，别混为一谈；超长输入由 EE 层 `clip_prompt` 截断（`ee/tabby-webserver/src/service/embedding.rs` · `embed` `+1`）。
6. **健康检查同样绕过代理**：`start()` 用 `no_proxy()` 客户端，`HTTP_PROXY` 指向上游会让 `/health` 永远失败。

---

## 2.4 `create_completion_and_chat` 详解：一个函数把 llama-server 真正起起来

**小结**（本节只讲这一个函数，讲够为止）：

1. 它是整条启动链上**唯一真正 `spawn` 子进程的那一步**：上层两个函数（`load_completion_and_chat`、`create_completion_service_and_chat`）只做选路与包装，二进制定位、端口分配、命令行拼装、spawn、等就绪、看护重启，全部发生在它调用的 `LlamaCppSupervisor::new` 里。
2. 它的职责是「**用两份本地模型配置，换回三个可调用对象**」：一个补全流、一份补全的 prompt 模板信息、一个对话流。返回值类型是三元组，不是四元组。
3. 它固定**先起对话进程**，再按「两份配置是否逐字段全等」决定补全是否复用这个进程。所以「对话进程总是先占端口、补全进程总是后占端口」是由代码顺序写死的，不是配置决定的。
4. 进程数量只有三种结局：**1 个**（两槽配置全等，共享）、**2 个**（两槽配置不等，各起各的）、**0 个**（压根进不到这个函数——任一槽是 Http 时走 per-slot 分支）。
5. 它内部有三处**硬 panic**（对话缺模板）和两处**继承下来的硬约束**（补全缺模板、二进制找不到），全部发生在「axum 开始监听端口」之前。

> **与 §2.2 的关系**：§2.2 的 ⑪⑫⑬⑭ 四步就是本函数内部的 5 个动作在整条链上的投影。本节把这 5 个动作**函数级**摊开：每个字段从哪来、每个参数怎么变成 llama-server 的命令行、每条分支的可见结果是什么。§2.2 回答「启动会起几个进程」，本节回答「为什么是这几个、以及每一步失败会长什么样」。

### 2.4.1 函数签名与它在链路上的位置

| 项 | 内容 |
|---|---|
| 函数 | `create_completion_and_chat`（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0`，函数体 `+0`~`+45`） |
| 输入 | `completion_model: &LocalModelConfig`、`chat_model: &LocalModelConfig`（两个**引用**，不消费配置） |
| 输出 | `(Arc<dyn CompletionStream>, PromptInfo, Arc<dyn ChatCompletionStream>)` —— 三元组 |
| 异步 | `async fn`，`await` 点 4 处（两次解析模型路径、两次取模板信息、起进程、封装两次） |
| 上游调用者（唯一） | `load_completion_and_chat`（`crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+11`），**只在两槽都是 `Local` 时**调用它 |
| 再上一层 | `load_code_generation_and_chat`（`crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+10`）→ `create_completion_service_and_chat`（`crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+11`）→ `serve::main`（`crates/tabby/src/serve.rs` · `main` `+60`） |
| 谁不进这个函数 | `ModelConfig::Http` 槽：走 `http_api_bindings::create` / `create_chat`（`crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+18`、`+41`），**一个二进制都不起** |

**前置条件（进函数之前必须已经成立）**：两份 `LocalModelConfig` 的 `model_id` 所指权重**已经在磁盘上**（`download_model_if_needed` 跑完了），否则 `resolve_model_path` 会 `expect("Model not found")` panic。函数本身**不负责下载**。

### 2.4.2 全链路函数调用过程（从 `serve::main` 到子进程就绪）

> 这条链与 §2.3 的向量链**完全独立**，只在 `serve::main` 这一层分叉。表内步骤按实际执行顺序编号；补全/对话任一槽为 `Http` 时走 per-slot 分支（见第 ⑦ 步），**该槽一个二进制都不起**。

| 步 | 调用者（文件 · 符号 +偏移） | 被调者（文件 · 符号 +偏移） | 这一步在代码里是什么 | 失败表现 |
|---|---|---|---|---|
| ① | `crates/tabby/src/serve.rs` · `main` `+60` | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+0` | `create_completion_service_and_chat(&config.completion, code, logger, model.completion, model.chat).await` | — |
| ② | `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+12` | `crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+0` | `load_code_generation_and_chat(completion, chat).await` 取「补全生成流 + prompt 信息 + 对话流」 | — |
| ③ | `crates/tabby/src/services/model/mod.rs` · `load_code_generation_and_chat` `+9` | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0` | `load_completion_and_chat(completion, chat).await` | — |
| ④ | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+8` | — |   `match (completion, chat)` 选路：**两槽都 `Local`** 才走 ⑤ | 任一槽 `None`/`Http` → 走 per-slot 分支（第 ⑦ 步），不进本函数 |
| ⑤ | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+11` | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0` | `create_completion_and_chat(&completion, &chat).await` —— **唯一的 spawn 点** | 见 §2.4.9 |
| ⑥ | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+18` | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+0` | `Arc::new(LlamaCppSupervisor::new("chat", ...))` 构造看护器（内部拼命令 + `spawn`） | 二进制找不到 / 端口全占 / spawn 失败 → 三处 panic |
| ⑥ | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+28` | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.start` `+0` | `server.start().await` 阻塞等 `/health` 2xx | 永不 2xx → 看护循环 5 次/60s → `exit(1)` |
| ⑦ | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+18`、`+41` | `crates/http-api-bindings/src/completion/mod.rs` · `create` `+0` / `crates/http-api-bindings/src/chat/mod.rs` · `create` `+0` | **per-slot 分支**：单槽 `Local` 走 `create_completion`/`create_chat_completion`，单槽 `Http` 走 `http_api_bindings::create`/`create_chat`，**不起子进程** | 外部 API 失败 → 由调用方处理 |
| ⑧ | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+45` | — | 返回 `(Arc<dyn CompletionStream>, PromptInfo, Arc<dyn ChatCompletionStream>)` | — |

> **与 §2.3.2 的对照**：两条链在 `serve::main` 的 `create_completion_service_and_chat` 与 `embedding::create` 处**同时**开始各自装配。向量链 ⑤ 之后只起**一个**进程（名字固定 `embedding`）；补全/对话链 ⑥ 之后按「两配置是否全等」起 **1 个或 2 个**进程（名字 `chat` / `completion`）。向量链的 `serve::main` 入口是 `main` `+16`（`embedding::create`），补全/对话链入口是 `main` `+60`——**向量装配在源码里先出现**，所以本机端口顺序是向量最先、对话其次、补全最后（仅双模型时）。（`serve::main` 指 `crates/tabby/src/serve.rs` 的 `main`，`+16`/`+60` 是对它的行偏移。）

**为什么这条链比向量链多一层转发？** 向量链是「服务层 → 模型加载层 → crate」三层；补全/对话链是「服务层（`create_completion_service_and_chat`）→ 加载层（`load_code_generation_and_chat`）→ 加载层（`load_completion_and_chat`）→ crate」四层。多出来的一层是 `load_code_generation_and_chat`：它除了转发 `load_completion_and_chat` 的**三元组**，还要用补全流 `engine.clone()` 再包一层 `CodeGeneration::new(engine, completion_model)`，**把补全流升级成带停用词、带补全模型配置的代码生成对象**（`crates/tabby-inference/src/code.rs` · `CodeGeneration` `+0`）。这个对象是 `tabby serve` 对外提供代码补全的**实际载体**——`load_completion_and_chat` 只返回裸的 `CompletionStream`，而代码补全需要 `CodeGeneration`（能处理 `additional_stop_words`、能拿模型配置）。所以这层不是「冗余转发」，而是**「补全流 → 代码生成器」的语义升级层**。理解这一点就能明白为什么 `serve::main` 拿到的不是 `Arc<dyn CompletionStream>` 而是 `Arc<CodeGeneration>`。

**第 ④ 步的选路为什么放在 `load_completion_and_chat` 而不是上层？** 因为它拿到的是**两份 `Option<ModelConfig>`**（`completion_model`、`chat_model`），选路要同时看两个槽的类型：两槽都 `Local` → 走合并链（⑤）；否则 → 走 per-slot 分支（⑦）。若把这个判定上移到 `serve::main`，启动代码就得自己处理四种组合（Local/Local、Local/Http、Http/Local、Http/Http），把「选路」这个横切关注点散落到装配层。收口在 `load_completion_and_chat` 后，启动代码只看到一个函数、一种返回类型。

### 2.4.3 A 段 · 函数内部主流程图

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

### 2.4.4 B 段 · 逐步白话讲解

**① 先把对话模型的「模型 ID」翻译成磁盘上的权重入口文件**。模型 ID 有两种形态：一个已存在的本地目录（走 `<目录>/ggml/` 下找分片入口），或一个注册表 ID（走模型注册表查）。分片模型只认 `model-00001-of-` 开头那个文件作为入口——llama-server 需要的是一个明确文件路径，不是一个目录。查不到就直接崩，这是本函数第一处硬失败，而且发生在任何子进程启动之前。

**② 立刻校验对话模型必须带对话模板**。这是本函数唯一一处「当场就炸」的模板校验。为什么对话模型必须有模板？因为 llama-server 要用 `--chat-template` 把「一轮轮的用户/助手消息」拼成模型真正看得懂的输入序列；没有模板，本地对话就没有可工作的输入格式。注意这次校验**发生在起进程之前**，所以你绝不会出现「起了个进程又崩」的中间态。

**③ 再解析补全模型的路径与 prompt 信息，但这一侧的模板校验被故意推迟**。补全模型缺 `prompt_template` 时本函数**不 panic**——它把整份信息原样塞进返回值，真正的拦截在上层（`CompletionService::new` 里 `panic!("Prompt template is required for code completion")`）。这是一个有意的分层：模板的「存在性」对下游包装层才有意义，本函数只负责拿到信息。**但请注意代价**：即便最终两槽配置全等、只起一个进程，这一步对补全模型的入口解析**照样执行一次**（解析结果在共享路径下被丢弃、没人消费）——它是无副作用的读目录操作，但确实白跑一次。

**④ 真正起进程的地方**：用对话模型的配置构造一个看护器（Supervisor），名字固定叫 `chat`，`embedding` 标志传 `false`（这是它与向量进程的**唯一**命令行差别，见 2.3.6），把 chat 模板包成 `Some` 传进去。构造这个看护器本身就是「把配置变成一条命令」的过程——二进制定位、端口分配、参数拼装、`spawn`、看护任务注册全在这里面。所以图里 ④ 下挂的四个 panic 分支（二进制找不到 / 端口全占 / spawn 失败）都是这一小步内部的。

**⑤ 等它就绪**：看护器构造完只是「进程被拉起」，**还不代表能接请求**。这里阻塞轮询本地健康检查端点，每次请求 1 秒超时，直到返回 2xx 才返回。这段时间主线程是卡住的——加载大模型时「启动像卡住十几秒」完全正常，不是死锁。重试节奏分两种：连不上 → `sleep(1s)` 再来；拿到 503（模型加载中）→ **不 sleep、不打日志，立刻下一轮**（§2.5.4）。

**⑥ 把进程包装成上层认识的对话流**：封装时写死三样东西——接口类型标记 `openai/chat`、模型名固定 `local`、本地限流每分钟 6000 次。从此上层只拿 trait 对象，不知道背后是本地二进制还是远端 API，这正是同一份代码能跑本地模型也能连 OpenAI 兼容服务的根。

**⑦⑧ 第二次分流：补全要不要再起一个进程**。判定条件是**两份 `LocalModelConfig` 逐字段全等**（该结构体派生了 `PartialEq`，所以六个字段一个都不放过）。全等就复用刚才那个进程（引用计数 +1，最终仍是 1 个 `llama-server`）；只要任一字段值不同，就为补全另起一个进程，名字叫 `completion`、不挂对话模板。

**⑨⑩ 收尾**：把补全引擎同样封装成 `CompletionServer`，然后连同补全的 prompt 信息、对话流一起返回三元组。注意返回的补全 prompt 信息是**整个函数只有这一份对外输出**，上层拿它去构造补全服务。

### 2.4.5 C 段 · 步骤 ↔ 源码锚点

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

### 2.4.6 六个配置字段怎么变成 llama-server 命令行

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

**这张表背后的三条设计逻辑（为什么字段这么定、改错会怎样）**：

1. **`parallelism` 默认 `4`、`num_gpu_layers` 默认 `9999` 是「够用就好 + 全量上 GPU」的两端策略**：前者让本地开发开箱即用（4 路并发不激进），后者让模型默认吃满 GPU（`9999` 在 llama.cpp 里是「全层」的约定值，不是真的要 9999 层）。若把 `parallelism` 默认改成 1，单用户场景排队明显；改成 8，8 路并发同时驻留模型，显存翻倍且多数空闲。这两个默认值都是「保守但可用」的平衡点，不要为「性能更好」调高而牺牲内存。

2. **`num_gpu_layers` 的 `0` 与缺省不等价，是这张表最反直觉的一条**：缺省走 serde 的 `default_num_gpu_layers()` 得 `9999`；显式写 `0` 才真正去掉 `-ngl`。**为什么这样设计**：让「不写」默认全 GPU（桌面/单机主流场景），同时保留「显式 0 = 纯 CPU」这个逃生舱（GPU 不足、显存紧张、需要在无 GPU 机器跑）。若把缺省改成 0，所有没显式配置的用户会静默落到 CPU，速度掉一个数量级且无任何报错——这是最危险的隐性回退。

3. **`additional_stop_words` 不进化命令行，却参与进程数量判定，是设计上的「隐形成本」**：它本意是给推理侧用的（`StopConditionFactory` 决定什么时候停止生成），但因为 `PartialEq` 逐字段比较（⑦）把它也纳入了「两配置是否全等」的判据。结果就是：两份配置只差 `additional_stop_words`，会多起一个命令行参数完全一样的 `llama-server`，白白占一份显存。**这是「多起进程」里唯一一种可避免的情况**——只要两槽的 `additional_stop_words` 一致，就不会多起。

### 2.4.7 进程数量与返回值的完整矩阵

| 补全槽 | 对话槽 | 是否进本函数 | llama-server 进程数 | 名字 | 返回三元组 |
|---|---|---|---|---|---|
| Local | Local | **是** | **1**（两配置全等） | 仅 `chat` | 补全流与对话流**指向同一端口** |
| Local | Local | **是** | **2**（任一字段不同） | `chat` + `completion` | 两者各自端口 |
| Local | Http | 否 | 1（per-slot） | `chat` | 对话流走外部 API |
| Http | Local | 否 | 1（per-slot） | `completion` | 补全流走外部 API |
| Http | Http | 否 | **0** | — | 两者都走外部 API，一个二进制都不起 |
| 任一槽 `None` | — | 否 | 相应少 1 | — | 对应位置返回 `None` |

> 注意第一行的**同端口**结论：两配置全等时，补全流与对话流的 `api_endpoint` 是同一个 `http://127.0.0.1:<同一端口>`，只是 `kind` 标记不同（`llama.cpp/completion` vs `openai/chat`）。同一个 llama-server 因此同时对外提供补全与对话两类接口。

**为什么「一个进程能同时提供两类接口」？** llama-server 本身不区分「补全」与「对话」——它接受请求，按路径/载荷判断是 `POST /completion`（补全，续写）还是 `POST /chat/completions`（对话，多轮）。所以同端口上挂两个 `kind` 标记只是**客户端视角**的区分：`CompletionServer` 把请求发成补全格式，`ChatCompletionServer` 发成对话格式，两者最终落到**同一个 llama-server 进程**。这就是「模型配置全等 → 只需 1 个进程」的物理依据——不是 Tabby 刻意做进程复用，而是 llama-server 天然支持两类端点，Tabby 只需给它们不同的客户端封装。

### 2.4.8 引用计数：为什么「最后一个持有者」才停进程

`LlamaCppSupervisor` 实例被 `Arc` 包住，④构造时 `Arc::new(...)` 记 1 次；⑥ 封装对话流时 `server.clone()` 记 2 次；⑧-a 共享分支把**原 `Arc` 移动**进 `CompletionServer`（仍是 2 次，不是 3 次——`clone` 之后那次是 `move`）。两条路径的终态不同：

| 分支 | 对话 Supervisor 的 `Arc` 引用数 | 补全侧 | 关停时可见现象 |
|---|---|---|---|
| ⑧-a 共享 | 2（对话流 1 + 补全流 1） | 复用同一进程 | 只看到**一次**子进程退出 |
| ⑧-b 独立 | 1（函数末尾局部变量 `server` 落出作用域被 drop） | 另有自己独立的进程 | 看到**两次**子进程退出 |

**为什么这样设计**：单模型配置下补全侧只是多持了一份引用，`Drop` 触发 `handle.abort()`、`kill_on_drop` 杀子进程的路径只走一次；双模型配置下两个进程生命周期完全独立，互不影响。这条机制解释了 §2.2.5 的「最后一个持有者才真正停进程」，也解释了为什么**关停顺序无所谓**——无论先丢谁，最后一个丢的那一刻才真正停。

**为什么 ⑧-a 用 `move` 而不是 `clone`？** 因为共享分支下 `server` 的 `Arc` 计数**已经够 2 了**（对话流 `clone` 过 1 次）。此时若再 `clone` 一次给补全侧，计数会变 3，但补全与对话共享的其实是同一个进程——没有第三个持有者。用 `move` 把**原 `Arc`**（计数 2 里的一份）挪给 `CompletionServer`，既保证「补全侧也能 drop 时释放」，又不虚构出一个不存在的第 3 份引用。这与「共享进程的引用数 = 2，不因多一个接口而变成 3」的语义严格一致。反观独立分支 ⑧-b 不需要 `move`——它另起一个全新进程，`server` 原值在函数末尾落出作用域自然 drop（计数归 0），补全侧拿的是**自己的**进程。

### 2.4.9 失败口径（按发生顺序）

| 序 | 触发点 | 失败形态 | 关键差别 |
|---|---|---|---|
| 1 | ① 对话模型入口查不到 | `panic: Model not found` | 注册表里查得到该模型，但本地没下载/路径不存在 |
| 2 | ② 对话 `chat_template` 为 `None` | `panic: Chat model requires specifying prompt template` | **任何子进程启动之前**，无残留进程 |
| 3 | ②/③ `tabby.json` 损坏 | `panic: Invalid metadata file: <path>` | 只发生在 `model_id` 是本地目录的情形 |
| 4 | ③ 补全模型入口查不到 | `panic: Model not found` | 与 1 同源，对象换成补全模型 |
| 5 | ④ 二进制找不到 | `panic: Failed to locate llama-server binary, ...` | 安装不完整或没带 `binary` feature 的精简构建 |
| 6 | ④ 端口区间全占 | `panic: Failed to find available port` | `30888..40000` 每个端口都 bind 失败 |
| 7 | ④ spawn 失败 | `panic: Failed to start llama-server <chat> with command ...` | 二进制存在但不可执行 / 权限问题 |
| 8 | ⑤ 就绪轮询永不返回 2xx | **不 panic**，无限重试（连不上时 `sleep(1s)`，收到 503 时**不 sleep**） | 子进程反复崩 → 看护循环在启动后 60s 内第 6 次失败时 `exit(1)` 带走整个 Tabby |
| 9 | ⑧ 补全侧起第 2 个进程失败 | 同 5/6/7，但 `name` 打成 `completion` | 此时**对话进程已经起来了**，退出会留下已就绪的对话侧——这是与 1~7 最大的差别 |

> **序 8 与序 9 是两处最容易被误判的地方**：序 8 看起来像「启动卡死」，实际是健康检查永远过不了（常见于模型加载失败、显存不足，子进程在崩、看护循环在重启）；序 9 的失败发生在链的中段，日志里会有两个名字不同的 `llama-server` 条目，别当成同一个进程的问题。

**序 9 的「半就绪态」为什么是设计必然？** 因为代码顺序是「先起对话（④⑤），再判等（⑦），才可能起补全（⑧-b）」。对话进程**必须**先就绪，因为⑦的全等比较要用到对话模型的配置——但⑧-b 另起补全时，对话侧**已经是一个活的、可服务的进程**了。所以补全侧失败（二进制/端口/spawn）时，Tabby 已经有一个就绪的对话进程，却整体启动失败退出——这个「白起了一个进程」的中间态是顺序调用的固有代价。若想避免它，需要把两进程的构造并行化（先各自定位二进制、分配端口，再同时 spawn），但当前实现没有这样做——所以排查时若看到「`llama-server <chat> started successfully` 后又跟着 `panic: Failed to start llama-server <completion>`」，不要惊讶，这正是顺序设计的正常表现，而非「对话进程崩了」。

### 2.4.10 一次真实配置走一遍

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

### 2.4.11 易错点与边界

1. **⑦ 比的是字段值，不是模型名**：同名模型 + 任一字段不同 → 2 个进程。判断「为什么起了两个」先比配置字段，别先怀疑模型下载。
2. **② 的 panic 在起进程之前，⑨ 的失败在起进程之后**：前者的报错干净利落；后者会出现「对话进程已就绪、补全起不来」的半就绪态。
3. **补全模板的校验不在本函数里**：本函数只把 `PromptInfo` 传出去；真正拦截在上层 `CompletionService::new`。所以「补全缺模板」的 panic 堆栈里看不到 `create_completion_and_chat`。
4. **⑤ 是主线程阻塞点**：`start()` 是 `pub async fn`，但在本函数里被 `.await` 且**不并发**——它期间不会去起补全进程。所以补全进程的启动**严格晚于**对话进程就绪。
5. **④ 内部的 `start()` 由调用方触发**：`LlamaCppSupervisor::new` 本身只 `tokio::spawn` 一个看护任务、立即返回；真正等就绪是 ⑤ 那一句 `server.start().await`。看护任务与就绪等待是**两条独立路径**。
6. **`stdout` 被置空、`stderr` 被接管**：`stdout(Stdio::null())` 意味着 llama-server 的标准输出被丢弃，所有可读信息只走 stderr（且过滤掉 `GET /health` 行）。排查时看 stderr，别找 stdout 日志。
7. **`num_gpu_layers` 的 `0` 与缺省不等价**：缺省 = `9999`（全 GPU），显式 `0` 才是纯 CPU。配置里「删掉这行」和「写成 0」是两个结果。
8. **本地健康检查特意绕过代理**：`start()` 用 `no_proxy()` 客户端。若本机 `HTTP_PROXY` 指向上游，普通客户端会把 `/health` 发给代理导致永远失败——这是「就绪轮询卡住」的一类隐蔽根因。

---

## 2.5 `LlamaCppSupervisor::new` 详解：从「一个配置」到「一个在跑的子进程」

**小结**（本节只讲这一个构造函数，讲够为止）：

1. **它只在入口处同步做两件事**（定位二进制、选空闲端口），其余全部塞进一个 `tokio::spawn` 的看护任务里。所以 `new` **返回得快得离谱**，返回时子进程**大概率还没 spawn**，更不用说加载好模型。这是本函数最反直觉、也最容易误判的一条：`new` 返回 ≠ 进程已起 ≠ 服务可用。
2. **八个参数分三组**：**三个无条件进命令行**（`model_path`→`-m`、`parallelism`→`-np`、`context_size`→`--ctx-size`）、**四个带开关**（`num_gpu_layers`→`-ngl`（`0` 时消失）、`embedding`→`--embedding --ubatch-size`、`chat_template`→`--chat-template`、`enable_fast_attention`→`-fa`）、**一个是纯标签**（`name` 只进日志，不进命令行）。`name` 是 `&'static str`——不能拼字符串，只能在三个写死的字面量里选（`"chat"` / `"completion"` / `"embedding"`）。
3. **参数拼装是逐项叠加的**：命令行的最终内容 = **三个恒定参数 + 最多四个条件参数 + 最多一个环境变量参数（`-t`）**。带开关的项在条件不成立时**整段消失**（不是传空值、也不是传默认值）。其中 `-t` 的取值来自**环境变量**而非配置，是唯一一处「配置之外还能改命令行」的口子。
4. **`stdout` 被丢弃、`stderr` 被接管**：从这一行开始，llama-server 的一切可读信息只能从 stderr 拿；`GET /health` 的行被过滤掉——因为上游会为**每一个**请求往 stderr 打一行 `request: GET /health <ip> <code>`（`crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `log_server_request` `+8`，即第 3683 行 `SRV_INF("request: %s %s %s %d\n", ...)`），而模型加载期间调用方是**无节流**地探健康检查（§2.5.4），不过滤就会把 100 格的环形队列填满健康检查行、把真正的错误挤掉。
5. **看护循环是 `loop` 而不是 `while`**：它没有「退出」分支，只有「继续下一轮」——正常退出也继续，异常退出重启后继续。唯一能让它停下的是 `Drop`（`handle.abort()`）或 `std::process::exit(1)`。
6. **退出条件是「一次性闸门」，不是滚动窗口**：`retry_count >= 5 && initial_time.elapsed() < 60s`。计数与时间窗都在**进 `new` 那一刻**开始算，所以它保护的是**启动期**；进程稳定跑过 60 秒后再崩，就永远不会触发退出，只会无限重启。这是 §2.2.4 那张表的准确版本。
7. **失败有两种完全不同的可见形态**：`new` 内部的 panic（二进制找不到、端口全占）会**同步抛给调用方**、直接终止启动；而 `spawn` 失败、健康检查不过、反复崩溃的 panic/`exit(1)` 都发生在**另一个任务里**，调用方只看到「就绪轮询永远转」。

> **与 §2.2 / §2.3 / §2.4 的关系**：§2.2 的 ⑫ 五小步、§2.3 的 ⑥⑦、§2.4 的 ④⑤，指的都是本函数。前三节回答「什么时候调它、调完接着干什么」，本节回答「它内部到底做了什么、每个参数去哪儿了、哪一步会以什么方式失败」。**本节不重复进程数量矩阵与引用计数**（那是 §2.4.7 / §2.4.8 的事），只把「一次 `new` 调用」这一个动作摊到函数体级别。

### 2.5.1 函数签名与四个调用点

| 项 | 内容 |
|---|---|
| 函数 | `LlamaCppSupervisor::new`（`crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+0`，函数体 `+0`~`+146`） |
| 输入 | 8 个参数（按声明顺序）：`name: &'static str`、`num_gpu_layers: u16`、`embedding: bool`、`model_path: &str`、`parallelism: u8`、`chat_template: Option<String>`、`enable_fast_attention: bool`、`context_size: usize` |
| 输出 | `LlamaCppSupervisor { name, port, handle }`——**返回时子进程尚未启动**（看护任务里才 spawn） |
| 同步/异步 | **同步函数**（不是 `async fn`），但内部 `tokio::spawn`；调用方必须已在 tokio runtime 里 |
| 副作用（同步部分） | 读一次当前可执行文件目录（定位二进制）、bind 一次端口（探测）、`tokio::spawn` 一个任务 |
| 副作用（异步部分） | 循环内：拼命令行、`spawn` 子进程、读 stderr、等退出、`sleep(1s)`、必要时 `exit(1)` |
| 生命周期 | 返回的 `handle` 在 `Drop` 里被 `abort()`（§2.5.9）；`command.kill_on_drop(true)` 保证子进程随任务被回收 |

**四个调用点，全部在 `crates/llama-cpp-server/src/lib.rs`**（`grep LlamaCppSupervisor::new` 只命中这四处，别处没有）：

| # | 调用点（文件 · 符号 +偏移） | `name` | `embedding` | `chat_template` | 归属进程 |
|---|---|---|---|---|---|
| 1 | `crates/llama-cpp-server/src/lib.rs` · `EmbeddingServer.new` `+7` | `"embedding"` | `true` | `None` | 向量进程（§2.3） |
| 2 | `crates/llama-cpp-server/src/lib.rs` · `CompletionServer.new` `+7` | `"completion"` | `false` | `None` | 补全独立进程（§2.4 ⑧-b） |
| 3 | `crates/llama-cpp-server/src/lib.rs` · `ChatCompletionServer.new` `+7` | `"chat"` | `false` | `Some(..)` | 对话进程（§2.4 ④） |
| 4 | `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+17` | `"chat"` | `false` | `Some(..)` | 补全与对话**共用**的进程（§2.4.8） |

> 第 4 处与第 3 处**参数完全相同**，区别只在**谁持有返回的 `Arc`**：第 3 处把 `LlamaCppSupervisor` 包进 `ChatCompletionServer`，第 4 处自己 `Arc::new(..)` 再 `clone()` 分给补全与对话两侧，于是两侧共享同一个子进程与同一个引用计数。**所以「进程个数」看的是走哪条路径，而不是 `new` 被调了几次**——这是 §2.4.7 那张矩阵的由来。

**为什么 `name` 是 `&'static str` 而不是 `String`？** 因为它只被两处消费：日志里的 `<{}>` 占位、以及 `Self { name, .. }` 存进结构体。它**不影响命令行、不影响行为**，纯粹是「这条日志属于哪个进程」的标签。用 `&'static str` 换掉一次分配，代价是调用方不能拼名字——所以本仓只有 `"embedding"` / `"chat"` / `"completion"` 三个字面量，**改名字要改源码**。若哪天要支持「用户自定义进程名」，这个签名会第一个挡住你。

### 2.5.2 A 段 · 函数内部主流程图

> 第一行写「谁发起了什么」：某个 `*Server::new` 拿到一份模型配置后交给本函数。图里把「同步返回」与「异步任务内」两条时间线画在一起，因为**它们才是理解本函数的关键**——返回之后发生的事，调用方是看不见的。

```mermaid
flowchart TD
    IN["某个 Server::new 把 8 个参数交给 LlamaCppSupervisor::new"] --> S1{"① 定位二进制 find_binary_name()"}
    S1 -->|"同级目录有 llama-server* 前缀项"| S2["② 选空闲端口<br/>30888..40000 第一个能 bind 的"]
    S1 -->|"同级目录没有，但 PATH 里有"| S2
    S1 -->|"两处都没有"| EP1["panic：Failed to locate llama-server binary<br/>（同步抛给调用方，启动终止）"]
    S2 -->|"30888..40000 全占"| EP2["panic：Failed to find available port<br/>（同步抛给调用方，启动终止）"]
    S2 --> S3["③ 初始化计数与计时起点<br/>retry_count = 0 / initial_time = now"]
    S3 --> S4["④ tokio::spawn 看护任务 → 立即返回 Self"]
    S4 --> OUT1["【调用方此刻拿到 supervisor】<br/>子进程还没起、port 已定、handle 已存"]
    S4 -.->|"↓ 以下在另一个任务里，调用方看不到"| L1["⑤ loop 顶部：用 current_exe 的同级目录 + 二进制名拼绝对路径"]
    L1 --> L2["⑥ 逐项叠参数：-m / --cont-batching / --port / -np / --ctx-size<br/>+ kill_on_drop / stderr=piped / stdout=null"]
    L2 --> L3{"⑦ 环境变量 LLAMA_CPP_N_THREADS 存在？"}
    L3 -->|"是"| L3a["追加 -t &lt;n&gt;"]
    L3 -->|"否"| L4
    L3a --> L4{"⑧ num_gpu_layers &gt; 0？"}
    L4 -->|"是"| L4a["追加 -ngl &lt;n&gt;"]
    L4 -->|"否（显式 0）"| L5
    L4a --> L5{"⑨ embedding 为真？"}
    L5 -->|"是"| L5a["追加 --embedding --ubatch-size &lt;4096 或环境变量&gt;"]
    L5 -->|"否"| L6
    L5a --> L6{"⑩ chat_template 为 Some？"}
    L6 -->|"是"| L6a["追加 --chat-template &lt;模板&gt;"]
    L6 -->|"否"| L7
    L6a --> L7{"⑪ enable_fast_attention 为真？"}
    L7 -->|"是"| L7a["追加 -fa"]
    L7 -->|"否"| SPAWN
    L7a --> SPAWN["⑫ command.spawn()"]
    SPAWN -->|"失败（不可执行/权限）"| EP3["panic：Failed to start llama-server &lt;name&gt;<br/>（在任务里，调用方收不到）"]
    SPAWN -->|"成功"| L8["⑬ 接管 stderr → BufReader::lines()<br/>建 100 条容量的 VecDeque"]
    L8 --> L9["⑭ 取 wait 句柄 + 循环读 stderr<br/>过滤含 GET /health 的行，其余入队（超 100 挤掉最旧）"]
    L9 -->|"stderr EOF（进程已死）"| L10["⑮ 取退出码（拿不到按 -1）"]
    L10 --> L11{"⑯ 退出码 != 0？"}
    L11 -->|"否：正常退出"| L1
    L11 -->|"是：异常退出"| L12["⑰ warn 打印退出码 + 完整命令行<br/>首次失败才把缓存的 stderr 打出来<br/>命中已知错误模式则打印建议"]
    L12 --> L13{"⑱ retry_count &gt;= 5 且<br/>initial_time.elapsed() &lt; 60s？"}
    L13 -->|"是"| EP4["eprintln + std::process::exit(1)<br/>整个 Tabby 退出"]
    L13 -->|"否"| L14["⑲ retry_count += 1<br/>sleep(1s) → 回到 ⑤ 重新 spawn"]
    L14 --> L1
```

### 2.5.3 B 段 · 逐步白话讲解

**① 定位二进制**——先看自己所在目录里有没有名字以 `llama-server` 开头的文件（发布包把两者放在一起），有就取**第一个**；没有再去 `PATH` 里找 `llama-server`。两处都没有就直接炸，报文里写明了「请确认二进制与当前可执行文件在同一目录」。这是唯一一处「报错能说清是安装问题」的地方，所以它的报文值得记住。

**② 选空闲端口**——从 `30888` 往上找第一个能绑上的端口，上限 `40000`。注意它做的是**试绑**（bind 一下成功就立刻放手），不是真的占住；真正占住端口的是随后 spawn 的子进程。所以理论上存在「两次 `new` 之间被别人抢走端口」的窗口，实际很难撞上（区间够大、启动是串行的）。全部占满就炸——这个报错在容器里很常见，因为容器常把端口范围卡得很窄。

**③ 初始化计数与计时**——`retry_count` 从 0 起，`initial_time` 取**当前时刻**。这两样东西的生命周期是「整个 supervisor」，而不是「每一轮循环」——所以它们是**累计**的，不是每轮重置。这一点直接决定了第 ⑱ 步的语义，后文专门讲。

**④ 起看护任务并立刻返回**——`tokio::spawn` 把后面所有事都甩给另一个任务，`new` 立刻返回。**这是全函数最需要记住的一行**：调用方拿到的 `supervisor` 此刻只有「端口号 + 一个任务句柄」，子进程可能还没被 spawn，也可能已经 spawn 了但还在加载权重。所以「`new` 成功了」这件事**什么都不能保证**。真正确认可用，是调用方再调 `start()` 轮询健康检查（§2.5.4）。

**⑤ 拼二进制绝对路径**——注意这里**又读了一次** `current_exe`，并且是 `expect`：拿不到当前可执行路径就 panic。之所以重复读，是因为第 ① 步只拿到了「名字」，而 spawn 需要「绝对路径」。这一步在**每一轮循环里都执行**（不是只算一次）——所以如果二进制在运行期被删掉，重启时会在这一步炸。

**⑥ 叠基础参数**——按固定顺序拼：模型路径、连续批处理、端口、并行数、上下文长度。同时设三个进程属性：`kill_on_drop`（句柄被 drop 时连带杀子进程，这是「不残留孤儿」的机制基础）、stderr 接管道、stdout 丢弃。**stdout 丢弃是有意的**：llama-server 的进度信息也走 stderr，stdout 上基本没东西，留着只是多一条没人读的管道。

**⑦ 线程数来自环境变量**——`LLAMA_CPP_N_THREADS` 存在才追加 `-t`。这是本函数**唯一一处不经过 `LocalModelConfig` 的输入**：配置里根本没有线程数这一项，想调只能设环境变量。它的实际含义是「换个环境变量就能调线程数，但配置文件里改不了」，排查时容易漏。

**⑧ GPU 层数**——`num_gpu_layers > 0` 才追加 `-ngl`。传 `0` 就整段消失，进程纯 CPU 跑。**这里没有「默认值兜底」**：默认值 `9999` 是配置层（serde）给的，到了本函数眼里只有一个数字，`0` 就是「不要这个参数」。

**⑨ embedding 开关**——为真才追加 `--embedding` 与 `--ubatch-size`，后者取 `LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE`，缺省 `4096`。这两个参数**必须成对出现**：`--embedding` 让 llama-server 只走向量化路径，`--ubatch-size` 给它一个合适的物理批大小。只有向量进程会走到这里。

**⑩ 对话模板**——`Some` 才追加 `--chat-template`。所以补全进程与向量进程的命令行里**没有这个参数**；对话进程有。模板内容是上层从 `tabby.json` 或模型注册表读出来传进来的，本函数只负责原样塞进命令行。

**⑪ 快速注意力**——为真才追加 `-fa`。它是**无值开关**（llama.cpp 侧不接受参数），所以代码里是 `.arg("-fa")` 而不是「参数名 + 值」。

**⑫ spawn**——真正启动进程的地方。失败（二进制不可执行、权限不足）会 panic，报文带上了完整命令行。**但这个 panic 在任务里**，调用方看不到（见 §2.5.7 的「两种失败形态」）。

**⑬ ⑭ 接管 stderr**——把 stderr 转成按行迭代，并准备一个最多 100 条的环形队列。循环里逐行读，**跳过包含 `GET /health` 的行**。这一条不是可有可无的优化：上游的请求日志器（`crates/llama-cpp-server/llama.cpp/tools/server/server.cpp:3675` `log_server_request`）会给每个请求打一行 `request: GET /health 127.0.0.1 <code>`，而调用方在模型加载期间是**无节流**地探（§2.5.4），几百毫秒就能刷出上百行。不过滤的话，`cudaMalloc` 那行真正的错误会被这些健康检查行反复挤出队列。

**⑮ ⑯ 等退出并判断**——stderr 读到 EOF 说明进程没了，此时去取退出码。**取不到退出码时按 `-1` 处理**（被信号杀死的情况），也就是**一律当成异常**。

**⑰ 报错与建议**——异常退出时先打一条 warn（带退出码与完整命令行），**只有第一次失败才把缓存的 stderr 全打出来**（否则重启几十次会把日志刷爆）。同时逐行过一遍已知错误模式：`cudaMalloc` 失败给「换小模型 / 降 GPU 占用」的建议；x86 上 `Illegal instruction` 且 CPU 不支持 AVX2 给「去 llama.cpp releases 下兼容二进制」的建议。**命中第一条建议就 `break`**——后面的错误行不再分析。

**⑱ 退出判定**——两个条件**同时**成立才退出：累计失败次数已到 5，**且**从进 `new` 算起还没到 60 秒。注意 `retry_count` 是在这一步**之后**才 +1 的，所以「`>= 5` 成立」意味着**这是第 6 次失败**。时间窗是「一次性闸门」：一旦 `elapsed()` 超过 60 秒，这个条件就永远为假，之后无论再崩多少次都不会退出。

**⑲ 隔一秒重来**——计数 +1、睡 1 秒、回到 ⑤ 重新拼路径重新 spawn。**整个循环没有「正常退出」的分支**：退出码为 0 时连 `sleep` 都不做，直接回到 ⑤ 再 spawn 一次——见 §2.5.7 末尾。

### 2.5.4 与 `start()` 的分工：一个起，一个等

**小结**：`new` 只负责「把进程拉起来」（还未必拉得起来），`start` 只负责「等它能用」。两者之间没有回调、没有事件，纯靠调用方主动轮询。

| 维度 | `new` | `start` |
|---|---|---|
| 是否 `async` | 否（同步返回） | 是（`pub async fn`） |
| 是否阻塞 | 不阻塞（把活甩给任务） | **阻塞**调用方，直到健康检查通过 |
| 是否感知「进程起来了」 | 不感知（返回时可能还没 spawn） | 间接感知（能收到 2xx 就说明起来了） |
| 失败如何表现 | 二进制/端口问题 → 同步 panic；spawn 问题 → 任务内 panic | 永不返回错误，只无限重试 |
| 超时 | 无 | 单次请求 1 秒；**总时长无上限** |
| 重试节奏 | — | **连不上才 `sleep(1s)`；收到 503 不 sleep，紧循环**（见下） |
| 幂等性 | 每次调用都新起一个任务 | 可重复调用，通过就返回 |

**重试节奏是这里最容易写错的一条。** 看 `start()` 的循环结构：`let Ok(resp) = client.get(...).send().await else { debug!(..); sleep(1s); continue; };`——**`sleep` 只挂在「请求失败」这个 `else` 分支上**。拿到响应（哪怕是 `503`）会走到循环末尾，而循环末尾没有 `sleep`，于是**立刻发起下一次请求**。两个分支的行为完全不同：

| 情形 | 会不会 sleep | 会不会打日志 | 实际频率 |
|---|---|---|---|
| 端口还没监听（连接被拒） | **会**，`sleep(1s)` | 会，debug 级 `not ready yet` | 每秒 1 次 |
| 端口已监听、模型正在加载（`503`） | **不会** | **不会**（连 debug 都没有） | **无节流，能多快就多快** |

为什么这条值得单独写？因为**加载权重的几十秒恰好落在第二种情形**：llama-server 是先把 HTTP 端口开起来、再慢慢加载模型的（§2.5.4 下一段），所以这段时间 `start()` 拿到的全是 `503`，它就在**全速空转**——每一次循环都是一个完整的本地 HTTP 往返 + JSON 解析。对大模型（加载几十秒到几分钟）这意味着一轮轮的请求轰炸，同时也解释了为什么这段时间**日志里一个字都没有**（两条 debug 都不打）。

反过来也说明：**看到日志里连续出现 `not ready yet`，意味着端口还没起来，而不是模型在加载**。这是一个可以直接用来区分两种「启动慢」的判据。

**上游证据（为什么「503 = 正在加载」这个等式成立）**：vendored 子模块里的启动顺序是**先监听、后加载**——在 `crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `main` `+1236~+1257`（第 4939–4960 行）先 `bind_to_port`、再起线程 `listen_after_bind()`，然后同函数 · `main` `+1261`（第 4964 行）才开始 `load_model`；状态变量在同函数 · `main` `+40`（第 3743 行）初始化为 `SERVER_STATE_LOADING_MODEL`，直到同函数 · `main` `+1273`（第 4976 行）`state.store(SERVER_STATE_READY)` 才切换。也就是说**从「端口可连」到「ready」之间，整个模型加载期都处在 LOADING_MODEL**。这段时间里 pre-routing 中间件（同函数 · `main` `+139`，即第 3842 行后的 `middleware_server_state`）对除 `/models`、`/v1/models`、`/api/tags` 之外的一切路径——**包括 `/health` 自己**——都返回 `ERROR_TYPE_UNAVAILABLE`，而 `crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `format_error_response` `+0`（第 1127 行）把该类型映射成 **HTTP 503**。同函数 · `main` `+184`（第 3887 行 `handle_health` lambda）里的注释「error and loading states are handled by middleware」说的正是这件事：它自己只负责在 ready 后回 `{"status":"ok"}`。

> 这段上游行为**不是 Tabby 的契约**，而是「2xx 代表可用」这一判断的**唯一依据**。升级 llama.cpp 子模块时值得复核三点：`SERVER_STATE_LOADING_MODEL` 是否仍是初值、`/health` 是否仍被中间件拦、`ERROR_TYPE_UNAVAILABLE` 是否仍映射 503。

**为什么健康检查要绕过代理？** `start()` 用 `no_proxy()` 建客户端。若本机 `HTTP_PROXY` 指向上游，普通客户端会把 `http://127.0.0.1:<port>/health` 也发给代理，代理当然连不上，于是**永远等不到 2xx**。这类环境下现象是「启动卡死、没有任何错误日志」，因为连接失败分支只在 debug 级别打一行「not ready yet」（生产默认 `info`，看不到），而 503 分支**连 debug 都不打**。

**为什么健康检查返回 2xx 就代表「可用」？** 这依赖 llama-server 的行为：它在**模型加载完成之前**就把 HTTP 端口开起来监听，但对绝大多数请求返回 `503`（中间件按服务状态拦），只有加载完成、状态切到 ready 之后才正常应答。所以「2xx」等价于「模型已经在显存里了」。这一点在升级 llama.cpp 子模块时值得复核——它属于**上游行为**，不是 Tabby 的契约。

### 2.5.5 八参逐个看：从哪来、去哪了、缺了会怎样

**小结**：八个参数按用途分三组——四个决定命令行（`model_path`/`parallelism`/`context_size`/`num_gpu_layers`）、三个是条件开关（`embedding`/`chat_template`/`enable_fast_attention`）、一个是纯标签（`name`）。

| 参数 | 类型 | 来源（配置字段或调用点常量） | 落到命令行的形态 | 缺省 / 边界行为 |
|---|---|---|---|---|
| `name` | `&'static str` | 调用点写死（`"chat"` / `"completion"` / `"embedding"`） | **不进命令行**，只进日志 | 无缺省；改名字要改源码 |
| `num_gpu_layers` | `u16` | `LocalModelConfig.num_gpu_layers`（serde 默认 `9999`） | `-ngl <n>` | `0` → 整段消失，纯 CPU |
| `embedding` | `bool` | 调用点常量（向量 `true`，其余 `false`） | `--embedding --ubatch-size <n>` | `false` → 两段都消失 |
| `model_path` | `&str` | `resolve_model_path(model_id)` 的结果（已解析成 GGUF 入口） | `-m <path>` | 路径错 → 子进程起不来 → 看护循环重启 |
| `parallelism` | `u8` | `LocalModelConfig.parallelism`（默认 `4`） | `-np <n>` | 恒出现；过小排队、过大显存翻倍 |
| `chat_template` | `Option<String>` | 对话侧 `resolve_prompt_info().chat_template`；其余传 `None` | `--chat-template <模板>` | `None` → 整段消失（补全/向量进程没有它） |
| `enable_fast_attention` | `bool` | `enable_fast_attention.unwrap_or_default()`（即 `None`→`false`） | `-fa`（无值） | `false` → 整段消失 |
| `context_size` | `usize` | `LocalModelConfig.context_size`（默认 `4096`） | `--ctx-size <n>` | 恒出现；过小截断、过大显存翻倍 |

**两个由这张表直接推出的反直觉结论：**

1. **`num_gpu_layers = 0` 与「不写这个字段」是两回事**。不写 → serde 给 `9999` → `-ngl 9999` 出现；显式写 `0` → 本函数看到 `0` → 整段消失 → 纯 CPU。本函数**不做任何兜底**，「0 就是不要这个参数」这个语义完全由调用方传进来的值决定。
2. **`-t` 不在这张表里**，因为它**根本不来自参数**——只有 `LLAMA_CPP_N_THREADS` 环境变量能让它出现。所以「命令行里的线程数」在配置文件里找不到出处，这是排查时最容易走错的一条。

**`parallelism` 与 `context_size` 的关系值得单独说一句**：llama-server 把 `--ctx-size` 的**总**上下文按 `--parallel` 均分给每个槽位。所以「配了 `ctx-size 4096` + `parallelism 4`」实际每路只有 1024 token 的窗口。这是上游行为，不是 Tabby 的计算，但它解释了为什么「上下文看着够、实际却被截断」。

### 2.5.6 C 段 · 步骤 ↔ 源码锚点

> 本节所有代码位置只在这张表出现。偏移 = 符号定义行 + 数字（`new` 的定义行是 `fn new(` 那一行）。

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 定位二进制 | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+10` | `let Some(binary_name) = find_binary_name() else { panic!(...) }` |
| ① 目录扫描 | 同上 · `find_binary_name` `+9` | `read_dir(binary_dir)` + 过滤 `starts_with("llama-server")` + `.next()` |
| ① PATH 回退 | 同上 · `find_binary_name` `+6` | `which("llama-server").ok().map(...)` |
| ① 当前可执行 | 同上 · `find_binary_name` `+1` | `current_exe().expect(...)` + `parent()` |
| ② 选端口 | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+15` | `let port = get_available_port();` |
| ② 端口区间 | 同上 · `get_available_port` `+1` | `(30888..40000).find(|p| port_is_available(*p)).expect(...)` |
| ② 试绑 | 同上 · `port_is_available` `+1` | `TcpListener::bind(("127.0.0.1", port)).is_ok()` |
| ③ 计数归零 | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.new` `+16` | `let mut retry_count = 0;` |
| ③ 计时起点 | 同上 · `LlamaCppSupervisor.new` `+17` | `let initial_time = Instant::now();` |
| ④ 起任务 | 同上 · `LlamaCppSupervisor.new` `+19` | `tokio::spawn(async move { loop { ... } })` |
| ④ 返回 | 同上 · `LlamaCppSupervisor.new` `+145` | `Self { name, handle, port }` |
| ⑤ 拼路径 | 同上 · `LlamaCppSupervisor.new` `+21` | `current_exe().expect(..).parent().expect(..).join(&binary_name)` |
| ⑥ 基础参数 | 同上 · `LlamaCppSupervisor.new` `+30` | `-m` / `--cont-batching` / `--port` / `-np` / `--ctx-size` 五组 |
| ⑥ 进程属性 | 同上 · `LlamaCppSupervisor.new` `+40` | `.kill_on_drop(true).stderr(piped).stdout(null)` |
| ⑦ 线程数 | 同上 · `LlamaCppSupervisor.new` `+44` | `if let Ok(n) = var("LLAMA_CPP_N_THREADS") { command.arg("-t").arg(n) }` |
| ⑧ GPU 层 | 同上 · `LlamaCppSupervisor.new` `+48` | `if num_gpu_layers > 0 { .arg("-ngl").arg(...) }` |
| ⑨ 向量参数 | 同上 · `LlamaCppSupervisor.new` `+52` | `if embedding { .arg("--embedding").arg("--ubatch-size").arg(...) }` |
| ⑨ ubatch 缺省 | 同上 · `LlamaCppSupervisor.new` `+56` | `var("LLAMA_CPP_EMBEDDING_N_UBATCH_SIZE").unwrap_or("4096".into())` |
| ⑩ 对话模板 | 同上 · `LlamaCppSupervisor.new` `+59` | `if let Some(t) = chat_template.as_ref() { .arg("--chat-template").arg(t) }` |
| ⑪ 快速注意力 | 同上 · `LlamaCppSupervisor.new` `+63` | `if enable_fast_attention { command.arg("-fa") }` |
| ⑫ 命令行快照 | 同上 · `LlamaCppSupervisor.new` `+67` | `let command_args = format!("{:?}", command);` |
| ⑫ spawn | 同上 · `LlamaCppSupervisor.new` `+69` | `command.spawn().unwrap_or_else(\|e\| panic!("Failed to start llama-server <{}> with command {:?}: {}", ...))` |
| ⑬ stderr 接管 | 同上 · `LlamaCppSupervisor.new` `+76` | `BufReader::new(process.stderr.take().expect(...)).lines()` |
| ⑬ 环形队列 | 同上 · `LlamaCppSupervisor.new` `+83` | `VecDeque::with_capacity(100)` |
| ⑭ wait 句柄 | 同上 · `LlamaCppSupervisor.new` `+85` | `let wait_handle = process.wait();` |
| ⑭ 逐行读 | 同上 · `LlamaCppSupervisor.new` `+87` | `while let Ok(Some(line)) = stderr.next_line().await` |
| ⑭ 健康检查过滤 | 同上 · `LlamaCppSupervisor.new` `+88` | `if !line.contains("GET /health") { ... }` |
| ⑭ 挤出最旧 | 同上 · `LlamaCppSupervisor.new` `+89` | `if error_lines.len() >= 100 { error_lines.pop_front(); }` |
| ⑮ 退出码 | 同上 · `LlamaCppSupervisor.new` `+96` | `wait_handle.await.ok().and_then(\|s\| s.code()).unwrap_or(-1)` |
| ⑰ 异常分支 | 同上 · `LlamaCppSupervisor.new` `+98` | `if status_code != 0 {`（**退出码 0 时整段跳过**，见 §2.5.7） |
| ⑰ warn | 同上 · `LlamaCppSupervisor.new` `+99` | `warn!("llama-server <{}> exited with status code {}, args: `{}`", ...)` |
| ⑰ 首次打印 | 同上 · `LlamaCppSupervisor.new` `+105` | `if retry_count == 0 { eprintln!(HeaderFormat::BoldRed ...) }` |
| ⑰ 遍历缓存行 | 同上 · `LlamaCppSupervisor.new` `+112` | `for line in error_lines {`（按值消费队列；每轮循环开头会新建，所以不影响下一轮） |
| ⑰ 逐行打印 | 同上 · `LlamaCppSupervisor.new` `+115` | `if retry_count == 0 { eprintln!("{}", line) }` |
| ⑰ 建议 | 同上 · `LlamaCppSupervisor.new` `+117` | `if let Some(solution) = analyze_error_message(&line) { ... break; }` |
| ⑱ 退出判定 | 同上 · `LlamaCppSupervisor.new` `+130` | `if retry_count >= 5 && initial_time.elapsed().as_secs() < 60` |
| ⑱ fatal 报文 | 同上 · `LlamaCppSupervisor.new` `+131` | `eprintln!("llama-server <{}> encountered a fatal error. ...")` |
| ⑱ 退出 | 同上 · `LlamaCppSupervisor.new` `+135` | `std::process::exit(1);` |
| ⑲ 计数 +1 | 同上 · `LlamaCppSupervisor.new` `+138` | `retry_count += 1;` |
| ⑲ 退避 | 同上 · `LlamaCppSupervisor.new` `+140` | `sleep(Duration::from_secs(1)).await` |
| 建议：显存 | `crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+1` | `if error_message.contains("cudaMalloc") { ... }` |
| 建议：AVX2 | 同上 · `analyze_error_message` `+11` | `#[cfg(x86)]` + `contains("Illegal instruction")` + `!is_x86_feature_detected!("avx2")` |
| 结构体字段 | `crates/llama-cpp-server/src/supervisor.rs` · `struct LlamaCppSupervisor` `+0` | `name` / `port` / `handle: JoinHandle<()>` |
| 端口访问器 | 同上 · `LlamaCppSupervisor.port` `+1` | `self.port` |
| 释放 | `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+1` | `self.handle.abort();` |

### 2.5.7 两种失败形态：为什么有的报错能看到、有的只能「卡住」

**小结**：本函数是**一个同步入口 + 一个异步循环**的混合体。凡是发生在同步段（① ②）的失败，调用方能立刻看到并终止启动；凡是发生在循环里（⑤~⑲）的失败，**调用方一概收不到**，只能通过「就绪轮询永远不返回」间接感知。这是本节最实用的一条排查知识。

| 失败点 | 发生在 | 调用方看到什么 | 最终结局 |
|---|---|---|---|
| ① 二进制找不到 | 同步段 | 立刻 panic，堆栈落在 `new` | 启动终止，进程退出码 101（panic） |
| ② 端口全占 | 同步段 | 立刻 panic | 同上 |
| ⑤ `current_exe` 失败 | 循环内 | **看不到**，只有任务崩掉 | 该 supervisor 再也不会重启子进程；`start()` 永远转 |
| ⑫ spawn 失败 | 循环内 | **看不到**，只有任务 panic | 同上（任务已死，计数与重启全部停止） |
| 子进程加载权重失败 | 循环内 | **看不到** | 子进程退出码非 0 → 计数 +1 → 重启；60s 内第 6 次 → `exit(1)` |
| 子进程稳定运行后崩溃 | 循环内 | **看不到** | 计数 +1 → 重启（但**永不退出**，见下） |

**为什么 `spawn` 失败会让 `start()` 永远转？** 因为 panic 发生在 `tokio::spawn` 出去的那个任务里：任务 panic 后**整个任务结束**（`handle` 变成「已完成」），而 `start()` 的循环**完全不看这个句柄**——它只反复请求 `/health`。于是现象是「日志里有一行 panic，然后启动永远卡住」。**排查判据**：如果日志里看到 `Failed to start llama-server` 却没有任何后续、进程也没退出，就是这种情况——它不是「启动慢」，是看护任务已经死了。

**「60 秒闸门」到底保护了什么、漏掉了什么？**

- **保护了**：启动期反复崩溃。模型路径错、显存不足、模板不兼容这类问题会让子进程**每次启动都崩**，没有闸门就会无限重启、把日志和显存拖死。闸门让它在第 6 次失败时直接退出，把问题暴露给人。
- **漏掉了**：**运行期崩溃**。进程稳定跑过 60 秒之后再崩（比如请求把显存打爆、上游 OOM killer 杀进程），`elapsed()` 已经大于 60，退出条件恒假，于是它**只重启、永不退出**。此时服务会在「起来—崩—起来」之间无限循环，而 Tabby 主进程始终活着、端口始终在监听、健康检查在重启窗口内还会短暂通过。**这是最难排查的一类故障**：日志里满是 `Attempting to restart the llama-server...`，但没有任何一条说「这个进程已经起不来了」。
- **还有一个细节**：`retry_count` 只增不减，且**跨「正常运行期」累计**。也就是说，启动期崩过 3 次、之后稳定跑了 10 分钟、再崩 3 次——此时 `retry_count` 已经到 6，但 `elapsed()` 早就超过 60 秒，所以**依然不退出**。反过来说，如果启动期崩了 5 次（正好卡在闸门边缘）、第 6 次发生在 59 秒，它会在「其实已经快加载好了」的时候退出。这两处都说明：**「窗口 + 次数」的实际语义是「启动期失败计数」，不是「最近的失败频率」**。

**为什么正常退出（退出码 0）反而更糟？** 因为退出码为 0 时，`if status_code != 0` 整段被跳过——**不打印、不计数、不 sleep**，直接回到 `loop` 顶部重新 spawn。后果是：

- 没有任何日志说明「进程正常退出了」，排查时只能看到 stderr 里 llama-server 自己打的收尾信息；
- 计数不涨，闸门永远不触发；
- 没有 1 秒退避，于是变成一个**紧循环**：spawn → 立刻退出 → spawn → ……CPU 会被这一轮轮 fork/exec 吃掉。

实践中什么时候会出现「正常退出」？最典型是子进程收到 **SIGTERM/SIGINT 并优雅收尾后返回 0**。也就是说，**如果有人在 Tabby 运行时手工 `kill`（默认信号）了 llama-server 子进程，得到的就是这种紧循环**，而不是「重启一次」。这解释了为什么手工 kill 子进程做「自愈演练」时，观察到的现象和预期不一样——预期是「重启一次然后恢复」，实际可能是「疯狂重启直到你自己去停掉 Tabby」。

### 2.5.8 一次真实配置走一遍

设 `config.toml` 里对话模型用默认字段（`parallelism=4`、`num_gpu_layers=9999`、`enable_fast_attention=None`、`context_size=4096`），未设 `LLAMA_CPP_N_THREADS`，`PATH` 里有代理但 `/health` 走 `no_proxy`：

| 步骤 | 发生了什么 | 可观察结果 |
|---|---|---|
| ① | 在 `tabby` 同级目录找到 `llama-server` | 无输出（成功路径不打日志） |
| ② | 试绑 `30888` 成功 | `port = 30888` |
| ③④ | 计数归零、计时开始、起任务、**`new` 返回** | **此刻日志里什么都还没有** |
| ⑤⑥ | 任务里拼出绝对路径与五个基础参数 | — |
| ⑦ | 未设环境变量 → 无 `-t` | 命令行里看不到线程数 |
| ⑧ | `9999 > 0` → `-ngl 9999` | — |
| ⑨ | `embedding = false` → 无 `--embedding` | — |
| ⑩ | `chat_template = Some(...)` → `--chat-template <模板>` | — |
| ⑪ | `enable_fast_attention = false` → 无 `-fa` | — |
| ⑫ | spawn 成功 | 子进程开始加载权重（stderr 有进度） |
| 调用方 | 紧接着调 `start()`，**全速**探 `/health`（拿到 503 不 sleep） | 只有「连不上」分支才打 debug `not ready yet`；503 分支完全静默 |
| 加载完成 | llama-server 状态切 ready，`/health` 返回 2xx | `llama-server <chat> started successfully` |

最终命令行（macOS、无环境变量）：

```text
<tabby 同级目录>/llama-server -m <TABBY_ROOT>/model/<模型>/ggml/model-00001-of-00001.gguf \
  --cont-batching --port 30888 -np 4 --ctx-size 4096 -ngl 9999 --chat-template <模板>
```

**反例（把 `num_gpu_layers` 显式写成 `0`）**：命令行里的 `-ngl 9999` **整段消失**，其余不变。进程纯 CPU 跑，能正常启动、不报错，只是慢一个数量级——这是最容易「以为配了但没生效」的一处。

**反例（手工 `kill <pid>` 掉子进程）**：子进程优雅收尾、退出码 0 → 看护循环不计数、不打印、不 sleep，**立刻再 spawn 一个**。若这个新进程能正常起来，看起来像「重启了一次」；若它起不来（比如端口被上一个进程的 TIME_WAIT 占着，或模型文件被删），就会进入 2.5.7 末尾说的紧循环。

### 2.5.9 易错点与边界

1. **`new` 返回 ≠ 进程已起**：同步段只做定位二进制与选端口。任何「`new` 之后就能发请求」的假设都是错的，必须再 `start()`。
2. **`name` 不进命令行**：它只影响日志里的 `<chat>` / `<completion>` / `<embedding>`。看到日志里两个不同名字，说明确实起了两个进程，不是同一个进程的两条日志。
3. **`-t` 只认环境变量**：`LocalModelConfig` 里没有线程数字段。想调线程数只能 `LLAMA_CPP_N_THREADS=<n>`，且它对**所有** llama-server 进程同时生效（向量、对话、补全都会读到同一个值）。
4. **`-fa` 是无值开关**：写成 `-fa true` 会被 llama.cpp 当成非法参数。代码里已经是 `.arg("-fa")`，不要「顺手补个值」。
5. **`--ubatch-size` 与 `--embedding` 绑定**：只有向量进程有这对参数。看命令行里有没有 `--embedding` 就能判断这是哪个进程。
6. **`stdout` 被丢弃**：`Stdio::null()` 意味着 llama-server 的标准输出没有任何去处。所有可读信息只走 stderr，且 `GET /health` 行被过滤——排查时别去 stdout 找。
7. **stderr 只留 100 行、且只在首次失败时打印**：这是「日志刷屏」与「看得见原因」之间的取舍。第二次及以后的失败只打 warn，不打内容——所以**真正有用的错误详情往往只出现一次**，日志被轮转掉就没了。
8. **端口是「试绑后放手」**：`get_available_port` 只验证「此刻能绑」，不占住。多进程同时启动时理论上可能抢到同一个端口，实际靠「区间够大 + 启动串行」规避，代码里没有额外保护。
9. **`Drop` 只 abort 任务，不显式 kill 进程**：杀子进程靠的是 `kill_on_drop(true)`（句柄 drop 时触发）。所以**主进程被 `SIGKILL` 时这个机制不生效**，子进程可能残留——这一条属于未实测缺口（§3.2）。
10. **60 秒闸门只护启动期**：稳定运行后的崩溃永远不会触发退出（§2.5.7）。想判断「是不是在无限重启」，看日志里 `Attempting to restart` 的**时间分布**——集中在启动后 1 分钟内 = 会退出；散布在几小时里 = 不会退出、会一直转。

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
- [ ] **崩溃自愈边界**：未人为 kill 子进程验证重启与「60 秒闸门」。§2.5.7 据此给出的三条判断（启动期第 6 次失败才退出、超过 60 秒后永不退出、退出码 0 会变成不计数不 sleep 的紧循环）全部是读码推断——**未实测**。尤其第三条反直觉，实测时要注意：手工 `kill <pid>` 发的是 SIGTERM，子进程优雅收尾后返回 0，预期现象是「立刻再起一个」而不是「退避 1 秒后再起」。
- [ ] **各 GPU 后端（cuda/rocm/vulkan）实际编译**：本机 Apple Silicon 只能验 Metal 路径。
- [ ] **`GGML_NATIVE=OFF` 跨机分发**：未在异构机器上验证产物可移植性。
- [ ] **`LlamaCppSupervisor::new` §2.5 的进程级行为**：本节结论全部来自读码 + 上游 README/源码，未真起进程观测。具体未验的四项：①「`new` 返回时子进程可能还没 spawn」——需要在 `new` 返回瞬间查进程表才能坐实；②「`GET /health` 行被过滤后队列不会被打满」——未在长跑实例上数过实际 stderr 行数；③「主进程被 `SIGKILL` 时 `kill_on_drop` 不生效、子进程残留」——`kill_on_drop` 是 `Drop` 触发的，而 `SIGKILL` 不给 `Drop` 机会，这一条在原理上成立但未实测；④「端口 30888~40000 试绑即放手、多进程并发时理论上可撞」——未构造并发场景；⑤「`start()` 在模型加载期拿到 503 后不 sleep、全速紧循环」——这是**读码**得出的（`sleep` 只在请求失败的 `else` 分支），未在加载大模型时抓过包或数过 QPS 坐实，实际会被本地 HTTP 往返耗时自然节流到某个速率，但代码层面**没有任何退避**。
- [ ] **向量（embedding）链路 §2.3**：`create_embedding` 全链路（开关门控、`EmbeddingServer::new`、`--embedding --ubatch-size` 命令行差异、HTTP `/embeddings` 客户端解析、失败口径 6 条）均为读码推断，未做进程级实测——未真启一个向量进程观测端口占用、未实测开关关闭时 `semantic_search` 的挂载行为。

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
| `struct LlamaCppSupervisor`（`name`/`port`/`handle` 三字段） | `crates/llama-cpp-server/src/supervisor.rs` · `struct LlamaCppSupervisor` `+0` |
| `port`（访问器） | `crates/llama-cpp-server/src/supervisor.rs` · `LlamaCppSupervisor.port` `+0` |
| `analyze_error_message`（cudaMalloc / Illegal instruction 两条建议） | `crates/llama-cpp-server/src/supervisor.rs` · `analyze_error_message` `+0` |
| `port_is_available`（试绑即放手） | `crates/llama-cpp-server/src/supervisor.rs` · `port_is_available` `+0` |
| `main`（两处起进程：向量槽 `+15`、补全/对话槽 `+60`） | `crates/tabby/src/serve.rs` · `main` `+0` |
| `load_completion_and_chat` | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0` |
| `release-llama-server-binary` / `package-from-upstream` | `.github/workflows/release.yml` · `release-llama-server-binary` `+0` / `package-from-upstream` `+0` |

### 3.4 关联文档

- `docs/topics/topic-serve-startup.md` —— `tabby serve` 启动全流程（llama-server 调用是其中第 ⑩ 步的展开）。
- `docs/topics/topic-model-download.md` —— 模型权重下载（llama-server 加载的 GGUF 从哪来）。
- `docs/readme.md` —— 本机安装/运维/端口实测。

---

## 4. 设计推演：如果不用 HTTP、改用「管道」与 llama-server 交互

> **定位**：本节是「如果……会怎样」的设计推演，**不是代码现状**（§1–§2 才是现状）。所有结论都来自 2026-12-22 在本机（Apple M1 Max）用当前仓库编译产物 `target/debug/llama-server`（与本文代码基准同一版 `952a47f45`）+ `nomic-embed-text`（768 维）跑出来的**实测**，无推测成分。

### 4.1 先把「管道」的四种含义分清楚（逐一验证）

「不用 HTTP、走管道」在工程上至少有四种解读，可行性完全不同：

| 方案 | 含义 | 结论 | 证据 |
|---|---|---|---|
| ① stdin/stdout 裸管道 | 把请求 JSON 直接喂给进程的 stdin | ❌ **不支持** | 实测把 `{"input":"ping"}` 经管道写入 llama-server 的 stdin：进程从头到尾不读 stdin，服务端只认 socket 上的 HTTP，管道里的 JSON 一次都没被识别 |
| ② 命名 FIFO + 自定义协议 | 剥掉 httplib，让 llama-server 在管道上说一套自定义帧协议 | ❌ 需 fork 上游 | `tools/server/` 的输入通道只有 HTTP socket 与命令行参数两类；管道要自己写服务端循环、帧协议、并发队列，等于重写 server 外壳 |
| ③ **Unix Domain Socket（AF_UNIX）+ HTTP 协议** | `--host <路径>.sock` | ✅ **原生支持** | `crates/llama-cpp-server/llama.cpp/common/arg.cpp` · `common_params_parser_init` `+1509`（`--host` 的参数定义，第 2736 行）；AF_UNIX 分支在 `crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `main` `+1229~+1236`（`is_sock` 分支 `set_address_family(AF_UNIX)` + `bind_to_port(hostname, 8080)`，后者参数被忽略） |
| ④ 进程内链接（彻底没有 IPC） | 把 llama.cpp 编成库链进 tabby 主进程 | ⚠️ 超出本篇 | 全仓库没有任何库形态的 llama 依赖（`crates/` 与 `Cargo.toml` 查过，只有子进程 + HTTP 这一条路）；而且这条路会丢掉 §1.1 用子进程的三条理由（隔离 / 复用上游 / 解耦 GPU 后端），属于另一次架构决策 |

所以现实可行的「管道化」= **方案 ③**：线上传输协议**仍然是 HTTP/1.1**，只是底下的「插座」从 AF_INET（127.0.0.1 环回）换成 AF_UNIX（磁盘上的 socket 文件）。URL、JSON、状态码、错误报文全部不变。

### 4.2 换成 Unix socket 得到什么（实测对照 TCP 环回）

**1. 零网络暴露。** `--host xxx.sock` 模式下进程**不开任何 TCP 端口**：实测对 8080 和 39877 发起请求都是 `Connection refused`（端口根本没监听）。一并消失的还有：端口冲突、`get_available_port()` 的 30888..40000 扫描（`supervisor.rs` · `get_available_port` `+0`，check-then-bind 竞态也随之消失）、本机代理/防火墙规则对 127.0.0.1 的干扰。

**2. 略快。** 同机、同进程、同一模型的实测：

| 负载 | TCP 环回 | Unix socket | 差值 |
|---|---|---|---|
| 300 × GET /health | 3338.2 ms（均 11.13 ms/req） | 3128.5 ms（均 10.43 ms/req） | 约快 6% |
| 100 × POST /v1/embeddings | 1776.4 ms（均 17.76 ms/req） | 1572.8 ms（均 15.73 ms/req） | 约快 11% |
| 100 个请求复用 1 条连接（keep-alive） | — | 72.4 ms（均 **0.72 ms/req**） | 单请求传输开销几乎归零，剩余耗时都是推理本身 |

第三行说明另一件事：llama-server **本来就支持 keep-alive**（httplib 默认 `CPPHTTPLIB_KEEPALIVE_MAX_COUNT 100` / `KEEPALIVE_TIMEOUT 5s`，`crates/llama-cpp-server/llama.cpp/vendor/cpp-httplib/httplib.h` · `Const:CPPHTTPLIB_KEEPALIVE_MAX_COUNT` 第 26 行、`Const:CPPHTTPLIB_KEEPALIVE_TIMEOUT_SECOND` 第 18 行、`Const:CPPHTTPLIB_KEEPALIVE_TIMEOUT_CHECK_INTERVAL_USECOND` 第 22 行 = 10000 微秒），一条连接连吃 100 个请求全部成功。所以「每请求新连接」的固定成本（TCP 握手 + 进程/任务队列）是可以被复用消掉的——这一点与选不选 UDS 是两回事，但复用后 UDS 的每请求成本更低。

**3. 上层逻辑几乎不用动。** 协议没变，所以 `crates/http-api-bindings/src/embedding/llama.rs` · `embed` `+27`（第 88 行 `ExponentialBackoff::from_millis(100).map(jitter).take(3)`，判定在 `+49~+50`：对 "Connection reset by peer" / "Broken pipe" 做 3 次指数退避——服务挂掉时 UDS 上同样报这类错）、`crates/tabby/src/services/completion/rate_limit.rs` 的 6000/min 漏桶、supervisor 的 stderr 环形缓冲与 `GET /health` 行过滤（§2.5.5）全部照旧。实测 socket 模式下请求日志（`log_server_r: request: POST /v1/embeddings 200`）依然从 stderr 出来。

### 4.3 代价与新问题（全部实测踩过）

| # | 问题 | 实测表现 | 对策 |
|---|---|---|---|
| 1 | **socket 文件残留，重启被卡死**（最要命） | SIGTERM 后 `.sock` 文件仍在磁盘——`crates/llama-cpp-server/llama.cpp/tools/server/server.cpp` · `main` `+1221` 的 `clean_up()` 只调 `svr->stop()`，不 unlink。看护循环用**同一路径**重起时直接 `main: couldn't bind HTTP server socket` 退出（该日志在同文件 · `main` `+1251`），自愈循环变成交替崩溃 | supervisor 每次 `spawn` 前 `std::fs::remove_file(&sock_path)`（一行）；或每轮换新路径 |
| 2 | **路径长度硬上限** | macOS `sockaddr_un.sun_path` 104 字节（`crates/llama-cpp-server/llama.cpp/vendor/cpp-httplib/httplib.h` 第 3555 行按 `sizeof(sockaddr_un::sun_path)` 直接返回 `INVALID_SOCKET`）；实测整路径 ≥128 字符全部 `BIND_FAILED`，约 40 字符的路径正常 | 用 `/tmp/tabby/llama.sock` 这类短路径，别把 socket 放进深目录 |
| 3 | **客户端库要支持 UDS** | Tabby 现锁的 reqwest 0.12.4 **没有** `.unix_socket()`；该 API 在 0.12.24 已存在且**无 feature 门控**，workspace 声明本就是 `"0.12"`，`cargo update -p reqwest` 即可拿到 | 见 §4.4 两个客户端写法（升级库 / 手写 framing 零新依赖） |
| 4 | **Windows 没有 AF_UNIX** | Tabby 是桌面产品，Windows 用户占大头 | 保留 TCP 路径；UDS 只能作为 Unix 类平台的可选传输，不能无条件替换 |

两个「不构成问题」的实测结论也记下来，防止误判：

- **安全面不变**：socket 文件权限实测 `srwxr-xr-x`，「本机任意用户可连」与 127.0.0.1 环回 TCP 完全同级，换 UDS 不会更安全也不会更危险。
- **100KB 长输入报 500 与传输方式无关**：TCP 与 UDS 两侧同样 500，那是 `--ctx-size` 溢出（模型侧），不是管道装不下。

### 4.4 简单实现：改动点一共三处

**① 启动参数**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+34~+35`，即第 59–60 行的 `.arg("--port").arg(port.to_string())` 两行换掉；重起前先 unlink）：

```rust
let sock_path = std::path::PathBuf::from("/tmp/tabby/llama-emb.sock");
std::fs::create_dir_all(sock_path.parent().unwrap()).expect("mkdir");

// 看护循环内，每次 spawn 之前：
std::fs::remove_file(&sock_path).ok();
// command.arg("--port").arg(port.to_string());  ← 删除这两行
command.arg("--host").arg(sock_path.to_string_lossy());
```

**② 就绪探测**（同文件 · `impl LlamaCppSupervisor` · **`start`** `+5`，即第 182 行的 `.get(api_endpoint(self.port) + "/health")`；注意它是独立方法 `pub async fn start(&self)`，不在 `new` 体内，`new` 的函数体只到第 171 行）：把该处换成 UDS 客户端的 `get("http://localhost/health")`——URL 的 host 段在 UDS 下是占位符，按惯例写 `localhost`；同函数第 178 行每次调用都新建 `reqwest::Client::builder().no_proxy().build()`，换 UDS 时在这里加 `.unix_socket(&sock_path)` 即可。

**③ 业务客户端**，两个写法任选：

写法 A（推荐：升级 reqwest ≥ 0.12.24 后用现成 API）：

```rust
fn uds_client(sock: &std::path::Path) -> reqwest::Client {
    reqwest::Client::builder()
        .unix_socket(sock)
        .timeout(std::time::Duration::from_secs(300))
        .build()
        .expect("build uds client")
}

let resp = uds_client(&sock_path)
    .post("http://localhost/v1/embeddings")
    .header("Authorization", format!("Bearer {api_key}"))
    .json(&EmbeddingRequest { content: prompt.to_owned() })
    .send()
    .await?;
```

写法 B（零新依赖：tokio `UnixStream` 手写 HTTP/1.1 framing；tokio 的 `net` feature 本就在 workspace）：

```rust
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

async fn http_over_uds(sock: &str, path: &str, body: &str, api_key: &str) -> anyhow::Result<String> {
    let mut stream = UnixStream::connect(sock).await?;
    let req = format!(
        "POST {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: Bearer {api_key}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len(),
    );
    stream.write_all(req.as_bytes()).await?;
    let mut buf = Vec::new();
    stream.read_to_end(&mut buf).await?;
    let text = String::from_utf8(buf)?;
    let sep = text.find("\r\n\r\n").ok_or_else(|| anyhow::anyhow!("no header/body separator"))?;
    Ok(text[sep + 4..].to_owned())
}
```

两个写法都在本机实测过：GET `/health` 返回 `{"status":"ok"}`，POST `/v1/embeddings` 拿到 768 维向量、头部数值与 TCP 路径完全一致（`-0.006746798288077116, -0.0013343471800908446, -0.1715578734874725, …`）。

### 4.5 一图对照

```mermaid
flowchart LR
    subgraph tcp [现状：TCP 环回]
        T1["Supervisor 扫 30888-39999 探空端口"] --> T2["llama-server --port N<br/>AF_INET，本机可被扫到"]
        T2 --> T3["reqwest 0.12.4<br/>http://127.0.0.1:N/v1/*"]
    end
    subgraph uds [推演：Unix socket]
        U1["固定短 .sock 路径<br/>每次重起前 unlink"] --> U2["llama-server --host /tmp/t.sock<br/>AF_UNIX，零 TCP 端口"]
        U2 --> U3["reqwest .unix_socket 或 tokio UnixStream<br/>URL 占位 http://localhost"]
    end
```

```text
[TCP 环回]                          [Unix socket]
探空端口 get_available_port         固定短 .sock 路径
        ↓                                ↓
llama-server --port N          →    llama-server --host /tmp/t.sock
(AF_INET 127.0.0.1:N)               (AF_UNIX 磁盘 socket 文件，无端口)
        ↓                                ↓
reqwest http://127.0.0.1:N     →    reqwest .unix_socket(path)
协议内容：两边完全相同（HTTP/1.1 + 同一套 JSON API），换的只是插座
```

### 4.6 结论

对 Tabby 的本地桌面场景，**方案 ③（Unix socket）**在隔离性（零端口）、免端口冲突、延迟（快 6–11%，复用连接后每请求传输开销 ~0.7 ms）上是严格改善，改动面很小（supervisor 两处 + 客户端一处）；代价是两条新纪律——**重起前 unlink 残留 socket**（否则自愈循环必死）和 **Windows 必须回落 TCP**。**方案 ①②（stdin / FIFO 裸管道）** llama-server 不支持、也不值得做；**方案 ④（进程内链接）** 是另一次架构决策，丢掉子进程隔离这条 §1.1 的立身理由。若真要落地，按 §4.4 的三处改动做一版开关（`transport = tcp | unix_socket`）灰度即可，无需动 llama.cpp 一行。
