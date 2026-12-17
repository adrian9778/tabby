# 第十三章：测试与评估

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。范围：Rust 单元/集成测试、golden 快照测试、前端 vitest/mocha、Python 评估（tabby-eval / tabby-loadtest / prompt-rewrite-eval）、CI 工作流、覆盖率门禁。

## 0. 结论速览

**一句话**：Tabby 的测试是「Rust 单元/文档测试 + 两个真实启动服务器的 golden 快照回归 + 前端 vitest / IDE agent mocha + 三个独立的 Python 评估/压测脚本 + GitHub Actions 驱动」的混合体；仓库里**没有** `[[bench]]` 基准、**没有** Playwright / `test:e2e`，golden 测试依赖真实模型文件与 GPU/CPU 设备，跑通它们需要先构建 `tabby` 二进制并下载模型。

**关键结论表**（每行结论均经实测核实）：

| # | 结论 | 实测依据 |
|---|------|---------|
| 1 | Rust workspace 共 **19** 个 crate（`crates/*` 15 + `ee/*` 4），版本 `0.33.0-dev.0` | `Cargo.toml` members 段实测 19 项 |
| 2 | **没有** `[[bench]]` 目标，仓库内无任何 `benches/` 目录 | `ls` 全仓 `benches/` 为空 |
| 3 | 集成测试目录仅 `crates/tabby/tests/`（goldentests.rs、goldentests_chat.rs）与 `crates/sqlx-migrate-validate/tests/` | `ls` 实测 |
| 4 | `crates/tabby/Cargo.toml` **没有** `[[test]]` 显式段；golden 测试靠 Cargo 从 `tests/` 自动发现 | `grep '\[\[test\]\]'` 实测为空 |
| 5 | golden 测试共 **4** 个函数（completions 2 + chat 2），依赖 `snapshots/` 下 **7** 个 `.snap` 快照 | `grep 'async fn run'` + `ls snapshots` |
| 6 | golden 测试会**真实启动 `tabby serve`**（`--no-webserver --port 9090`）并下载模型（StarCoder-1B / Mistral-7B），需 metal(Apple Silicon)/cpu 设备 | `goldentests.rs` · `initialize_server` `+0` |
| 7 | `ee/tabby-db/src/` 有 **14** 处 `#[cfg(test)]`、**29** 个 `#[test]`/`#[tokio::test]`，**0** 个 `#[sqlx::test]`（用 `DbConn::new_in_memory`/`new_blank` 建内存库） | `grep -c` 实测 |
| 8 | 迁移安全测试集中在 `ee/tabby-db/src/migration_tests.rs` · `test_repository_migration_0029` `+0` 与 `crates/sqlx-migrate-validate` | `anchor.py offset` |
| 9 | 前端 `ee/tabby-ui` 用 **vitest**（`"test": "vitest run"`），测试文件在 `ee/tabby-ui/test/` 共 **5** 个；`src/` 下无 `.test.tsx` | `find` + `package.json` |
| 10 | IDE agent `clients/tabby-agent` 用 **mocha**（非 vitest），`src/**/*.test.ts` 共 **14** 个（13 个在 `codeCompletion/postprocess/`） | `.mocharc.js` + `find` |
| 11 | `python/tabby-eval/` 只剩 `modal/`，入口是 `predict.py` · `main` `+0`；`tabby/` 包、独立打分脚本**不存在** | `ls -R` + 读 `predict.py` |
| 12 | `python/tabby-loadtest/` 是 Modal + k6 压测；`record.csv` 有 **58** 行历史，覆盖 T4/A10G/A100 × 6 个模型 | `wc -l` + `cut` |
| 13 | CI 有 **16** 个 workflow；测 Rust 的是 `test-rust.yml`（`RUST_TOOLCHAIN=1.82.0`），前端是 `test-pnpm.yml`，插件是 `test-intellij.yml` | `ls .github/workflows/` |
| 14 | 覆盖率门禁在 `codecov.yml`：project `threshold: 0%`、patch `target: 75%`；**没有** `require_ci_to_pass` | 读 `codecov.yml` |
| 15 | 根 `Makefile` 只有 `fix / fix-ui / update-ui / update-db-schema / dev / bump-* / update-*`，**没有** `test` / `build` 目标 | 读 `Makefile` |

