# 专题：模型注册表与下载（registry 同步 → 分片下载 → 完整性校验）

> 主题：Tabby 从「一句 `--model TabbyML/Qwen2.5-Coder-1.5B`」到「磁盘上出现可用 gguf 文件」的完整机制——模型元数据（`models.json`）怎么从远端 registry 拉到本地、分片下载怎么重试与校验、启动期与推理期两条「解析模型路径」的分支到底走哪条。
> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核）。所有文件路径均相对仓库根目录；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范

---

## 0. 结论速览

| # | 结论 | 一句话判据 |
|---|---|---|
| 1 | **没有远端 registry 定时同步**：`models.json` 每次加载模型时现拉，`ModelRegistry::new` 无缓存周期、无 TTL | `crates/tabby-common/src/registry.rs` 里没有 cron 与调度器 |
| 2 | **远端失败才降级读本地**：拉不到 `models.json` 就用上次拉下来的本地副本，两份都失败则 panic | 回退链在 `ModelRegistry::new` 里 |
| 3 | **URL 拼写硬编码**：`https://raw.githubusercontent.com/{registry}/registry-tabby/main/models.json` | `load_remote_registry` |
| 4 | **HTTP 客户端 5 秒超时**：`reqwest::Client` builder 显式 `timeout(5s)` | 防 registry 挂起导致启动卡死 |
| 5 | **分片命名固定**：`model-00001-of-00001.gguf` 起，`GGML_MODEL_PARTITIONED_PREFIX = "model-00001-of-"` | 推理侧靠这个前缀找入口文件 |
| 6 | **下载前先整目录删除**：`fs::remove_dir_all(model_dir)`，`NotFound` 忽略 | 半截文件不残留 |
| 7 | **重试策略**：`ExponentialBackoff::from_millis(100).map(jitter).take(2)` → 每次分片最多 3 次 | `download_model_impl` 循环体 |
| 8 | **临时文件 `.tmp` 后缀 + rename**：校验通过才 `fs::rename` | `download_file` |
| 9 | **完整性判定按分片逐个 SHA256**：`HashChecker::check`，任一不匹配就整模型重新下载 | 校验在 `download_model_impl` 里 |
| 10 | **`prefer_local_file=true` 时跳过下载**，但仅在「全部分片文件已存在」时成立 | 存在性检查按分片索引遍历 |
| 11 | **两个环境变量控制下载域**：`TABBY_DOWNLOAD_HOST`（挑 URL 用）与 `TABBY_HUGGINGFACE_HOST_OVERRIDE`（URL 替换用） | `get_download_host` / `get_huggingface_mirror_host` |
| 12 | **kind 校验在 ModelRegistry 拿到后立刻做**：Completion 模型必须有 `prompt_template`，Chat 必须有 `chat_template`，Embedding 恒通过 | `validate_model_kind` |
| 13 | **启动期与推理期两条独立的模型路径解析**：启动走 `download_model_if_needed`，推理走 `resolve_model_path` + `resolve_prompt_info` | 两条路径各自调 `ModelRegistry::new`，互不感知 |
| 14 | **模型缓存根可重定向**：`TABBY_MODEL_CACHE_ROOT` 优先于 `<TABBY_ROOT>/models` | `path::models_dir` |

---

## 1. 生产视角：怎么用、看到什么

### 1.1 两种真实入口

| 场景 | 入口 | 命令 |
|---|---|---|
| 启动时按需下载（默认） | `tabby serve --model TabbyML/Qwen2.5-Coder-1.5B` | `crates/tabby/src/serve.rs` 的 `load_model` |
| 单独下载 | `tabby download --model TabbyML/Qwen2.5-Coder-1.5B` | `crates/tabby/src/download.rs` 的 `main` |

两者都最终落到 `download_model_impl`。区别在于：前者传 `prefer_local_file=true`（`download_model_if_needed` 里），后者由 CLI 参数决定（默认 `prefer_local_file=false`）。

### 1.2 从命令到磁盘：真实例子

假设你跑：

```
tabby serve --device metal --model TabbyML/Qwen2.5-Coder-1.5B \
            --chat-model TabbyML/Qwen2.5-Coder-1.5B-Instruct \
            --port 9080
```

**你看到的日志序列**（理想路径）：

```
INFO  Loading model from local path ...（若已下载过，走本地加载）
INFO  Checking model integrity..         （分片 SHA256 校验）
INFO  ... 下载进度条（aim_downloader 的 WrappedBar）
```

**最终磁盘形态**：

