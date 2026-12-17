# 第八章：部署指南

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。范围：Docker、源码构建、GPU/CPU 选型、反向代理、云部署、生产加固、数据库备份恢复。不覆盖：EE 功能细节（第 4 章）、配置项全表（第 12 章）、系统管理（第 9 章）。

## 0. 结论速览

### 0.1 一句话说清

Tabby 的部署形态是**单个 Rust 二进制 `tabby`**，通过 `serve` 子命令同时提供补全/chat 的 HTTP API 与（EE 构建下）Web 管理界面；Docker 镜像是唯一官方发布形态，默认即 CUDA 构建，CPU 用同一镜像换 entrypoint。

### 0.2 关键结论表

| # | 结论 | 说明 |
|---|------|------|
| 1 | CLI 只有两个子命令：`serve`、`download` | `crates/tabby/src/main.rs` · `enum Commands` `+0`（无 `scheduler` 等） |
| 2 | `serve` 真实参数 | `crates/tabby/src/serve.rs` · `struct ServeArgs` `+0`：`--model`、`--chat-model`、`--host`(默认 `0.0.0.0`)、`--port`(默认 `8080`)、`--device`(默认 `cpu`)、`--chat-device`、`--parallelism`(默认 `1`)、`--no-webserver`(仅 ee) |
| 3 | `download` 只有两个参数 | `--model`（必填）+ `--prefer-local-file`（默认 false），见 `crates/tabby/src/download.rs` · `struct DownloadArgs` `+0` |
| 4 | `--device` 枚举有 5 值 | `cpu/cuda/rocm/metal/vulkan`；但 `metal` 在 serve 路径从未匹配，且 `llama-cpp-server` 无 metal feature —— 死值 |
| 5 | Docker 官方镜像默认即 CUDA | `.github/workflows/docker.yml` matrix device-type = `[cuda]`；没有 `:cuda`/`:rocm` tag；CPU 用 `--entrypoint /opt/tabby/bin/tabby-cpu` |
| 6 | 无 Redis | 全仓唯一命中是爬虫种子 URL `https://redis.io/docs/`（`preset_web_documents_data.rs`） |
| 7 | `crates/tabby/Cargo.toml` 只有 `cuda`/`rocm`/`vulkan` | 无 `metal` feature；`prod` = `ee` + `tabby-webserver/prod` |
| 8 | 数据布局由 `TABBY_ROOT` 决定 | `crates/tabby-common/src/path.rs` · `tabby_root` `+0`；EE 数据库在 `<TABBY_ROOT>/ee/db.sqlite` |
| 9 | 数据库是 SQLite（WAL） | `ee/tabby-db/src/lib.rs` `.journal_mode(Wal)`；26 张业务表 |
| 10 | access token 30 分钟 / refresh token 7 天 | `ee/tabby-webserver/src/jwt.rs`（30 分钟）、`ee/tabby-db/src/refresh_tokens.rs` · `impl DbConn` · `create_refresh_token` `+0`（`+7 days`） |
| 11 | 备份推荐 `.backup` | `sqlite3 "$DB" ".backup ..."`；先 checkpoint 再复制不保证一致快照（WAL 下） |
| 12 | 云部署官方路径是容器 | SkyPilot/HF Space/BentoML/Modal 全部基于 Docker 镜像；PyPI 无 `tabby` 包 |

**适用范围**：生产部署（自托管 `tabby serve`/Docker 镜像）与备份恢复。**不做什么**：模型下载细节（第 6 章 / topic-model-download）、EE 的 OAuth/LDAP/许可证（第 4 章）、指标与告警（第 9 章）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口

**Docker（推荐，官方唯一发布形态）**：

```bash
# CUDA（默认 ENTRYPOINT）
docker run -d --name tabby --gpus all -p 8080:8080 \
  -v $HOME/.tabby:/data tabbyml/tabby \
  serve --model Qwen2.5-Coder-7B --device cuda

# CPU（同一镜像，换 entrypoint 到 CPU 二进制）
docker run -d --name tabby --entrypoint /opt/tabby/bin/tabby-cpu \
  -p 8080:8080 -v $HOME/.tabby:/data tabbyml/tabby \
  serve --model StarCoder-1B --chat-model Qwen2-1.5B-Instruct

# 验证
curl http://localhost:8080/v1/health | jq '.state'   # → "ready"
```

**源码构建**：

