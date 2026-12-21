# 第十四章：FAQ 与排障

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。范围：安装（GPU/镜像/模型下载/Web UI）、模型加载、补全质量、IDE 扩展、SSO/OAuth、数据库、性能调优、邮件投递、诊断命令速查。不覆盖：部署细节（第 8 章）、EE 配置项全表（第 12 章）、索引系统内部（第 10 章）。

## 0. 结论速览

### 0.1 一句话说清

Tabby 排障的第一原则是**先分清故障在客户端（IDE 扩展 / tabby-agent）还是服务端（`tabby serve`）**：绝大多数「补全不出 / 连不上」是**客户端 agent 的 `/v1/health` 请求没拿到 `200`**，而服务端真正的健康信息在 `HealthState` 结构体里，**没有** `state:"ready"` 字段。

### 0.2 关键结论表

| # | 结论 | 说明 |
|---|------|------|
| 1 | `/v1/health` 同时支持 GET 与 POST | `crates/tabby/src/serve.rs` 注册两处；客户端先 GET、`405` 时回退 POST（`clients/tabby-agent/src/http/tabbyApiClient.ts`） |
| 2 | `HealthState` **没有** `state` 字段 | `crates/tabby/src/services/health.rs` · `struct HealthState` `+0`：`model` / `chat_model` / `chat_device` / `device` / `cuda_devices` / `models` / `arch` / `cpu_info` / `cpu_count` / `version` / `webserver`。`jq '.state'` 恒为 `null` |
| 3 | 客户端就绪信号是 `updateStatus("ready")` | `clients/tabby-agent/src/http/tabbyApiClient.ts`：`healthCheck` 成功后设 `updateStatus("ready")`；`chat` 可用性 = `!!health["chat_model"]` |
| 4 | 模型加载失败的真实错误串 | `Invalid model id {id}`（`crates/tabby-common/src/registry.rs` · `parse_model_id` `+7`）、`Invalid `model_id` <R/N>; please consult ...`（`get_model_info` panic）、`Model not found`（`resolve_model_path` 的 `.expect("Model not found")`） |
| 5 | 嵌入/语义搜索的开关 | `TABBY_EMBEDDING_ENABLED=yes`（**必须是 `yes`**，`crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0`）；关闭时后台索引作业打印 `Embedding is disabled, please enable it to enable the job` |
| 6 | 模型目录形态 | `{models_dir}/{Registry}/{Name}/ggml/model-00001-of-00001.gguf`；`tabby.json` 在 `{Name}` 层**不在** `ggml/` 里（`crates/tabby-common/src/registry.rs` · `save_model_info` `+0`） |
| 7 | MCP 端点默认**不挂载** | `TABBY_MCP_TOKEN` 未设置时 `/mcp/*` 返回空路由；鉴权头必须精确等于 `Bearer {token}`（`crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0`） |
| 8 | 后台作业在 `tabby serve` 内跑 | 调度器是 `serve`（EE feature）里的三个 CronStream（`@hourly`/`@daily`/`*/10s`）；**没有** `tabby scheduler` 子命令 |
| 9 | 用户级限流硬编码 120/分钟 | `ee/tabby-webserver/src/rate_limit.rs` · `Const:USER_REQUEST_LIMIT_PER_MINUTE` `+0` = 120；`/v1/health` 恒放行 |
| 10 | 索引清理没有 CLI 命令 | `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0` 只有 `Inspect`/`Bench`/`Head`；清理是每小时 `IndexGarbageCollection` 作业 |
| 11 | 数据库记账表叫 `_sqlx_migrations` | 不是 `_schema_migrations`；业务表都**不带**下划线前缀 |
| 12 | 数据库清理只删行、不 VACUUM | `DbMaintenanceJob`（每小时）删过期 token/线程/策略 + 3 个月保留；磁盘回收要手工 `VACUUM`（WAL 下建议停服） |

**适用范围**：自托管 `tabby serve` 或 Docker 镜像的日常故障定位与修复命令。**不做什么**：不重复第 8 章的部署细节、第 12 章的配置全表；错误消息以源码原文为准，生产未复现的路径标 `[待运行验证]`。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口（诊断命令速查）

最常用的一批诊断命令（全部可复制执行）：