```
~/.tabby/models/TabbyML/Qwen2.5-Coder-1.5B/
├── tabby.json                        # 元数据副本，由 save_model_info 写入
└── ggml/
    ├── model-00001-of-00002.gguf     # 分片 1
    └── model-00002-of-00002.gguf     # 分片 2
```

**单文件模型**（如 StarCoder-1B）则只有一个 `model-00001-of-00001.gguf`。

### 1.3 失败会看到什么

| 现象 | 原因 | 出口 |
|---|---|---|
| `panic: Failed to fetch model organization <TabbyML>` | 远端 `models.json` 拉不到 **且** 本地副本也不存在 | `ModelRegistry::new` 的双 `unwrap_or_else` 兜底失败 |
| `panic: Invalid model_id <xxx>` | 模型名超过 2 段（含 2 个以上 `/`） | `parse_model_id` |
| `panic: Invalid model_id <xxx/yyy>; please consult ...` | 模型名在 registry 里不存在 | `get_model_info` |
| `bail!("No download URLs available for <...>")` | registry 里这条模型的 `urls` 字段空/缺失，且 `partition_urls` 也空 | `download_model_impl` |
| `Failed to fetch model 'xxx' due to '...'` | `download_model_impl` 返回 `Err` 且 `download_model` 走 `unwrap_or_else(handler)` → panic | `crates/tabby-download/src/lib.rs` |
| 启动卡住后自动恢复 | `models.json` 网络挂起，5 秒超时兜底 → 本地副本 | `reqwest` timeout |

### 1.4 环境变量全景（下载相关）

| 变量 | 作用 | 缺省 |
|---|---|---|
| `TABBY_DOWNLOAD_HOST` | 选 `urls` 数组中 `contains(host)` 的那条 URL | `huggingface.co` |
| `TABBY_HUGGINGFACE_HOST_OVERRIDE` | 命中后把 URL 中的 `huggingface.co` 字符串替换掉 | 未设置 = 不替换 |
| `TABBY_ROOT` | 决定 `models_dir()` 落在哪 | `~/.tabby` |
| `TABBY_MODEL_CACHE_ROOT` | 若设置则覆盖 `<TABBY_ROOT>/models` | 未设置 = 走 `TABBY_ROOT` |
| `TABBY_EMBEDDING_ENABLED` | 控制 embedding 模型是否下载（见 §2.4） | 关 |

### 1.5 一次「换镜像」的最小操作

```bash
# 让下载走自建 HuggingFace 镜像
export TABBY_HUGGINGFACE_HOST_OVERRIDE=my-internal-mirror.example.com
# 并让 URL 筛选命中该镜像
export TABBY_DOWNLOAD_HOST=my-internal-mirror.example.com

tabby download --model TabbyML/Qwen2.5-Coder-1.5B
```

命中后 URL 形如 `https://my-internal-mirror.example.com/TabbyML/.../model-00001-of-00002.gguf`。

---

## 2. 开发视角：调用链、机制与配置

### 2.1 主流程图

```mermaid
flowchart TD
    A[CLI 解析 --model / --chat-model / model.embedding] --> B{LocalModelConfig}
    B --> C[load_model 按配置逐个触发]
    C --> D[download_model_if_needed]
    D --> E{模型文件已存在?}
    E -- 是 --> F[本地加载返回]
    E -- 否 --> G[download_model(prefer_local_file=true)]
    G --> H[parse_model_id 解析 org/name]
    H --> I[ModelRegistry::new]
    I --> J{远端 models.json 拉得到?}
    J -- 是 --> K[写本地 models.json]
    J -- 否 --> L{本地 models.json 存在?}
    L -- 是 --> K
    L -- 否 --> P[panic]
    K --> M[validate_model_kind]
    M --> N[download_model_impl]
    N --> O[filter_download_address 选 URL]
    O --> Q{分片文件全部存在?}
    Q -- 是 + prefer_local --> R[直接返回]
    Q -- 是 + 不 prefer --> S[SHA256 校验]
    S -- 匹配 --> R
    S -- 不匹配 --> T[warn 重新下载]
    Q -- 否 --> T
    T --> U[remove_dir_all 模型目录]
    U --> V[save_model_info 写 tabby.json]
    V --> W[逐分片: 指数退避 3 次 + .tmp + rename]
    W --> X[推理侧 resolve_model_path 找 ggml/model-00001-of-*.gguf]
    X --> Y[llama-server 加载完成]
```

### 2.2 编号白话讲解