```bash
cargo build --release --features cuda,prod   # 或 rocm / 默认(ee)
./target/release/tabby download --model Qwen2.5-Coder-7B
./target/release/tabby serve --model Qwen2.5-Coder-7B --device cuda
```

### 1.2 前置条件

| 条件 | 值 | 依据 |
|------|-----|------|
| Rust toolchain | CI 固定 1.82.0 | `.github/workflows/docker.yml` · `RUST_TOOLCHAIN` |
| CUDA 容器运行时 | nvidia-container-toolkit + `--gpus all` | 官方 docker.mdx / Dockerfile.cuda |
| 持久化目录 | `/data`（映射到宿主 `$HOME/.tabby`） | Dockerfile `ENV TABBY_ROOT=/data` |
| 模型 | 先 `download --model`（或 `serve` 时自动拉取） | `crates/tabby/src/download.rs` |
| Node.js | 仅源码构建需（ee/tabby-ui 前端）；运行时不需要 | `.github/workflows/test-pnpm.yml` |
| 端口 | `--port` 默认 8080 | `struct ServeArgs` `+0` |

### 1.3 用户看到什么

- **启动**：`serve` 会打印模型加载进度（`try_run_spinner`，仅 `prod` feature）与监听地址。
- **就绪**：`GET /v1/health` 返回 `{"state":"ready"}`；GPU 场景下 `jq '.arch'` → `"cuda"`。
- **管理**：EE 构建下同端口提供 Web 管理界面（`/`）；`--no-webserver` 关闭。
- **错误**：模型未就绪时补全接口返回错误；`--model` 缺省会启动失败（`download --model` 必填）。

### 1.4 常见操作路径

| 操作 | 命令/配置 |
|------|----------|
| 指定模型 | `serve --model <id> --chat-model <id>` |
| 指定设备 | `serve --device cuda\|rocm\|cpu\|vulkan`（`metal` 是死值） |
| 改监听 | `serve --host <0.0.0.0> --port <8080>` |
| 模型缓存重定向 | `TABBY_MODEL_CACHE_ROOT=/data/models`（`crates/tabby-common/src/path.rs` · `models_dir` `+0`） |
| 关闭匿名用量上报 | `TABBY_DISABLE_USAGE_COLLECTION=1`（`crates/tabby-common/src/usage.rs`，仅存在性判断） |
| 下载模型走镜像 | `TABBY_DOWNLOAD_HOST` / `TABBY_HUGGINGFACE_HOST_OVERRIDE`（`crates/tabby-download/src/lib.rs` · `get_download_host` `+0`） |
| 嵌入模型开关 | `TABBY_EMBEDDING_ENABLED=yes`（必须是 `yes`，不是 `1`） |

### 1.5 生产流程图

