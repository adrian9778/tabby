# 专题：API 服务（HTTP 接口全貌：REST / GraphQL / MCP / SSE / OpenAPI）

> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-17 12:06，工作区干净无未提交改动）。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **范围**：讲清 Tabby 对外暴露的**所有 HTTP 接口**——谁在什么条件下能调用、每个端点收什么发什么、失败看到什么状态码，以及代码里怎么把这些路由装出来（中间件顺序、鉴权、限流、超时、SSE 流式、OpenAPI 文档）。
> **不覆盖**：MCP 协议内部细节（四个工具的响应预算、`source_id` 对齐）见 [MCP 代码搜索服务](topic-mcp-server.md)；`tabby serve` 整体启动顺序见 [serve 启动流程](topic-serve-startup.md)；一次对话从请求到落库的完整链路见 [对话生命周期](topic-chat-lifecycle.md)；GraphQL 全字段逐条展开见 [GraphQL 管理端](topic-graphql-admin.md)。
> **术语**：**REST** = 用 HTTP 方法 + 路径表达操作的接口风格；**GraphQL** = 客户端自己声明要哪些字段的查询语言（Tabby EE 管理面用它）；**MCP** = Model Context Protocol，让 AI 客户端挂载外部工具的协议；**SSE** = Server-Sent Events，服务端单向推流（Chat 用它做打字机效果）；**OpenAPI** = 机器可读的接口说明书（Swagger UI 就是渲染它）；**Bearer token** = `Authorization: Bearer <token>` 这种携带凭证的方式。

---

## 0. 结论速览

### 0.1 一句话说清这篇讲什么

`tabby serve` 启动后，同一个端口上同时跑着**四类接口**：开源 REST（`/v1/*`、`/v1beta/*`）、Prometheus 指标（`/metrics`）、MCP 代码搜索（`/mcp/{slug}`，需环境变量开启）、以及 EE 才有的 GraphQL（`/graphql` + `/subscriptions`）与管理面（`/repositories/*`、`/oauth/*`、`/hub` WebSocket）。请求进门的顺序是**固定的四层**：CORS → Prometheus 计数 → （EE）鉴权+限流 → 业务 handler；出问题时状态码本身就是协议的一部分，因为**错误响应体是空的**。

### 0.2 关键结论（每条都可回源码核验）