## 1. 生产视角：实际怎么用、会得到什么

> 大白话：这一节回答「开发/运维平时怎么把测试跑起来，跑完能看到什么」。Rust 测试要先把 `tabby` 二进制构建出来（golden 测试要真实服务器），Python 侧是三个彼此独立的脚本，各有各的环境变量和入口。

### 1.1 跑 Rust 测试

`crates/tabby/Cargo.toml` 的 `[features]` 段（实测）：`default = ["ee", "llama-cpp-server/binary"]`，另有 `ee / cuda / rocm / vulkan / static-ssl / prod`。**community build**（去掉 EE）用 `--no-default-features`。

| 目的 | 命令 | 实测要点 |
|------|------|---------|
| 全 workspace 测试 | `cargo test --all-targets --all-features` | 会触发 golden 测试（需模型下载 + 设备） |
| 单 crate 单元测试 | `cargo test -p tabby-common` | 配置解析等，`config.rs` 内 `mod tests` |
| 服务层单测 | `cargo test -p tabby --lib` | 即 CI `tests` job 第三步，覆盖 `src/` 12 个测试 |
| community build 测试 | `cargo test --bin tabby --no-default-features` | 即 CI `tests` job 第二步 |
| 文档测试 | `cargo test --doc` | 即 CI `tests` job 第一步 |
| golden completions | `cargo test -p tabby --test goldentests` | 见 2.2，需 `target/debug/tabby` + StarCoder-1B |
| golden chat | `cargo test -p tabby --test goldentests_chat` | 见 2.2，需 Mistral-7B |
| 迁移校验 | `cargo test -p sqlx-migrate-validate` | `tests/validate.rs` 4 个用例 + 4 组迁移 fixture |

> ⚠️ 注意：`crates/tabby/Cargo.toml` 中**没有** `[[test]]` 段（实测 `grep` 为空）。golden 测试是 Cargo 按惯例从 `crates/tabby/tests/` 目录**自动发现**的，`--test goldentests` / `--test goldentests_chat` 直接引用目录下文件名。

### 1.2 跑前端与 IDE agent 测试

| 区域 | 命令 | 实测说明 |
|------|------|---------|
| Admin 面板 | `cd ee/tabby-ui && pnpm test` | `"test": "vitest run"`，无独立 vitest 配置文件（用默认 + next 配置），5 个测试文件 |
| IDE agent | `cd clients/tabby-agent && pnpm test` | `"test": "mocha"`，`.mocharc.js` 的 `spec: ["src/**/*.test.ts"]` + ts-node |
| 一键 | `pnpm test`（仓库根） | `"test": "turbo test"`，按 turbo 管道跑各包 |
| CI 前端入口 | `.github/workflows/test-pnpm.yml` | 仅 PR 触发，`clients/**` + `ee/tabby-ui/**` 变更，顺序 `pnpm lint / test / build` |

### 1.3 跑 Python 评估：`python/tabby-eval/`

目录实测只有 `modal/`（`predict.py` 209 行 + 自动生成的 `tabby_python_client/`）。**没有** README、`tabby/` 包、独立打分脚本。入口是 Modal 的 `local_entrypoint`：

```bash
# 部署到 Modal 并跑一批补全预测（main 是 Modal local_entrypoint）
modal run python/tabby-eval/modal/predict.py --language python --files data.jsonl,more.jsonl
```

- `predict.py` · `main` `+0`：读 `./data/{model_name}/{language}/{file}` 的 JSONL；每行取 `prompt`（若有 `crossfile_context.text` 则拼在其前）作为 `raw_prompt`；每 30 行一批 `asyncio.gather` 并发调 `v1/completion`；成功写回 `prediction` 列、失败写 `error` 列（**就地覆盖原文件**）；日志追加到 `./modal/log.txt`。
- 走的是 `CompletionRequest(debug_options=DebugOptions(raw_prompt=prompt))`（`predict.py` · `complete` `+0`），即**直接投喂完整 prompt**，不让服务端拼。
- 打分（pass@k / exact match / nll）**不在仓库内**，需离线基于回写列自行计算。

