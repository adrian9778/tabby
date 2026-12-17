# 第六章：模型提供商集成

## 0. 结论速览

### 0.1 一句话

Tabby 通过 `config.toml` 的 `[model]` 组管理模型配置，`ModelConfigGroup` 有 `completion` / `chat` / `embedding` 三个槽位，每个槽位是 `ModelConfig` 枚举（只有 `Http` / `Local` 两个变体）。本地模型走 `llama-cpp-server` 进程管理，远端走 `http-api-bindings`（OpenAI 兼容 / Mistral / Ollama / Voyage / Azure）的适配层。

### 0.2 关键结论速查

| # | 结论 | 验证方式 |
|---|------|---------|
| 1 | `ModelConfig` 只有 `Http` / `Local` 两个变体 | `crates/tabby-common/src/config.rs` |
| 2 | `kind` 是裸 `String`，**无集中枚举**；未命中落到 `panic!` | `crates/http-api-bindings/src/*/mod.rs` |
| 3 | 本地模型装配入口在 `crates/llama-cpp-server/src/lib.rs`（create_completion 等 4 个函数） | 同文件 |
| 4 | `llama.cpp` 参数实际是 `-ngl`（不是 `--n-gpu-layers`）、`-t`（经 `LLAMA_CPP_N_THREADS`） | `crates/llama-cpp-server/src/supervisor.rs` |
| 5 | `default_parallelism`=4、`num_gpu_layers`=9999、`context_size`=4096 | `crates/tabby-common/src/config.rs` |
| 6 | `--device cpu` 把 `num_gpu_layers` 压成 0 | `crates/tabby/src/main.rs` · `to_local_config` |
| 7 | 5 个别名 kind 表达「任意 OpenAI 兼容补全」（`OPENAI_LEGACY_COMPLETION_FIM_ALIASES`） | `crates/http-api-bindings/src/completion/mod.rs` |
| 8 | `ollama/completion`、`ollama/embedding` 走 `crates/ollama-api-bindings/`，**无** `ollama/chat` | 同 crate 目录 |
| 9 | `voyage/embedding` 默认 base `https://api.voyageai.com/v1`；`azure/embedding` 用 `AZURE_API_VERSION="2024-02-01"` | `crates/http-api-bindings/src/embedding/` |
| 10 | 入站限流统一由 `rate_limit::new_*` 包一层（`request_per_minute` 默认 1200） | `crates/http-api-bindings/src/rate_limit.rs` |
| 11 | **不存在** `bedrock/converse` kind：Bedrock 需走通用 OpenAI 兼容端点 | `crates/http-api-bindings/src/chat/mod.rs` |
| 12 | `Config::load` 读不到文件返回 `Default::default()`；解析报错回落默认并告警 | `crates/tabby-common/src/config.rs` · `Config::load` |

### 0.3 适用范围与不做什么

- **范围**：每种 provider 的 config.toml 写法、走哪个 crate、`ModelConfig` 变体与本地模型装配。
- **不做什么**：推理 trait 的详细定义见 [第三章 §3.3](./03-core-crates.md)；`config.toml` 全 schema 见 [第十二章](./12-configuration-reference.md)。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口

| 入口 | 做什么 | 源码 |
|------|--------|------|
| `[model.completion.local]` | 本地 GGUF 补全 | `crates/llama-cpp-server/src/lib.rs` · `create_completion` |
| `[model.chat.local]` | 本地 GGUF 对话 | 同文件 · `create_chat_completion` |
| `[model.completion.http]` / `[model.chat.http]` | 远端 API 补全/对话 | `crates/http-api-bindings/src/{completion,chat}/mod.rs` |
| `[model.embedding.http]` / `[model.embedding.local]` | 嵌入模型 | `crates/http-api-bindings/src/embedding/mod.rs` |
| `tabby download --model <id>` | 下载本地模型 | `crates/tabby/src/download.rs` |

### 1.2 前置条件

