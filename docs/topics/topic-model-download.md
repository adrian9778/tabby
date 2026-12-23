# 专题：模型下载全流程（从 `serve` 的 `load_model` 到 GGUF 落盘）

> **代码基准**：`adrian@d48ed8f35`（`docs:` 重生成提交；`crates/tabby-download`、`crates/tabby` 相对 `7d7bf73` 零 diff，源码行为基准不变）；核实日期：2026-12-17；同日增补 `tabby download` 子命令实测（§1.6、§3.1）。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：覆盖 `tabby serve` 启动期自动下载、`tabby download` 子命令、URL 生成、下载/校验/重试、落盘位置、分支与失败。**不覆盖**：模型加载进 llama.cpp（`llama-cpp-server` 如何起进程）、推理请求路径、索引系统。
> **术语约定**：GGUF = llama.cpp 使用的单文件量化模型权重格式；partition = 大模型被切成若干片（`model-00001-of-00005.gguf` …）；FIM = Fill-in-the-Middle 代码补全。

---

## 0. 结论速览

### 0.1 这项能力现在能做什么

Tabby 的模型下载解决「**模型权重不在本地时，自动（或手动）从远端拉到本地磁盘**」这件事。它被两条路径触发：

1. **`tabby serve` 启动时自动触发**：服务启动前，只要 `config.toml` 里某个模型槽位是 `Local`（本地模型）且本地没有对应文件，`load_model` 就会按槽位逐个把模型下载下来；下载完成后才继续起 Web 服务。
2. **`tabby download --model <model-id>` 手动触发**：提前预下载某个模型，`serve` 起来就不用再等。

完成后，模型权重落在 `<models_dir>/<registry>/<name>/ggml/model-00001-of-NNNNN.gguf`，并伴随一个 `tabby.json`（记录该模型的模板与下载地址元数据）。

### 0.2 关键结论、适用范围与不做什么

| # | 结论 | 说明 |
|---|---|---|
| 1 | 下载源不是写死的，而是**从注册表 `models.json` 取 URL** | 注册表从 `https://raw.githubusercontent.com/<registry>/registry-tabby/main/models.json` 拉取，本地有缓存 （https://raw.githubusercontent.com/TabbyML/registry-tabby/main/models.json）|
| 2 | URL 通过 **`filter_download_address`** 生成 | 在模型声明的多个候选地址里，挑「包含下载主机」的那个；可被环境变量替换为镜像 |
| 3 | 落盘目录 = `<TABBY_ROOT>/models/<registry>/<name>/ggml/` | 除非设置了 `TABBY_MODEL_CACHE_ROOT` |
| 4 | 文件名固定为 `model-00001-of-NNNNN.gguf` 序列 | 片数由 `partition_urls` 长度决定 |
| 5 | 已存在文件**是否重下**取决于路径与标志 | `serve`/`--prefer-local-file`：全存在即直接复用（连校验都跳过）；CLI `download` 默认会校验，但校验把**裸文件名**交给 `HashChecker`、按**相对 CWD** 打开（`crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+2`` + `crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``）——CWD 不在 ggml 目录时必然判「不匹配」→ 整目录重下（缺陷 D1，实测见 §1.6） |
| 6 | 断点续传 | 下载目标是 `.tmp` 中间文件，已存在则 `Range` 续传；完成后 rename 成正式名 |
| 7 | 失败会**重试**（指数退避 + 抖动） | 每个分片最多 3 次尝试，之后 `panic` |
| 8 | 只下载**本地（Local）**模型 | `Http` 模型（外接 API）不经过此流程 |
| 9 | 每次下载都会**先刷注册表** | 远端 `models.json` 拉取成功即**覆写**本地缓存（`registry.rs:69`），失败才回退读本地（`registry.rs:100-103`） |

**适用范围**：本地 GGUF 模型（`ModelConfig::Local`）。**不做什么**：不下载外接 HTTP 模型的权重（那是外部服务的事）；不做多卡/多节点分发。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

**项目形态**：常驻服务（`tabby serve`）+ CLI 工具（`tabby download`）。

| 项 | 内容 |
|---|---|
| 触发入口 1 | `tabby serve ...` 启动命令（**服务启动期**，自动） |
| 触发入口 2 | `tabby download --model <model-id> [--prefer-local-file]`（**手动**） |
| 操作者 | 运维/开发者（手动路径）；`serve` 进程自身（自动路径） |
| 前置条件 | `TABBY_ROOT` 已指向数据目录（不设则回退 `~/.tabby`）；模型 ID 必须存在于注册表 |
| 需要的资料 | 模型 ID（如 `Qwen2.5-Coder-1.5B`）或 `config.toml` 里已配好的 `model_id` |
| 外部依赖 | 能访问注册表（`raw.githubusercontent.com`）和下载主机（默认 `huggingface.co`，可用镜像替换） |
| 可见结果 | 权重文件落盘 + `tabby.json`；`serve` 路径下载完成后才起服务；手动路径打印 `model '<model-id>' is ready`（这是 `download.rs` 的 log 格式串，`{}` 处被替换成实际模型 ID） |

### 1.2 生产主流程图

```mermaid
flowchart TD
    A[tabby serve 启动] --> B{load_model 遍历三个槽位}
    B --> C[completion / chat / embedding 槽位是 Local 吗]
    C -- 否 Http 或空 --> Z[跳过，不下载]
    C -- 是 Local --> D[download_model_if_needed]
    D --> E{本地路径存在吗}
    E -- 是 已存在的本地文件 --> Z2[当作本地模型加载, 不下载]
    E -- 否 --> F[download_model 解析 model_id]
    F --> G[拉取/读注册表 models.json]
    G --> H[filter_download_address 生成下载URL]
    H --> I{本地已下载且完整性通过?}
    I -- 是 全部存在+sha256匹配 --> Z3[直接用, 不重下]
    I -- 否 --> J[删旧目录 → 建目录 → 保存 tabby.json]
    J --> K[逐分片下载 校验 重试]
    K --> L[全部成功]
    L --> M[继续启动 Web 服务]
    K -- 任一失败且重试耗尽 --> X[panic 进程退出]

    subgraph 手动路径
    T[tabby download --model X] --> F
    end
```

### 1.3 输入、处理环节、输出与接收方