```bash
# 1. 服务端健康（GET 优先，405 自动回退 POST —— 两者都合法）
curl http://localhost:8080/v1/health | jq
# 注意：返回体里没有 "state":"ready"。判断服务就绪看 HTTP 200 + 客户端状态 "ready"。

# 2. 模型是否加载
curl http://localhost:8080/v1/health | jq '.model, .chat_model'

# 3. 可用模型列表（仅 Http 配置的 supported_models 有值，本地模型为 null）
curl http://localhost:8080/v1beta/models | jq

# 4. 端口监听
lsof -i :8080        # macOS
ss -tlnp | grep 8080 # Linux

# 5. 数据库迁移状态
sqlite3 ~/.tabby/ee/db.sqlite "SELECT version, description, success FROM _sqlx_migrations ORDER BY version;"
#（dev 构建下库文件是 ~/.tabby/ee/dev-db.sqlite）

# 6. 业务表计数（业务表不带下划线前缀）
sqlite3 ~/.tabby/ee/db.sqlite "SELECT 'users', count(*) FROM users UNION ALL SELECT 'repos', count(*) FROM repositories;"

# 7. 容器日志 / GPU
docker logs tabby --tail 100
docker exec tabby nvidia-smi

# 8. MCP 端点（需要 TABBY_MCP_TOKEN，缺省则不挂载）
curl -H "Authorization: Bearer $TABBY_MCP_TOKEN" http://localhost:8080/mcp/all/semantic_search
```

### 1.2 前置条件

| 条件 | 值 | 依据 |
|------|-----|------|
| 服务就绪判定 | HTTP `200`（而非 JSON 字段） | `crates/tabby/src/routes/health.rs` · `health` `+0` 返回 `Json(HealthState)` |
| 客户端就绪状态 | `tabby-agent` 内部 `updateStatus("ready")` | `clients/tabby-agent/src/http/tabbyApiClient.ts` |
| GPU 前置 | `nvidia-container-toolkit` + `--gpus all` | `docker run --rm --gpus all nvidia/cuda:12.2-base nvidia-smi` |
| 嵌入索引前置 | `TABBY_EMBEDDING_ENABLED=yes`（且 `[model.embedding]` 配置有效） | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` |
| MCP 前置 | `TABBY_MCP_TOKEN` 环境变量 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` |
| 数据根目录 | `TABBY_ROOT`（默认 `~/.tabby`） | `crates/tabby-common/src/path.rs` · `tabby_root` `+0` |
| 数据库文件 | `<TABBY_ROOT>/ee/db.sqlite`（prod）/ `dev-db.sqlite`（dev） | `ee/tabby-webserver/src/path.rs` · `db_file` `+0` |

### 1.3 用户看到什么（常见现象 → 根因 → 处理）

下面每条 FAQ 都按「**现象 → 根因 → 处理命令**」三段给出，命令可复制执行；错误串是源码原文（见 §3.1）。

**1.3.1 安装 / GPU**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| Docker 启动报 `NVIDIA-SMI has failed` | 宿主机缺 `nvidia-container-toolkit` 或驱动未装 | `sudo apt install -y nvidia-container-toolkit && sudo systemctl restart docker`，再 `docker run --rm --gpus all nvidia/cuda:12.2-base nvidia-smi` |
| `docker pull` 失败 | 网络不通 / registry 不可达；仓库无云厂商官方源证据 | 换 `ghcr.io/tabbyml/tabby` 或自建 `registry.tabbyml.com`；**不要**把阿里云/腾讯云域名当官方源 |
| 模型下载挂起 | 模型数 GB；只有 `TABBY_DOWNLOAD_HOST` / `TABBY_HUGGINGFACE_HOST_OVERRIDE` 两个换源变量；**没有** `TABBY_MODEL_DOWNLOAD_TIMEOUT` | `export TABBY_DOWNLOAD_HOST=hf-mirror.com`（示例），或手动下载到 `~/.tabby/models/TabbyML/<Name>/ggml/` 并补 `tabby.json` |
| Web UI 打不开 | 端口未绑定 / 防火墙 | `curl http://localhost:8080/v1/health`；`lsof -i :8080`；`sudo ufw status` |