```mermaid
flowchart TD
    USER[IDE 客户端 / 浏览器] -->|HTTP| PROXY[反向代理\nNginx / Caddy / Traefik]
    PROXY -->|TLS| SERVE[tabby serve\n监听 0.0.0.0:8080]
    SERVE -->|加载| MODEL[模型缓存\nTABBY_MODEL_CACHE_ROOT]
    SERVE -->|嵌入索引| IDX[代码索引目录\nindex_dir]
    SERVE -->|读写| DB[(SQLite WAL\nTABBY_ROOT/ee/db.sqlite)]
    SERVE -->|管理界面| WEB[EE Web 管理界面]
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

| 组件 | 入口 | 核心源码 |
|------|------|---------|
| CLI 主入口 | `crates/tabby/src/main.rs` · `main` `+0` | `enum Commands` `+0`（Serve/Download）、`Device` `+0` |
| serve 子命令 | `crates/tabby/src/serve.rs` · `main` `+0` | `struct ServeArgs` `+0`、`merge_args` `+0`、`api_router` `+0`、`load_model` `+0` |
| download 子命令 | `crates/tabby/src/download.rs` · `main` `+0` | `struct DownloadArgs` `+0` |
| 数据目录 | `crates/tabby-common/src/path.rs` · `tabby_root` `+0` | `models_dir` `+0`、`config_file` `+0`、`repositories_dir` `+0`、`index_dir` `+0`、`events_dir` `+0` |
| EE 路径 | `ee/tabby-webserver/src/path.rs` · `tabby_ee_root` `+0` | `db_file` `+0`、`background_jobs_dir` `+0` |
| 模型下载 | `crates/tabby-download/src/lib.rs` · `download_model` `+0` | `get_download_host` `+0`、`get_huggingface_mirror_host` `+0` |
| 配置加载 | `crates/tabby-common/src/config.rs` · `load` `+0` | `struct ServerConfig`、`struct ModelConfigGroup`、`struct CompletionConfig` |
| Docker | `docker/Dockerfile.cuda` / `docker/Dockerfile.rocm` | `.github/workflows/docker.yml` |
| 数据库 | `ee/tabby-db/src/lib.rs` | `ee/tabby-db/schema/schema.sql`（26 业务表）、`migrations/`（49 组） |

### 2.2 技术前置条件

- **编译 feature**：`crates/tabby/Cargo.toml` `[features]`：`default = ["ee", "llama-cpp-server/binary"]`、`ee`、`cuda`、`rocm`、`vulkan`、`static-ssl`、`prod = ["ee", "tabby-webserver/prod"]`。**无 `metal`**。`llama-cpp-server` 的 `cuda/rocm/vulkan` 都只是 `["binary"]`。
- **数据布局**：`TABBY_ROOT` 默认 `~/.tabby`（`path.rs` 懒加载静态 `TABBY_ROOT`）。子目录：`config.toml`、`models/`、`repositories/`、`index/`、`events/`、`usage_anonymous_id`。
- **EE 数据库**：`<TABBY_ROOT>/ee/db.sqlite`（`prod`）或 `dev-db.sqlite`（默认 dev 构建），由 `db_file` `+0` 决定；`background_jobs_dir` 为 `jobs/`（prod）/ `dev-jobs/`。
- **鉴权**：JWT（access 30 分钟，`ee/tabby-webserver/src/jwt.rs` · `generate_jwt` `+0`）+ refresh token（7 天，`ee/tabby-db/src/refresh_tokens.rs` · `impl DbConn` · `create_refresh_token` `+0` 写 `+7 days`）。
- **日志**：tracing 到 stdout；**不读 `RUST_LOG`**（全仓 grep 无命中）。
- **CORS**：API 路由直接挂 `CorsLayer::permissive()`（`crates/tabby/src/routes/mod.rs`），收紧只能在反向代理层做。

### 2.3 开发调用图

```mermaid
sequenceDiagram
    participant CLI as clap (Cli)
    participant MAIN as main (main.rs)
    participant SRV as serve::main (serve.rs)
    participant CFG as Config::load (config.rs)
    participant MODEL as load_model (serve.rs)
    participant API as api_router (serve.rs)

    CLI->>MAIN: Cli::parse()
    MAIN->>MAIN: otel::init_tracing_subscriber(otlp_endpoint)
    MAIN->>CFG: Config::load()（读 config.toml，失败回落 Default）
    MAIN->>MAIN: create_dir_all(tabby_root) + chmod 0o700
    MAIN->>SRV: match Commands::Serve(args)
    SRV->>CFG: merge_args(config, args)（warn 覆盖 completion/chat 模型）
    SRV->>MODEL: load_model(...)（按 device 选 GPU 层数）
    SRV->>API: api_router(args, config, ...)
```

### 2.4 机制：CLI 与真实参数

**`main.rs`**：`Cli` 只有一个 `--otlp-endpoint`（隐藏）。`main` 流程：`Cli::parse` → `otel::init_tracing_subscriber(cli.otlp_endpoint)` → `Config::load()` → `create_dir_all(tabby_root)`（unix 下 `chmod 0o700`）→ match `Serve`/`Download`。

**`struct ServeArgs`**（`+0`）字段：`--model`、`--chat-model`、`--host`（默认 `0.0.0.0`）、`--port`（默认 `8080`）、`--device`（默认 `Device::Cpu`）、`--chat-device`（`Option<Device>`，`requires("chat_model")`）、`--parallelism`（默认 `1`）、`--no-webserver`（`#[cfg(feature="ee")]` 隐藏）。

**`merge_args`**：若 CLI 传了 `--model`/`--chat-model`，覆盖 `config.model.completion/.chat`，并 `warn!("Overriding completion model from config.toml")`。

**`to_local_config`**（`crates/tabby/src/main.rs` · `to_local_config` `+0`）：`num_gpu_layers` = `device != Cpu` ? `LLAMA_CPP_N_GPU_LAYERS` 默认 9999 : 0；`enable_fast_attention` = `LLAMA_CPP_FAST_ATTENTION` 是否存在。