| 环节 | 输入 | 处理 | 输出 | 接收方 |
|---|---|---|---|---|
| 槽位判断 | `config.toml` 的 `model.completion/chat/embedding` | 只处理 `Local` 变体 | 需要下载的 `model_id` + `ModelKind` | `download_model_if_needed` |
| 本地存在判断 | `model_id` 字符串 | `fs::metadata(model_id)` 是否为文件 | 是→跳过；否→下载 | 分发 |
| 注册表解析 | `model_id` | `parse_model_id` 拆成 `(registry, name)` | 注册表名 + 模型名 | `ModelRegistry` |
| 注册表加载 | 注册表名 | 远端拉取 `models.json`，失败回退本地缓存 | `Vec<ModelInfo>` | `filter_download_address` |
| URL 生成 | `ModelInfo` | 挑含下载主机的地址，可换镜像 | `Vec<(Option<url>, sha256)>` | 下载循环 |
| 完整性检查 | 磁盘文件 + sha256 | 逐片 `HashChecker`（传裸文件名、相对 CWD 打开——缺陷 D1，见 §1.6） | 匹配→跳过；不匹配→重下 | 下载循环 |
| 下载 | url + 目标目录 + sha256 | `HTTPSHandler::get` 断点续传 | 权重文件 | `<model_dir>/ggml/` |
| 收尾 | — | rename `.tmp`→正式名 | 正式 `.gguf` 文件 | 磁盘 |

### 1.4 业务分支、异常表现、重复操作与边界

| 情况 | 表现 |
|---|---|
| 模型已全部下载且 sha256 匹配 | 直接复用，**不重新下载**（`prefer_local_file=true` 时连校验都跳过，直接返回） |
| 文件存在但校验不匹配 | 打警告「Checksum doesn't match ... re-downloading」，删除旧目录后重下 |
| 候选 URL 里没有任何一个匹配下载主机 | `bail!("No download URLs available for <registry>/<name>")`，进程 panic |
| 模型 ID 不在注册表 | `get_model_info` panic，提示去 registry-tabby 查正确 ID |
| 单分片下载失败（HTTP 错误/校验失败） | 指数退避重试（100ms 起、jitter、最多 3 次），耗尽后 panic |
| 模型目录首次不存在 | 忽略 `NotFound`，正常创建 |
| 本地路径是普通文件（非模型 ID） | 不下载，当作已存在本地模型加载（`download_model_if_needed` 的 `metadata` 分支） |
| 旧版 `ggml/model.gguf`（单文件遗留） | 自动 rename 成 `model-00001-of-00001.gguf`（迁移） |
| 模型完好但在非 ggml 目录执行 `tabby download` | 缺陷 D1：完整性校验按相对 CWD 打开裸文件名 → 打不开 → 判「校验不匹配」→ `remove_dir_all` 整目录重下（实测：CWD=仓库根时 `Can not open model-00001-of-00001.gguf: No such file or directory` → WARN → 删目录；见 §1.6 实测 2） |
| `TABBY_ROOT` 目录 chmod 0700 失败 | 启动即 panic，根本走不到下载：``called `Result::unwrap()` on an `Err` value: Os { code: 1, kind: PermissionDenied }``（`crates/tabby/src/main.rs` · `main` `+13``，实测沙箱复现） |
| `--prefer-local-file` 且全部分片已存在 | 直接返回（不校验不下载）；但**分片不全时照走重下流程**（先删目录） |

### 1.5 一次真实操作示例

**自动路径（本机实测配置）**：`config.toml` 配 `--model Qwen2.5-Coder-1.5B`，`serve` 启动：

1. `load_model` 看到 `completion` 槽位是 `Local(Qwen2.5-Coder-1.5B)` → 调 `download_model_if_needed("Qwen2.5-Coder-1.5B", Completion)`。
2. `fs::metadata("Qwen2.5-Coder-1.5B")` 不是本地文件 → 调 `download_model`。
3. `parse_model_id` 拆出 `("TabbyML", "Qwen2.5-Coder-1.5B")`（无 `/` 时默认注册表 `TabbyML`）。
4. 注册表返回 `ModelInfo`：`partition_urls=[{urls:["https://huggingface.co/ikw/Qwen2.5-Coder-1.5B-GGUF/resolve/main/qwen2.5-coder-1.5b-q8_0.gguf"], sha256:"116f205c..."}]`。
5. `filter_download_address` 挑出 huggingface.co 那条（1 个分片）。
6. 目录不存在 → 删除(忽略 NotFound) → 建 `<models_dir>/TabbyML/Qwen2.5-Coder-1.5B/ggml/` → 写 `tabby.json`。
7. 下载到 `.../ggml/model-00001-of-00001.gguf.tmp`，sha256 校验通过后 rename 成 `model-00001-of-00001.gguf`。
8. 下一槽位 chat `Qwen2.5-Coder-1.5B-Instruct` 同法；embedding 槽位 `Nomic-Embed-Text` 在 `TABBY_EMBEDDING_ENABLED=yes` 时同样下载。

**手动路径**：`tabby download --model Qwen2.5-Coder-1.5B-Instruct` → 同一流程（`kind=None`，跳过类型校验），完成后打印 `model 'Qwen2.5-Coder-1.5B-Instruct' is ready`。CLI 子命令的完整实测见 §1.6。

**失败表现示例**：断网或主机不可达 → 每个分片重试 3 次后进程 `panic`，`serve` 不会起 Web 服务；日志可见「Fetching '...' failed: Server returned ... HTTP status」。

### 1.6 `tabby download` 子命令（2026-12-17 实测专节）

**定位**：手动预下载/重拉某个模型；与 `serve` 共用 `download_model`（`kind=None`，跳过模型类型校验）；下载完成即退出，不起服务。

**CLI 原文（本机 `tabby download --help` 实测输出）**

```text
Download the language model for serving

Usage: tabby download [OPTIONS] --model <MODEL>

Options:
      --model <MODEL>      model id to fetch
      --prefer-local-file  If true, skip checking for remote model file
  -h, --help               Print help
  -V, --version            Print version
```

| 参数 | 必填 | 语义（代码 + 实测） |
|---|---|---|
| `--model <MODEL>` | 是 | 注册表内的模型 ID，如 `Qwen2.5-Coder-1.5B`；带 `/` 时前段为自定义注册表名 |
| `--prefer-local-file` | 否（默认 false） | **全部分片已存在时**直接返回（跳过完整性校验）；分片不全时**照走重下流程**（先删目录）。它不做任何 sha256 比对 |

**执行序列**（`tabby download --model X`，日志为 dev 构建、`tabby=debug` 过滤，含 `文件:行号`）：

1. 启动期：`Config::load`（DEBUG 日志 `config.rs:45: Config file ... not found, apply default configuration`）→ 建 `TABBY_ROOT` 并 `chmod 0700`（`crates/tabby/src/main.rs` · `main` `+8`` / `crates/tabby/src/main.rs` · `main` `+13``；chmod 失败即 panic，下载根本不会开始）。
2. 注册表加载：远端 `models.json`（5s 超时）成功 → **覆写**本地缓存 `<models_dir>/<registry>/models.json`（`registry.rs:69`）；失败 → 回退读本地缓存（`registry.rs:100-103`）。
3. 存在性检查：逐分片对**全路径** `<models_dir>/<registry>/<name>/ggml/model-XXXXX-of-NNNNN.gguf` 做 `fs::metadata`（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+14`）。
4. 全存在 + `--prefer-local-file` → 直接成功返回（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+25`）。
5. 全存在 + 默认 → 逐分片 `HashChecker::check`（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``）算 SHA-256 比对。
6. 校验不匹配 → WARN「Checksum doesn't match ... re-downloading...」（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+45``）→ `remove_dir_all(模型目录)`（NotFound 忽略）→ 重建目录 → 写 `tabby.json` → 逐分片下载（`.tmp` + sha256 + rename，重试 3 次）。
7. 成功：`INFO tabby::download: crates/tabby/src/download.rs:18: model 'X' is ready`；任何失败：panic（`crates/tabby-download/src/lib.rs` · `download_model` `+14`` 的 `Failed to fetch model 'X' due to '...'`）。