**1.3.2 模型加载**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| 启动 panic `Invalid model id {id}` | `--model` 传了含 3 段或 0 段的 id | 检查 `--model` 必须是 `Owner/Name` 或裸 `Name`（默认 owner `TabbyML`）：`crates/tabby-common/src/registry.rs` · `parse_model_id` `+7`（panic 串在函数体尾部） |
| 启动 panic `` Invalid `model_id` <R/N>; please consult https://github.com/<R>/registry-tabby ... `` | `model_id` 不在注册表里 | `crates/tabby-common/src/registry.rs` · `get_model_info` `+0` 的 panic 原文；去对应 registry 查正确 id |
| 启动 panic `Model not found` | 模型文件缺失（`ggml/` 下没有入口文件） | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` 的 `.expect("Model not found")`；检查 `~/.tabby/models/TabbyML/<Name>/ggml/model-00001-of-*.gguf` 存在 |
| 启动 panic `Failed to fetch model organization <R>: ...` | `ModelRegistry::new` 拉注册表失败 | 网络问题；用 `TABBY_DOWNLOAD_HOST` 换源后重试 |

**1.3.3 补全质量**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| 补全不相关 / 质量差 | 代码索引未更新，或 `code_search_params` 阈值不当 | 提高 `[answer] code_search_params.min_embedding_score`（默认 0.5）；或 `[completion]` 的 `CodeSearchParams::default()`（`min_embedding_score` 0.75 / `min_bm25_score` 8.0 / `min_rrf_score` 0.028） |
| 建议在编辑文件后中断 | 预期行为：补全只在当前 buffer 作用域 | 无需修复；agent 会在保存后自动重索引（1–3 秒延迟） |
| 想自定义后处理规则 | 规则在客户端 `clients/tabby-agent/src/codeCompletion/postprocess/` | 编辑对应 `.ts` 后 `cd clients/tabby-agent && pnpm build` |

**1.3.4 IDE 扩展**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| VS Code 不出建议 | 服务端不可达 / 未连接 | `curl http://localhost:8080/v1/health`；状态栏应显示连接状态；`Ctrl+Shift+P` → `Tabby: Connect to Server`（**不是** `server.url` 设置，扩展用 `tabby.endpoint`，默认 `http://localhost:8080`） |
| IntelliJ 连接错误 | 服务器地址/代理不对 | Settings → Tools → Tabby → Server URL `http://localhost:8080`；代理需设 `http_proxy`/`https_proxy` |
| Vim 不触发 | 插件未加载 / omnifunc 未设 | `:filetype plugin indent on`；`:echo &omnifunc` 应显示 tabby 补全函数 |

**1.3.5 SSO/OAuth**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| OAuth 回调不匹配 | 回调路径是 `/oauth/callback/<provider>`（provider 是路径段，**不是** `{provider}/callback`） | 在 OAuth 提供方后台设 redirect URL 为 `https://<你的域名>/oauth/callback/github`（github/google/gitlab/oidc 四选一），见 `ee/tabby-webserver/src/routes/oauth.rs` |
| OIDC discovery 失败 | issuer URL 不可达 / 配置错误 | `curl https://auth.example.com/.well-known/openid-configuration \| jq .issuer` |
| LDAP bind 失败 | 连接或凭据错 | `ldapsearch -H ldap://ldap.yourcompany.com:389 -D "cn=admin,dc=yourcompany,dc=com" -w "<密码>" -b "ou=users,dc=yourcompany,dc=com" "(uid=testuser)"`；`telnet ldap.yourcompany.com 389` |

**1.3.6 数据库**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| 数据库损坏 | 需从备份恢复 | `docker compose down tabby` → `cp /backup/tabby_latest.db ~/.tabby/ee/db.sqlite` → `docker compose up -d tabby` |
| 库文件过大 | `DbMaintenanceJob` 只删行、不 VACUUM | 停服后 `sqlite3 ~/.tabby/ee/db.sqlite "VACUUM;"`（WAL 下运行中易 `database is locked`） |

**1.3.7 性能**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| 高并发下慢 | CPU/RAM/GPU/限流某一环 | 见 §2.6 瓶颈表 |
| 索引耗时过长 | 索引全部分支 / 大仓库 | `config.toml` 里 `[[repositories]] git_url = "..." refs = ["main"]` 限定分支 |
| 索引目录磁盘占用高 | 无 CLI 清理命令 | 等每小时 `IndexGarbageCollection` 作业；或调低 `[answer] code_search_params.num_to_score`（默认 100） |

**1.3.8 邮件投递**