### 1.4 跑压测：`python/tabby-loadtest/`

目录实测 `README.md / loadtest.js / record.csv / run.sh / server.py`。`run.sh` 编排：`modal deploy server.py` → 轮询 `/v1/health` 至 200 → `k6 run loadtest.js` → 指标追加 `record.csv`；用 `dichotomic_search` 对并发上限做二分搜索。

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `GPU_CONFIG` | `T4` | 也可 `A10G` / `A100`，`server.py` 传给 `@stub.function(gpu=...)` |
| `MODEL_ID` | `TabbyML/StarCoder-1B` | 构建期 `tabby download --model $MODEL_ID` |
| `PARALLELISM` | `4` | `allow_concurrent_inputs` + `serve --parallelism` |
| `TABBY_API_HOST` | `https://wsxiaoys--tabby-server-loadtest-app.modal.run`（run.sh 内） | 压测目标地址，README 要求按部署改 |

镜像：`tabbyml/tabby:0.6.0`（`server.py` · `IMAGE_NAME`），清空 `ENTRYPOINT`；函数内 `tabby serve --port 8000 --device cuda --parallelism $PARALLELISM`，轮询就绪后 `return asgi_proxy(...)`。

k6 阈值（`loadtest.js`，注释标明对 StarCoder-1B + T4 校准）：`http_req_failed rate<0.001`；`med/avg<1800ms`、`p(90)<2500ms`、`p(95)<3000ms`。payload 是固定 Python `binarySearch` prefix，每 VU `sleep(0.5)`。

`record.csv`（59 行 = 表头 + **58** 行）历史分布（实测 `cut`）：

| GPU | 行数 | 覆盖模型 |
|-----|------|---------|
| A100 | 31 | CodeLlama-7B/13B、DeepseekCoder-1.3B/6.7B、StarCoder-1B/3B |
| A10G | 17 | StarCoder-1B/3B、DeepseekCoder-1.3B/6.7B |
| T4 | 10 | StarCoder-1B/3B、DeepseekCoder-1.3B |

仓库内**没有** RTX 4090 的测量记录。

### 1.5 跑 prompt 重写评估：`experimental/prompt-rewrite-eval/`

目录实测 `README.md / dashboard.py / eval.toml / evaluator.py / requirements.txt`。入口是 `python evaluator.py`（`evaluator.py` · `main` `+0`；**不是** README 里写的 `evaluation.py`——那是个笔误，实际文件名 `evaluator.py`）。`eval.toml` 五个字段（实测）：

| 字段 | 示例值（eval.toml 实测） | 作用 |
|------|------------------------|------|
| `tabby_path` | `/home/jiachen/workspace/tabbyml/tabby/target/debug/tabby` | tabby 二进制路径 |
| `index_repo_url` | `https://github.com/huggingface/transformers` | 被索引的仓库（写进 `~/.tabby/config.toml` + `experimental.enable_prompt_rewrite=true`） |
| `sample_repo_url` | `https://github.com/huggingface/transformers` | 生成请求的仓库（用独立 `TABBY_ROOT=~/.tabby/eval_sample` 索引） |
| `language` | `python` | 生成补全段用的语言 |
| `prompt_count` | `10` | 生成的补全段数量 |

流程（`evaluator.py` 实测）：`index()` 写 `~/.tabby/config.toml` 并跑 `tabby scheduler --now`；`generate_completion_segments()` 读 sample 仓库 `dataset/*.jsonl`，随机挑光标位置、前后各 10 行生成 `{prefix, suffix}`；`rewrite_prompt()` 拉起 `tabby serve --model TabbyML/T5P-220M` 把各段 POST 到 `/v1/completions`；prompt 事件落盘到 `~/.tabby/events/` 日切 jsonl，用 `streamlit run dashboard.py` 按语言浏览最近 prompt（无 `results.json`，不落单独文件）。

### 1.6 CI 触发与门禁