**实测 1（校验通过 → 零下载返回；CWD=该模型 ggml 目录，文件已在本机）**

```text
2026-12-17T03:22:46.398545Z DEBUG tabby_common::config: crates/tabby-common/src/config.rs:45: Config file /tmp/tabby-dl-test/config.toml not found, apply default configuration
2026-12-17T03:22:47.004315Z  INFO tabby_download: crates/tabby-download/src/lib.rs:99: Checking model integrity..
✅ Checksum OK.
2026-12-17T03:24:00.938048Z  INFO tabby::download: crates/tabby/src/download.rs:18: model 'Qwen2.5-Coder-1.5B' is ready
```

- 1.6GB 单分片 SHA-256 校验耗时 **1m14s**（纯 CPU 单线程）；全程零下载、零写入（权重文件 mtime 不变）。
- `✅ Checksum OK.` 是 `crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+-8`` 的 `println!` 直印（无时间戳/级别，绕过 tracing）。

**实测 2（缺陷 D1 → 误判重下；同一完好模型，仅 CWD=仓库根，日志节选、已去色）**

```text
2026-12-17T03:20:51.958490Z  INFO tabby_download: crates/tabby-download/src/lib.rs:99: Checking model integrity..
Can not open model-00001-of-00001.gguf:
  No such file or directory (os error 2)
2026-12-17T03:20:51.958917Z  WARN tabby_download: crates/tabby-download/src/lib.rs:115: Checksum doesn't match for <TabbyML/Qwen2.5-Coder-1.5B>, re-downloading...
The application panicked (crashed).
Message:  Failed to fetch model 'Qwen2.5-Coder-1.5B' due to 'Operation not permitted (os error 1)'
Location: crates/tabby-download/src/lib.rs:210
```

- 同一个完好模型，仅换 CWD 就从「1m14s 校验通过」变成「判不匹配 → 删目录重下」。本次删除动作被测试沙箱拦停（panic 于 `crates/tabby-download/src/lib.rs` · `download_model` `+14``）；生产环境中 `remove_dir_all` 会**真实删除整个模型目录**并全量重下。
- 事后复核：本机真实模型目录完好无损（1.6GB 文件、mtime 未变）。

**缺陷 D1（`tabby download` 对已下载模型的不必要重下）**

- 机制：存在性检查用全路径（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+14`），完整性校验却把**裸文件名**传给 `HashChecker::check`（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``），而它内部 `fs::File::open(filename)` 原样打开（`crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+2``）→ 相对**当前工作目录**解析。
- 影响：CWD ≠ `<models_dir>/<registry>/<name>/ggml` 时，CLI `download` 对已完好模型必然判「校验失败」→ 整目录删除重下（大模型场景代价高）。
- `serve` 不受影响：`prefer_local_file=true` 在完整性校验之前短路返回（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+25`）。
- 规避：`cd` 进模型 ggml 目录再执行；或对已存在模型改用 `--prefer-local-file`。
- 修法（待办）：`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33`` 应传 `get_model_store_dir(name).join(partitioned_file_name!(...))` 全路径。

**失败速查**

| 失败 | 锚点 | 表现 |
|---|---|---|
| `TABBY_ROOT` chmod 失败 | `crates/tabby/src/main.rs` · `main` `+13`` | 启动即 panic（PermissionDenied），不会开始下载 |
| 注册表远端+本地都失败 | `registry.rs:100-103` | panic「Failed to fetch model organization <registry>」 |
| 模型 ID 不在注册表 | `registry.rs:172-179` | panic「Invalid `model_id` <registry>/<name>」 |
| 校验不匹配 → 重下失败 | `crates/tabby-download/src/lib.rs` · `download_model` `+14`` | panic「Failed to fetch model '<id>' due to '...'」 |
| 完好模型被误判重下 | `crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+2`` + `crates/tabby-download/src/lib.rs` · `download_model_impl` `+33`` | 缺陷 D1，见上 |

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

| 角色 | 文件与符号 |
|---|---|
| CLI 入口（子命令分发 + 启动期建根目录/0700 chmod） | `crates/tabby/src/main.rs` · `enum Commands`（`Serve`/`Download`）`+0`；`fn main` `+0`，匹配在 `+16`；`create_dir_all(TABBY_ROOT)` 在 62 行、`set_permissions(0o700)` 在 67 行（失败即 panic，实测见 §1.6） |
| 下载子命令参数 | `crates/tabby/src/download.rs` · `struct DownloadArgs` `+0`（`--model` 必填、`--prefer-local-file` 默认 false）；`main` `+0`（调 `download_model(model, prefer_local_file, None)` 后打 ready 日志，实测见 §1.6） |
| serve 启动期触发 | `crates/tabby/src/serve.rs` · `main` `+0`（`load_model(&config)` 在 `+3`）；`load_model` `+0` |
| 服务层「按需下载」 | `crates/tabby/src/services/model/mod.rs` · `download_model_if_needed` `+0` |
| 下载核心库 | `crates/tabby-download/src/lib.rs` · `download_model` `+0`、`download_model_impl` `+0`、`download_file` `+0`、`filter_download_address` `+0`、`get_download_host` `+0`、`get_huggingface_mirror_host` `+0`、`enum ModelKind` `+0`、`validate_model_kind` `+0` |
| URL/目录/迁移 | `crates/tabby-common/src/registry.rs` · `parse_model_id` `+0`、`impl ModelRegistry`（`new`/`get_model_dir`/`get_model_store_dir`/`get_model_entry_path`/`migrate_legacy_model_path`/`save_model_info`/`get_model_info`）、`load_remote_registry` `+0`、`load_local_registry` `+0` |
| 路径解析 | `crates/tabby-common/src/path.rs` · `tabby_root` `+0`、`models_dir()` `+0` |
| 配置开关 | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0`、`enum ModelConfig` `+0`、`struct LocalModelConfig` `+0` |
| 下载/校验/续传 | `crates/aim-downloader/src/https.rs` · `HTTPSHandler::get` `+0`、`_get` `+0`；`hash.rs` · `HashChecker::check` `+0`；`io.rs` · `get_output` `+0` |
| 单元测试 | `crates/tabby-download/src/lib.rs` `#[cfg(test)]`（`filter_download_address` 的 8 个用例）；`registry.rs` `test_model_migration`；`hash.rs` 3 用例 |