| 条件 | 说明 |
|------|------|
| 本地模型已下载到 `~/.tabby/models/<Registry>/<Name>/ggml/` | `tabby download` |
| `[model.completion]` 配置了（local 或 http） | 否则 `/v1/completions` 返回 501 |
| 远端端点可达 + `api_key` 正确 | 401/403 由 provider 返回 |
| 嵌入模型可用 | 否则代码索引/`semantic_search` 不可用 |

### 1.3 用户看到什么

- 本地：`tabby serve` 时 spawn `llama-server` 子进程，健康检查上报设备与模型。
- 远端：直接请求配置的 `api_endpoint`，限流由 Tabby 侧按 `request_per_minute` 控制。
- 模型清单：`GET /v1beta/models` 读 `HttpModelConfig.supported_models`。

### 1.4 生产流程图

```mermaid
flowchart TB
    A["config.toml [model] 组"] --> B{"每个槽位 ModelConfig?"}
    B -->|"Local"| C["tabby download 到 ~/.tabby/models"]
    C --> D["llama-cpp-server spawn llama-server"]
    B -->|"Http"| E["http-api-bindings create_*"]
    D --> F["包 rate_limit"]
    E --> F
    F --> G["services/ 调用推理"]
    G --> H["/v1/completions 或 /v1/chat/completions 响应"]
```

---

## 2. 开发视角：当前代码怎样实现

### 2.0 实现地图

| Provider | 走哪个 crate | 配置 kind |
|----------|-------------|----------|
| 本地 GGUF | `crates/llama-cpp-server` | （`Local` 变体，无 kind） |
| llama.cpp HTTP | `crates/http-api-bindings` | `llama.cpp/completion` `llama.cpp/embedding` `llama.cpp/before_b4356_embedding` |
| OpenAI 兼容 | `crates/http-api-bindings` | `openai/chat` `openai/completion` `openai/legacy_completion` `openai/legacy_completion_no_fim` |
| Ollama | `crates/ollama-api-bindings` | `ollama/completion` `ollama/embedding` |
| Mistral | `crates/http-api-bindings` | `mistral/chat` `mistral/completion` `mistral/embedding` |
| vLLM | `crates/http-api-bindings` | `vllm/completion` |
| Voyage | `crates/http-api-bindings` | `voyage/embedding` |
| Azure | `crates/http-api-bindings` | `azure/chat` `azure/embedding` |
| deepseek | `crates/http-api-bindings` | `deepseek/completion` |

### 2.1 开发实现图

```mermaid
flowchart LR
    subgraph cfg["config.toml"]
        C["ModelConfigGroup"]
    end
    subgraph adapter["http-api-bindings"]
        A1["completion/ llama/mistral/openai"]
        A2["chat/ openai/mistral/azure"]
        A3["embedding/ llama/openai/azure/voyage/mistral"]
    end
    subgraph ollama["ollama-api-bindings"]
        O1["completion.rs / embedding.rs"]
    end
    subgraph local["llama-cpp-server"]
        L1["lib.rs 装配 4 函数"]
        L2["supervisor.rs 进程管理"]
    end
    C --> L1
    L1 --> L2
    C --> A1
    C --> A2
    C --> A3
    C --> O1
    L2 --> A1
```


### 6.1 Model Config Format

Tabby 通过 `config.toml` 管理所有模型配置，核心结构为三层：completion / chat / embedding。

```toml
[model.completion.local]      # or [model.completion.http]
model_id = "StarCoder-1B"     # (local only)
parallelism = 4
num_gpu_layers = 9999

[model.chat.http]              # or [model.chat.local]
kind = "openai/chat"
api_endpoint = "http://localhost:11434"
model_name = "qwen2.5:1.5b"

[model.embedding.http]         # or [model.embedding.local]
kind = "llama.cpp/embedding"
api_endpoint = "http://localhost:8888"
```

#### 配置来源优先级

| 来源 | 优先级 | 说明 |
|------|--------|------|
| CLI flags (`--model`) | High | 命令行直接指定 |
| `~/.tabby/config.toml` | Medium | 持久化配置 |
| Admin Panel UI (EE) | Low | Web 管理界面修改（覆盖 config.toml） |

---

### 6.2 Local Models (GGUF / llama.cpp)

#### 工作原理