1. **入口在 `serve.rs` 的 `load_model`**：`tabby serve` 启动时按 `config.model` 的 `completion / chat / embedding` 三项，逐项匹配 `ModelConfig::Local`，命中就调 `download_model_if_needed`。注意 `embedding` 分支**外面套了 `is_embedding_service_enabled()`**——embedding 服务默认关，所以这个分支多数情况下不会执行。

2. **`download_model_if_needed` 是「启动期」薄壳**：只做一件事——若 `fs::metadata(model)` 存在就走本地加载，否则转 `download_model(model, prefer_local_file=true, Some(kind))`。这里的 `model` 参数是 CLI 给的**原始 model_id 字符串**（如 `TabbyML/Qwen2.5-Coder-1.5B`），可能本身就是路径（`PathBuf::from(model).exists()` 为真时直接加载），也可能需要走 registry。

3. **`parse_model_id` 是 model_id 的唯一解析器**：单段 → 默认 `TabbyML` 组织；两段 → `(parts[0], parts[1])`；超过两段 → panic。这意味着**你不能写 `myorg/suborg/model`** 这种三段式，也不要做 `TabbyML//Model`。

4. **`ModelRegistry::new` 是唯一的元数据装载点**：先 `load_remote_registry`（拉 `raw.githubusercontent.com/{org}/registry-tabby/main/models.json`），失败则 `load_local_registry`（读 `<models_dir>/{org}/models.json`），再失败 panic。关键点：**这里不做任何重试、不做退避**，只靠 `reqwest` 的 5 秒 timeout 兜底。

5. **`validate_model_kind` 是 kind 与元数据的强校验**：`Completion` 必须 `prompt_template` 非空，`Chat` 必须 `chat_template` 非空，`Embedding` 恒通过。校验失败**不 return Err**，而是通过 `context` 附上下文后 `unwrap()` → 进程 panic。这是「模型选错了」的正确信号——启动期就该崩。

6. **`download_model_impl` 的幂等判定**：
   - 先用 `fs::metadata(store_dir/model-0000{i}-of-0000N.gguf)` 逐分片探测存在性，任一缺失 → `model_existed=false`；
   - `model_existed=true` **且** `prefer_local_file=true` → 直接返回；
   - `model_existed=true` 且需要重下 → 逐分片 `HashChecker::check` 对 `sha256` 字段做校验，全部匹配 → 返回；任一不匹配 → warn 后重新下载。
   - `prefer_local_file=false`（CLI `tabby download`）会**强制重下**，无论本地是否已存在。

7. **重下前先 `remove_dir_all`**：这是刻意的——半截下载残留会让推理侧 `get_model_entry_path` 拿到一个不完整的 `.gguf`，llama.cpp 加载时报格式错。所以**下载失败不会留半成品**，要么全删重来，要么保留上一次完整目录。

8. **重试策略的取值**：`ExponentialBackoff::from_millis(100).map(jitter).take(2)`。`take(2)` 意为「最多重试 2 次」，加首次共 3 次。首次等待 ~100ms，二次 ~200ms（jitter 抖动）。**注意这是分片级重试，不是 URL 级**——3 次都失败会 `?` 上抛，`download_model` 的 handler 再 panic 进程。

9. **`download_file` 的临时文件约定**：先写 `<fullpath>.tmp`，用 `HTTPSHandler::get(url, tmp, bar, expected_sha256)` 下载并**边下边校验**（`expected_sha256` 直接传给下载器），成功后才 `fs::rename(tmp, fullpath)`。这保证推理侧 `get_model_entry_path` 永远不会看到 `.tmp`。

10. **URL 筛选的两步法**：
    - `filter_download_address` 先在 `model_info.urls` 里 `find(contains(download_host))`，命中后若设了 mirror host，则 `url.replace("huggingface.co", mirror)`；
    - 若 `urls` 为空数组/缺失，则回退 `partition_urls`（**每个分片独立筛选**，不是先算总地址再切分）。
    - 注意「命中 filter 后 mirror 替换」这个顺序：先挑含 `download_host` 的 URL，再替换 `huggingface.co` 字串。若你的镜像不是 huggingface.co 域名（如 `hf-mirror.com`），那 `replace` 不会命中，**你需要通过 `TABBY_DOWNLOAD_HOST` 直接指向镜像**，而不是靠 override。