### 2.2 技术前置条件：配置、依赖、初始化、权限与数据

**环境变量（影响本流程）**

| 变量 | 默认值 | 读取点 | 作用 |
|---|---|---|---|
| `TABBY_ROOT` | `~/.tabby` | `path.rs` `tabby_root()` `+0` | 数据根目录 |
| `TABBY_MODEL_CACHE_ROOT` | 无 | `path.rs` `models_dir()` `+0` | 设置则**覆盖**模型目录（模型独立于数据根） |
| `TABBY_DOWNLOAD_HOST` | `huggingface.co` | `tabby-download` `get_download_host()` `+0` | 决定从哪个主机选 URL |
| `TABBY_HUGGINGFACE_HOST_OVERRIDE` | 无 | `get_huggingface_mirror_host()` `+0` | 把 URL 里的 `huggingface.co` 替换成镜像 |
| `TABBY_EMBEDDING_ENABLED` | 未设=关 | `config.rs` `is_embedding_service_enabled()` `+0` | 只有 `=yes` 才会下载/加载 embedding 槽位 |

**注册表数据（`models.json`）**

- 远端：`https://raw.githubusercontent.com/<registry>/registry-tabby/main/models.json`（`registry.rs` `load_remote_registry` `+0`）。
- 本地缓存：`<models_dir>/<registry>/models.json`（`models_json_file` `+0`）。
- 结构：`Vec<ModelInfo>`；`ModelInfo{ name, prompt_template, chat_template, urls, sha256, partition_urls }`（`crates/tabby-common/src/registry.rs` · `ModelInfo` `+0`）。

**依赖**：`reqwest`（HTTP）、`tokio-retry`（重试，workspace 版本 0.3.0）、`sha2`（SHA-256）、`aim-downloader`（vendored 下载器，`crates/aim-downloader`）。

### 2.3 真实调用链与关键源码锚点

> 调用链三段式：A 主流程图 → B 编号白话讲解（无路径/函数名/行号）→ C 单一锚点表（本节的唯一代码位置出口）。`tabby download` 与 `tabby serve` 两条入口共用同一套下载实现，流程一致，仅前置校验不同。

**A 段 · 主流程图**（谁发起了什么 → 每步做什么 → 分支与结局）：

```mermaid
flowchart TD
    A["tabby download --model X [--prefer-local-file]<br/>或 tabby serve（serve 先做模型就绪）"] --> B{"模型 ID 解析成 registry + name？"}
    B -->|"格式不对（parse_model_id 仍返回切分）"| B1["registry 与 name 由冒号切分"]
    B --> C["ModelRegistry::new(registry)<br/>加载远端 models.json，失败回落本地"]
    C --> D{"kind 校验（serve 传入 Completion/Chat/Embedding；download 为 None 跳过）"}
    D -->|"校验失败"| F1["panic：Model validation has failed（含官网指引）"]
    D -->|"通过或跳过"| E["download_model_impl"]
    E --> G{"每个分片本地文件已存在？"}
    G -->|"全部存在"| H{"prefer_local_file？"}
    H -->|"是"| I["直接返回（不下载不校验）"]
    H -->|"否"| J{"逐片 sha256 校验通过？"}
    J -->|"是"| I
    J -->|"否"| K["warn 后重下"]
    G -->|"有缺失"| K
    K --> L["filter_download_address 生成 URL<br/>None → bail 无可用 URL"]
    L --> M["清旧目录 + create_dir_all + save_model_info"]
    M --> N["逐分片：Retry 指数退避（100ms×2 次）<br/>download_file → HTTPSHandler Range 续传 + 进度条<br/>→ HashChecker 校验 → rename .tmp → 正式"]
    N --> O{"下载成功？"}
    O -->|"是"| P["模型就绪，打 model 'X' is ready"]
    O -->|"退避重试 2 次仍失败"| F2["panic：Failed to fetch model 'X' due to ..."]
```

**B 段 · 逐步讲解**（图上每行一段；只说干什么 / 为什么这么设计 / 失败看到什么）：

1. **入口分两种**：`tabby download` 直接下载；`tabby serve` 先做模型就绪（本地文件存在则跳过），需要时才调 `download_model`。两条入口最终都走到同一套 `download_model_impl`。
2. **解析模型 ID**：形如 `registry/name` 的 ID 按冒号切成 registry 前缀与模型名；没有 registry 前缀时用默认 registry。
3. **加载注册表**：先读远端 `models.json`；失败回落本地 `models.json`。远端拿不到就退化成本地清单，不阻塞下载本身。
4. **类型校验（仅 serve）**：补全模型必须有 `prompt_template`、对话必须有 `chat_template`、embedding 无要求；`tabby download` 不传类型直接跳过。校验失败直接 panic 并给出模型官网指引。
5. **存在性检查**：逐分片看 `<store_dir>/<filename>` 是否已存在。全部存在且用户要求「优先本地文件」就立即返回——本地已缓存时绝不重新下载。
6. **完整性检查**：全部存在但未要求本地优先时，逐片比对 sha256；一致则返回，不一致则打警告并进入重下。
7. **生成下载地址**：从 `urls`（或分片 `partition_urls`）里挑含下载主机的地址，可选镜像替换；找不到任何地址就 bail「无可用下载 URL」。
8. **清理与准备**：删除旧模型目录（忽略 Not Found）、重建存储目录、写 `model_info.json`。
9. **逐分片下载**：每个分片用指数退避重试（100ms 起、最多 2 次）；HTTP 用 Range 续传、写 `.tmp`、显示进度条；完成后校验该片 sha256，再 `rename` 成正式文件名。
10. **收尾**：全部分片成功即模型就绪；任一退避重试耗尽仍失败则 panic 携带原因。