| workflow | 触发 | 跑什么 |
|----------|------|--------|
| `test-rust.yml` | push `main` + PR，路径 `Cargo.toml/Cargo.lock/crates/ee`（排除 `ee/tabby-ui`） | `tests`(仅 PR): `cargo test --doc` → `--bin tabby --no-default-features` → `--bin tabby --lib`；`coverage`: `cargo llvm-cov --bin tabby --lib --lcov` + codecov 上传 |
| `test-pnpm.yml` | 仅 PR，路径 `clients/**` + `ee/tabby-ui/**` | `pnpm install` → `lint` → `test` → `build` |
| `test-intellij.yml` | 仅 PR，路径 `clients/tabby-agent/**` + `clients/intellij/**` | JDK 17 + Node 18 + pnpm 9，gradle test |
| `codecov.yml` | 门禁 | project `threshold: 0%`；patch `target: 75%`、`threshold: 0%`（无 `require_ci_to_pass`） |

```mermaid
flowchart LR
    A[改代码] --> B{改了什么}
    B -- crates/ ee/ Cargo.toml --> C[test-rust.yml]
    B -- clients/ ee/tabby-ui/ --> D[test-pnpm.yml]
    B -- clients/intellij/ --> E[test-intellij.yml]
    C --> F[cargo test --doc]
    C --> G[cargo test --bin tabby --no-default-features]
    C --> H[cargo test --bin tabby --lib]
    C --> I[cargo llvm-cov --bin tabby --lib --lcov]
    D --> J[pnpm lint / test / build]
    E --> K[gradle test]
    I --> L{覆盖率}
    L -- patch >= 75% --> M[通过]
    L -- patch < 75% --> N[门禁失败]
```

## 2. 开发视角：当前代码怎样实现

> 大白话：这一节回答「测试代码放在哪、fixture 怎么搭、golden 测试怎么跑起来、前端怎么跑」。核心是两类：Rust 侧「单元 `mod tests` + 真实服务器 golden 快照」，前端侧「vitest 组件/工具测试 + mocha agent 单测」。

### 2.1 Rust 测试代码分布

| 层 | 位置 | 实测 |
|----|------|------|
| 单元测试 | 各 crate 内 `#[cfg(test)] mod tests` | `crates/tabby/src/` 有 12 个 `#[test]`/`#[tokio::test]`、5 个 `#[cfg(test)]` 文件；`tabby-common` 16、`tabby-index` 14、`tabby-inference` 4 |
| 服务层 mock | `crates/tabby/src/services/completion.rs` · `struct MockCodeSearch` `+0` | 567 行 `#[cfg(test)] mod tests`，`test_completion_service` `+0`（622 行） |
| 配置解析 | `crates/tabby-common/src/config.rs` · `mod tests` | 8 个 `#[test]` |
| 集成/golden | `crates/tabby/tests/goldentests.rs`、`goldentests_chat.rs` | 自动发现，见 2.2 |
| DB 单测 | `ee/tabby-db/src/`（14 处 `#[cfg(test)]`、29 个测试函数） | 用 `DbConn::new_in_memory`（lib.rs `+0`），见 2.3 |
| 迁移安全 | `ee/tabby-db/src/migration_tests.rs` · `test_repository_migration_0029` `+0`；`crates/sqlx-migrate-validate/tests/validate.rs` | 见 2.3 |

### 2.2 Golden 测试怎么跑（重点）

`goldentests.rs` / `goldentests_chat.rs` 的机制（读源码实测）：

1. `workspace_dir()` 用 `cargo locate-project --workspace` 定位仓库根，`tabby_path()` 取 `target/debug/tabby`；
2. `initialize_server()` 启动 `tabby serve --model TabbyML/StarCoder-1B`（chat 用 `--chat-model TabbyML/Mistral-7B`）`--no-webserver --port 9090`（chat 同 9090），`kill_on_drop(true)`；`--device metal`（Apple Silicon）/`cpu`；
3. `wait_for_server()` 轮询 `http://127.0.0.1:9090/v1/health` 直到 200；
4. `golden_test()` 先发一次请求取响应文本（`eprintln` 调试），再发第二次请求把 JSON 交给 `insta::assert_yaml_snapshot!`，`.id` 字段重写为 `"test-id"`（消抖动）；chat 侧则用 `reqwest_eventsource` 逐 chunk 拼 `content`；
5. 快照落在 `crates/tabby/tests/snapshots/`（**7** 个 `.snap`）。