11. **推理侧的 `resolve_model_path`**（`crates/llama-cpp-server/src/lib.rs`）：`PathBuf::from(model_id).exists()` 为真 → 视为本地路径，`get_model_entry_path(model_id/ggml)`；否则走 registry 找 `ggml/` 下以 `model-00001-of-` 开头的文件。这与启动期路径**完全独立**——`resolve_prompt_info` 同理，本地时读 `<model_id>/tabby.json`，远端时从 `ModelRegistry` 内存态取。

12. **入口文件定位的双副本**：`registry.rs` 的 `get_model_entry_path` 与 `llama-cpp-server/src/lib.rs` 的 `get_model_entry_path` 是两份独立实现，逻辑一致（找前缀 `model-00001-of-`）。这是「启动期/推理期各走一遍」的副产品——**改前缀常量只改一处不彻底**。

13. **`models_dir()` 的覆盖关系**：`TABBY_MODEL_CACHE_ROOT` 存在则覆盖 `<TABBY_ROOT>/models`；否则走 `TABBY_ROOT`。`TABBY_ROOT` 本身缺省 `~/.tabby`。这三个变量**只在进程启动时被读一次**（`lazy_static`），运行期改环境变量无效。

14. **`ModelInfo` 字段的语义**：`prompt_template`/`chat_template` 是**模板字符串**，由 llama.cpp 的 `build_jinja_prompt` 或类似机制插值；`urls` 是**单文件模型**下载地址数组（多镜像），`partition_urls` 是**分片模型**的地址列表（每个分片一个 `PartitionModelUrl { urls, sha256 }`）。**单文件模型与分片模型不能混用**——`filter_download_address` 走 `urls` 只挑一条，走 `partition_urls` 则逐个。

### 2.3 单一锚点表

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1. CLI 解析模型 ID | 从 `--model` / `--chat-model` / `model.embedding` 收集 model_id 字符串 | `crates/tabby/src/serve.rs` · `load_model` `+0`；`crates/tabby/src/download.rs` · `main` `+0` |
| 2. 启动期按需下载 | 本地存在则直接加载，否则下载 | `crates/tabby/src/services/model/mod.rs` · `download_model_if_needed` `+0` |
| 3. 解析 org/name | 单段→TabbyML；两段→(parts[0], parts[1])；多段 panic | `crates/tabby-common/src/registry.rs` · `parse_model_id` `+0` |
| 4. 拉远端 registry | 5s 超时 GET `{org}/registry-tabby/main/models.json` | `crates/tabby-common/src/registry.rs` · `load_remote_registry` `+0` |
| 5. 回退本地 registry | 远端失败后读 `<models_dir>/{org}/models.json` | `crates/tabby-common/src/registry.rs` · `load_local_registry` `+0` |
| 6. 装载 registry | 远端失败→本地→panic | `crates/tabby-common/src/registry.rs` · `impl ModelRegistry` · `new` `+0` |
| 7. kind 校验 | Completion 需 prompt_template；Chat 需 chat_template；Embedding 恒通过 | `crates/tabby-download/src/lib.rs` · `validate_model_kind` `+0` |
| 8. 下载主流程 | 选 URL → 幂等判定 → 校验/删除/下载/重试 | `crates/tabby-download/src/lib.rs` · `download_model_impl` `+0` |
| 9. 选 URL | `urls` 命中 `download_host` → 替换 mirror；否则走 `partition_urls` | `crates/tabby-download/src/lib.rs` · `filter_download_address` `+0` |
| 10. 下载单分片 | `.tmp` 写 → 校验 → rename | `crates/tabby-download/src/lib.rs` · `download_file` `+0` |
| 11. 元数据落盘 | 写 `<model_dir>/tabby.json` | `crates/tabby-common/src/registry.rs` · `impl ModelRegistry` · `save_model_info` `+0` |
| 12. 老路径迁移 | `ggmlmodel.gguf` → `ggml/model-00001-of-00001.gguf` | `crates/tabby-common/src/registry.rs` · `impl ModelRegistry` · `migrate_legacy_model_path` `+0` |
| 13. 模型路径解析 | 本地路径 or registry 二分支 | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` |
| 14. 入口文件定位 | 找前缀 `model-00001-of-` 的文件 | `crates/llabby-common/src/registry.rs` · `impl ModelRegistry` · `get_model_entry_path` `+0`；`crates/llama-cpp-server/src/lib.rs` · `get_model_entry_path` `+0` |
| 15. 模板解析 | 本地读 `tabby.json`；远端从 registry 内存态 | `crates/llama-cpp-server/src/lib.rs` · `resolve_prompt_info` `+0` |
| 16. 下载域配置 | 缺省 `huggingface.co` | `crates/tabby-download/src/lib.rs` · `get_download_host` `+0`；`get_huggingface_mirror_host` `+0` |
| 17. 模型缓存目录 | `TABBY_MODEL_CACHE_ROOT` > `<TABBY_ROOT>/models` | `crates/tabby-common/src/path.rs` · `models_dir` `+0` |
| 18. embedding 开关 | 关则不下载 embedding | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` |