**C 段 · 步骤 ↔ 源码锚点表**：

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 解析 ID | `crates/tabby-common/src/registry.rs` · `parse_model_id` `+0` | `let (registry, name) = parse_model_id(model_id)`（调用点 `crates/tabby-download/src/lib.rs` · `download_model` `+1`） |
| ② 建注册表 | `crates/tabby-common/src/registry.rs` · `impl ModelRegistry` · `new` `+0` | `ModelRegistry::new(registry).await` |
| ③ 加载远端 | `crates/tabby-common/src/registry.rs` · `load_remote_registry` `+0` | 读远端 `models.json`；失败 → `load_local_registry` `+0` |
| ④ 类型校验 | `crates/tabby-download/src/lib.rs` · `validate_model_kind` `+0` | Completion 缺 prompt / Chat 缺 chat_template → `anyhow!` 并 `context(...).unwrap()` panic |
| ⑤ 下载主体 | `crates/tabby-download/src/lib.rs` · `download_model_impl` `+0` | 存在性检查 `+15~+22`、sha256 检查 `+28~+39`、URL 生成 `+5`、清旧目录 `+45`、逐片下载 `+52~+67` |
| ⑥ 生成地址 | `crates/tabby-download/src/lib.rs` · `filter_download_address` `+0` | 见 §2.4；`None` 分支在 `download_model_impl` `+47` bail |
| ⑦ 分片下载 | `crates/tabby-download/src/lib.rs` · `download_file` `+0` | 目标 `<dir>/<filename>`、中间 `<target>.tmp`；`HTTPSHandler::get`（Range 续传 + 进度条 + 逐片校验），完成 `fs::rename` |
| ⑧ 入口转发 | `crates/tabby-download/src/lib.rs` · `download_model` `+0` | `tabby download` 的 `download::main` 与 `serve` 的 `load_model`/`download_model_if_needed` 都汇聚到这里 |

### 2.4 URL 如何生成（`filter_download_address`）

这是「如何生成 URL」的核心，逻辑在 `tabby-download/src/lib.rs` `filter_download_address` `+0`（`+0`=第 21 行）：

**选择规则**

1. 读 `get_download_host()`（默认 `huggingface.co`，可由 `TABBY_DOWNLOAD_HOST` 覆盖）。
2. 若 `ModelInfo.urls` 非空：在 `urls` 里找**第一个包含下载主机**的地址（`find(|f| f.contains(&download_host))`）。
3. 若 `urls` 为空：改用 `partition_urls`，**逐分片**各自找第一个包含下载主机的地址。
4. 选中后，若设了 `TABBY_HUGGINGFACE_HOST_OVERRIDE`，把 URL 中的 `huggingface.co` 子串替换成镜像主机。
5. 返回值是 `Vec<(Option<String>, String)>`：每项 = `(最终URL, 该片 sha256)`。若没找到含下载主机的地址，`Option` 为 `None`（后续会 bail）。

**关键点**

- `urls` 优先于 `partition_urls`（一个模型要么整体一个 URL，要么被切成多个分片；`partition_urls` 有值时 `urls` 通常为空）。
- 匹配是**子串匹配**（`contains`），不是精确域名比较；所以 `https://huggingface.co/...` 能命中默认主机。
- 镜像替换是**纯字符串 replace**，只影响包含 `huggingface.co` 的地址；其它主机地址不受影响。
- 返回值里 `url.0` 为 `None` 的情况会在 `download_model_impl` 第 `+51` 处被拦下（`urls.iter().any(|url| url.0.is_none())` → bail）。

**真实示例（本机 `models.json` 里的 Qwen2.5-Coder-1.5B）**

```json
"partition_urls": [
  {"urls": ["https://huggingface.co/ikw/Qwen2.5-Coder-1.5B-GGUF/resolve/main/qwen2.5-coder-1.5b-q8_0.gguf"],
   "sha256": "116f205cba3d96dfd6b6c1e37bef6149a6722c62687621200be218314eb2851b"}
]
```

`filter_download_address` 结果：`[(Some("https://huggingface.co/ikw/Qwen2.5-Coder-1.5B-GGUF/resolve/main/qwen2.5-coder-1.5b-q8_0.gguf"), "116f205c...")]`（1 个分片）。
若设 `TABBY_HUGGINGFACE_HOST_OVERRIDE=modelscope.cn`，URL 变成 `https://modelscope.cn/ikw/...`。

### 2.5 下载后保存在哪里

**路径公式**（`registry.rs` + `path.rs`）：

```text
模型目录   = models_dir()/<registry>/<name>
存储目录   = 模型目录/ggml
权重文件   = 存储目录/model-00001-of-<N>.gguf   (N = 分片总数)
元数据文件 = 模型目录/tabby.json
```

其中：

- `models_dir()`（`crates/tabby-common/src/path.rs` · `models_dir` `+0`）：`TABBY_MODEL_CACHE_ROOT` 若设置→用它；否则 `tabby_root().join("models")`。
- `tabby_root()`（`crates/tabby-common/src/path.rs` · `tabby_root` `+0`）：`TABBY_ROOT` 若设置→用它；否则 `~/.tabby`。
- `get_model_store_dir`（`crates/tabby-common/src/registry.rs` · `ModelRegistry.get_model_store_dir` `+0`）= `get_model_dir(name).join("ggml")`。
- 文件名由宏 `partitioned_file_name!(index, total)`（`crates/tabby-download/src/lib.rs` · `partitioned_file_name` `+0`）生成：`format!("model-{:05}-of-{:05}.gguf", index+1, total)`。
- `get_model_entry_path`（`crates/tabby-common/src/registry.rs` · `ModelRegistry.get_model_entry_path` `+0`）：找 `model-00001-of-` 前缀的文件作为入口（llama.cpp 加载时用）。

**本机实测落盘位置**（`TABBY_ROOT=~/data/tabby/data`，`TABBY_MODEL_CACHE_ROOT` 未设）：

```
~/data/tabby/data/models/TabbyML/Qwen2.5-Coder-1.5B/ggml/model-00001-of-00001.gguf
~/data/tabby/data/models/TabbyML/Qwen2.5-Coder-1.5B/tabby.json
~/data/tabby/data/models/TabbyML/Qwen2.5-Coder-1.5B-Instruct/ggml/model-00001-of-00001.gguf
~/data/tabby/data/models/TabbyML/Nomic-Embed-Text/ggml/model-00001-of-00001.gguf
```

**`tabby.json` 内容**（`save_model_info` `+0` 写入）= 该模型的 `ModelInfo` 序列化（name、prompt_template/chat_template、sha256、partition_urls），供后续加载参考。

### 2.6 下载、校验、续传与重试

**下载（`download_file`，`tabby-download` `+0`）**：

- 目标 `fullpath = <dir>/<filename>`；中间 `intermediate = fullpath + ".tmp"`。
- 调 `HTTPSHandler::get(&url, &intermediate, &mut bar, expected_sha256)`。
- 成功后 `fs::rename(intermediate, fullpath)`（原子改名，避免半截文件冒充正式文件）。

**续传（`aim-downloader`）**：

- `io::get_output`（`crates/aim-downloader/src/io.rs` · `get_output` `+0`）：目标 `.tmp` 已存在 → 以 append 打开并返回已有大小（`transferred = file_size`）；否则新建。
- `HTTPSHandler::_get`（`crates/aim-downloader/src/https.rs` · `HTTPSHandler._get` `+0`）带 `Range: bytes=<transferred>-` 请求头；响应流式写入；进度条用 `WrappedBar`。
- 鉴权：仅当 URL 解析出的密码不是 `anonymous` 时才加 `basic_auth`（`HTTPSHandler._get` `+16` 附近）。