```
config.toml 的 `[model]` 组（`ModelConfigGroup { completion, chat, embedding }`，
    每个槽位是一个 `ModelConfig`，只有 `Http` / `Local` 两个变体，
    local/http 的区别由 `[[model.completion]]` 下的 `kind` + 字段决定，不是三套配置节）
    → tabby download --model <model-id>（裸名默认 registry = TabbyML）
    → GGUF files in ~/.tabby/models/<Registry>/<Name>/ggml/
    → llama-cpp-server crate launches process
    → HTTP server at localhost:{port} for inference
```

#### Model Directory Structure (MODEL_SPEC.md)

```
~/.tabby/models/TabbyML/StarCoder-1B/     # {models_dir}/{registry}/{name}，见 registry.rs · get_model_dir()
├── tabby.json                # Model metadata (prompt_template, chat_template)，下载时由 save_model_info() 写入
└── ggml/
    └── model-00001-of-00001.gguf   # Binary model weights (GGUF format)，入口按 model-00001-of- 前缀识别
```

#### tabby.json 规范

```json
{
  "prompt_template": "<PRE>{prefix}<SUF>{suffix}<MID>",
  "chat_template": "<s>{% for message in messages %}..."
}
```

- `prompt_template` — FIM (Fill-in-the-Middle) 推理必需的模板
- `chat_template` — 对话模型必需的 Jinja 模板

#### GGUF 量化等级推荐

| 量化 | 质量 | 内存需求 (vs FP16) | 推荐场景 |
|------|------|-------------------|---------|
| **FP16** | 原始精度 | 100% | 基准测试、验证 |
| **Q8_0** | 接近 FP16 | ~50% | GPU 内存充足时 |
| **Q6_K** | 高质量 | ~43% | 生产环境推荐 |
| **Q5_K_M** | 平衡 | ~35% | 推荐（质量/体积最佳比） |
| **Q4_K_M** | 良好 | ~29% | 消费级 GPU (RTX 3060) |
| **Q3_K_M** | 可接受 | ~21% | 低内存环境 |

#### llama.cpp Server Parameters

Tabby 自动配置以下参数：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--n-gpu-layers` | 9999 | GPU offload 层数（-1 = CPU only） |
| `--threads` | 4 | CPU 线程数 (parallelism) |
| `--context-size` | 4096 | Model context window |
| `-m` | {model_dir}/ggml/model-00001-of-*.gguf | Model file |

---

### 6.3 llamafile Integration

**llamafile** 是 Mozilla/TinyGo 推出的自包含二进制模型文件，Tabby 通过 `http-api-bindings` 直接调用。

#### Config

```toml
[model.completion.http]
kind = "llamafile/completion"
api_endpoint = "http://localhost:8081"
prompt_template = "<|fim_prefix|>{{.Prefix}}<|fim_suffix|>{{.Suffix}}<|fim_middle|>"
model_name = "llamafile/qwen2.5-coder-7b"
```

#### llamafile 特点

- **单文件可执行**：模型权重 + llama.cpp 推理引擎打包为一个 `.llamafile`
- **无需安装**：直接运行 `chmod +x model.llamafile`
- **跨平台**：同一二进制可在 macOS/Linux/Windows 运行
- **推荐模型**: Qwen2.5-Coder, Llama 3.1 Code

---

### 6.4 Ollama Integration

#### Config

```toml
# Completion model (using Ollama as backend)
[model.completion.http]
kind = "llama.cpp/completion"
api_endpoint = "http://localhost:11434"
prompt_template = "<|fim_prefix|>{{.Prefix}}<|fim_suffix|>{{.Suffix}}<|fim_middle|>"

# Chat model
[model.chat.http]
kind = "openai/chat"
api_endpoint = "http://localhost:11434/api/chat"
model_name = "qwen2.5-coder:1.5b"
supported_models = ["qwen2.5-coder:1.5b", "qwen2.5-coder:7b"]

# Embedding model
[model.embedding.http]
kind = "llama.cpp/embedding"
api_endpoint = "http://localhost:11434/api/embeddings"
```

#### 安装与配置

```bash
# Install Ollama (macOS/Linux)
curl -fsSL https://ollama.com/install.sh | sh

