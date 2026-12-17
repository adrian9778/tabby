# 专题：`llama-server`（生成 / 编译 / 使用 / 代码调用）

> **代码基准**：`adrian@7d7bf73`（2026-12-17 复核）；llama.cpp 子模块 `952a47f455fbd92e2659b98b9b6317a2dafeb532`（`gguf-v0.17.1-337-g952a47f45`）。相对 `3424897` 无源码改动（`build.rs` 在 macOS + `cuda` feature 下显式跳过 CUDA 后端：`crates/llama-cpp-server/build.rs` · `main` `+21`，warn 后回落 Metal），本文 §2.2 与 §3.1 已覆盖该分支。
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
[构建期·编译]                    [发布期·打包]              [运行期·使用]                 [退出期·释放]
cargo build                      CI 分别编译                tabby serve                   主进程退出
--features binary          →     llama-server + tabby  →    Supervisor 拉起子进程    →    Drop→abort→kill
build.rs 驱动 CMake               打成同一目录的发布包        经 127.0.0.1:<port> 调用      子进程被回收
  ↓                               ↓                          ↓                            ↓
target/release/llama-server      tabby_<ver>.tar.gz         补全/对话/embedding 就绪       孤儿进程风险（见 §3.3）
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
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

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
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
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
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

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```rust
let out = config.build();                                    // :74  触发 CMake 编译
let server_binary = make_output_binary(&out, "llama-server"); // :75  <out>/bin/llama-server<EXE_SUFFIX>
copy_to_output(&server_binary).expect(...);                   // :79  复制进 target/<profile>/
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```

#### 2.1.3 编译命令

**本地手动**（产物落 `target/release/llama-server`）：

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```bash
cargo build --features binary --release --package llama-cpp-server         # CPU（macOS 含 Metal）
cargo build --features binary,cuda --release --package llama-cpp-server    # CUDA
cargo build --features binary,rocm --release --package llama-cpp-server    # ROCm（需 ROCM_ROOT）
cargo build --features binary,vulkan --release --package llama-cpp-server  # Vulkan
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```

**CI**（`release.yml` `release-llama-server-binary` job，`release.yml:27-123`）：checkout 带 `submodules: recursive`（拉子模块源码）→ 跑 `ci/prepare_build_environment.sh` 装依赖 → 按平台矩阵编译（`release.yml:113`）：

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```bash
cargo build <build_args> --release --target <target> --package llama-cpp-server
# build_args 例：--features binary（CPU）/ --features binary,cuda（CUDA）
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```

然后改名上传 artifact（`release.yml:115-123`）：`mv target/<target>/release/llama-server llama-server_<binary>`。

#### 2.1.4 发布打包（与 `tabby` 合并）

llama-server 和 `tabby` 是**两个独立 job** 分别编译的（`release-llama-server-binary` vs `release-binary`），最后在 `package-from-upstream` job（`release.yml:215+`）里按版本号配对、`cp` 进同一目录打成发布包（`release.yml:283-314`）：

- `cp $llama_server $release_dir/llama-server` + `cp $tabby $release_dir/tabby`；
- Windows 打 `.zip`，macOS/Linux 打 `.tar.gz`。

**这决定了发布包里 `llama-server` 与 `tabby` 同目录**，正对应运行期的二进制定位规则（§3.2 第二步）。

#### 2.1.5 编译期关键坑

- **默认构建没有 llama-server**：不带 `--features binary` 编出的 `tabby serve`，一旦配 Local 模型，运行时会在 `find_binary_name` 处 `panic`。本地调试要么带 feature 编译，要么把官方发布的 `llama-server` 放到 `tabby` 同目录/`PATH`。
- **macOS 无 CUDA**：`cuda` feature 在 macOS 上被显式忽略并 warn（`build.rs` 内 `if cfg!(target_os="macos")` 分支），不会编译失败但也没 GPU 加速。
- **`GGML_NATIVE=OFF`**：产物不绑定编译机的 CPU 指令集，跨机分发才安全；若自己改开 NATIVE，换机器可能遇 `Illegal instruction`（运行期对应 §3.3 的 AVX2 建议）。