**`Device`**（`crates/tabby/src/main.rs` · `enum Device` `+0`）：`cpu/cuda/rocm/metal/vulkan`。`metal` 是死值（serve 路径从未匹配；`llama-cpp-server` 无 metal feature）。

### 2.5 机制：Docker 镜像与环境变量

**CI 构建**（`.github/workflows/docker.yml`）：matrix `device-type: [cuda]`；镜像 `ghcr.io/tabbyml/tabby` + `tabbyml/tabby`（`IMAGE_NAME=${GITHUB_REPOSITORY,,}${IMAGE_SUFFIX}`）；tag：分支 → `{{branch}}-{{sha}}`，schedule → `nightly` + `YYYYMMDD`，`v*` tag → semver + `latest`；release 另发 `-cuda11`（CUDA 11.7.1）。`RUST_TOOLCHAIN=1.82.0`，`CUDA_VERSION=12.4.1`（构建），运行时镜像 `nvidia/cuda:${VER}-runtime-ubuntu22.04`。

**Dockerfile.cuda**（90 行）：构建 `cargo build --no-default-features --features cuda,prod --release --package tabby`；把 `llama-server`+`tabby` 拷到 `/opt/tabby/bin/`，并 `cp tabby tabby-cpu`（"For compatibility with the legacy cpu build"）；运行时装 `git curl unzip openssh-client ca-certificates libgomp1`、`katana v1.1.2`、`git config --system --add safe.directory "*"`、`libnvidia-ml.so` symlink（amd64，GPU stats）；`ENV PATH+=/opt/tabby/bin`、`ENV TABBY_ROOT=/data`；`ENTRYPOINT ["/opt/tabby/bin/tabby"]`。

**Dockerfile.rocm**（77 行）：`ROCM_VERSION=5.7.1`，base `rocm/dev-ubuntu-22.04:5.7.1-complete`；`cargo build --no-default-features --features rocm,prod`；运行时加 `libssl3 rocblas hipblas libgomp1`；同样 `tabby-cpu` 拷贝 + `TABBY_ROOT=/data`。**未接入 docker.yml 自动发布**（需自建）。

**环境变量（实测）**：

| 变量 | 作用 | 锚点 |
|------|------|------|
| `TABBY_ROOT` | 数据根目录（默认 `~/.tabby`） | `crates/tabby-common/src/path.rs` · `tabby_root` `+0` |
| `TABBY_MODEL_CACHE_ROOT` | 模型缓存重定向 | `crates/tabby-common/src/path.rs` · `models_dir` `+0` |
| `TABBY_DOWNLOAD_HOST` | 模型下载域名（默认 huggingface.co） | `crates/tabby-download/src/lib.rs` · `get_download_host` `+0` |
| `TABBY_HUGGINGFACE_HOST_OVERRIDE` | HF 镜像域名（modelscope） | `crates/tabby-download/src/lib.rs` · `get_huggingface_mirror_host` `+0` |
| `TABBY_EMBEDDING_ENABLED` | 嵌入索引开关（必须是 `yes`） | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` |
| `TABBY_DISABLE_USAGE_COLLECTION` | 关闭匿名用量上报（仅存在性） | `crates/tabby-common/src/usage.rs` |
| `TABBY_CRAWL_ENABLE_HEADLESS` | 爬虫 headless 模式 | `crates/tabby-crawler/src/lib.rs` · `crawl_url` `+0` |
| `LLAMA_CPP_N_GPU_LAYERS` | GPU 层数（默认 9999） | `crates/tabby/src/main.rs` · `to_local_config` `+0` |
| `LLAMA_CPP_FAST_ATTENTION` | 快速注意力开关 | `crates/tabby/src/main.rs` · `to_local_config` `+0` |

> 监听地址/端口**不是**环境变量，而是 `serve --host/--port`。`TABBY_REGISTRATION_DISABLED`、`TABBY_LOG_FORMAT`、`RUST_LOG` 均不存在。

### 2.6 机制：TABBY_ROOT 布局与数据库路径

**布局**（`crates/tabby-common/src/path.rs`）：`TABBY_ROOT` 懒加载（`env TABBY_ROOT else home/.tabby`）；`config_file` = `<root>/config.toml`；`repositories_dir` = `<root>/repositories`；`index_dir` = `<root>/index`；`models_dir` = `TABBY_MODEL_CACHE_ROOT` 或 `<root>/models`；`events_dir` = `<root>/events`；`usage_id_file` = `<root>/usage_anonymous_id`。

**EE 路径**（`ee/tabby-webserver/src/path.rs`）：`tabby_ee_root` `+0` = `<root>/ee`；`db_file` `+0` = `prod` → `db.sqlite`，否则 `dev-db.sqlite`；`background_jobs_dir` = `jobs/`（prod）/ `dev-jobs/`。

**数据库**：SQLite + WAL（`ee/tabby-db/src/lib.rs` · `impl DbConn` `.journal_mode(Wal)`）；26 张业务表（`schema.sql` 28 CREATE TABLE 减 `_sqlx_migrations`/`sqlite_sequence`）；49 组迁移（up/down 成对，0001→0050 缺 0032）。

### 2.7 机制：反向代理 / 云部署

**反向代理**：
- **Nginx**：`proxy_pass http://127.0.0.1:8080`；SSE 流式需 `proxy_buffering off`、`proxy_cache off`、`proxy_read_timeout 300s`；chat 流式是 SSE 不是 WebSocket，故不需要 `Upgrade`/`Connection` 头。
- **Caddy**：仓库真实参考栈是 `experimental/deploy/Caddyfile`——`http://*:8080`，`handle_path /repos*` → klaus:8080（`header_up X-Script-Name "/repos"`），`handle_path /*` → tabby:8080。
- **Traefik**：标准 `Host()` + `tls=true` + `loadbalancer.server.port=8080` 标签（通用示例）。