4 个测试函数（`grep 'async fn run'` 实测）：

| 函数 | 设备 | 断言 |
|------|------|------|
| `goldentests.rs` · `run_golden_tests` `+0` | `metal`（`cfg(target_os=macos, target_arch=aarch64)`） | 2 个 python 补全（fib、parse_expenses） |
| `goldentests.rs` · `run_golden_tests_cpu` `+0` | `cpu` | 2 个 python 补全（is_prime、char_frequencies） |
| `goldentests_chat.rs` · `run_chat_golden_tests` `+0` | `metal` | 2 个 chat 请求 |
| `goldentests_chat.rs` · `run_chat_golden_tests_cpu` `+0` | `cpu` | 1 个 chat 请求 |

**前置条件**：先 `cargo build` 出 `target/debug/tabby`；模型文件已下载（StarCoder-1B / Mistral-7B）；Apple Silicon 上 `metal` 设备可跑，否则只能跑 `*_cpu` 变体。**注意**：`*_metal` 函数用 `#[cfg(all(target_os="macos", target_arch="aarch64"))]` 门控，非 Apple Silicon 上会被跳过。

```mermaid
sequenceDiagram
    participant C as cargo test --test goldentests
    participant T as tabby serve (target/debug/tabby)
    participant M as /v1/completions
    participant S as snapshots/
    C->>T: spawn serve --model StarCoder-1B --no-webserver --port 9090 --device metal
    loop 直到 health 200
        C->>T: GET /v1/health
    end
    C->>M: POST /v1/completions (python fib / parse_expenses)
    M-->>C: JSON
    C->>S: insta::assert_yaml_snapshot!(actual)
    Note over C,S: .id 重写为 test-id 消抖动；比对失败→生成 .snap.new
```

### 2.3 DB 与迁移测试怎么搭

- **单元测试**：`ee/tabby-db/src/` 各模块 `#[cfg(test)] mod tests` 用 `DbConn::new_in_memory()`（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `new_in_memory` `+0`）建 SQLite 内存库，无需真实 DB；共 **29** 个 `#[test]`/`#[tokio::test]`（实测）。`users.rs` 最多（8 个）。
- **迁移安全**：`ee/tabby-db/src/migration_tests.rs` · `test_repository_migration_0029` `+0` 用 `sqlx::migrate!("./migrations")` 拿到 `Migrator`，把 `..29` 号迁移逐条执行到 `DbConn::new_blank()`（lib.rs · `impl DbConn` · `new_blank` `+0`），造出 `github_repository_provider`/`gitlab_repository_provider` 等旧表数据后，再执行第 29 号迁移，断言 `provided_repositories` 合并结果。
- **`#[sqlx::test]` 数量 = 0**（实测 `grep -c` 为 0）——本仓库不用 sqlx 宏自动建库，而是手动 `new_in_memory`/`new_blank`。
- **独立校验 crate**：`crates/sqlx-migrate-validate/tests/validate.rs`（71 行）有 4 个用例：`validate_returns_ok_with_same_migrations`、`validate_returns_err_with_more_migrations_in_source`、`validate_returns_err_with_less_migrations_in_source`、`validate_returns_err_with_migration_content_mismatch`，fixture 在 `tests/migrations-1..4`（各 1/2/1/1 个 `.sql`）。

### 2.4 前端与 agent 测试怎么跑

- **Admin 面板（vitest）**：`ee/tabby-ui/package.json` · `"test": "vitest run"`（vitest `^1.5.2`）。测试文件都在 `ee/tabby-ui/test/`（`tsconfig.json` 的 `include` 含 `test`），共 **5** 个（实测 `find`）：
  - `test/index.test.ts`
  - `test/utils/markdown.test.ts`
  - `test/utils/remark-placeholder-parser.test.ts`
  - `test/utils/remark-codeblock-to-placeholder.test.ts`
  - `test/components/chat/form-editor/helper.test.ts`
  - `ee/tabby-ui/src/` 下**无** `.test.ts`/`.test.tsx`（实测 `find` 为 0）。