---

### 2.2 运行期：使用与代码调用

#### 2.2.1 入口语句：`serve.rs::main` 里哪一行开始调 llama-server

`main`（`crates/tabby/src/serve.rs` · `main` `+0`）**没有直接出现 `LlamaCppSupervisor`**，llama-server 在两个装配调用的**内部**被拉起：

| # | `serve.rs` 语句 | 行号 | 起子进程？ |
|---|---|---|---|
| ① | `let embedding = if is_embedding_service_enabled() { embedding::create(&config.model.embedding).await } else { None };` | `:132-136`（触发在 `:133`） | 条件性（embedding 开启且 Local 时起第 1 个） |
| ② | `let (completion, completion_stream, chat) = create_completion_service_and_chat(...).await;` | `:177-184`（触发在 `:177`） | 是（补全/对话进程） |

> `load_model`（`crates/tabby/src/serve.rs` · `main` `+3`）**只下载权重、不起子进程**——它是 spawn 的前置条件，不是调用方。

#### 2.2.2 完整代码调用链

两条独立下钻链，各自落到 `LlamaCppSupervisor::new`：

- **E 分支（embedding，语句①）**：
  `crates/tabby/src/serve.rs` · `main` `+16` embedding::create → `crates/tabby/src/services/embedding.rs` · `create` `+0` → `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+0` load_embedding → `llama_cpp_server::create_embedding`（`crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0`）→ Local 分支 `EmbeddingServer::new`（`crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+10`）→ **`LlamaCppSupervisor::new`（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0`）**。
- **C 分支（补全/对话，语句②）**：
  `crates/tabby/src/serve.rs` · `main` `+60` create_completion_service_and_chat → `crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+11` model::load_code_generation_and_chat → `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0` load_completion_and_chat → 两者都 Local 时 `create_completion_and_chat`（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0`）→ **`LlamaCppSupervisor::new`（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+17`）**；per-slot 时走 `create_completion`（`crates/llama-cpp-server/src/lib.rs` · `create_completion` `+0`）/`create_chat_completion`（`crates/llama-cpp-server/src/lib.rs` · `create_chat_completion` `+0`）。

#### 调用流程图

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```mermaid
flowchart TD
    subgraph MAIN["serve.rs::main (`crates/tabby/src/serve.rs` · `main` `+0`)"]
        M2{{"语句① :132-133<br/>embedding 开启 ?"}}
        M3["embedding::create :133"]
        M4["语句② :177<br/>create_completion_service_and_chat"]
    end
    M2 -->|"no"| ENONE["embedding=None（不起进程）"]
    M2 -->|"yes"| M3 --> EMB1["`crates/tabby/src/services/embedding.rs` · `create` `+0` → `crates/tabby/src/services/model/mod.rs` · `load_embedding` `+0`<br/>→ create_embedding `crates/llama-cpp-server/src/lib.rs` · `create_embedding` `+0`"]
    EMB1 --> EMB2{{"Local ?"}}
    EMB2 -->|"Http"| EHTTP["http_api_bindings（不起子进程）"]
    EMB2 -->|"Local"| ESUP["Supervisor::new(name=embedding)<br/>`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0`"]
    M4 --> CG1["`crates/tabby/src/services/completion.rs` · `create_completion_service_and_chat` `+12` → `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0`"]
    CG1 --> CG3{{"补全与对话都 Local ?<br/>`crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+8`"}}
    CG3 -->|"是"| CG4["create_completion_and_chat `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+0`<br/>Supervisor::new(name=chat) `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+17`"]
    CG4 --> CG5{{"补全==对话同模型 ?<br/>`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+31`"}}
    CG5 -->|"是"| SHARED["共享同一 Supervisor（1 个进程）"]
    CG5 -->|"否"| SEC["再起第 2 个补全进程 `crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+34`"]
    CG3 -->|"否"| PERSLOT["per-slot：Http 不起 / Local 各起一个"]
    ESUP --> SUP
    CG4 --> SUP
    SEC --> SUP
    PERSLOT --> SUP
    subgraph SUP["LlamaCppSupervisor::new (`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+0`)"]
        S1["find_binary_name :224（找不到 panic）"]
        S2["get_available_port 30888..40000 :247"]
        S3["tokio::spawn 看护 loop :44<br/>拼命令行 spawn :53-99"]
        S4["start(): /health 轮询到就绪 :177"]
        S1 --> S2 --> S3 --> S4
    end
    S3 -.-> PROC["[子进程] llama-server<br/>-m <gguf> --cont-batching --port <p><br/>-np <p> --ctx-size <n>"]
    S4 -.->|"HTTP /health,补全,对话,向量"| PROC
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```

#### 2.2.3 Supervisor 四步：定位 → 端口 → spawn → 就绪

1. **定位二进制**（`find_binary_name`，`crates/llama-cpp-server/src/supervisor.rs` · `find_binary_name` `+0`）：先扫当前 `tabby` exe 同目录下文件名以 `llama-server` 开头的项，没有则 `which("llama-server")` 查 `PATH`；都无 → `panic`（`:36`）。**这一步能否命中，取决于 §2 构建期把二进制放哪。**
2. **分配端口**（`get_available_port`，`crates/llama-cpp-server/src/supervisor.rs` · `get_available_port` `+0`）：`30888..40000` 从低到高找第一个可 bind 的端口；全占满则 `expect` panic。
3. **spawn 子进程**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+19`，在 `tokio::spawn` 的看护 loop 内）：拼命令行 `llama-server -m <gguf> --cont-batching --port <p> -np <parallelism> --ctx-size <n>`，条件附加 `-t`（`LLAMA_CPP_N_THREADS`）、`-ngl`（GPU 层数）、`--embedding --ubatch-size`（仅 embedding）、`--chat-template`（仅对话）、`-fa`（fast attention）。进程设 `kill_on_drop(true)`、stderr piped、stdout null。
4. **等就绪**（`start()`，`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `start` `+0`）：`reqwest` `no_proxy` 客户端 GET `/health`，单次超时 1s、未成功每 1s 重试，直到 2xx 才返回。`start()` 由各 `*Server::new` 在 spawn 后立刻调用，所以装配函数返回时进程已可接请求。

#### 2.2.4 看护与自愈（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+19`）