| 现象 | 根因 | 处理命令 |
|------|------|---------|
| SMTP 测试邮件未发 | 网络/凭据/加密方式不匹配 | `nc -vz smtp.example.com 587`；加密枚举 `StartTls`(25/587)/`SslTls`(465)/`None`（`ee/tabby-schema/src/schema/email.rs` · `enum Encryption` `+0`）；认证枚举 `None`/`Plain`/`Login`（`enum AuthMethod` `+0`）；**没有** `tls_enabled` 布尔 |
| 邮件进垃圾箱 | 缺 SPF/DKIM/DMARC | 在 DNS 配 `v=spf1` / `_domainkey` / `_dmarc` 记录（示例） |

### 1.4 常见操作路径（速查表）

| 操作 | 命令/配置 |
|------|----------|
| 探活（服务端） | `curl http://localhost:8080/v1/health` |
| 探活（客户端就绪） | 看 IDE 状态栏 "ready" / agent 日志 `updateStatus("ready")` |
| 换模型下载源 | `export TABBY_DOWNLOAD_HOST=hf-mirror.com`；`TABBY_HUGGINGFACE_HOST_OVERRIDE` |
| 开嵌入索引 | `TABBY_EMBEDDING_ENABLED=yes`（必须 `yes`） |
| 开 MCP 语义搜索 | `export TABBY_MCP_TOKEN=<随机串>`（Bearer 鉴权） |
| 看迁移状态 | `sqlite3 ~/.tabby/ee/db.sqlite "SELECT version, success FROM _sqlx_migrations ORDER BY version;"` |
| 手工回收 DB 空间 | 停服后 `sqlite3 "$DB" "VACUUM;"` |
| 调索引相关性 | `[answer] code_search_params.min_embedding_score = 0.5`（默认 0.5） |
| 调补全相关阈值 | `[completion] code_search_params.min_embedding_score = 0.75`（默认 0.75，`CodeSearchParams::default()`） |

### 1.5 生产流程图

```mermaid
flowchart TD
    A[IDE 扩展<br/>VS Code / IntelliJ / Vim] -->|HTTP /v1/health| B[tabby-agent<br/>客户端进程]
    B -->|GET /v1/health<br/>405 回退 POST| C[tabby serve<br/>HTTP API]
    C --> D[HealthState<br/>model / chat_model / device<br/>无 state 字段]
    B -->|200 → updateStatus ready| E[状态栏显示连接]
    C -->|嵌入开关 on| F[代码索引<br/>Tantivy + 嵌入模型]
    C -->|读| G[(SQLite WAL<br/>TABBY_ROOT/ee/db.sqlite)]
    C -->|TABBY_MCP_TOKEN 有值| H["/mcp/* 语义搜索<br/>Bearer 鉴权"]
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

| 组件 | 入口 | 核心源码 |
|------|------|---------|
| 健康检查 | `crates/tabby/src/routes/health.rs` · `health` `+0` | `crates/tabby/src/services/health.rs` · `struct HealthState` `+0`（GET+POST 注册在 `crates/tabby/src/serve.rs`） |
| 客户端健康 | `clients/tabby-agent/src/http/tabbyApiClient.ts`（`healthCheck`） | `clients/tabby-agent/src/chat/index.ts`（`isAvailable = !!health["chat_model"]`） |
| 模型注册表 | `crates/tabby-common/src/registry.rs` · `parse_model_id` `+0` | `get_model_info` `+0`（panic `Invalid `model_id` ...`）、`save_model_info` `+0`（`tabby.json` 落 `{Name}` 层） |
| 模型路径解析 | `crates/llama-cpp-server/src/lib.rs` · `resolve_model_path` `+0` | `.expect("Model not found")` |
| 后台作业调度 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` | `DbMaintenanceJob`（`db.rs`）、`IndexGarbageCollection`（`index_garbage_collection.rs` · `run` `+0`） |
| MCP 端点 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | `require_token` `+0`（`Bearer {TABBY_MCP_TOKEN}`，否则 401） |
| 嵌入开关 | `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` | `crates/tabby/src/serve.rs`（`embedding::create` 分支） |
| OAuth 回调 | `ee/tabby-webserver/src/routes/oauth.rs`（`/callback/{provider}`） | `ee/tabby-webserver/src/service/auth.rs` · `impl AuthServiceImpl` · `oauth_callback_url` `+0` |
| 用户限流 | `ee/tabby-webserver/src/rate_limit.rs` · `Const:USER_REQUEST_LIMIT_PER_MINUTE` `+0` | `UserRateLimiter`（`is_allowed` 对 `/v1/health` 恒放行） |
| 索引 CLI | `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0` | 仅 `Inspect`/`Bench`/`Head`；无 `gc` 子命令 |
| 数据库 | `ee/tabby-db/src/lib.rs` | `ee/tabby-db/schema/schema.sql`（26 业务表）、`migrations/`（49 组，缺 0032） |