### 2.4 字段与状态

**`ModelInfo`**（`crates/tabby-common/src/registry.rs` · `struct ModelInfo` `+0`）：

| 字段 | 类型 | 语义 | 缺省 |
|---|---|---|---|
| `name` | `String` | 模型标识（registry 内的 key） | 必填 |
| `prompt_template` | `Option<String>` | Completion 模型必需 | `None` |
| `chat_template` | `Option<String>` | Chat 模型必需 | `None` |
| `urls` | `Option<Vec<String>>` | **单文件模型**下载地址（多镜像） | `None` |
| `sha256` | `Option<String>` | 与 `urls` 配套的完整性校验 | `None` |
| `partition_urls` | `Option<Vec<PartitionModelUrl>>` | **分片模型**下载地址 | `None` |

**`PartitionModelUrl`**（`crates/tabby-common/src/registry.rs` · `struct PartitionModelUrl` `+0`）：

| 字段 | 类型 | 语义 |
|---|---|---|
| `urls` | `Vec<String>` | 该分片的多个镜像地址 |
| `sha256` | `String` | 该分片的校验和 |

**分片文件命名宏**（`crates/tabby-download/src/lib.rs` · 第 64–68 行的 `partitioned_file_name!`）：`model-{:05}-of-{:05}.gguf`，索引从 1 开始，总数 = `urls.len()`。

### 2.5 目录布局

```
<TABBY_ROOT>/                     # 缺省 ~/.tabby
├── config.toml                   # 用户配置
├── models/                       # 或 TABBY_MODEL_CACHE_ROOT
│   └── <org>/
│       ├── models.json           # registry 本地副本（远端拉取失败时兜底）
│       └── <model_name>/
│           ├── tabby.json        # 该模型的元数据副本（save_model_info 写）
│           └── ggml/
│               ├── model-00001-of-0000N.gguf
│               └── model-0000N-of-0000N.gguf
├── events/                       # 事件日志（本篇不涉及）
├── repositories/                 # 仓库克隆（本篇不涉及）
└── index/                        # tantivy 索引（本篇不涉及）
```

### 2.6 分支与必须保持的规则

| 规则 | 依据 | 违反后果 |
|---|---|---|
| **`GGML_MODEL_PARTITIONED_PREFIX` 与 `migrate_model_path` 生成的文件名前缀必须一致** | 前者用于推理侧定位入口文件；后者是迁移老路径时的目标文件名 | 迁移后 `get_model_entry_path` 找不到文件，llama-server 加载 panic |
| **`remove_dir_all(model_dir)` 必须在 `create_dir_all` 之前** | 防止 `fs::create_dir_all` 返回 `AlreadyExists`（若目标存在但空）以外的错误路径 | 半截文件残留，推理侧读到不完整 gguf |
| **`.tmp` 后缀 + rename 必须原子** | 推理侧 `read_dir` 只看 `model-00001-of-*` 前缀，不看 `.tmp`，但下载中断可能同时发生 | 下载到一半的 `.tmp` 被 rename 成正式文件，llama.cpp 报格式错 |
| **`prefer_local_file=true` 与 `HashChecker::check` 必须同时成立才跳过下载** | 单独 `model_existed=true` 不足够——文件可能被本地改动过 | 跳过校验后加载到篡改/损坏的模型文件 |
| **`urls` 与 `partition_urls` 二选一，不混用** | `filter_download_address` 对二者的循环语义不同 | 混用会导致分片数与实际文件数不匹配 |
| **`reqwest::Client` timeout 必须显式设** | 远端 registry 无 SLA，默认无超时会挂住启动 | `tabby serve` 卡在 `load_model`，需 Ctrl-C 才能退出 |

### 2.7 一次真实操作（本机实测，2026-12-22）