- **IDE agent（mocha）**：`clients/tabby-agent/package.json` · `"test": "mocha"`（mocha `^10.2.0`）；`.mocharc.js`：`spec: ["src/**/*.test.ts"]`、`require: ["ts-node/register", "./.mocha.env.js"]`；`.mocha.env.js` 设 `NODE_ENV=test`、`IS_TEST=1`。共 **14** 个 `.test.ts`（实测 `find`），其中 **13** 个在 `clients/tabby-agent/src/codeCompletion/postprocess/`（如 `dropDuplicated.test.ts`、`formatIndentation.test.ts`、`trimSpace.test.ts` 等），**1** 个在 `src/config/`（`default.test.ts`）。
- **根一键**：仓库根 `package.json` · `"test": "turbo test"`，turbo 管道按各包 `test` 脚本分发。

### 2.5 开发源码映射表（核心表）

| 被测对象 | 测试文件/函数 | 定位记法 |
|---------|--------------|---------|
| 补全 golden（metal） | `crates/tabby/tests/goldentests.rs` | `run_golden_tests` `+0` |
| 补全 golden（cpu） | `crates/tabby/tests/goldentests.rs` | `run_golden_tests_cpu` `+0` |
| chat golden（metal/cpu） | `crates/tabby/tests/goldentests_chat.rs` | `run_chat_golden_tests` `+0` / `run_chat_golden_tests_cpu` `+0` |
| 服务层 mock 单测 | `crates/tabby/src/services/completion.rs` | `impl MockCodeSearch` · `test_completion_service` `+0` |
| 配置解析 | `crates/tabby-common/src/config.rs` | `mod tests`（8 个 `#[test]`） |
| DB 内存库单测 | `ee/tabby-db/src/lib.rs` | `impl DbConn` · `new_in_memory` `+0` |
| DB 迁移安全 | `ee/tabby-db/src/migration_tests.rs` | `test_repository_migration_0029` `+0` |
| 迁移校验 crate | `crates/sqlx-migrate-validate/tests/validate.rs` | `validate_returns_ok_with_same_migrations` `+0` |
| Admin 前端 | `ee/tabby-ui/test/`（5 个文件） | `index.test.ts` `+0` 等 |
| IDE agent | `clients/tabby-agent/src/`（14 个 `.test.ts`） | `codeCompletion/postprocess/dropDuplicated.test.ts` `+0` 等 |
| Modal 补全预测 | `python/tabby-eval/modal/predict.py` | `main` `+0` |
| Modal 压测服务 | `python/tabby-loadtest/server.py` | `app` `+0` |
| k6 压测 | `python/tabby-loadtest/loadtest.js` | `default` `+0` |
| prompt 重写评估 | `experimental/prompt-rewrite-eval/evaluator.py` | `main` `+0` |

## 3. 验证、缺口与后续修改

### 3.1 代码回核表（声称 vs 实测）

| 项 | 旧文档（13.1–13.7） | 本轮实测 | 判定 |
|----|--------------------|---------|------|
| Rust workspace crate 数 | 19 | 19（`Cargo.toml` members） | ✅ 一致 |
| golden 测试函数 | 提到 `goldentests` / `goldentests_chat` | 4 个函数（`run_golden_tests`×2 + `run_chat_golden_tests`×2） | ✅ 一致 |
| `[[test]]` 段 | 声称 `crates/tabby/Cargo.toml` 有 | **没有**（`grep` 为空） | ❌ 旧文档不实 |
| `[[bench]]` 基准 | 声称不存在 | 不存在（`benches/` 无） | ✅ 一致 |
| `test-rust.yml` 跑的命令 | `cargo test --doc` → `--bin tabby --no-default-features` → `--bin tabby --lib` | 完全一致 | ✅ 一致 |
| `test-pnpm.yml` 覆盖 | 声称含 `clients/**` + `ee/tabby-ui/**` | 一致（PR 触发） | ✅ 一致 |
| 前端 vitest 文件位置 | 声称 `ee/tabby-ui/test/` | 5 个文件在 `test/`，`src/` 无 | ✅ 一致 |
| IDE agent runner | 声称 vitest | **mocha**（`"test": "mocha"` + `.mocharc.js`） | ❌ 旧文档不实 |
| `tabby-agent` 测试文件数 | 未精确 | 14 个 `.test.ts` | ➕ 补充 |
| `codecov.yml` | 声称 `require_ci_to_pass` + patch 80% | **无** `require_ci_to_pass`，patch `target: 75%` | ❌ 旧文档不实 |
| `ci.yml`（单一含 fmt/clippy/protobuf） | 声称存在 | **不存在**（只有 16 个 workflow） | ❌ 旧文档不实 |
| `tabby-eval` 形态 | 声称多文件框架 | 只剩 `modal/`，`predict.py` · `main` `+0` | ✅ 一致 |
| prompt-rewrite 入口 | 声称 `python eval.py --model ...` | **`python evaluator.py`**；README 写的 `evaluation.py` 是笔误 | ❌ 旧文档不实 |
| `record.csv` 行数 | 声称 58 行历史 | **58** 行数据（+表头） | ✅ 一致 |
| 根 `Makefile` `test/build` | 未提及 | **没有** `test`/`build` 目标（只有 `fix`/`update-*`/`dev`） | ➕ 补充 |