| # | 结论 | 证据 |
|---|------|------|
| 1 | **只有 `/v1/*` 与 `/v1beta/*` 受鉴权保护**，其他路径（`/metrics`、`/graphql`、`/mcp/*`、`/hub`）走各自的独立门禁或完全不鉴权 | `ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `authorize_request` `+0` |
| 2 | **`/metrics` 完全不需要鉴权**，且 CORS 是 `permissive()`（任意来源） | `crates/tabby/src/routes/mod.rs` · `run_app` `+2`、`+16` |
| 3 | **`/v1/health` 同时挂 GET 与 POST**；**没有 `/v1beta/health` 这个路由**（限流豁免却按它判，属代码遗留） | `crates/tabby/src/serve.rs` · `api_router` `+19`、`+23`；`ee/tabby-webserver/src/rate_limit.rs` · `is_allowed` `+2` |
| 4 | **错误一律空 body + 状态码**：补全失败 400、Chat 失败 500、事件未知 type 400、无 token 401、限流 429 | 各 `routes/*.rs` 返回值类型 |
| 5 | **`/v1/completions` 未配模型时返回 501，不是 503** | `crates/tabby/src/serve.rs` · `api_router` `+79` |
| 6 | **`/v1/chat/completions` 未配 chat 模型时返回 501**（OpenAPI 注释里写的 405 是错的） | `crates/tabby/src/serve.rs` · `api_router` `+95` |
| 7 | **`/v1/completions` 请求体 7 个字段**：`language`/`segments`/`user`/`debug_options`/`temperature`/`seed`/`mode`；**无** `max_tokens`、无 `stop` | `crates/tabby/src/services/completion.rs` · `CompletionRequest` `+0` |
| 8 | **prompt 模板只认 `{prefix}` 与 `{suffix}` 两个占位符**，`strfmt!` 展开，无 `{language}` | `crates/tabby/src/services/completion/completion_prompt.rs` · `impl PromptBuilder` · `build_prompt` `+5` |
| 9 | **`/v1/events` 的 `type` 只接受 `view`/`select`/`dismiss`**；`select_kind=line` 走**查询串**不走 body | `crates/tabby/src/routes/events.rs` · `log_event` `+6`、`+17` |
| 10 | **`/v1beta/models` 只对 HTTP 模型返回非空数组**；本地模型（`Local`）一律返回 `null` | `crates/tabby/src/routes/models.rs` · `impl From` · `from` `+0` |
| 11 | **入站限流按用户 120 次/分钟**（桶容量 240），`/v1/health` 豁免；**只对识别出用户身份的请求生效** | `ee/tabby-webserver/src/rate_limit.rs` · `Const:USER_REQUEST_LIMIT_PER_MINUTE`；`ee/tabby-webserver/src/service/mod.rs` · `dispatch_request` `+17` |
| 12 | **补全请求有服务端超时**（`config.server.completion_timeout`），Chat **没有超时层** | `crates/tabby/src/serve.rs` · `api_router` `+73` |
| 13 | **Swagger UI 挂在 `/swagger-ui`**，schema 在 `/api-docs/openapi.json`，根路径 `fallback` 302 跳转过去 | `crates/tabby/src/serve.rs` · `main` `+89` |
| 14 | **EE 会把 GraphQL SDL 与 OSS 的 OpenAPI 合并进同一份文档** | `crates/tabby/src/serve.rs` · `main` `+87` |
| 15 | **`x-tabby-user` 是内部约定头**，由 EE 中间件写入、路由层读出覆盖 body 里的 `user` 字段 | `crates/tabby-common/src/axum.rs` · `MaybeUser` `+0`；`crates/tabby/src/routes/completions.rs` · `completions` `+7` |

**适用范围**：想接 Tabby 的 IDE 插件作者、写脚本调接口的人、要改接口的开发者、排查「为什么返回 401/400/501」的运维。
**不做什么**：不教你写 axum（只讲本项目怎么用）；不列举 GraphQL 每个字段（给计数 + 代表性 schema）；不涉及 llama-server 内部 HTTP（见 [llama-server](topic-llama-server.md)）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者与真实入口

| 角色 | 从哪来 | 调哪些接口 |
|------|--------|-----------|
| IDE 插件（VSCode/Vim/IntelliJ/`tabby-agent`） | 用户装了插件、填了 server URL | `/v1/completions`、`/v1/chat/completions`、`/v1/events`、`/v1beta/*` |
| AI 编码客户端（Claude Code / Cursor 等） | 用户手工配 MCP | `/mcp/{slug}` |
| 管理后台（浏览器） | 管理员打开 EE Web UI | `/graphql`、`/subscriptions`、`/repositories/*`、`/oauth/*` |
| 监控系统（Prometheus） | 抓取配置 | `/metrics` |
| 负载均衡 / K8s 探针 | 健康检查配置 | `/v1/health` |
| 运维脚本 / curl | 人手敲 | 任意 |

一个端口（默认 `8080`，本机部署用 `9080`）同时承载全部这些。**没有任何路径前缀区分「开源」和「企业版」**——同一个 `/v1beta/server_setting` 在 OSS 下返回硬编码常量，在 EE 下返回数据库里的真实设置。

### 1.2 前置条件（缺哪条会怎样）

| 前提 | 不满足时的表现 |
|------|---------------|
| 进程已监听端口 | 连接被拒（`Connection refused`），日志无任何请求记录 |
| 要用 `/v1/completions` | 必须有补全模型。缺了返回 **501**，日志打 `Completion model is not configured` |
| 要用 `/v1/chat/completions` | 必须有 chat 模型。缺了返回 **501**（OpenAPI 里写的 405 是文档错误） |
| EE 下要调 `/v1/*` | 必须带 `Authorization: Bearer <token>`。没带 → **401**（空 body） |
| EE 下用普通用户 token | license 无效或 demo 模式时，只有 **owner** token 能用，否则 401 |
| 同一用户高频调用 | 超过 120 次/分钟 → **429**（空 body） |
| 要用 `/mcp/*` | 必须设 `TABBY_MCP_TOKEN`。没设 → 整个 `/mcp` 路由**不存在**，请求落到 fallback（OSS 下 302 到 `/swagger-ui`） |
| 要抓 `/metrics` | 无条件可用，但指标只有 `axum_http_*` 四类，**没有** `tabby_*` 业务指标。另注意：`/metrics` 是 `.layer()` **之后**才注册的，所以**它自己不被 Prometheus 计数**（详见 §2.4） |
| 要用 GraphQL | 必须是 EE 构建（`--features ee`）且未加 `--no-webserver` |

### 1.3 生产流程图（请求进门的四层）

```mermaid
flowchart TD
    A["客户端发请求<br/>任意路径"] --> M0{"/metrics ?"}
    M0 -->|"是"| M1["直接进 metrics handler<br/>不经过任何 layer"]
    M0 -->|"否"| B["PrometheusMetricLayer<br/>计时 + 计数"]
    B --> C["CorsLayer::permissive<br/>任意来源放行"]
    C --> D{"EE 构建？"}
    D -->|"否（OSS）"| H["进业务 handler"]
    D -->|"是"| E{"路径是否 /v1/ 或 /v1beta/ 开头"}
    E -->|"否"| H
    E -->|"是"| F{"Authorization: Bearer 是否有效"}
    F -->|"没带"| G1["401 空 body"]
    F -->|"带了但无效"| G1
    F -->|"有效（JWT 或 auth token）"| I{"该用户是否超 120 次/分"}
    I -->|"是"| G2["429 空 body"]
    I -->|"否"| J["注入 x-tabby-user 头<br/>注入 AllowedCodeRepository"]
    J --> H
    H --> K{"命中哪个路由"}
    K -->|"/v1/completions"| L1["CompletionService::generate"]
    K -->|"/v1/chat/completions"| L2["ChatCompletionStream::chat_stream"]
    K -->|"/v1/events"| L3["EventLogger::log"]
    K -->|"/v1/health"| L4["返回 HealthState 快照"]
    K -->|"/v1beta/models"| L5["返回 ModelInfo"]
    K -->|"/graphql"| L7["juniper 执行"]
    K -->|"/mcp/slug"| L8["MCP 会话"]
    K -->|"都不匹配"| N{"ui 有没有 fallback"}
    N -->|"OSS/EE 都有：302"| N1["302 → /swagger-ui"]
```

**图下说明**：三条「短路」最容易被误判——

1. **`/metrics` 走最左边那条路**：它是在两个 `.layer()` 之后才 `.route()` 上去的，axum 的 layer 只作用于**已存在**的路由，所以 `/metrics` **既不被 Prometheus 计数，也不被 CORS 包裹**（见 §2.6）。
2. 401 发生在业务代码之前，所以**日志里看不到任何 handler 记录**。
3. 429 也一样，且**只有识别出用户身份才限流**，OSS 下永远不触发（OSS 没有用户概念）。
4. **未匹配路径不是 404**：`ui` 上挂了 `.fallback(302 → /swagger-ui)`，所以随便打一个不存在的路径会被重定向（见 §2.8）。

### 1.4 一次真实操作走一遍（curl 补全）

```bash
# 前提：tabby serve 已在 9080 跑着，config.toml 里配了 [model.completion]
curl -s -X POST http://127.0.0.1:9080/v1/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "language": "python",
    "segments": {
      "prefix": "def fib(n):\n    ",
      "suffix": "\n        return fib(n - 1) + fib(n - 2)"
    }
  }'
```

**逐步发生了什么**：

1. CORS 层放行（`permissive`，不校验来源）。
2. Prometheus 层记一次 `axum_http_requests_total`。
3. OSS 构建直接进 handler；EE 构建且没带 token → 到此为止，401。
4. `completions` handler 取 `Extension<AllowedCodeRepository>`、读 `x-tabby-user`（没有就是 `None`）、读 `User-Agent`。
5. 进 `CompletionService::generate`：生成 `cmpl-<uuid>` → 判断 `mode` 是否 `next_edit_suggestion` → 取 `raw_prompt`（无）→ 走 `segments` 分支 → 检索 snippet → 拼 prompt → 调模型 → 记事件。
6. 返回 JSON：

```json
{
  "id": "cmpl-3f2a...",
  "choices": [{ "index": 0, "text": "return fib(n - 1) + fib(n - 2)" }],
  "mode": "standard"
}
```

**同一请求的三种失败**：

| 改了什么 | 返回 | 为什么 |
|---|---|---|
| 删掉 `segments` 且不传 `debug_options.raw_prompt` | `400` | `CompletionError::EmptyPrompt`，路由层统一转 400 |
| EE 下不带 `Authorization` | `401` 空 body | `authorize_request` 直接拒绝 |
| 一分钟内同一 token 调 121 次 | `429` 空 body | `UserRateLimiter::is_allowed` 返回 false |

### 1.5 各端点速查（生产视角，不含内部实现）

| 端点 | 方法 | 谁用 | 成功返回 | 典型失败 |
|------|------|------|----------|----------|
| `/v1/completions` | POST | IDE 补全 | `{id, choices[], debug_data?, mode}` | 400（空 prompt/生成失败）、501（无模型）、401、429 |
| `/v1/chat/completions` | POST | IDE 对话 | SSE 流，每帧 `data: {...}` | 500（流建立失败）、501（无 chat 模型）、401、429 |
| `/v1/events` | POST | IDE 上报采纳/浏览/忽略 | `200` 空 body | 400（`type` 不是三者之一） |
| `/v1/health` | GET / POST | 探针、`tabby status` | `HealthState` 全量快照 | 无失败分支（永远 200） |
| `/v1beta/models` | GET | 客户端发现可用模型 | `{completion?, chat?}` | 无失败分支 |
| `/v1beta/server_setting` | GET | 客户端读服务端开关 | `{disable_client_side_telemetry}` | EE 下读库失败 → 500 |
| `/v1beta/ingestion` | POST / DELETE | 第三方数据摄入（EE） | `200` | 401（registration token 不对） |
| `/metrics` | GET | Prometheus | 文本指标 | 无失败分支 |
| `/graphql` | POST / GET | 管理后台 | `{data, errors?}` | GraphQL 层错误在 `errors` 里，HTTP 仍 200 |
| `/subscriptions` | GET | 管理后台实时订阅 | SSE | — |
| `/mcp/{slug}` | GET/POST/DELETE | AI 客户端 | MCP JSON-RPC | 401（token 不对）、404（未启用） |
| `/hub` | GET | EE 内部 Worker 长连接 | WebSocket | — |
| `/repositories/*` | — | EE 仓库管理 | — | 走 `require_login` |
| `/oauth/*` | — | EE OAuth 登录 | — | — |
| `/avatar/{id}` | GET | EE 用户头像 | `image/*` | 404（无头像） |
| `/background-jobs/{id}/logs` | GET | EE 任务日志下载 | 文件流 | 401、404 |
| `/swagger-ui`、`/api-docs/openapi.json` | GET | 开发者 | Swagger 页面 / OpenAPI JSON | — |

### 1.6 边界与非目标

- **错误体永远是空的**（除 GraphQL）。客户端不能靠解析错误 JSON 拿原因，只能靠状态码 + 服务端日志。这是当前实现的硬事实，不是疏漏。
- **`/v1/health` 永远返回 200**，哪怕模型没加载。判活要看 body 里的 `models.completion`/`models.chat` 是否存在，不能只看状态码。
- **CORS 全开**（`permissive`），浏览器可从任意站点调用。生产环境靠网络层隔离，不靠 CORS。
- **没有 API 版本演进机制**：`/v1beta` 是「还没定稿」的意思，但代码里 `chat/completions` 同时挂了 `/v1` 与 `/v1beta` 两份，行为完全一致。
- **MCP 与 REST 共用端口**，但门禁机制完全不同（一个靠全局环境变量，一个靠数据库 token）。

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图（源码映射表）

| 层次 | 文件 | 关键符号 | 职责 |
|------|------|----------|------|
| 进程入口 | `crates/tabby/src/main.rs` | `main`、`enum Commands` | 解析子命令，`serve` 进 `serve::main` |
| 服务装配 | `crates/tabby/src/serve.rs` | `main`、`api_router`、`merge_args`、`load_model` | 建服务实例、拼 Router、挂 EE |
| 监听与中间件 | `crates/tabby/src/routes/mod.rs` | `run_app` | CORS + Prometheus + `/metrics` + 绑定端口 |
| 补全 handler | `crates/tabby/src/routes/completions.rs` | `completions` | 抽头、转调服务、错误转 400 |
| Chat handler | `crates/tabby/src/routes/chat.rs` | `chat_completions`、`ChatState`、`chat_completions_utoipa` | 建 SSE 流、过滤 `Stream ended` |
| 事件 handler | `crates/tabby/src/routes/events.rs` | `log_event` | 按 `type` 分发三个 `Event` 变体 |
| 健康 handler | `crates/tabby/src/routes/health.rs` | `health` | 克隆 `HealthState` 返回 |
| 模型/设置 handler | `crates/tabby/src/routes/models.rs`、`server_setting.rs` | `models`、`setting`、`ModelInfo` | 静态/半静态配置返回 |
| 指标 handler | `crates/tabby/src/routes/metrics.rs` | `metrics` | `PrometheusHandle::render()` |
| 补全业务 | `crates/tabby/src/services/completion.rs` | `CompletionService`、`generate`、`generate_next_edit_suggestion`、`text_generation_options` | 检索增强 + prompt 组装 + 模型调用 + 事件 |
| prompt 组装 | `crates/tabby/src/services/completion/completion_prompt.rs` | `PromptBuilder`、`build`、`collect`、`build_prefix` | snippet 检索、注释化拼装、`strfmt!` 展开 |
| 健康快照 | `crates/tabby/src/services/health.rs` | `HealthState`、`ModelsHealth`、`ModelHealth`、`Version` | 采集 CPU/GPU/模型/版本 |
| 公共类型 | `crates/tabby-common/src/api/event.rs` | `LogEventRequest`、`Event`、`EventLogger`、`ComposedLogger` | 事件协议 + 双写日志器 |
| 用户头解析 | `crates/tabby-common/src/axum.rs` | `MaybeUser`、`AllowedCodeRepository`、`closest_match` | 读 `x-tabby-user`、仓库白名单匹配 |
| OpenAPI 定义 | `crates/tabby/src/serve.rs` | `struct ApiDoc`、`struct SecurityAddon` | utoipa 声明 + Bearer 安全方案 |
| EE 路由合并 | `ee/tabby-webserver/src/routes/mod.rs` | `create`、`require_login_middleware`、`require_registration_token`、`server_setting`、`avatar`、`background_job_logs` | GraphQL/hub/oauth/repositories 装配 |
| EE 鉴权 | `ee/tabby-webserver/src/service/mod.rs` | `impl ServerContext` · `authorize_request`、`impl WorkerService for ServerContext` · `dispatch_request` | 白名单、token 校验、限流、扩展注入 |
| EE Bearer 抽取 | `ee/tabby-webserver/src/axum/extract.rs` | `AuthBearer`、`extract_bearer_token` | query 优先于 header |
| EE 限流 | `ee/tabby-webserver/src/rate_limit.rs` | `UserRateLimiter`、`is_allowed`、`Const:USER_REQUEST_LIMIT_PER_MINUTE` | 每用户令牌桶 |
| GraphQL 根 | `ee/tabby-schema/src/schema/mod.rs` | `create_schema`、`Root` | Query/Mutation/Subscription 聚合 |
| MCP 装配 | `crates/tabby-mcp-server/src/lib.rs` | `routes`、`endpoint`、`require_token` | 逐仓库挂载 |

### 2.2 技术前置条件

| 条件 | 代码位置 | 说明 |
|------|----------|------|
| `config.model.completion` 或 `--model` | `crates/tabby/src/serve.rs` · `merge_args` `+0` | 决定 `completion` 是否为 `Some`，进而决定挂真 handler 还是 501 |
| `config.model.chat` 或 `--chat-model` | 同上 `+8` | 同上，决定 chat 两处路由 |
| `config.server.completion_timeout` | `crates/tabby/src/serve.rs` · `api_router` `+73` | 默认值来自 `CompletionConfig::default`，单位秒 |
| `TABBY_MCP_TOKEN` | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 没设就返回空 Router |
| `TABBY_EMBEDDING_ENABLED` | `tabby-common/src/config.rs` · `is_embedding_service_enabled` | 决定 `code: Option<CodeSearch>`，影响 `semantic_search` 与检索增强 |
| `--features ee` | `Cargo.toml` + `crates/tabby/src/serve.rs` 的 `#[cfg(feature = "ee")]` | 决定是否合并 EE 路由、是否加鉴权层 |
| `--no-webserver`（EE 隐藏参数） | `crates/tabby/src/serve.rs` · `ServeArgs` `+0` | 关掉 EE Web 服务，此时才在 OSS 侧挂 `server_setting` |
| license 有效性 | `ee/tabby-webserver/src/service/mod.rs` · `authorize_request` `+24` | 无效则 auth token 必须是 owner |
| `is_demo_mode()` | 同上 `+25` | demo 模式同样强制 owner |

### 2.3 开发实现图（装配与调用）

```mermaid
flowchart TB
    subgraph entry["进程入口"]
        M["main.rs · main"]
        S["serve.rs · main"]
        RA["routes/mod.rs · run_app"]
    end
    subgraph build["服务构建"]
        L["load_model<br/>下载缺的模型"]
        E["embedding::create"]
        C["create_completion_service_and_chat"]
        CS["create_code_search"]
    end
    subgraph router["Router 拼装"]
        AR["api_router"]
        R1["/v1/completions + TimeoutLayer"]
        R2["/v1/chat/completions"]
        R3["/v1beta/chat/completions"]
        R4["/v1/events /v1/health /v1beta/models"]
        R5["/v1beta/server_setting"]
        R6["tabby_mcp_server::routes"]
    end
    subgraph ee["EE 合并"]
        W["Webserver::attach"]
        G["/graphql /subscriptions /hub /oauth /repositories"]
    end
    M --> S --> L --> E --> CS --> C --> AR
    AR --> R1 & R2 & R3 & R4 & R5 & R6
    AR --> W --> G
    AR --> RA
    RA --> BIND["TcpListener::bind<br/>axum::serve"]
```

**图下说明**：`api_router` 返回的是**未加 CORS/Prometheus 的裸 Router**，`run_app` 才是最后加中间件并绑端口的地方。EE 的 `attach` 发生在 `api_router` 之后、`run_app` 之前——所以 EE 的鉴权层是**最内层**（离 handler 最近），CORS 在最外层。

### 2.6 中间件顺序（从外到内，最容易搞错的一点）

axum 的 `.layer()` 是**后加的在外层**。`run_app` 的写法：

```rust
let app = api
    .layer(CorsLayer::permissive())      // 内层？不，先写的先被包住
    .layer(prometheus_layer)             // 外层
    .route("/metrics", ...);
```

实际执行顺序（请求从外到内）：

1. `PrometheusMetricLayer`（最后 `.layer` 的，最外）
2. `CorsLayer::permissive()`
3. `/metrics` 路由匹配
4. `api` 里 EE 加的 `distributed_tabby_layer`（鉴权+限流）
5. 业务 handler

**这意味着**：401/429 的请求**已经被 Prometheus 统计过了**（你能在 `/metrics` 里看到它们），但**没有被 CORS 之外的任何东西拦**。反过来，`/metrics` 自己也在 Prometheus 层之内，所以抓指标这个动作本身也被计数。

### 2.7 每个端点的实现要点

#### 2.7.1 `/v1/completions`

签名（`crates/tabby/src/routes/completions.rs` · `completions` `+0`）：

```rust
pub async fn completions(
    State(state): State<Arc<CompletionService>>,
    Extension(allowed_code_repository): Extension<AllowedCodeRepository>,
    TypedHeader(MaybeUser(user)): TypedHeader<MaybeUser>,
    user_agent: Option<TypedHeader<headers::UserAgent>>,
    Json(mut request): Json<CompletionRequest>,
) -> Result<Json<CompletionResponse>, StatusCode>
```

**四个 extractor 的顺序有意义**：`Json` 放最后是因为它消费 body，前面的 `Extension`/`TypedHeader` 只读头。若把 `Json` 放前面会编译不过（body 只能被消费一次）。

`generate` 的分支树（`crates/tabby/src/services/completion.rs` · `CompletionService.generate` `+0`）：

```mermaid
flowchart TD
    A["generate 入口"] --> B["生成 cmpl-uuid"]
    B --> C{"mode == next_edit_suggestion"}
    C -->|"是"| N["generate_next_edit_suggestion"]
    C -->|"否"| D{"debug_options.raw_prompt 有值"}
    D -->|"是"| E["直接用 raw_prompt<br/>snippets 为空"]
    D -->|"否"| F{"request.segments 有值"}
    F -->|"否"| X["Err EmptyPrompt → 400"]
    F -->|"是"| G{"prefix/suffix 含 CRLF"}
    G -->|"是"| H["标记 use_crlf"]
    G -->|"否"| I["正常"]
    H --> J["build_snippets 检索增强"]
    I --> J
    J --> K["PromptBuilder::build<br/>strfmt 展开 prefix/suffix"]
    K --> L["engine.generate"]
    L --> M["记 Event::Completion<br/>返回 CompletionResponse"]
```

**关键细节（源码可核）**：

- `completion_id` 格式固定为 `cmpl-{uuid}`，客户端上报事件时要原样带回。
- CRLF 处理是**双向**的：prompt 里把 `\r\n` 压成 `\n`（`override_prompt`），生成结果再把单独的 `\n` 补回 `\r\n`（`override_generated_text`，用正则 `([^\r])\n` 避免重复加）。这是为了 Windows 编辑器里光标位置不漂移。
- `next_edit_suggestion` 模式的 `max_decoding_tokens` 是标准模式的 **2 倍**（`config.max_decoding_tokens * 2`）。
- 该模式下 `segments` 和 `segments.edit_history` **两个都必须有**，缺任何一个都返回 `EmptyPrompt` → 400。
- 响应里的 `mode` 字段在标准模式恒为 `"standard"`，next-edit 模式恒为 `"next_edit_suggestion"`——**注意它回填的是硬编码值，不是请求里的 `mode`**（请求传了别的值，走标准分支，响应仍是 `"standard"`）。

#### 2.7.2 `/v1/chat/completions`

`chat_completions`（`crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`）返回 `Sse<impl Stream<Item = Result<Event, anyhow::Error>>>`。

流式处理里有一个**必须存在的特判**：

```rust
if let OpenAIError::StreamError(content) = err {
    if content == "Stream ended" {
        break;
    }
}
```

`async_openai_alt` 在上游正常结束时抛的是字符串 `"Stream ended"` 的 `StreamError`，不是 `None`。不特判就会把它当错误 `yield Err(...)`，客户端收到一个假的流错误。**这是本项目最容易踩的坑之一**。

`state.logger.log(user, LoggerEvent::ChatCompletion {})` 在**返回 SSE 之前**调用，所以事件记录的是「发起了一次对话」，**不是**「对话完成」。流中途断开也照样记了一次。

#### 2.7.3 `/v1/events`

`log_event` 是三个 `if/else if` 分支，没有 `match`。`type` 字段靠 `#[serde(rename = "type")]` 映射到 `event_type`。

`select_kind` 从 `Query<HashMap<String,String>>` 读：

```rust
let is_line = params.get("select_kind").map(|x| x == "line").unwrap_or(false);
```

所以 `POST /v1/events?select_kind=line` 才是「按行采纳」，body 里写 `select_kind` **无效**（会被忽略，因为 `LogEventRequest` 没这个字段，serde 默认忽略未知字段）。

`elapsed` 是 `Option<u32>`，只在 `select` 与 `dismiss` 里用；`view` 分支不读它。

#### 2.7.4 `/v1/health`

`health` 只是 `Json(state.as_ref().clone())`——**状态在启动时算一次，之后不变**。所以：

- `cpu_info`/`cpu_count` 是进程启动那一刻的快照，机器负载变化不会反映。
- `models.*` 反映的是**配置**，不是**运行时健康**。模型加载失败也照样显示配置里有。
- `version.git_sha` 来自编译期 `env!("VERGEN_GIT_SHA")`，即**构建时的 commit**，不是运行时。

`HealthState` 的 serde 行为：所有 `Option` 字段带 `skip_serializing_if = "Option::is_none"`，`cuda_devices` 带 `skip_serializing_if = "Vec::is_empty"`。所以在 Mac 上（无 CUDA）响应里**根本没有 `cuda_devices` 这个键**，不是空数组。

#### 2.7.5 `/v1beta/models`

`impl From<Config> for ModelInfo` 只匹配 `ModelConfig::Http` 分支：

```rust
if let Some(ModelConfig::Http(completion_http_config)) = models.completion {
```

本地模型（`ModelConfig::Local`）走不进任何分支，`completion` 保持 `None` → 序列化成 `null`（`Option<Vec<String>>` 没有 `skip_serializing_if`）。**所以本机部署（全是 Local）调这个接口只会得到 `{"completion":null,"chat":null}`**，这是设计如此，不是 bug——这个接口是给「客户端要发现远端有哪些模型名」用的。

#### 2.7.6 `/v1beta/server_setting`

OSS 版本（`crates/tabby/src/routes/server_setting.rs` · `setting` `+0`）硬编码 `disable_client_side_telemetry: false`。EE 版本（`ee/tabby-webserver/src/routes/mod.rs` · `server_setting` `+0`）读 `setting().read_security_setting()`，失败返回 500。

**挂载条件**很绕（`crates/tabby/src/serve.rs` · `api_router` `+110` 附近）：

- EE 且 `--no-webserver`：OSS 的挂上去。
- EE 且**没**加 `--no-webserver`：EE 的 `create()` 里覆盖挂载（`.route` 同路径，后者覆盖前者）。
- 非 EE：OSS 的挂上去。

### 2.8 鉴权与限流的完整判据

`authorize_request`（`ee/tabby-webserver/src/service/mod.rs` · `+0`）的逻辑可以压成一张表：

| 路径 | 有 Bearer | token 类型 | 结果 |
|------|-----------|-----------|------|
| 不以 `/v1/` 或 `/v1beta/` 开头 | — | — | **放行，user=None**（不限流） |
| `/v1/*` | 无 | — | **401** |
| `/v1/*` | 有 | JWT 有效 | 放行，user=JWT.sub |
| `/v1/*` | 有 | JWT 无效 → auth token 有效且 license 有效 | 放行，user=token 对应 id |
| `/v1/*` | 有 | JWT 无效 → auth token 有效但 license 无效/demo | **401**（除非是 owner） |
| `/v1/*` | 有 | 两者都无效 | **401** |

`AuthBearer` 的抽取顺序（`extract.rs` · `AuthBearer` `+0`）：**先查 query `?access_token=`，再查 header**。所以 `?access_token=xxx` 可以绕过 header 检查——这是给 SSE/WebSocket 这类不能自定义头的场景留的口子，但也意味着**token 会出现在 URL 里**（可能进 access log）。

`extract_bearer_token` 只认 `"Bearer"`（大写 B），`"bearer"` 小写会被判为无效。

### 2.9 超时、限流、并发

| 机制 | 作用域 | 参数 | 位置 |
|------|--------|------|------|
| 补全超时 | 仅 `/v1/completions` | `config.server.completion_timeout` 秒 | `crates/tabby/src/serve.rs` · `api_router` `+73` |
| Chat 超时 | **无** | — | 无 `TimeoutLayer` |
| 用户限流 | EE 下 `/v1/*`、`/v1beta/*` | 120/min，桶 240，初始 120 | `ee/tabby-webserver/src/rate_limit.rs` |
| 限流豁免 | `/v1/health`、`/v1beta/health` | — | `is_allowed` `+2` |
| MCP 并发 | 每会话独立 | — | 见 MCP 专题 |

**限流的三个容易误解的点**：

1. **只对 `user.is_some()` 生效**（`ee/tabby-webserver/src/service/mod.rs` · `dispatch_request` `+17`）。OSS 下永远没有 user，所以**OSS 完全不限流**。
2. 限流器是 `TimedCache` 存的，**60 秒不活跃就被回收**——用户隔一分钟再来，桶会重建（重新从 120 开始）。
3. 限流 key 是 **user id**，不是 IP，也不是 token 字符串。

### 2.10 OpenAPI 与 Swagger

`struct ApiDoc` 用 utoipa 的 derive 声明了 5 个路径（`log_event`、`completions`、`chat_completions_utoipa`、`health`、`setting`）与 12 个 schema。挂载在：

```rust
SwaggerUi::new("/swagger-ui").url("/api-docs/openapi.json", doc)
```

外加 `fallback` 302 到 `/swagger-ui`——所以访问任意不存在的路径（在 OSS 下）会被**重定向**，不是 404。

**文档与实现不一致的三处**（写接口文档时别照抄 OpenAPI）：

| OpenAPI 写的 | 实际 |
|---|---|
| `/v1/chat/completions` 未配模型返回 405 | 返回 **501** |
| `/v1beta/models` 响应 body 声明为 `ServerSetting` | 实际是 `ModelInfo` |
| `/v1/chat/completions` 声明 422（prompt malformed） | 代码里没有 422 分支，只有 500 |

`chat_completions_utoipa` 这个函数体是 `unimplemented!()`——它**只为了生成 OpenAPI 而存在**，永远不会被路由调用。这是 utoipa 的常见手法。

### 2.11 EE 路由装配的三个独立门禁

`ee/tabby-webserver/src/routes/mod.rs` · `create` `+0` 里，不同路由挂在不同中间件后面，**互相之间没有继承关系**：

```mermaid
flowchart LR
    A["api（OSS 的 Router）"] --> B["distributed_tabby_layer<br/>鉴权 + 限流"]
    B --> C["/v1/* /v1beta/*"]
    A --> D["protected_api<br/>require_login"]
    D --> E["/background-jobs/{id}/logs"]
    A --> F["registration_api<br/>require_registration_token"]
    F --> G["/v1beta/ingestion*"]
    A --> H["无中间件"]
    H --> I["/graphql /subscriptions /hub<br/>/repositories/* /avatar /oauth"]
```

**注意**：`distributed_tabby_layer` 只 `.layer()` 到 `api`（即 OSS 那个 Router），**不覆盖**后面 `.merge()` 进来的 `protected_api` 与 `registration_api`。所以：

- `/background-jobs/*` 走 **JWT 校验**（`require_login_middleware`），不是 auth token。
- `/v1beta/ingestion` 走 **registration token**（一个单独存在数据库里的字符串），不是用户 token。
- `/graphql` **完全不经过任何 axum 中间件**，鉴权在 juniper 的 `Context` 里做（`FromAuth::build`）。

### 2.12 测试覆盖情况

| 有单测 | 位置 | 测了什么 |
|---|---|---|
| `test_completion_service` | `completion.rs` 底部 | 用 mock 引擎验证 prompt 拼装与返回 |
| `test_contains_crlf` | 同上 | CRLF 检测 |
| `test_closest_match` 系列（4 个） | `tabby-common/src/axum.rs` | 仓库 URL 匹配的各种变形 |
| `test_user_rate_limiter` | `ee/tabby-webserver/src/rate_limit.rs` | 前 120 次通过、第 121 次拒绝、health 豁免 |

| 无单测 | 风险 |
|---|---|
| 所有 `routes/*.rs` 的 handler | 状态码映射（400/501/500）没有测试锁住，改动易破 |
| SSE 流的 `"Stream ended"` 特判 | 无测试，回归时会静默退化 |
| `authorize_request` 的 license 分支 | 无测试，靠人工验证 |
| GraphQL 层 | 有集成测试但不在本专题范围 |

---

## 3. 验证、缺口与后续

### 3.1 代码回核记录

| 结论 | 核验方式 | 结果 |
|------|----------|------|
| 无 `/v1beta/health` 路由 | 全文搜 `api_router` 里所有 `.route(` 调用 | 确认只有 `/v1/health` 两次（GET+POST） |
| 未配模型返回 501 | 读 `crates/tabby/src/serve.rs` · `api_router` 的 `else` 分支 | 确认 `StatusCode::NOT_IMPLEMENTED` |
| 限流 120/min | 读常量 + 单测断言 | 一致 |
| prompt 只有两个占位符 | 读 `build_prompt` 的 `strfmt!` 调用 + 单测默认模板 | 一致 |
| `MaybeUser` 不拒请求 | 读 `decode` 实现 | 无值时返回 `Ok(MaybeUser(None))`，不是 Err |

### 3.2 已知缺口与待验证

- [ ] `config.server.completion_timeout` 的默认值未在本篇写死——它来自 `CompletionConfig::default()`，需要读 `tabby-common/src/config.rs` 确认（本篇未展开）。
- [ ] `/v1beta/ingestion` 的请求体结构未展开（属于 ingestion 子系统，不是「API 服务」核心）。
- [ ] GraphQL 的 43/62/5 计数来自旧文档，本篇未重新统计（该范围现由 [GraphQL 管理端](topic-graphql-admin.md) 承接）。
- [ ] `distributed_tabby_layer` 在 worker 模式下的实际行为（`dispatch_request` 是否转发到远端）未验证。
- [ ] `[待运行验证]` 各状态码在真实进程上的实测——本篇结论全部来自源码阅读，未起服务逐条打。

### 3.3 本篇相对旧文档的纠正

> 「旧文档说法」指本库 2026-12-22 重建前的 `05-api-reference` 篇；该篇已不存在，其范围现由 [HTTP 接口与鉴权](../sourceReader/10-HTTP接口与鉴权.md) 与 [GraphQL 管理端](topic-graphql-admin.md) 承接。下表保留原始记录以便追溯。

| 旧文档说法 | 纠正 |
|---|---|
| `05-api-reference` 1.1 表格写 `/v1/health`、`/v1beta/health` | **`/v1beta/health` 不存在**，只有 `/v1/health`（GET+POST） |
| `05-api-reference` 0.2 第 14 条「未配模型返回 501；503 在 REST 侧无对应实现」 | 正确，本篇补充「chat 端点同样 501，而 OpenAPI 注释写 405 是错的」 |
| 旧文档未提 | 补充 `/swagger-ui` fallback 302、CORS permissive、`?access_token=` 旁路 |