**校验（`HashChecker`，`crates/aim-downloader/src/hash.rs` · `HashChecker` `+0`）**：

- `check(filename, expected_hash)`：`expected_hash` 非空时算 SHA-256 并比对；不匹配返回 `ValidateError::Sha256Mismatch`。
- 在 `HTTPSHandler::get` 里 `_get` 成功后调用；`download_model_impl` 的完整性检查也复用它。
- `filename` 被 `fs::File::open` **原样使用**（`crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+2``，相对 CWD 解析）。`HTTPSHandler::get` 传的是 `.tmp` 全路径没问题；`download_model_impl` 却传**裸文件名**（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``）→ 只有 CWD 恰为该模型 ggml 目录时才校得到（缺陷 D1，实测见 §1.6）。
- 提示语用 `println!` 直印（`Can not open ...` / `✅ Checksum OK.` / `❌ Checksum verification failed ...`，`crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+-8`/19/28`），无时间戳与日志级别，不走 tracing。

**重试（`download_model_impl`，`tabby-download` `+0`）**：

- `ExponentialBackoff::from_millis(100).map(jitter).take(2)` → 提供 **2 个退避延迟**（tokio-retry 语义：延迟数 = 重试次数），即**最多 3 次尝试**（首次 + 2 次重试）。
- `Retry::spawn` 在**任何错误**下重试（`|_| true` 条件）。
- 单分片重试耗尽 → `Retry::spawn` 返回 Err → `download_model_impl` 的 `?` 向上传播 → `download_model` 的 `.unwrap_or_else(handler)` → `panic!`。

**错误归类（`download_file`，`tabby-download` `+0`）**：

- `DownloadError::HttpError{name, code}` → `"Fetching '{name}' failed: Server returned {code} HTTP status"`
- `DownloadError::Validate{source}` → `"Failed to validate '{source}'"`

### 2.7 分支、失败处理与必须保持的规则

**`download_model_impl` 的决策顺序**（`tabby-download` `+0`）：

1. `get_model_info(name)`：不在注册表 → panic（提示去 registry-tabby 查）。
2. `migrate_legacy_model_path(name)`：旧 `ggml/model.gguf` 存在 → rename 成 `model-00001-of-00001.gguf`。
3. 算 URL 列表。
4. 逐片对**全路径** `get_model_store_dir/ggml/model-XXXXX-of-NNNNN.gguf` 做 `fs::metadata`（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+14`）。
5. **全存在 && `prefer_local_file`** → 直接 `return Ok(())`（最快路径，不校验；`crates/tabby-download/src/lib.rs` · `download_model_impl` `+25`）。
6. **全存在 && !prefer_local_file** → 逐片 `HashChecker::check`（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``，传裸文件名、相对 CWD 打开——缺陷 D1）；全匹配（仅当 CWD=ggml 目录）→ 返回；任一不匹配 → warn「re-downloading」（`crates/tabby-download/src/lib.rs` · `download_model_impl` `+45``）。
7. 任一 `url.0` 为 `None` → `bail!("No download URLs available for <registry>/<name>")`。
8. `remove_dir_all(get_model_dir)`（NotFound 忽略）→ `create_dir_all(get_model_store_dir)` → `save_model_info(name)`。
9. 逐分片下载（带重试）。

**必须保持的规则**（改代码时勿破坏）：

- 入口文件必须是 `model-00001-of-` 前缀（`GGML_MODEL_PARTITIONED_PREFIX`），llama.cpp 按它找入口。
- `.tmp` 中间文件的存在性 = 断点续传的依据；删除它会丢进度，但不会丢数据正确性（校验兜底）。
- `name` 的 slug 决定 MCP 子路径，但**模型下载与 MCP 子路径无关**（`name` 在此仅作目录名）。
- `prefer_local_file=true` 是 `serve` 路径的语义（跳过校验只查存在）；`tabby download` 默认 `false`（会校验）。

### 2.8 开发图、配置表与异常对照表

**开发实现图**

```mermaid
flowchart TD
    subgraph CLI
    M[main.rs Commands]
    end
    M -- Serve --> S[serve.rs load_model +0]
    M -- Download --> D[download.rs main +0]
    S --> NS[services/model/mod.rs download_model_if_needed +0]
    D --> DL[tabby-download download_model +0]
    NS --> DL
    DL --> PR[parse_model_id registry.rs +0]
    DL --> MR[ModelRegistry::new +0]
    MR --> RLR[load_remote_registry +0]
    MR --> LLR[load_local_registry +0]
    DL --> FA[filter_download_address +0]
    DL --> DI[download_model_impl +0]
    DI --> DF[download_file +0]
    DF --> HG[HTTPSHandler::get https.rs +0]
    HG --> HC[HashChecker::check hash.rs +0]
    HG --> IO[io.rs get_output 续传 +0]
    DI --> SD[get_model_store_dir registry.rs +0]
    DI --> SI[save_model_info +0]
```

**配置/开关总表（影响本流程）**

| 参数 | 类型 | 默认 | 读取点 | 改了会怎样 |
|---|---|---|---|---|
| `TABBY_ROOT` | env | `~/.tabby` | `path.rs tabby_root +0` | 换数据根，模型路径随之变 |
| `TABBY_MODEL_CACHE_ROOT` | env | 无 | `path.rs models_dir +0` | 设了就**脱离**数据根，模型单独放 |
| `TABBY_DOWNLOAD_HOST` | env | `huggingface.co` | `tabby-download get_download_host +0` | 决定从哪个候选主机挑地址 |
| `TABBY_HUGGINGFACE_HOST_OVERRIDE` | env | 无 | `get_huggingface_mirror_host +0` | 把 huggingface.co 替换成镜像 |
| `TABBY_EMBEDDING_ENABLED` | env | 关 | `config.rs is_embedding_service_enabled +0` | `=yes` 才下载 embedding 模型 |
| `config.model.*.model_id` | toml | — | `serve.rs load_model +0` | 决定下载哪个模型 |
| `--model`/`--chat-model` | CLI | 覆盖 config | `serve.rs merge_args +0` | 命令行覆盖 config.toml |

**异常对照表**