**云部署**（官方路径全部基于 Docker 镜像，**无 PyPI 包**）：
- **SkyPilot**：`website/docs/references/cloud-deployment/skypilot/index.md` + `tabby.yaml`。
- **HF Space**：Docker Space，复制模板 `TabbyML/tabby-template-space`；Private Space 在 agent 侧 `~/.tabby-client/agent/config.toml` 配 `[server.requestHeaders]` 的 Authorization 头。
- **BentoML**：`website/docs/references/cloud-deployment/bentoml/`（`bentodeploy.yaml`、`service.py`、`setup-docker.sh`、`index.md`）；用 Python `subprocess` 拉起 tabby + `asgi_proxy` 转发；`bentodeploy.yaml` 设 `TABBY_MODEL_CACHE_ROOT=/home/bentoml/tabby-models`。
- **Modal**：`website/docs/references/cloud-deployment/modal/`（`index.md` + `app.py`）；镜像构建时清空 ENTRYPOINT、用 `/opt/tabby/bin/tabby download` 预下载权重，`@asgi_app` 内拉起 `tabby serve` 后 `asgi_proxy` 转发。

> `experimental/deploy/docker-compose.yaml` 的 `scheduler` 服务命令是 **stale**：当前 `enum Commands` 没有 `scheduler` 子命令。

### 2.8 机制：生产加固

| 项 | 配置方式 |
|----|---------|
| HTTPS 强制 | 反向代理 TLS + HTTP→HTTPS redirect |
| 身份认证 | EE OAuth/LDAP；Community/Team/Enterprise 三档 License（非 Free/Pro/Enterprise） |
| Rate Limiting | Admin Panel → Security Settings |
| CORS | 路由直接 `CorsLayer::permissive()`，收紧只能在代理层 |
| Secret | API keys 在环境变量，不落 config 文件 |
| DB 备份 | `sqlite3 .backup`（见 2.9） |
| 日志 | tracing → stdout；不读 `RUST_LOG` |

### 2.9 机制：数据库备份与恢复

**DB 位置**：`~/.tabby/ee/db.sqlite`（prod）/ `dev-db.sqlite`（dev 构建），由 `ee/tabby-webserver/src/path.rs` · `db_file` `+0` 决定。**不是** `~/.tabby/db/default.sqlite`。

**备份**：

```bash
DB=~/.tabby/ee/db.sqlite   # dev 构建下是 ~/.tabby/ee/dev-db.sqlite

# 推荐：.backup（在线、一致快照，无停机）
sqlite3 "$DB" ".backup /backup/tabby-$(date +%Y%m%d).db"

# 文本导出（便于人工核对/迁移）
sqlite3 "$DB" ".dump" > /backup/tabby.sql

# 先 checkpoint 再复制（进程仍在写时**不**保证一致快照，仅作参考）
sqlite3 "$DB" "PRAGMA wal_checkpoint(TRUNCATE);"
cp "$DB" /backup/tabby-$(date +%Y%m%d).db
```