### 2.2 技术前置条件

- **健康检查无鉴权**：`/v1/health` 在 `UserRateLimiter::is_allowed` 里恒放行（`ee/tabby-webserver/src/rate_limit.rs`）。
- **嵌入开关是环境变量**：`TABBY_EMBEDDING_ENABLED=yes`（严格 `yes`，非 `1`）；关闭时 `serve.rs` 里 `embedding = None`，代码/文档搜索服务不创建。
- **MCP 默认关闭**：`TABBY_MCP_TOKEN` 未设 → `routes` 返回空 `Router`，`/mcp/*` 全部 404；开启后 `Authorization: Bearer <token>` 精确匹配。
- **后台作业随 `serve` 跑**：三个 CronStream（`@hourly`/`@daily`/`*/10s`）在 `serve` 进程内启动（EE feature），**没有独立 scheduler 进程**。
- **限流两层**：用户级 `USER_REQUEST_LIMIT_PER_MINUTE=120`（静态）；HTTP 模型级 `[model.*.http] rate_limit.request_per_minute`（默认 1200）。
- **数据/DB 路径**：见 §1.2 前置条件表；SQLite WAL 模式（`ee/tabby-db/src/lib.rs` · `impl DbConn` · `.journal_mode(Wal)`）。

### 2.3 开发调用图

```mermaid
sequenceDiagram
    participant EXT as IDE 扩展
    participant AG as tabby-agent
    participant API as tabby serve /v1/health
    participant HS as HealthState
    participant BJ as 后台作业调度器
    participant DB as SQLite

    EXT->>AG: 请求补全/探活
    AG->>API: GET /v1/health
    API-->>HS: 读 Arc<HealthState>
    HS-->>AG: 200 Json(HealthState)
    AG->>AG: updateStatus("ready")（无 state 字段，只看 HTTP 200）
    BJ->>DB: 每小时 DbMaintenanceJob（删行，不 VACUUM）
    BJ->>DB: 每小时 IndexGarbageCollection（清索引目录）
```

### 2.4 机制：安装与模型加载

- **GPU 检测**：Docker 用 `nvidia-container-toolkit`；`--device cuda` 由 `Device` 枚举驱动（`crates/tabby/src/main.rs` · `enum Device` `+0`）。`metal` 是死值（`crates/tabby/Cargo.toml` 无 `metal` feature）。
- **模型下载**：`crates/tabby-download/src/lib.rs` 用 `TABBY_DOWNLOAD_HOST`（默认 `huggingface.co`）与 `TABBY_HUGGINGFACE_HOST_OVERRIDE`；文件命名 `model-00001-of-00001.gguf`；**无 `TABBY_MODEL_DOWNLOAD_TIMEOUT`**。
- **模型目录**：`{models_dir}/{Registry}/{Name}/ggml/`（入口 `model-00001-of-*.gguf`）；`tabby.json`（含 `prompt_template`）落在 `{Name}` 层，由 `save_model_info` 写。
- **加载失败 panic 串**（源码原文，全部实测 grep 到）：
  - `Invalid model id {model_id}` — `crates/tabby-common/src/registry.rs` · `parse_model_id` `+7`（`parse_model_id` 3+ 段）。
  - `` Invalid `model_id` <R/N>; please consult https://github.com/<R>/registry-tabby for the correct `model_id`. `` — `get_model_info` panic。
  - `Model not found` — `llama-cpp-server` `resolve_model_path` 的 `.expect("Model not found")`。
  - `Failed to fetch model organization <R>: {err:?}` — `ModelRegistry::new` panic。
  - `Invalid metadata file: {}` — `PromptInfo::read` 在 `tabby.json` 不可读时 panic。
- **补全 prompt**：FIM 模板示例 `"<PRE> {prefix} <SUF>{suffix} <MID>"`（`crates/tabby/src/services/completion/completion_prompt.rs` · `PromptBuilder` 的 FIM 模板 `+0`）。

### 2.5 机制：补全质量与后处理