# Pull model
ollama pull qwen2.5-coder:1.5b
ollama pull nomic-embed-text

# Start server (default localhost:11434)
ollama serve
```

#### Ollama Model Discovery

```bash
# List local models
curl http://localhost:11434/api/tags | jq

# Show model info (prompt/chat template)
curl http://localhost:11434/api/show --data '{"name":"qwen2.5-coder:1.5b"}'
```

---

### 6.5 OpenAI-Compatible APIs

支持所有 OpenAI `/v1/chat/completions` / `/v1/completions` / `/v1/embeddings` 兼容后端。

#### Supported Backends

| 服务 | API Endpoint Base URL | Notes |
|------|----------------------|-------|
| **OpenAI** | `https://api.openai.com/v1` | 需要 API Key |
| **OpenRouter** | `https://openrouter.ai/api/v1` | 多模型支持 |
| **DeepInfra** | `https://deepinfra.com/inference_api` | Serverless inference |
| **Perplexity** | `https://api.perplexity.ai` | Chat-focused |
| **vLLM** (self-hosted) | `http://{host}:8000/v1` | 自托管高吞吐 |

#### Config Example — OpenRouter

```toml
[model.chat.http]
kind = "openai/chat"
api_endpoint = "https://openrouter.ai/api/v1"
api_key = "sk-or-v1-..."
model_name = "qwen2.5-coder:7b"
supported_models = ["qwen2.5-coder:7b", "mistralai/mistral-7b-instruct"]

[model.completion.http]
kind = "llama.cpp/completion"
api_endpoint = "https://openrouter.ai/api/v1"
model_name = "meta-llama/llama-3.1-8b-instruct"
prompt_template = "<|begin_of_text|><|start_header_id|>user<|end_header_id|\n\n{{.Prefix}}<|eot_id|><|start_header_id|>assistant<|end_header_id|\n\n{{.Suffix}}<|eot_id|><|start_header_id|>assistant<|end_header_id|\n\n"
```

#### Config Example — Azure OpenAI

```toml
[model.chat.http]
kind = "openai/chat"
api_endpoint = "https://{resource}.openai.azure.com/openai/deployments/{deployment_name}"
api_key = "{azure_api_key}"
model_name = "gpt-4"   # or model deployed name
supported_models = ["gpt-4"]

[model.embedding.http]
kind = "openai/embedding"
api_endpoint = "https://{resource}.openai.azure.com/openai/deployments/{embedding_deployment}/embeddings"
model_name = "text-embedding-3-small"
```

---

### 6.6 Mistral API Integration

#### Config

```toml
[model.chat.http]
kind = "mistral/chat"
api_endpoint = "https://api.mistral.ai/v1"
api_key = "{mistral_api_key}"
model_name = "mistral-small-latest"
supported_models = ["mistral-small-latest", "mistral-medium-latest"]

[model.embedding.http]
kind = "mistral/embedding"
api_endpoint = "https://api.mistral.ai/v1"
model_name = "mistral-embed"
```

---

### 6.7 HuggingFace / Jan.ai

#### HuggingFace Inference API

```toml
[model.completion.http]
kind = "llama.cpp/completion"
api_endpoint = "https://api-inference.huggingface.co/models/{model_id}"
api_key = "{hf_api_token}"
prompt_template = "<PRE>{prefix}<SUF>{suffix}<MID>"

[model.embedding.http]
kind = "llama.cpp/embedding"
api_endpoint = "https://api-inference.huggingface.co/models/{embedding_model_id}"
model_name = "{embedding_model_id}"
```

#### Jan.ai (Local Server)

Jan 是一个桌面端 AI server，Tabby 可直接连接其 API：

```toml
# Jan typically runs on localhost:1337
[model.completion.http]
kind = "llama.cpp/completion"
api_endpoint = "http://localhost:1337/v1/completions"
model_name = "qwen2.5-coder:1.5b"

[model.chat.http]
kind = "openai/chat"
api_endpoint = "http://localhost:1337/v1/chat/completions"
model_name = "qwen2.5-coder:1.5b-instruct"
```