> 因为 `ee/tabby-db/src/lib.rs` 用 `SqliteConnectOptions::journal_mode(Wal)` 打开 WAL，进程在写时直接 `cp` 主库文件**不**保证一致快照；要稳妥用 `.backup`。

**恢复**：先停 `tabby`（`docker compose down tabby` 或 kill 进程），替换 DB 文件，再启动。

**迁移**：`ee/tabby-db/migrations/` 每个迁移是成对 up/down（可回滚，运行期默认向前）；迁移前先备份。

### 测试

- CLI 参数（`ServeArgs`/`DownloadArgs`）：clap 派生，无专门单测；`merge_args`/`to_local_config` 亦无单测。
- 路径函数（`path.rs`）：无单测。
- 数据库迁移：`sqlx` 编译期 `migrate!` 校验（`ee/tabby-db/src/lib.rs`），运行期默认向前应用。
- Docker 构建：CI 实测（`.github/workflows/docker.yml`），本地无单测。

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|------|---------|------|
| `enum Commands` 只有 Serve/Download | 读 `crates/tabby/src/main.rs` | ✅（`scheduler` 不存在） |
| `ServeArgs` 字段 | 读 `crates/tabby/src/serve.rs` | ✅ 8 字段 |
| `DownloadArgs` 只有 2 字段 | 读 `crates/tabby/src/download.rs` | ✅ |
| `Device` 含 metal 死值 | 读 `crates/tabby/src/main.rs` + `llama-cpp-server/Cargo.toml` | ✅ |
| `TABBY_ROOT`/`models_dir` 路径 | 读 `crates/tabby-common/src/path.rs` | ✅ |
| `db_file` 位置 | 读 `ee/tabby-webserver/src/path.rs` | ✅ |
| access/refresh token 周期 | 读 `jwt.rs` + `refresh_tokens.rs` | ✅ 30 分钟 / 7 天 |
| Docker 默认 CUDA | 读 `.github/workflows/docker.yml` + `Dockerfile.cuda` | ✅ |
| 无 Redis | grep 全仓 | ✅ |
| 26 张业务表 | `schema.sql` CREATE TABLE 计数 | ✅（SPEC §4 底账） |

### 3.2 已知缺口和待验证事项

- [ ] **GPU 二进制选择**：Dockerfile 里 `tabby` 是 CUDA 构建、`tabby-cpu` 是同一构建的 CPU 入口（`--device cpu` 由运行时参数控制），未做 CPU 机器上 `--device cuda` 的实际失败路径实测。
- [ ] **ROCm 自建镜像**：`Dockerfile.rocm` 未接入 CI 自动发布，`docker build` 实测通过情况未记录（需在 AMD 机器验证）。
- [ ] **反向代理 SSE**：Nginx/Caddy 的流式超时参数未做真实长响应实测。
- [ ] **恢复流程**：未在真实生产库上验证过 `docker compose down` → 替换 DB → `up` 的完整恢复。
- [ ] **迁移回滚**：`sqlx migrate revert`（或 down 脚本）的实际行为未验证，仅确认 up/down 文件成对存在。

### 3.3 本篇纠正清单（相对旧版）

| 旧版 | 新版 |
|------|------|
| `TABBY_HOST`/`TABBY_PORT` 环境变量 | 不存在；监听是 `serve --host/--port` |
| `TABBY_REGISTRATION_DISABLED`/`TABBY_LOG_FORMAT`/`RUST_LOG` | 均不存在 |
| 有 `:cuda`/`:rocm` 镜像 tag | 没有；默认即 CUDA，ROCm 需自建 |
| `TABBY_EMBEDDING_ENABLED=1` | 必须是 `yes`（`is_embedding_service_enabled`） |
| `scheduler` 子命令可用 | `enum Commands` 无 `scheduler`（experimental compose 的 `command: scheduler` 是 stale） |
| DB 位置 `~/.tabby/db/default.sqlite` | `~/.tabby/ee/db.sqlite`（prod）/ `dev-db.sqlite`（dev） |
| License「Free/Pro/Enterprise」 | Community/Team/Enterprise 三档 |