- **相关性阈值**：`CodeSearchParams`（`crates/tabby-common/src/api/code.rs` · `struct CodeSearchParams` `+0`）默认 `min_embedding_score 0.75` / `min_bm25_score 8.0` / `min_rrf_score 0.028` / `num_to_return 20` / `num_to_score 40`，用于 `[completion]`/`[embedding]`。
- **`[answer]` 单独一套**：`default_answer_code_search_params` `+0` 默认 `min_embedding_score 0.5` / `min_bm25_score -1.0` / `min_rrf_score -1.0` / `num_to_return 10` / `num_to_score 100`。**两套默认值不同**，调参时别混淆。
- **后处理在客户端**：`clients/tabby-agent/src/codeCompletion/postprocess/` 导出 `preCacheProcess`/`postCacheProcess`，按序 `removeRepetitiveBlocks` → `trimSpace` → `dropDuplicated` → `normalizeIndentation` 等；改完 `cd clients/tabby-agent && pnpm build`。
- **补全只在当前 buffer**：agent 在保存后自动重索引，有 1–3 秒延迟，属预期行为。

### 2.6 机制：性能瓶颈表

| 瓶颈 | 检查 | 修复 |
|------|------|------|
| CPU 线程 | `top`/`htop` 看 tabby | `[model.completion.local] parallelism`（serde 默认 **4**，`default_parallelism` `+0`） |
| RAM | `free -m` | 加内存或减 `context_size`（默认 4096） |
| 磁盘 I/O | `iostat -x 1` | 把 `TABBY_ROOT` 移到 SSD/NVMe |
| GPU 显存 | `nvidia-smi` | 减 `num_gpu_layers` 或用更小模型 |
| 用户限流 | 日志里的 429 | `USER_REQUEST_LIMIT_PER_MINUTE=120` 硬编码，不可调；改走 HTTP 模型级 `rate_limit.request_per_minute`（默认 1200） |
| 索引目录 | `du -sh ~/.tabby/index/` | 等每小时 `IndexGarbageCollection`；无 `tabby index gc` |

> `[model.completion.local]` 的 `parallelism` 由 serde `default_parallelism()` 返回 **4**；结构体 `Default` impl 里的 `1` 只在手工构造时生效，`config.toml` 省略该键走 serde 默认 `4`。

### 2.7 机制：数据库与后台作业

- **`DbMaintenanceJob`**（`ee/tabby-webserver/src/service/background_job/db.rs` · `impl DbMaintenanceJob` · `cron` `+0`）：每小时删过期 refresh token / 过期 password reset / 过期 ephemeral thread / 未用 source 的 read access policy，并对 `job_runs`/`user_events` 做 3 个月保留。**不做 VACUUM** → 磁盘回收需手工 `VACUUM`（WAL 下建议停服，否则易 `database is locked`）。
- **`IndexGarbageCollection`**（`index_garbage_collection.rs` · `impl IndexGarbageCollection` · `run` `+0`）：每小时清 Tantivy 索引目录（与 SQLite 无关）。
- **嵌入关闭时**：`SchedulerGitRepository` 等作业在 `embedding` 为 `None` 时打印 `Embedding is disabled, please enable it to enable the job`（`mod.rs` 5 处，`logkit::info!(exit_code = -1; ...)`）。
- **迁移**：`_sqlx_migrations` 记账（`sqlx` 编译期 `migrate!` 校验），49 组 up/down，0001→0050 缺 0032。

### 2.8 测试覆盖现状