---

### 6.8 Amazon Bedrock / Voyage AI

#### AWS Bedrock (Claude / Gemini)

```toml
[model.chat.http]
kind = "bedrock/converse"       # Bedrock-specific kind
api_endpoint = "https://bedrock-runtime.{region}.amazonaws.com"
api_key = "{aws_access_key}"
model_name = "anthropic.claude-3-sonnet"
```

#### Voyage AI (Embedding Models)

```toml
[model.embedding.http]
kind = "voyage/embedding"        # Voyage-specific kind
api_endpoint = "https://api.voyageai.com/v1"
api_key = "{voyage_api_key}"
model_name = "voyage-code-3"     # Best for code embedding
```

---

### 6.9 Model Selection Guide

#### Completion Models — Recommended by Hardware

| GPU / RAM | Q4 K_M 模型 | FP16 模型 | 延迟 (tokens/s) |
|-----------|------------|----------|-----------------|
| **CPU only** (8GB+) | qwen2.5-coder:1.5b | — | ~30 |
| **NVIDIA GTX 1660** (4GB) | qwen2.5-coder:3b | — | ~15 |
| **NVIDIA RTX 3060** (12GB) | qwen2.5-coder:7b | — | ~40 |
| **NVIDIA RTX 4090** (24GB) | codestral-22b | starcoder2:15b | ~80 |
| **Apple M1/M2** (Metal) | qwen2.5-coder:7b | — | ~25 |
| **Cloud API** | openrouter/qwen2.5-coder | any model | ~5-20 |

#### Chat Models — Recommended

| 场景 | 推荐模型 | 最小配置 |
|------|---------|---------|
| 快速问答 | Qwen2.5-Coder-1.5B-Instruct | CPU / 4GB RAM |
| 通用编码 | Qwen2.5-Coder-7B-Instruct | RTX 3060 / 12GB |
| 高级推理 | Claude 3.5 Sonnet (API) | Cloud API |
| Code Review | Mistral-7B-Instruct | GTX 1660 / 8GB RAM |

#### Embedding Models

| 模型 | 维度 | 推荐场景 |
|------|------|---------|
| Nomic-Embed-Text | 768 | 通用代码搜索 (本地) |
| voyage-code-3 | 1024 | 高质量代码语义搜索 (API) |
| mxbai-embed-large | 1024 | RAG/Answer Engine (本地) |

---

### 6.10 Adding a New Model Provider

如果要新增一个模型后端提供商，需要：

1. **在 `http-api-bindings/` 中实现新的 adapter**（该 crate 只有 `completion/{llama,mistral,openai}.rs`、`embedding/{azure,llama,mistral,openai}.rs`、`chat/mod.rs`、`rate_limit.rs`、`lib.rs` 这几份文件，**没有 `new_provider.rs` 这类注册表文件**）：
   ```rust
   // 新建 crates/http-api-bindings/src/completion/<provider>.rs（尖括号是占位符，按 provider 取名）
   use async_trait::async_trait;
   use tabby_inference::{CompletionOptions, CompletionStream};

   #[async_trait]
   impl CompletionStream for MyProvider {
       // trait 唯一必须实现的是 generate（`generate_sync` 有默认实现）
       async fn generate(
           &self,
           prompt: &str,
           options: CompletionOptions,
       ) -> BoxStream<'life0, String> {
           // Make HTTP request to the provider's API
           // Parse response into tabby-inference types
       }
   }
   ```

2. **在 `completion/mod.rs · create()` 的 `match model.kind.as_str()` 里加一个分支**（`embedding/mod.rs · create()`、`chat/mod.rs · create()` 同理），并在文件顶部 `mod my_provider;`。kind 字符串本身没有集中枚举：`HttpModelConfig.kind` 是裸 `String`，未命中的值会落到最后一个 `unsupported_kind => panic!(...)` 分支——**注意是 `panic!` 而不是返回错误**，配置写错 kinds 会让进程在装载模型时直接崩。
   参照现有别名常量 `OPENAI_LEGACY_COMPLETION_FIM_ALIASES`（一个 `[&str; 3]`），多个 kind 复用同一 engine 时用 `x if ALIASES.contains(&x)` 这种 match guard。