```bash
$ ls /Users/vincent/data/tabby/data/models/TabbyML/
Qwen2.5-Coder-1.5B
models.json

$ ls /Users/vincent/data/tabby/data/models/TabbyML/Qwen2.5-Coder-1.5B/ggml/
model-00001-of-00002.gguf
model-00002-of-00002.gguf

$ ls /Users/vincent/data/tabby/data/models/TabbyML/Qwen2.5-Coder-1.5B/
tabby.json
ggml

$ head -c 200 /Users/vincent/data/tabby/data/models/TabbyML/models.json
[{"name":"Qwen2.5-Coder-1.5B","prompt_template":"...",
 "chat_template":"...", "urls":["https://huggingface.co/TabbyML/..."],
 "sha256":"...", "partition_urls":[
   {"urls":["https://huggingface.co/..."], "sha256":"..."},
   {"urls":["https://huggingface.co/..."], "sha256":"..."}]}], ...
```

`models.json` 是**每次启动都会重新拉的**（若网络可用）；本地这份文件的存在让断网时仍能启动（但会拿到上次的元数据，不能反映 registry 后续新增的模型）。

### 2.8 配置与 CLI 参数

| 参数 / 变量 | 来源 | 缺省 | 说明 |
|---|---|---|---|
| `--model` / `--chat-model` | CLI | 无 | model_id 字符串 |
| `--prefer-local-file` | CLI（`tabby download`） | `false` | 已存在则跳过下载 |
| `model.completion` / `model.chat` / `model.embedding` | `config.toml` | `None` | `ModelConfig::Local` 或 `Http` |
| `TABBY_DOWNLOAD_HOST` | env | `huggingface.co` | 从 `urls` 数组选 URL |
| `TABBY_HUGGINGFACE_HOST_OVERRIDE` | env | 未设置 | 替换 URL 中的 `huggingface.co` |
| `TABBY_ROOT` | env | `~/.tabby` | 根目录 |
| `TABBY_MODEL_CACHE_ROOT` | env | 未设置 | 覆盖 `<TABBY_ROOT>/models` |
| `TABBY_EMBEDDING_ENABLED` | env | `no` | 决定 `model.embedding` 是否下载 |

---

## 3. 验证、缺口与后续

### 3.1 代码回核记录（2026-12-22 复核）

- `crates/`、`ee/` 相对旧文档基准 `0f096c276` 零 diff。
- 本篇所有锚点经校验器核对（校验命令见 [UPDATE-SPEC](UPDATE-SPEC.md) §4），结果 ✗ 0、? 0。
- 本机 `/Users/vincent/data/tabby/data` 下的目录结构与本篇 §2.5 描述一致（实测）。

### 3.2 已知缺口

| 项 | 状态 | 说明 |
|---|---|---|
| **`tabby download` 的 `--prefer-local-file` 默认值** | `[待运行验证]` | `crates/tabby/src/download.rs` 的 `main` 直接透传 `args.prefer_local_file`；具体缺省值在 `download.rs` 的 struct 定义里，本篇未展开 |
| **`aim_downloader` 的边下边校验实现细节** | `[推断]` | 从 `HTTPSHandler::get(..., expected_sha256)` 的参数签名推断其在下载过程中逐块校验；实际行为需读 `aim-downloader` 源码 |
| **`models.json` 拉取失败时的进程退出方式** | `[待运行验证]` | 代码走 `unwrap_or_else(panic)`，实测应能触发；但生产环境是否真能复现未验证 |
| **分片模型与单文件模型混用场景** | `[待运行验证]` | 理论上不可能（registry 数据决定），未做混用测试 |
| **`TABBY_HUGGINGFACE_HOST_OVERRIDE` 在非 huggingface 镜像上的行为** | `[推断]` | `replace("huggingface.co", mirror)` 只对 URL 中真含 `huggingface.co` 的情况生效；若镜像是完全不同的域名，replace 不生效——用户应直接改 `TABBY_DOWNLOAD_HOST` |

### 3.3 修改联动清单与源码索引

- **加新的 registry 组织**：改 `parse_model_id` 的默认组织常量（当前硬编码 `TabbyML`），或支持自定义——本篇未涉及。
- **改分片前缀**：`GGML_MODEL_PARTITIONED_PREFIX` + `migrate_model_path` 生成的文件名 + `llama-cpp-server` 的 fallback 前缀，**三处**。
- **改 URL 筛选策略**：`filter_download_address` 是唯一的筛选点；不要散落到别处。
- **改下载重试**：`ExponentialBackoff::from_millis(100).map(jitter).take(2)` 在 `download_model_impl` 的循环体内；改 `take(N)` 改重试次数。

---

*本篇由模型注册表与下载机制的代码路径归纳而成，覆盖从 CLI 到磁盘的完整链路。*