### 3.2 已知缺口

1. **golden 测试无法在无模型/无 GPU 环境跑**：`run_*_metal` 需要真实 StarCoder-1B/Mistral-7B 模型文件与 Apple Silicon metal 设备；`run_*_cpu` 需要下载模型。CI `test-rust.yml` 只跑 `--bin tabby --lib` 与 `--doc`，**没有**跑 `goldentests`——golden 回归主要靠本地/有模型的机器，CI 覆盖不到快照比对。
2. **覆盖率为 `--bin tabby --lib` 的 llvm-cov**，仅覆盖 `tabby` 二进制的 lib 部分，不含 `ee/tabby-webserver`、`tabby-index` 等 crate 的覆盖率，codecov patch 门禁 75% 只针对该子集。
3. **DB 测试不用 `#[sqlx::test]`**（0 个），而是手动 `new_in_memory`/`new_blank`，无法用 sqlx 的测试库隔离/并发特性。
4. **`prompt-rewrite-eval` README 文件名笔误**：README 写 `python evaluation.py`，实际是 `python evaluator.py`；`eval.toml` 的 `tabby_path` 写死 `/home/jiachen/...`（作者机器路径），换机必须改。
5. **`tabby-eval` 无 README/打包入口**：只有自动生成的 `tabby_python_client/setup.py`，使用方式靠读 `predict.py` 源码推断，无文档化说明。
6. **前端 vitest 无独立配置文件**：依赖默认 + `next.config.js`，`test/` 目录由 `tsconfig.json` include 引入，配置可见性差。
7. **`clients/tabby-agent` 用 mocha 而 root `pnpm test` 走 turbo**：两者通过 `"test"` 脚本对齐，但 mocha 与 vitest 混用，无统一断言风格。

### 3.3 纠正清单（相对旧文档必须改的）

1. **删除**「`crates/tabby/Cargo.toml` 有 `[[test]]` 段」的说法 → 改为「无 `[[test]]`，golden 测试由 Cargo 从 `tests/` 自动发现」。
2. **删除**「`clients/tabby-agent` 用 vitest」→ 改为「用 mocha（`"test": "mocha"`，`.mocharc.js` spec `src/**/*.test.ts`）」。
3. **删除**「`codecov.yml` 有 `require_ci_to_pass`、patch target 80%」→ 改为「无 `require_ci_to_pass`，project `threshold: 0%`，patch `target: 75%`、`threshold: 0%`」。
4. **删除**「单一 `ci.yml`（含 fmt/clippy/protobuf/codecov target=80%）」→ 改为「仓库无 `ci.yml`，格式/lint 由 `ast-grep-lint.yml` + 3 个 `autofix-*.yml` 承担」。
5. **删除**「`python eval.py --model ... --output results.json`」→ 改为「`python evaluator.py`（读 `eval.toml`）；README 的 `evaluation.py` 为笔误」。
6. **保留**旧文档正确的部分：golden 测试机制、`tabby-eval` 形态、`record.csv` 58 行、`test-rust.yml` 三步、`test-pnpm.yml` 覆盖。