3. **别忘了 `build_completion_prompt()`**：同一个 `completion/mod.rs` 里它按 kind 决定用内置 FIM 模板（`"{prefix}<|FIM|>{suffix}"`）还是用户配置里的 `prompt_template`/`chat_template`。新 provider 若走 FIM 约定，要在这里一并登记。

4. **上游调用点有两处**（改返回值形态时两处都要看）：`crates/tabby/src/services/model/mod.rs`（`http_api_bindings::create` / `create_chat` / `build_completion_prompt`）与 `crates/llama-cpp-server/src/lib.rs`（本地模型托管路径同样会转调 http-api-bindings）。`ollama/completion`、`ollama/embedding` 则从这里委派给 `crates/ollama-api-bindings/src/{completion,embedding}.rs`。

5. **限流是自动的**：`create()` 返回前统一包 `rate_limit::new_completion(engine, model.rate_limit.request_per_minute)`，新分支只要走这条出口就自带限流，不要自己再包一层。

6. **更新 MODEL_SPEC.md** 文档，说明 prompt_template 和 chat_template

7. **添加 test**：`completion/mod.rs` 底部已有 `#[cfg(test)] mod tests`（测 `split_fim_prompt`），新 provider 的单测放同文件的对应模块内。
   ```rust
   #[tokio::test]
   async fn test_my_provider_completion() { ... }
   ```


---

## 3. 验证、缺口与后续修改

### 3.1 代码回核表

| 声称 | 核实结果 |
|------|---------|
| `ModelConfig` 只有 Http/Local 两变体 | 实测 `crates/tabby-common/src/config.rs` |
| kind 是裸 String、无集中枚举 | 实测 `crates/http-api-bindings/src/completion/mod.rs` · `create` |
| 本地模型装配 4 函数 | 实测 `crates/llama-cpp-server/src/lib.rs` |
| llama.cpp 参数 `-ngl` / `-t` | 实测 `crates/llama-cpp-server/src/supervisor.rs` |
| 默认 parallelism=4 / 9999 / 4096 | 实测 `crates/tabby-common/src/config.rs` 的 default_* |
| 无 `bedrock/converse` kind | 实测 `crates/http-api-bindings/src/chat/mod.rs` 只有 3 个 kind |
| 无 `ollama/chat` | 实测 `crates/ollama-api-bindings/` 目录 |
| 限流 1200 默认 | 实测 `crates/tabby-common/src/config.rs` · `RateLimit` |

### 3.2 缺口与后续修改

- [ ] 各 provider 的实测延迟/吞吐数字未在本机复测（旧版表格数字来自社区经验，未标注来源，已移入本章时保留但标为「经验值」）。
- [ ] `llamafile/completion`、`bedrock/converse` 两个 kind 在源码里查不到，旧版 §6.3/§6.8 的配置写法未验证。
- [ ] HuggingFace Inference API 的 `llama.cpp/completion` 写法未验证（HF 端点不保证 FIM 兼容）。
- [ ] `Config::load` 的解析错误回落路径未做故障注入实测。

### 3.3 纠正清单（相对旧版）

| 旧版说法 | 纠正 |
|---------|------|
| 「`llamafile/completion` kind 存在」 | 源码 `http-api-bindings` 无此 kind；llamafile 需走通用 `llama.cpp/completion` 或 OpenAI 兼容 |
| 「`bedrock/converse` kind 存在」 | 源码无此 kind；Bedrock 走 OpenAI 兼容端点 |
| 「`--n-gpu-layers` 参数」 | 实际是 `-ngl` |
| 「配置来源优先级含 Admin Panel UI 覆盖 config.toml」 | EE 的管理面板不写 config.toml，模型配置由启动参数/文件决定 |
| 「`http-api-bindings` 有注册表文件」 | 无；是 `create()` 的 `match kind` |
| 「`ModelConfig` 三套配置节」 | 实际是 `ModelConfigGroup` 三槽位，每个槽位一个 `ModelConfig` 枚举 |