- **stderr 收集**：容量 100 的滚动窗口，跳过 `GET /health` 行（`:112-119`）。
- **异常判定**：子进程退出码非 0 视为异常（`:121-123`）。
- **首轮诊断**：`retry_count==0` 时打印 `Recent llama-cpp errors:` + 错误行，并跑 `analyze_error_message`（`:200-222`）给建议——`cudaMalloc`→显存不足；x86 无 AVX2 遇 `Illegal instruction`→换兼容二进制。
- **退出 vs 重启**：`retry_count>=5 && elapsed<60s` → `exit(1)` 整体退出（`:155-161`）；否则 `retry_count++`、sleep 1s、重新 spawn（`:163-165`）。

#### 2.2.5 释放（被动两级）

```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```rust
impl Drop for LlamaCppSupervisor {          // `crates/llama-cpp-server/src/supervisor.rs` · `impl Drop` · `drop` `+0`
    fn drop(&mut self) { self.handle.abort(); }   // 只取消看护 loop
}
```mermaid
flowchart LR
    B["构建期·编译<br/>cargo build --features binary<br/>build.rs 驱动 CMake<br/>→ target/release/llama-server"] --> R["发布期·打包<br/>CI 分别编译<br/>llama-server + tabby 打成同一发布包<br/>→ tabby_&lt;ver&gt;.tar.gz"]
    R --> U["运行期·使用<br/>tabby serve<br/>Supervisor 拉起子进程<br/>经 127.0.0.1:&lt;port&gt; 调用<br/>补全/对话/embedding 就绪"]
    U --> X["退出期·释放<br/>Drop→abort→kill<br/>子进程被回收<br/>孤儿进程风险（见 §3.3）"]
```