| 异常/失败 | 触发 | 代码锚点 | 表现 |
|---|---|---|---|
| `Invalid model_id` | 含 3+ 段 | `parse_model_id +0` | panic |
| 注册表拉取+本地都失败 | 网络断 | `ModelRegistry::new +0` | panic「Failed to fetch model organization」 |
| `Invalid model_id`（注册表无此名） | 名字打错 | `get_model_info +0` | panic，提示查 registry-tabby |
| 类型校验失败 | 模型缺模板 | `validate_model_kind +0` | panic，提示选合适模型 |
| `No download URLs available` | 主机不匹配 | `download_model_impl +0` | bail → panic |
| 下载 HTTP 错误 | 404/5xx | `download_file +0` | 重试 3 次后 panic |
| SHA-256 不匹配 | 下载损坏，或缺陷 D1（CWD≠ggml 目录时裸文件名打不开） | `HashChecker::check +0`（`crates/aim-downloader/src/hash.rs` · `HashChecker.sha256sum` `+2`` + `crates/tabby-download/src/lib.rs` · `download_model_impl` `+33``） | 重试；已存在时触发整目录重下（见 §1.6） |
| `TABBY_ROOT` chmod 失败 | 启动期权限异常 | `crates/tabby/src/main.rs` · `main` `+13`` | panic `Os { code: 1, kind: PermissionDenied }`（实测沙箱复现） |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 项 | 状态 | 证据 |
|---|---|---|
| `load_model` 三槽位遍历 | 代码回核 | `serve.rs load_model +0`（`+0`=235 行，遍历 236–248 行） |
| `download_model_if_needed` 本地路径判断 | 代码回核 | `services/model/mod.rs +0`（83 行，metadata 分支在 84 行） |
| URL 生成规则 | 代码回核 + 测试 | `tabby-download filter_download_address +0`；8 个单测覆盖多 URL/镜像/分片/主机 |
| 落盘路径公式 | 代码回核 + 实测 | `registry.rs get_model_dir/get_model_store_dir`；本机 `~/data/tabby/data/models/TabbyML/*` 实测 |
| 文件名序列 | 代码回核 | `partitioned_file_name!` 宏；本机 `model-00001-of-00001.gguf` 实测 |
| 断点续传 | 代码回核 | `io.rs get_output +0`；`https.rs _get +0` Range 头 |
| 重试次数 | 代码回核 | `ExponentialBackoff::from_millis(100).map(jitter).take(2)` → 最多 3 次 |
| 本机三个模型的真实 URL/sha256 | 生产实测（只读） | `~/data/tabby/data/models/TabbyML/models.json` 与各 `tabby.json` |
| `tabby download --help` 输出 | 生产实测 | §1.6 原文（`--model` 必填 + `--prefer-local-file`） |
| 校验通过分支（已存在模型零下载返回） | 生产实测 | CWD=ggml 目录：`✅ Checksum OK.` → `model 'Qwen2.5-Coder-1.5B' is ready`（`download.rs:18`）；1.6GB 单片 sha256 耗时 1m14s；零写入（mtime 未变） |
| 校验失败 → 重下分支 | 生产实测（沙箱拦停于 remove_dir_all） | CWD=仓库根：`Can not open ... os error 2` → WARN `crates/tabby-download/src/lib.rs` · `download_model_impl` `+45`` → panic `crates/tabby-download/src/lib.rs` · `download_model` `+14``；事后复核真实模型目录完好 |
| 启动期 chmod panic 路径 | 生产实测（沙箱复现） | `crates/tabby/src/main.rs` · `main` `+13`` `PermissionDenied` panic，下载不会开始 |
| 注册表缓存覆写/回退 | 代码回核 | 远端成功覆写本地 `models.json`（`registry.rs:69`）；失败回退读本地（`registry.rs:100-103`）；实测缓存 md5 前后一致 |
| 真实全量重下（删目录后完整 HTTP 下载） | 未实测 | 重下分支已实测推进到 `remove_dir_all`（沙箱拦停）；真实 HTTP 下载行为（进度条/续传/重试）仍 `[待运行验证]` |

### 3.2 已知缺口和待验证事项

- 真实全量重下（清空某模型目录再 `tabby download`）的完整 HTTP 行为与进度条输出 —— `[待运行验证]`（重下分支的触发与删目录动作已实测，见 §1.6 实测 2；被沙箱拦停于 `remove_dir_all`）。
- **缺陷 D1 待修**：`crates/tabby-download/src/lib.rs` · `download_model_impl` `+33` 应把 `partitioned_file_name!` 拼上 `get_model_store_dir(name)` 全路径再传 `HashChecker`（现状：相对 CWD 解析，CWD≠ggml 目录时完好模型被整目录重下，实测见 §1.6）。
- 镜像替换（`TABBY_HUGGINGFACE_HOST_OVERRIDE`）在真实网络下的可用性未实测 —— `[待运行验证]`。
- `TABBY_MODEL_CACHE_ROOT` 路径分支本机未设置，未实测 —— `[待运行验证]`。
- 分片模型（>1 个 `model-0000X-of-N` 文件）的下载在现有三个模型上都不存在（均为 1 片），分片路径依赖单测，未走真实大模型 —— `[待运行验证]`。

### 3.3 修改联动清单、源码索引与关联文档

**改这里要同步/注意**

- 改 `filter_download_address` → 同步 `tabby-download/src/lib.rs` 的 8 个单测（它们锁定了 URL 选择与镜像行为）。
- 改文件名宏/入口前缀 → 同步 `GGML_MODEL_PARTITIONED_PREFIX`、`get_model_entry_path`、llama-cpp-server 的加载路径。
- 改 `ModelInfo` 字段 → 同步 `models.json` 消费方与 `tabby.json` 序列化。
- 改 `save_model_info` 位置/内容 → 同步文档与 `get_model_entry_path`。
- 改 `HashChecker::check`/`sha256sum` → 注意 `crates/tabby-download/src/lib.rs` · `download_model_impl` `+33` 的裸文件名传参（缺陷 D1 根源，修复时一并同步 §1.6/§3.2）。
- 改 `DownloadArgs` 字段或 `--help` 文案 → 同步 §1.6 的 CLI 原文与参数表。

**源码索引（`文件:函数:行号`，供复核跳转）**

- `crates/tabby/src/serve.rs:load_model:235`
- `crates/tabby/src/services/model/mod.rs:download_model_if_needed:83`
- `crates/tabby/src/download.rs:main:16`
- `crates/tabby/src/main.rs:main:`（`create_dir_all(TABBY_ROOT)` 在 62 行、`set_permissions(0o700)` 在 67 行——启动期 chmod 失败即 panic）
- `crates/tabby-download/src/lib.rs:download_model:196` / `download_model_impl:70` / `download_file:164` / `filter_download_address:21` / `get_download_host:13` / `get_huggingface_mirror_host:17` / `validate_model_kind:216`
- `crates/tabby-common/src/registry.rs:parse_model_id:183` / `ModelRegistry::new:97` / `get_model_dir:114` / `get_model_store_dir:109` / `get_model_entry_path:120` / `migrate_legacy_model_path:135` / `save_model_info:165` / `get_model_info:172` / `load_remote_registry:42` / `load_local_registry:74`
- `crates/tabby-common/src/path.rs:tabby_root:23` / `models_dir:44`
- `crates/tabby-common/src/config.rs:is_embedding_service_enabled:156` / `ModelConfig:284` / `LocalModelConfig:347`
- `crates/aim-downloader/src/https.rs:HTTPSHandler::get:19` / `_get:121`
- `crates/aim-downloader/src/hash.rs:HashChecker::check:9` / `sha256sum:25`
- `crates/aim-downloader/src/io.rs:get_output:29` / `get_output_file:3`

**关联文档**

- [模型注册表与下载](../sourceReader/07-模型注册表与下载.md) §2.2 / §2.3（注册表与加载的全局视图，本篇是它的下载深度展开）
- `docs/readme.md`（本地安装/启停/模型目录实测）
- [系统骨架与生产总览](../sourceReader/02-系统骨架与生产总览.md) §3.1 / §3.2（tabby-download / tabby-common 归属与依赖方向）

---

## 4. 测试用最小模型清单（2026-12-18 增补）

> **用途**：做下载/起服务/推理链路测试时，选**文件体积最小**的模型，下载快、占内存低、试错成本小。下表按**实测字节体积**（Q8_0 量化，`curl -IL` 跟随重定向取 `Content-Length`，2026-12-18 实测）升序排列，**不是**按参数名排——0.5B 基座比 0.5B-Instruct 还小（见注）。

### 4.1 最小模型速查（按实测体积升序）

| 排序 | 模型 ID（`--model` 值） | 用途 | 参数 | 实测体积 | 单片 URL（默认主机 huggingface.co） |
|---|---|---|---|---|---|
| ① 最小 | `Qwen2.5-Coder-0.5B` | 补全 FIM | 0.5B | **506 MB**（531,068,128 B） | `https://huggingface.co/ikw/Qwen2.5-Coder-0.5B-GGUF/resolve/main/qwen2.5-coder-0.5b-q8_0.gguf` |
| ② | `Qwen3-0.6B` | 对话 Chat | 0.6B | 610 MB（639,446,688 B） | `https://huggingface.co/Qwen/Qwen3-0.6B-GGUF/resolve/main/Qwen3-0.6B-Q8_0.gguf` |
| ③ | `Qwen2.5-Coder-0.5B-Instruct` | 对话 Chat | 0.5B | 644 MB（675,710,848 B） | `https://huggingface.co/Qwen/Qwen2.5-Coder-0.5B-Instruct-GGUF/resolve/main/qwen2.5-coder-0.5b-instruct-q8_0.gguf` |
| ④ | `StarCoder-1B` | 补全 FIM | 1B | 1.26 GB（1,318,591,424 B） | `https://huggingface.co/TabbyML/models/resolve/main/starcoderbase-1B.Q8_0.gguf` |
| ⑤ | `Qwen2.5-Coder-1.5B` | 补全 FIM | 1.5B | 1.57 GB（1,646,573,056 B） | `https://huggingface.co/ikw/Qwen2.5-Coder-1.5B-GGUF/resolve/main/qwen2.5-coder-1.5b-q8_0.gguf` |

**注（为什么「0.5B」不一定最小）**：体积由量化后权重大小决定，`Qwen2.5-Coder-0.5B` 基座（FIM 模板）实测 506 MB，比参数更多的 `Qwen3-0.6B`（610 MB）和 `0.5B-Instruct`（644 MB）都小；所以**要体积最小选 ①**，要「同名 0.5B 的对话版」选 ③。

### 4.2 测试用最小三件套（补全 + 对话 + 嵌入）

跑一条完整 `serve` 链路（`completion` / `chat` / `embedding` 三槽位）时，各取最小的一只：

| 槽位 | 推荐模型 ID | 实测体积 | 理由 |
|---|---|---|---|
| completion（补全） | `Qwen2.5-Coder-0.5B` | 506 MB | 全表实测最小（506 MB） |
| chat（对话） | `Qwen3-0.6B` | 610 MB | 最小对话模型（610 MB） |
| embedding（语义检索，需 `TABBY_EMBEDDING_ENABLED=yes`） | `Nomic-Embed-Text` | 139 MB（146,146,432 B） | 两个嵌入模型里较小的一只 |

> 嵌入模型备选：`Jina-Embeddings-V2-Code` 实测 165 MB（172,869,120 B，同为 `Q8_0`），比 Nomic 大；要最小选 Nomic。

对应 `config.toml`（最小测试配置，`serve` 起来即自动下载）：

```toml
[model.completion.local]
model_id = "Qwen2.5-Coder-0.5B"

[model.chat.local]
model_id = "Qwen3-0.6B"

[model.embedding.local]
model_id = "Nomic-Embed-Text"
```

> embedding 槽位默认关（`TABBY_EMBEDDING_ENABLED` 未设），不填 `embedding` 也可；填了则须同时 `TABBY_EMBEDDING_ENABLED=yes`，否则只配不用。

### 4.3 手动预下载（最小一只）

```bash
# 体积最小的一只（补全，506 MB）
tabby download --model Qwen2.5-Coder-0.5B

# 或一次把三槽位都预下好
tabby download --model Qwen2.5-Coder-0.5B
tabby download --model Qwen3-0.6B
tabby download --model Nomic-Embed-Text
```

落盘位置与 `tabby.json`、分片命名见 §2.5；`download` 子命令的实测行为（含缺陷 D1：CWD≠ggml 目录会对已完好模型误判重下）见 §1.6。

### 4.4 体积依据

§4.1/§4.2 的 URL 即注册表 `models.json` 各模型默认下载条目（本库 `tabby download` 实际拉的就是它们，量化一律 `Q8_0`），体积用 `curl -sIL`（跟随 302 到 LFS 真文件）取 `Content-Length`，2026-12-18 实测：

| 模型 ID | 实测体积 |
|---|---|
| `Qwen2.5-Coder-0.5B` | 531,068,128 B（506 MB） |
| `Qwen3-0.6B` | 639,446,688 B（610 MB） |
| `Qwen2.5-Coder-0.5B-Instruct` | 675,710,848 B（644 MB） |
| `StarCoder-1B` | 1,318,591,424 B（1.26 GB） |
| `Qwen2.5-Coder-1.5B` | 1,646,573,056 B（1.57 GB） |
| `Nomic-Embed-Text` | 146,146,432 B（139 MB） |
| `Jina-Embeddings-V2-Code` | 172,869,120 B（165 MB） |

与 §1.6 已记录的「Qwen2.5-Coder-1.5B = 1.6GB」一致（本表实测 1.57 GB）。参数规模取自注册表 `models.json` 的模型名（`Q8_0` 量化约 1.06 B/param）。