- `HealthState` / `parse_model_id` / `CodeSearchParams` 无专门单测；`parse_model_id` 的非法分支靠 `panic!`。
- `health` handler（axum）无单测；`UserRateLimiter` 有单测覆盖 `/v1/health` 恒放行。
- 后台作业（`DbMaintenanceJob`/`IndexGarbageCollection`）无单测。
- `tabby-index-cli` 的 `Inspect`/`Bench`/`Head` 是 CLI 驱动，无单测。
- 数据库迁移由 `sqlx` 编译期校验，运行期默认向前。

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|------|---------|------|
| `HealthState` 无 `state` 字段 | 读 `crates/tabby/src/services/health.rs` | ✅（`.state` 恒 `null`；就绪靠 HTTP 200） |
| `/v1/health` GET+POST 双注册 | 读 `crates/tabby/src/serve.rs` | ✅ |
| `Invalid model id` panic 原文 | grep `crates/tabby-common/src/registry.rs` · `parse_model_id` `+7` | ✅ |
| `Invalid `model_id` <R/N>...` 原文 | grep `get_model_info` | ✅ |
| `Model not found` 原文 | grep `resolve_model_path` `.expect` | ✅ |
| `Missing or invalid bearer token` 原文 | grep `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+15` | ✅ |
| `Embedding is disabled...` 原文 | grep `ee/tabby-webserver/src/service/background_job/mod.rs`（5 处） | ✅ |
| `Failed to run katana: {}` 原文 | grep `crates/tabby-crawler/src/lib.rs` · `crawl_url` `+35` | ✅ |
| `USER_REQUEST_LIMIT_PER_MINUTE`=120 | 读 `ee/tabby-webserver/src/rate_limit.rs` | ✅ |
| `CodeSearchParams` 默认（completion） | 读 `crates/tabby-common/src/api/code.rs` · `default` `+0` | ✅ 0.75/8.0/0.028/20/40 |
| `[answer]` 默认 | 读 `crates/tabby-common/src/config.rs` · `default_answer_code_search_params` `+0` | ✅ 0.5/-1.0/-1.0/10/100 |
| `parallelism` serde 默认 | 读 `default_parallelism` `+0` | ✅ 4（非 1） |
| `tabby-index-cli` 无 `gc` | 读 `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0` | ✅ 仅 Inspect/Bench/Head |
| OAuth 回调路径 | 读 `ee/tabby-webserver/src/routes/oauth.rs` | ✅ `/oauth/callback/{provider}` |
| 26 业务表 / 49 组迁移 | SPEC §4 底账 | ✅（不重测） |

### 3.2 已知缺口和待验证事项

- [ ] **生产未复现**：`Invalid model id` / `Model not found` 等 panic 路径仅在源码确认，未在真实 `tabby serve` 上逐条触发验证。
- [ ] **`.state` 判断**：旧文档用 `jq '.state'`（应为 "ready"）——源码证明无此字段；客户端就绪以 `updateStatus("ready")` 为准，`[待运行验证]` 在真实 agent 日志里确认。
- [ ] **GPU 实测**：`--device cuda` 在 CPU-only 机器上的失败路径未实测。
- [ ] **VACUUM 在线执行**：未在真实运行中的库上验证 `database is locked` 触发条件（理论：WAL 独占写）。
- [ ] **`TABBY_MCP_TOKEN` 鉴权**：`Bearer` 精确匹配的 401 路径未做端到端实测。
- [ ] **`[answer]` vs `[completion]` 阈值**：两套 `code_search_params` 默认值不同的实际效果未做对比实测。

### 3.3 本篇纠正清单（相对旧版）

| 旧版 | 新版 |
|------|------|
| `/v1/health \| jq '.state'` 应为 `"ready"` | `HealthState` **没有** `state` 字段；就绪判定 = HTTP 200 + 客户端 `updateStatus("ready")` |
| 模型加载错误表 `GGUF format invalid`/`Cannot allocate memory`/`CUDA error: out of memory`/`Model file not found`（无源码命中） | 换成源码真实 panic 串：`Invalid model id {id}` / `` Invalid `model_id` <R/N>... `` / `Model not found` / `Failed to fetch model organization <R>` |
| `tabby index gc`（无此子命令） | `tabby-index-cli` 只有 `Inspect`/`Bench`/`Head`；清理靠每小时 `IndexGarbageCollection` |
| VS Code `server.url` 设置 | 扩展配置键是 `tabby.endpoint`（默认 `http://localhost:8080`），连接走 `Connect to Server` 命令 |
| OAuth 回调 `/{provider}/callback` | 实际是 `/oauth/callback/{provider}`（`github`/`google`/`gitlab`/`oidc`） |
| `parallelism` 默认 1 | serde 默认 **4**（`default_parallelism`）；结构体 `Default` 里的 1 仅手工构造用 |
| `[completion] code_search_params` 默认 `min_embedding_score 0.5` | `CodeSearchParams::default()` = `0.75`；`[answer]` 才是 `0.5`（两套默认不同） |
| 用户限流可配 | `USER_REQUEST_LIMIT_PER_MINUTE=120` 硬编码；HTTP 模型级 `rate_limit`（默认 1200）才可配 |
| `tabby scheduler` 子命令可用 | `enum Commands` 无 `scheduler`；作业在 `serve` 内跑（EE feature） |
| 数据库清理含 VACUUM | `DbMaintenanceJob` 只删行；VACUUM 需手工（建议停服） |