- **第二级靠 `kill_on_drop(true)`**（`crates/llama-cpp-server/src/supervisor.rs` · `impl LlamaCppSupervisor` · `new` `+40`）：看护任务被 abort → 栈上 `Child` drop → tokio 向子进程发 kill。两级串起来才真正回收 llama-server 进程。
- **触发时机**：补全/对话进程由 `Arc<LlamaCppSupervisor>` 持有（`crates/llama-cpp-server/src/lib.rs` · `struct CompletionServer` `+2` /121），共享时最后一个 `*Server` drop、计数归零才释放（`crates/llama-cpp-server/src/lib.rs` · `create_completion_and_chat` `+29`）；embedding 进程是值字段（`crates/llama-cpp-server/src/lib.rs` · `struct EmbeddingServer` `+2`），`EmbeddingServer` drop 即释放。
- **整体**：这些服务活在 `serve::main` 栈 / Router state 里，`axum::serve` 常驻期间不退；**主进程收到终止信号、`main` 返回、栈展开**时才逐级触发释放。
- **⚠️ 行为边界（读码推断，未实测）**：`Drop` 只 `abort()` + `kill_on_drop`，**没有发 SIGTERM 做优雅停机**。若主进程被 `SIGKILL`（无法栈展开），llama-server 子进程可能残留为孤儿、继续占端口——运维上遇「主进程没了但 llama-server 还在」需手动清理。

#### 2.2.6 封装成 trait 对象（对上层透明）

| llama-server 能力 | Tabby 封装 | 暴露成 | 上层路由 |
|---|---|---|---|
| 补全 | `CompletionServer`（`crates/llama-cpp-server/src/lib.rs` · `struct CompletionServer` `+0`） | `Arc<dyn CompletionStream>` | `/v1/completions` |
| 对话 | `ChatCompletionServer`（`crates/llama-cpp-server/src/lib.rs` · `struct ChatCompletionServer` `+0`） | `Arc<dyn ChatCompletionStream>` | `/v1/chat/completions` |
| 向量 | `EmbeddingServer`（`crates/llama-cpp-server/src/lib.rs` · `struct EmbeddingServer` `+0`） | `Arc<dyn Embedding>` | 代码检索 / MCP `semantic_search` |
| 健康 | Supervisor `start()` + 看护 loop | （内部探针） | — |

封装时固定口径（`crates/llama-cpp-server/src/lib.rs` · `impl CompletionServer` · `new_with_supervisor` `+0`/`148-161`）：`api_endpoint` 指向子进程端口；本地限流 `request_per_minute=6000`（`crates/llama-cpp-server/src/lib.rs` · `build_rate_limit_config` `+0`）；对话 `kind="openai/chat"`、`model_name="local"`。路由层拿到的是 trait 对象，**底层是本地 llama-server 还是外接 Http API 对其透明**。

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
| `main`（两条入口语句在 `+16` 与 `+60`） | `crates/tabby/src/serve.rs` · `main` `+0` |
| `load_completion_and_chat` | `crates/tabby/src/services/model/mod.rs` · `load_completion_and_chat` `+0` |
| `release-llama-server-binary` / `package-from-upstream` | `.github/workflows/release.yml` · `release-llama-server-binary` `+0` / `package-from-upstream` `+0` |

### 3.4 关联文档

- `docs/topics/topic-serve-startup.md` —— `tabby serve` 启动全流程（llama-server 调用是其中第 ⑨ 步的展开）。
- `docs/topics/topic-model-download.md` —— 模型权重下载（llama-server 加载的 GGUF 从哪来）。
- `docs/readme.md` —— 本机安装/运维/端口实测。
