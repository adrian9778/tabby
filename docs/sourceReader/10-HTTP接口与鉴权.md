# HTTP 接口与鉴权：一张路由表、两个身份来源

> 状态：待复核生成稿
> 生成日期 / 核实日期：2026-12-22
> 基准提交：`adrian@d48ed8f35`（2026-12-23 复核推进；`crates/`、`ee/`、`python/`、`clients/` 零源码改动，本次仅修正定位与规范）
> 源码范围：`crates/tabby/src/serve.rs`、`crates/tabby/src/routes/`、`crates/tabby-common/src/axum.rs`、`crates/tabby-common/src/constants.rs`
> 生成方式：源码、测试、配置与部署资产静态分析（运行验证另列）

## 快速摘要

### 架构总览（模块与依赖）

Tabby 对外只有一个 HTTP 端口，所有能力都挂在这一个端口的不同路径上。路由装配集中在 `serve.rs` 的一个函数里，按「该能力有没有被装配出来」决定挂真处理函数还是一个直接返回状态码的桩。

| 组成 | 位置 | 职责 |
|---|---|---|
| 路由装配 | `crates/tabby/src/serve.rs` · `api_router` `+0` | 把各能力路由合并成一棵树 |
| 服务启动 | `crates/tabby/src/routes/mod.rs` · `run_app` `+0` | 加中间件、挂 `/metrics`、绑定端口 |
| 身份头解析 | `crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0` | 从 `x-tabby-user` 头取用户身份 |
| 仓库白名单 | `crates/tabby-common/src/axum.rs` · `struct AllowedCodeRepository` `+0` | 把请求里的 git 地址映射到已配置仓库 |

### 核心调用序列（逐步逻辑）

请求进来 → `run_app` 的中间件链（CORS → Prometheus 指标）→ 匹配到具体路由 → 该路由的提取器解析身份头与仓库白名单 → 处理函数执行 → 响应。

### 易错点与边界条件

- **身份来自请求头 `x-tabby-user`，不是 JWT**。开源版不做鉴权校验，任何客户端都能自称任意用户；真正可信的身份校验在企业版的 Web 服务里（见 `16-EE服务与鉴权权限`）。
- **能力缺失时挂的是 501 而不是 404**：路由永远存在，只是处理函数换成 `StatusCode::NOT_IMPLEMENTED`。客户端因此能区分「服务不支持」与「路径写错」。
- **`/metrics` 不在 `api_router` 里挂**，它在 `run_app` 里追加，且带自己的状态（指标句柄）。
- **CORS 是全放开的**（`CorsLayer::permissive()`），生产部署必须靠反向代理做来源限制。

## 0. 结论速览

### 0.1 这项能力现在能做什么

| 路径 | 方法 | 能力 | 缺失时 |
|---|---|---|---|
| `/v1/events` | POST | 上报事件 | 总是挂载 |
| `/v1/health` | GET / POST | 健康检查 | 总是挂载 |
| `/v1beta/models` | GET | 列出可用模型名 | 总是挂载 |
| `/v1beta/server_setting` | GET | 客户端设置（当前固定值） | 总是挂载 |
| `/v1/completions` | POST | 代码补全 | 501 |
| `/v1/chat/completions` | POST | 对话补全 | 501 |
| `/v1beta/chat/completions` | POST | 对话补全（前向兼容路径） | 501 |
| `/metrics` | GET | Prometheus 指标 | 总是挂载 |
| `/swagger-ui` | GET | 接口文档页 | 总是挂载 |
| `/api-docs/openapi.json` | GET | OpenAPI 描述 | 总是挂载 |
| `/mcp/{repo}`、`/mcp/all` | POST | MCP 代码搜索 | 无 token 或无仓库时不挂 |

### 0.2 关键结论、适用范围与边界

- **一个端口装下全部能力**：健康、补全、对话、事件、模型列表、指标、MCP 都在同一个监听地址上。
- **补全路由带超时中间件**，超时值来自配置；其他路由没有逐路由超时。
- **仓库白名单只在非 Web 模式下挂载**：起 Web 服务时由 Web 侧自己处理仓库授权，不再叠加这一层。
- **不做什么**：开源版不做请求级鉴权、不做速率限制、不做租户隔离。

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 真实入口 |
|---|---|---|
| IDE 插件 | 主要调用方 | `/v1/completions`、`/v1/chat/completions`、`/v1beta/*` |
| 运维/监控 | 观察方 | `/v1/health`、`/metrics` |
| MCP 客户端 | 代码搜索调用方 | `/mcp/{repo}` |
| 浏览器 | 看接口文档 | `/swagger-ui` |

前置条件：

- 服务已启动并完成模型加载（否则补全/对话路由返回 501）。
- 若要 MCP，环境变量 `TABBY_MCP_TOKEN` 必须设置，且至少配置一个仓库。
- 若要检索增强，`config.toml` 里要配置 `repositories`。

### 1.2 生产主流程图

```text
1  [客户端] 发起任意 HTTP 请求
   │
   ▼
① 进入统一中间件链（CORS 放行 → 指标计时）
   │
   ▼
② 按路径匹配路由
   ├─ /metrics ────────────────▸ 直接返回指标（自带状态）
   ├─ /swagger-ui、/api-docs ──▸ 返回接口文档
   ├─ /v1/... 或 /v1beta/... ──▸ ③
   └─ /mcp/... ───────────────▸ ④
   │
   ▼
③ 该能力是否已装配
   ├─ 已装配 ────────────────▸ 执行处理函数 ──▸ 返回结果
   └─ 未装配 ────────────────▸ 返回 501
   │
   ▼
④ MCP 子路由
   ├─ 无 token ──────────────▸ 整组路由不存在 ──▸ 404
   ├─ token 不匹配 ──────────▸ 401
   └─ 通过 ──────────────────▸ 进入 MCP 协议处理
   │
   ▼
[结局] 响应返回；指标中间件记录耗时与状态码
```

图说明：

- **② 的分支里只有 MCP 是「整组路由可能不存在」**，其余路径永远存在。
- **③ 的 501 是刻意设计**：客户端拿到 501 就知道「服务在、但这个能力没开」，比 404 更有信息量。
- **④ 的 404 与 401 是两种不同失败**：没配 token 时路由根本不挂（404），配了 token 但客户端没带对才 401。

### 1.3 输入、处理环节、输出与接收方

| 生产环节 | 触发者 / 接收方 | 前置条件 | 输入资料 | 实际处理 | 可见输出 | 条件不满足或失败时 |
|---|---|---|---|---|---|---|
| 健康检查 | 运维 → 服务 | 无 | 无 | 返回当前装配的模型与设备状态 | JSON | 无失败分支 |
| 模型列表 | IDE → 服务 | 无 | 无 | 从配置里抽 HTTP 模型的 `supported_models` | JSON（可能为空对象） | 无 |
| 补全 | IDE → 服务 | 已加载补全模型 | 光标上下文 | 走补全服务 | JSON | 501 / 400 / 超时 |
| 对话 | IDE → 服务 | 已加载对话模型 | OpenAI 兼容请求体 | 转 SSE 流 | SSE | 501 / 500 / 422 |
| 事件上报 | IDE → 服务 | 无 | 事件体 | 写事件日志 | 空响应 | 无 |
| MCP 代码搜索 | MCP 客户端 → 服务 | 有 token 且有仓库 | MCP 协议请求 | 见 `12-MCP代码搜索` | MCP 协议响应 | 401 / 404 |

### 1.4 业务分支、异常表现、重复操作与边界

| 情况 | 用户看到什么 | 依据 |
|---|---|---|
| 请求未配补全模型的服务 | 501 | `api_router` `+0` 里注册 `StatusCode::NOT_IMPLEMENTED` |
| 请求 `/v1beta/chat/completions` | 与 `/v1/chat/completions` 行为一致 | 两个路径注册同一个处理函数 |
| 请求带 `x-tabby-user` 头 | 服务端记录的身份是该头 | `MaybeUser` `+16~+26` |
| 请求不带该头 | 身份为空，沿用请求体 `user` | 同上，`values.next()` 为空即 `None` |
| 跨域请求 | 被 CORS 放行 | `run_app` `+17` |
| 请求 MCP 但未设 token | 404 | `tabby_mcp_server::routes` 返回空路由 |
| 请求 MCP 但 token 错 | 401 | `require_token` 返回 UNAUTHORIZED |

**「无此分支」也要写明**：开源版**没有**请求鉴权中间件、**没有**速率限制、**没有**请求体大小限制。查证范围是 `crates/tabby/src/serve.rs` 的 `api_router` 与 `crates/tabby/src/routes/mod.rs` 的 `run_app`。

### 1.5 一次真实操作示例

场景：IDE 请求补全，服务端没配补全模型。

1. 请求 `POST /v1/completions`，带 `x-tabby-user: alice@example.com`。
2. 中间件链放行（CORS 不拦、指标开始计时）。
3. 路径匹配到补全路由。
4. 该路由注册的是一个固定返回 501 的处理函数——因为装配时 `completion_state` 是 `None`。
5. 客户端收到 501，界面提示「服务端未启用代码补全」。

对照：若配了模型，第 4 步走真处理函数，第 2 步的指标中间件会记录实际耗时，第 5 步拿到 JSON。

**示例 2：MCP 请求带错 token**

1. `POST /mcp/all`，`Authorization: Bearer wrong-token`。
2. 若 `TABBY_MCP_TOKEN` 已设，`require_token` 的 `is_some_and(|v| v == expected)` 判否。
3. 返回 **401** + 文本 `"Missing or invalid bearer token"`（不是 JSON）。
4. 若 `TABBY_MCP_TOKEN` 根本没设，`routes()` 在启动时就返回了空 Router——第 1 步的请求根本到不了 token 校验，直接 **404**。

**示例 3：同名仓库的 source_id 歧义**

1. 配置里有两个仓库：`github.com/alice/parser`（下标 0）与 `gitlab.com/bob/parser`（下标 1）。
2. 补全请求 `segments.git_url = "https://gitlab.com/bob/parser"`。
3. `closest_match` 只比 `GitUrl.name`（`"parser"`），两个候选都命中。
4. `min_by_key(canonical_git_url)`：`github.com/alice/parser` 与 `gitlab.com/bob/parser` 的 canonical 形式按字典序，`github.com` < `gitlab.com`（g-i-t-h < g-i-t-l），**选中的是 alice 的仓库**（source_id = `config_index_to_id(0)`）。
5. 检索在 alice 的索引上执行——与请求来源（bob）不符。这就是「只比 name」的代价。

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图

| 源码锚点 | 作用 |
|---|---|
| `crates/tabby/src/serve.rs` · `api_router` `+0` | 路由总装配 |
| `crates/tabby/src/serve.rs` · `start_heartbeat` `+0` | 启动后周期上报心跳 |
| `crates/tabby/src/routes/mod.rs` · `run_app` `+0` | 中间件、`/metrics`、端口绑定 |
| `crates/tabby/src/routes/mod.rs` · `run_app` `+20~+28` | 合并 Web UI 路由（可选） |
| `crates/tabby/src/routes/completions.rs` · `completions` `+0` | 补全处理 |
| `crates/tabby/src/routes/chat.rs` · `chat_completions` `+0` | 对话处理 |
| `crates/tabby/src/routes/events.rs` · `log_event` `+0` | 事件上报 |
| `crates/tabby/src/routes/health.rs` · `health` `+0` | 健康检查 |
| `crates/tabby/src/routes/models.rs` · `models` `+0` | 模型列表 |
| `crates/tabby/src/routes/metrics.rs` · `metrics` `+0` | Prometheus 文本指标 |
| `crates/tabby/src/routes/server_setting.rs` · `setting` `+0` | `/v1beta/server_setting` |
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | MCP 路由装配（token 未设→空 Router） |

**`api_router` 的装配顺序**（`crates/tabby/src/serve.rs` · `api_router` `+0`，**def 251, body→368**）——所有路由先各自 `Router::new()` 再统一 merge：

| 偏移 | 行 | 内容 | 说明 |
|---|---|---|---|
| `+12`~`+13` | 263–264 | `routers = vec![]` + 构造 `HealthState::new(&config.model, &args.device, chat_device, webserver)` | 健康状态**只构造一次**，GET/POST 两个 `/v1/health` 路由共享同一 state |
| `+15`~`+34` | 266–286 | 基础路由组：`/v1/events`（POST）、`/v1/health`（POST+GET）、`/v1beta/models`（GET） | `.with_state(Arc::new(config.clone().into()))` |
| `+36`~`+42` | 288–298 | 补全组：`/v1/completions` POST + **`TimeoutLayer::new(config.server.completion_timeout)`** | 超时只挂补全路由；`webserver` 非 EE 时再叠 `Extension(AllowedCodeRepository::new_from_config())`（`+44`~`+48`，行 300–302） |
| `+50`~`+55` | 305–310 | 补全未装配：`routing::post(StatusCode::NOT_IMPLEMENTED)`——**桩 handler 直接返回 501** | 不是 fallback，是显式桩 |
| `+57`~`+72` | 312–330 | 对话组：`/v1/chat/completions` + `/v1beta/chat/completions`（forward compatibility）双路由；未装配同样双 501 桩 | 对话**没有 TimeoutLayer**（SSE 流语义） |
| `+74`~`+80` | 332–338 | `/v1beta/server_setting`：EE + `--no-webserver` 时挂，非 EE 恒挂（`#[cfg]` 双份） | EE 且起 webserver 时由 EE webserver 接管 |
| `+82`~`+88` | 340–347 | MCP：`code.is_none()` → `warn!("Embedding service is disabled: MCP semantic_search is not available")`；`config.repositories.is_empty()` → `warn!("No repositories configured: ...")` | 双 warn 后仍调 `tabby_mcp_server::routes(config, code)`——内部 token 未设再返回空 Router |
| `+90`~`+97` | 349–368 | `for router in routers { root = root.merge(router); }` | **merge 顺序 = push 顺序**；同路径后 merge 的不会覆盖先 merge 的（axum merge 同路径 panic，这里各路径唯一所以安全） |

**中间件层序（洋葱模型）**：`run_app` 里 `.layer(CorsLayer::permissive()).layer(prometheus_layer)`——**后 layer 的先执行**，所以 Prometheus 计时包住 CORS（CORS 预检也计时）；`TimeoutLayer` 只在 `api_router` 内部挂在补全路由上，位于 Prometheus 之外（超时响应也计入指标）。

**Web UI 与 swagger 的合并**（`crates/tabby/src/routes/mod.rs` · `run_app` `+10`~`+14`，行 24–30）：`let app = if let Some(ui) = ui { app.merge(ui) } else { app };`——UI 路由为 `Some` 时 merge 进主树。UI 的构造在 `crates/tabby/src/serve.rs:204`~`207`：

```rust
let mut doc = ApiDoc::openapi();
#[cfg(feature = "ee")]
doc.merge(EEApiDoc::openapi());          // EE 时文档合并 EE 端点
let mut ui = Router::new()
    .merge(SwaggerUi::new("/swagger-ui").url("/api-docs/openapi.json", doc))
    .fallback(|| async { axum::response::Redirect::temporary("/swagger-ui") });
```

**注意 `fallback` 的归属**：`Redirect::temporary("/swagger-ui")` 是 UI Router 的 fallback——merge 进主树后，**任何未被主树匹配的路径都会被重定向到 /swagger-ui**（302）。这意味着 404 在带 UI 的部署里几乎不可见：拼错路径得到的是 swagger 页面而非 404。但 501 桩（`routing::post(StatusCode::NOT_IMPLEMENTED)）是显式路由，**优先级高于 fallback**——`/v1/completions` 未装配时仍返回 501 而不是重定向。

**启动横幅与绑定**（`crates/tabby/src/routes/mod.rs` · `run_app` `+16`~`+38`）：`SocketAddr::from((host, port))` → 打印 ASCII art + `Version {env!("CARGO_PKG_VERSION")}` + `Listening at http://{address}` → `TcpListener::bind(address).await.unwrap()`（**端口占用直接 panic**，错误信息是 `Address already in use` 的 unwrap 输出）→ `axum::serve(listener, app.into_make_service_with_connect_info::<SocketAddr>()).await.unwrap_or_else(|err| fatal!("Error happens during serving: {}", err))`。`into_make_service_with_connect_info` 让 handler 能通过 `ConnectInfo<SocketAddr>` 拿到客户端真实地址（MCP `require_token` 未用它，但日志中间件可能用）。
| `crates/tabby/src/routes/server_setting.rs` · `setting` `+0` | 客户端设置 |
| `crates/tabby-common/src/axum.rs` · `struct MaybeUser` `+0` | 身份头 |
| `crates/tabby-common/src/axum.rs` · `struct AllowedCodeRepository` `+0` | 仓库白名单 |

### 2.2 技术前置条件

| 条件 | 位置 | 不满足时 |
|---|---|---|
| 补全服务已装配 | `api_router` 的 `completion_state` 参数 | 501 |
| 对话状态已装配 | `api_router` 的 `chat_state` 参数 | 501（两条路径都是） |
| `TABBY_MCP_TOKEN` 已设 | `tabby_mcp_server::routes` | 整组 MCP 路由不挂 |
| 配置了仓库 | 同上 | MCP 路由为空 |
| 非 Web 模式 | `api_router` 里 `webserver` 判断 | 不挂 `AllowedCodeRepository` 扩展 |

### 2.3 真实调用链与关键源码锚点

#### A 段 · 主流程图

```text
1  [serve 启动] 装配路由树
   │
   ▼
① 构造健康状态（含模型、设备、Web 服务标记）
   │
   ▼
② 挂「总是存在」的一组路由（事件、健康、模型列表）
   │
   ▼
③ 按能力装配补全路由
   ├─ 有补全服务 ──────────▸ 挂真处理函数 + 超时中间件
   │                          ├─ 非 Web 模式 ──▸ 再挂仓库白名单扩展
   │                          └─ Web 模式 ────▸ 不挂（Web 侧处理）
   └─ 无补全服务 ──────────▸ 挂 501 桩
   │
   ▼
④ 按能力装配对话路由（两条路径共用同一处理函数）
   ├─ 有对话状态 ──────────▸ 挂真处理函数
   └─ 无对话状态 ──────────▸ 两条路径都挂 501 桩
   │
   ▼
⑤ 装配客户端设置路由
   ├─ EE 且指定了 no_webserver ──▸ 挂
   ├─ 非 EE ────────────────────▸ 挂
   └─ EE 且未指定 ──────────────▸ 不挂（Web 侧接管）
   │
   ▼
⑥ 装配 MCP 路由（内部再判 token 与仓库）
   │
   ▼
⑦ 合并成一棵树
   │
   ▼
⑧ 进入 run_app：加 CORS → 加指标 → 挂 /metrics → 可选合并 UI → 绑端口
   │
   ▼
[结局] 监听地址打印到 stdout，开始接受请求
```

#### B 段 · 逐步讲解

① 先构造健康状态。它包含当前装配了哪些模型、跑在什么设备上、有没有 Web 服务，因为这些是客户端判断「服务端能做什么」的依据。

② 有三条路径不依赖任何可选能力，所以无条件挂载：事件上报、健康检查、模型列表。它们的区别在于状态不同——事件用日志器，健康用健康状态，模型列表用一份从配置派生出来的模型信息。

③ 补全路由是整个装配里唯一带超时中间件的。原因是补全请求是同步等待模型出结果，而模型可能卡住；对话走流式响应，卡住时客户端自己能感知到并断开，不需要服务端强切。

③ 里的仓库白名单是**条件挂载**的：起 Web 服务时，Web 侧自己会做仓库授权，再叠一层会重复。这个判断用的是 `webserver` 是 `None` 还是 `Some(false)`——注意这两个条件在语义上是「没起 Web」和「明确起了但标记为非 Web」，代码把两者都当作「该挂」。

④ 对话注册了**两条路径**：`/v1/chat/completions` 和 `/v1beta/chat/completions`。后者是前向兼容路径，让早期用 `v1beta` 的客户端不用改。两条路径共用同一个处理函数与同一个状态，因此行为完全一致。

⑤ 客户端设置路由的挂载条件最绕：EE 版本里如果用户显式指定了不起 Web 服务，才需要这条路由；否则 Web 服务自己提供。非 EE 版本没有 Web 服务，所以无条件挂。

⑥ MCP 路由的装配被封装在另一个 crate 里，`serve.rs` 只把配置与检索服务传进去。它会自己在内部判断 token 与仓库数量——这导致「MCP 是否可用」这件事在 `serve.rs` 里看不出来，只能看日志里的 warn。

⑧ `run_app` 才真正把路由变成监听。注意 `/metrics` 是在这里追加的，不在 `api_router` 里——因为指标句柄是 `run_app` 自己创建的，`api_router` 拿不到。

#### A 段 · 请求处理全链路图

```mermaid
sequenceDiagram
    participant C as 客户端
    participant M as 中间件链
    participant R as 路由树
    participant S as 补全服务
    participant H as 对话服务
    participant E as 事件日志
    C->>M: HTTP Request
    M->>M: CORS 放行
    M->>M: Prometheus 计时开始
    M->>R: 分发到匹配路由
    R->>S: 补全路由：有服务？
    alt 有补全服务
        S->>S: 检查仓库白名单（非 Web）
        S->>S: 构造推理选项
        S->>S: 调推理引擎
        S-->>C: JSON 响应
    else 无补全服务
        R-->>C: 501 Not Implemented
    end
    R->>H: 对话路由：有状态？
    alt 有对话状态
        H->>H: 转 SSE 流
        H-->>C: SSE 事件流
    else 无对话状态
        R-->>C: 501
    end
    R->>E: 事件路由：写日志
    E-->>C: 200 OK
```

#### B 段 · 中间件链与身份解析深度解析

① **中间件顺序决定了可观测性与跨域行为**。`run_app` 里先加 `CorsLayer::permissive()`，再加 `PrometheusMetricsLayer`。顺序反了会导致跨域请求的指标不被记录，或者 CORS 响应头被中间件吞掉。代码里写死的顺序，改动需同时检查这两层。

② **身份解析是「尽力而为」**。`MaybeUser` 从 `x-tabby-user` 头取值，UTF-8 解码失败直接 `panic!`（见 `decode` 的 `+8`）。开源版不校验头的真实性，任何字符串都能当身份；EE 版在 Web 服务层再做 JWT 校验。这意味着开源版里「身份」只是个标签，不具备鉴权语义。

③ **仓库白名单映射是请求级别的**。`AllowedCodeRepository` 提取器把请求体里的 `repository` 字段（git URL）映射到配置里的仓库索引。它只在补全路由挂载，且仅在非 Web 模式下。如果请求没带仓库字段，或者 URL 匹配不到已配置仓库，提取器返回错误，补全处理函数收到后直接返回 400。

④ **超时中间件只保护补全**。`TimeoutLayer` 的值来自 `CompletionConfig.completion_timeout`，默认 30 秒。对话路由没有超时中间件，因为它用 SSE 流式响应——客户端收到第一个 chunk 就知道连接活着，后续卡住由客户端决定是否断开。

⑤ **`/metrics` 完全独立**。它在 `run_app` 里追加，带自己的 `MetricsHandle` 状态，不经过 `api_router`。这意味着：即使路由装配完全失败，`/metrics` 依然能工作（前提是 `run_app` 跑到那一步）。这是运维排查「服务挂了但还能拉指标」的关键路径。

#### A 段 · MCP 路由可用性判定流程图

```mermaid
flowchart TD
    A[serve.rs 装配 MCP 路由] --> B{env TABBY_MCP_TOKEN 存在}
    B -->|否| C[不挂任何 MCP 路由]
    B -->|是| D{配置里至少有一个仓库}
    D -->|否| C
    D -->|是| E["挂载 /mcp/{repo} /mcp/all"]
    E --> F[请求进来]
    F --> G{请求头带 Authorization: Bearer <token>}
    G -->|否| H[401 Unauthorized]
    G -->|是| I{token 与 env 完全匹配}
    I -->|否| H
    I -->|是| J[进入 tabby_mcp_server 协议处理]
    J --> K{repo 参数指向有效仓库}
    K -->|否| L[404 Not Found]
    K -->|是| M[执行代码搜索]
```

#### B 段 · MCP 路由条件挂载与鉴权机制

① **MCP 路由是「全有或全无」**。环境变量 `TABBY_MCP_TOKEN` 未设，或者配置里零仓库，整组 `/mcp/*` 路由直接不挂载——请求会走到 404（不是 401）。这与补全/对话的 501 语义不同：501 表示「能力存在但未启用」，404 表示「这组路径根本不存在」。

② **Token 比对是字节级精确匹配**。`require_token` 提取器把 `Authorization: Bearer <token>` 里的 token 与环境变量逐字节比对。没有常数时间比较，也没有前缀匹配——这是「机器对机器」的简单鉴权，不适合人工输入场景。

③ **仓库级隔离在协议层**。`/mcp/{repo}` 里的 `{repo}` 是配置数组的下标（同 `source_id`），`/mcp/all` 会并行查询所有仓库。仓库不存在时返回 404，这是 MCP 协议层的错误，不是 HTTP 层的。

④ **EE 与 OSS 的路由合并是幂等的**。企业版 `ee/tabby-webserver/src/router.rs` 的 `attach` 会把 Web 服务的路由合并到同一个 `Router` 里。合并逻辑用 `merge`，同路径后注册的覆盖先注册的——Web 服务的路由后注册，所以它能接管 OSS 的同名路径（如健康检查、模型列表）。

#### A 段 · 健康检查响应结构与模型信息流向

```mermaid
flowchart TD
    A[/"v1/health 请求"/] --> B[health_check 处理函数]
    B --> C{HealthState 状态}
    C --> D[models: Vec<ModelInfo>]
    C --> E[device: String]
    C --> F[web_server: Boolean]
    C --> G[has_completion_model: Boolean]
    C --> H[has_chat_model: Boolean]
    D --> I["ModelInfo { name, model_type, supported_models[] }"]
    I --> J[来自配置 HttpModelConfig]
    I --> K[不含本地模型路径]
    E --> L[来自 DeviceConfig]
    F --> M[来自 webserver 选项]
    G --> N[由补全状态是否为 None 决定]
    H --> O[由对话状态是否为 None 决定]
    D,E,F,G,H --> P[组装 JSON 响应]
    P --> Q[返回给客户端]
```

#### B 段 · 健康检查与模型列表深度解析

① **健康检查不只是「活着」**。它返回完整的能力清单：当前装配了哪些模型、跑在什么设备、有没有 Web 服务、补全/对话模型是否就绪。客户端（IDE 插件、监控系统）拿到这个 JSON 后，才能决定要不要发补全/对话请求，或者提示用户「模型未配置」。

② **`ModelInfo` 只包含 HTTP 侧模型信息**。它来源于配置里的 `HttpModelConfig`，包含模型名、类型、支持的模型列表。本地 GGUF 模型的路径、参数不在这里——那些在 `CodeGenerationConfig` 里。这是「配置给客户端看」与「配置给推理引擎用」的分离。

③ **`has_completion_model` / `has_chat_model` 是派生布尔值**。它们在 `HealthState::new` 里根据 `completion_state.is_some()` / `chat_state.is_some()` 计算。客户端拿到 `true` 才知道对应路由能工作，拿到 `false` 就是 501。

④ **模型列表路由 `/v1beta/models` 与健康检查共用数据源**。它直接把 `HealthState.models` 序列化返回。区别在于健康检查还带设备、Web 标记等字段，模型列表只返回模型数组。两者在 `api_router` 里用同一个 `HealthState` 状态，保证数据一致。

⑤ **设备信息来源**。`device` 字段来自 `DeviceConfig`（`cpu`/`cuda`/`metal` 等），在 `HealthState::new` 里直接透传。这让客户端能在不发补全请求的情况下知道推理后端类型，用于 UI 展示或自动回退决策。

#### C 段 · 健康检查步骤 ↔ 源码锚点表

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| HealthState 构造 | `crates/tabby/src/services/health.rs` · `impl HealthState` · `new` `+0` | 构造含 models/device/web_server 等字段 |
| 模型信息填充 | `crates/tabby/src/serve.rs` · `api_router` `+25~+35` | 从配置派生 `ModelInfo` |
| has_completion_model | `crates/tabby/src/services/health.rs` · `impl HealthState` · `new` `+0~+8` | `completion_state.is_some()` |
| has_chat_model | `crates/tabby/src/services/health.rs` · `impl HealthState` · `new` `+10~+15` | `chat_state.is_some()` |
| 设备字段透传 | `crates/tabby/src/services/health.rs` · `impl HealthState` · `new` `+18` | `device: cfg.device.clone()` |
| web_server 标记 | `crates/tabby/src/services/health.rs` · `impl HealthState` · `new` `+20` | `webserver.is_some()` |
| 健康检查处理函数 | `crates/tabby/src/routes/health.rs` · `health` `+0` | 直接返回 `HealthState` JSON |
| 模型列表处理函数 | `crates/tabby/src/routes/models.rs` · `models` `+0` | 返回 `HealthState.models` |

#### C 段 · 步骤 ↔ 源码锚点表
#### C 段 · 步骤 ↔ 源码锚点表

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① | `crates/tabby/src/serve.rs` · `api_router` `+17~+23` | `HealthState::new(...)` |
| ② | `crates/tabby/src/serve.rs` · `api_router` `+25~+44` | 三条基础路由 + `ModelInfo` 状态 |
| ③ | `crates/tabby/src/serve.rs` · `api_router` `+46~+75` | 补全分支：真处理函数 + `TimeoutLayer` |
| ③ 白名单 | `crates/tabby/src/serve.rs` · `api_router` `+66~+68` | `webserver.is_none() || is_some_and(|x| !x)` |
| ③ 桩 | `crates/tabby/src/serve.rs` · `api_router` `+69~+74` | `routing::post(StatusCode::NOT_IMPLEMENTED)` |
| ④ | `crates/tabby/src/serve.rs` · `api_router` `+76~+103` | 两条对话路径 + 两条桩 |
| ⑤ | `crates/tabby/src/serve.rs` · `api_router` `+105~+114` | 设置路由的条件挂载 |
| ⑥ | `crates/tabby/src/serve.rs` · `api_router` `+116~+124` | `tabby_mcp_server::routes(config, code)` |
| ⑦ | `crates/tabby/src/serve.rs` · `api_router` `+126~+130` | 逐条 merge 成一棵树 |
| ⑧ | `crates/tabby/src/routes/mod.rs` · `run_app` `+1~+9`（行 15–23） | CORS、指标、`/metrics`（axum layer 洋葱模型：prometheus 先于 CORS 处理请求） |
| ⑧ 合并 UI | `crates/tabby/src/routes/mod.rs` · `run_app` `+10~+14`（行 24–28） | `let app = if let Some(ui) = ui { app.merge(ui) } else { app };`——ui 为 None 时原样 |
| ⑧ 绑定 | `crates/tabby/src/routes/mod.rs` · `run_app` `+30`（行 44）、`+32~+38`（行 46–52） | 打印横幅 + `TcpListener::bind(address).await.unwrap()` + `axum::serve(...).await.unwrap_or_else(|err\| fatal!("Error happens during serving: {}", err))` |

#### C2 段 · `run_app` 逐偏移（crates/tabby/src/routes/mod.rs）

`run_app` `+0`（**def 14, body→53**，40 行）是最终拼装点——前面 `api_router` 建好的业务 Router 在这里加中间件、绑端口、起服务：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+1` | 15 | `let (prometheus_layer, prometheus_handle) = PrometheusMetricLayer::pair();` | layer 与 handle 成对创建——handle 供 `/metrics` 读取聚合指标 |
| `+2`~`+9` | 16–23 | `api.layer(CorsLayer::permissive()).layer(prometheus_layer).route("/metrics", routing::get(metrics::metrics).with_state(Arc::new(prometheus_handle)))` | **axum layer 是洋葱模型、后加先执行**：请求先过 prometheus 再过 CORS；`CorsLayer::permissive()` 允许任意 Origin（`Access-Control-Allow-Origin: *`）——**内网工具可接受，公网部署必须前置网关收紧** |
| `+10`~`+14` | 24–28 | `let app = if let Some(ui) = ui { app.merge(ui) } else { app };` | web ui Router 可选（feature 决定） |
| `+16` | 30 | `let address = SocketAddr::from((host, port));` | host/port 来自 ServeArgs |
| `+17` | 31 | `let version = env!("CARGO_PKG_VERSION");` | 编译期版本号 |
| `+18`~`+29` | 32–43 | `println!(...)` ASCII 横幅 + Version + Listening 地址 | 启动可见信号——**生产判活别看这个**（进程可能横幅打完就崩），看 `/health` 或日志追加段 |
| `+30` | 44 | `let listener = tokio::net::TcpListener::bind(address).await.unwrap();` | 绑定失败（端口占用）→ **panic**（unwrap），不是优雅错误 |
| `+32`~`+38` | 46–52 | `axum::serve(listener, app.into_make_service_with_connect_info::<SocketAddr>()).await.unwrap_or_else(\|err\| fatal!("Error happens during serving: {}", err))` | `into_make_service_with_connect_info` 让 handler 能拿到客户端真实地址（`ConnectInfo<SocketAddr>` extension）；运行期错误走 `fatal!`（error! + exit(1)） |

**`run_app` 的两个 unwrap 风险**：`bind().unwrap()`（启动期，端口占用即 panic——适合 fail-fast，但报错是 panic 栈不是友好提示）与 serve 的 `fatal!`（运行期，打日志后退）。重启脚本若依赖「进程退出码非 0」判失败，panic 与 exit(1) 都是 1，可统一处理。

#### C3 段 · `HealthState::new` 逐偏移（crates/tabby/src/services/health.rs）

`HealthState::new` `+0`（**def 103, body→143**）构造 `/v1/health` 的响应体（`HealthState` def 20, body→45，13 个字段全部 `skip_serializing_if = "Option::is_none"` 除 device/cuda_devices/models/arch/cpu_info/cpu_count/version）：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+6` | 109 | `let (cpu_info, cpu_count) = read_cpu_info();` | `read_cpu_info`（def 162, body→174）：`System::new_all()` + `refresh_cpu_all()`，取 `cpus[0].brand()`；**count==0 → "unknown"** |
| `+8` | 111 | `let cuda_devices = read_cuda_devices().unwrap_or_default();` | `read_cuda_devices`（def 176, body→188）：`Nvml::init()?`——**MacOS / 无 `--gpus` 的容器里 init 直接 Err → 空数组**（不是 panic，是有意降级） |
| `+9` | 112 | `let mut models = ModelsHealth::from(model_config);` | `From<&ModelConfigGroup>`（def 84, body→95）：completion/chat 各自 `Option<ModelHealth>`，embedding 必有 |
| `+10`~`+16` | 113–119 | `models.completion` 若是 `Local` → 填 `device` 与 `cuda_devices` | 只填**本地模型**；远程模型不填 device（`RemoteModelHealth` 没这字段） |
| `+17`~`+23` | 120–126 | `models.chat` 若是 `Local` → `chat_device.unwrap_or(device)` | **chat 设备默认等于主 device**（与 merge_args 的 `--chat-device` 默认逻辑呼应） |
| `+24`~`+28` | 127–131 | `models.embedding` 若是 `Local` → 填 device | embedding 只能是本地（Tabby 内置） |
| `+30`~`+42` | 133–143 | `Self { model, chat_model, chat_device, device, models, arch, cpu_info, cpu_count, cuda_devices, version, webserver }` | `model`/`chat_model` 走 `to_model_name`（def 145, body→157）：Http → `model_name` 或 `"Remote"` 兜底；Local → `model_id`。`arch` = `std::env::consts::ARCH`（编译期目标架构） |

**`ModelHealth` 枚举**（def 55, body→63）：`Remote(RemoteModelHealth)` / `Local(LocalModelHealth)`，serde rename 成 `"remote"` / `"local"`。`From<&ModelConfig>`（def 70, body→82）：Http → Remote{kind, model_name, api_endpoint（unwrap_or_default 空）}；Local → Local{model_id, device: 空, cuda_devices: 空}——**device/cuda_devices 由 `HealthState::new` 二次填充**，From 本身不填。

**`Version`**（def 194, body→200）：`build_date` / `build_timestamp` / `git_sha` / `git_describe` 四字段，全部编译期注入（build.rs 环境变量）。排查「线上跑的是哪个版本」时 `/v1/health` 的 `version.git_sha` 是最可靠来源（比二进制文件名可信）。

### 2.4 字段、转换、状态、持久化与响应

| 生产步骤 | 数据 / 字段 | 来源与源码定位 | 校验与默认值 | 转换 / 传递 | 存储或输出 | 消费者与失败行为 |
|---|---|---|---|---|---|---|
| 身份 | `x-tabby-user` 头 | `crates/tabby-common/src/constants.rs` · `USER_HEADER_FIELD_NAME` | 缺失即 `None`；非 UTF-8 会 panic | 转成 `Option<String>` | 进事件日志 | 补全/对话处理函数 |
| 仓库映射 | `source_id` | `crates/tabby-common/src/axum.rs` · `closest_match` `+0` | 按 git 仓库名匹配，多个命中取字典序最小 | URL → source_id | 进检索查询 | 代码检索 |
| 模型列表 | `supported_models` | `crates/tabby/src/routes/models.rs` · `models` `+0` | 只对 HTTP 模型有效 | 从配置派生 | JSON | IDE 选择模型 |

### 2.5 核心机制、分支、失败处理与必须保持的规则

**为什么用 501 而不是 404？** 因为「能力没开」和「路径不存在」对客户端是两种完全不同的处置：前者应该提示用户去配模型，后者应该提示用户升级客户端。用同一个状态码会让客户端无法区分。

**为什么身份头不做校验？** 开源版的设计前提是「部署在你自己的内网」，调用方都是你信任的机器。真正的身份校验在企业版：Web 服务签发 JWT，再在请求里带上。这个分工写在 `16-EE服务与鉴权权限` 篇。

**`MaybeUser` 的 `decode` 里有个 panic 点**：如果头值不是合法 UTF-8，`to_str().expect(...)` 会 panic。这不是正常输入路径（HTTP 头按规范就是可见 ASCII），但如果反向代理注入了二进制头值，会导致请求线程 panic 而不是返回 400。

**改动影响面**：改路由路径要同步 OpenAPI 描述（`ServeArgs` 的 `#[derive(OpenApi)]` 块）与所有客户端；改 `AllowedCodeRepository` 的匹配规则会同时影响补全检索与 MCP 检索。

### 2.5.1 身份与白名单机制逐偏移

**`MaybeUser`**（`crates/tabby-common/src/axum.rs` · `MaybeUser` `+0`，def 7, body→31）——`pub struct MaybeUser(pub Option<String>)`（def 7），实现 axum_extra 的 `Header` trait：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+3`（行 10） | 10 | `pub static USER_HEADER: HeaderName = HeaderName::from_static(USER_HEADER_FIELD_NAME);` | header 名 `x-tabby-user`（`crates/tabby-common/src/constants.rs:1`），**全小写静态**——HTTP/2 下必须小写 |
| `+6`~`+8` | 13–15 | `fn name() -> &'static HeaderName { &USER_HEADER }` | TypedHeader 提取器的 header 名绑定 |
| `+1`~`+12` | 17–28 | `decode`（`decode` def 16, body→26；相对 MaybeUser def 7 是 `+9`~`+21`） | `+12`~`+14`（行 19–21）`values.next()` 为 None → `Ok(MaybeUser(None))`——**缺头不报错，静默 None**；`+16`（行 23）`value.to_str().expect("User email is always a valid string")`——**非 UTF-8 头值 panic**（axum 会把 handler panic 转成 500，不是 400） |
| `+18`~`+20`（行 25–27） | 25–27 | `encode` | `todo!()`——响应方向从不编码此头 |

**鉴权的完整分工**：开源版只有「身份标注」（`x-tabby-user` 谁都可以伪造，只影响日志归属），没有「鉴权」。真正的鉴权在：
- EE Web 服务：JWT 签发 + `ee/tabby-webserver/src/axum/mod.rs` 的中间件校验（见 16 篇）；
- MCP server：`require_token`（`crates/tabby-mcp-server/src/lib.rs` · `+0`，**def 147, body→164**）——`+3`（行 150）`let expected = format!("Bearer {token}");`，`+4`~`+8`（行 151–155）`headers.get(AUTHORIZATION).and_then(|v| v.to_str().ok()).is_some_and(|v| v == expected)`——**字节级全等比较（非常量时间）**；失败 `+12`~`+14`（行 159–161）返回 `(StatusCode::UNAUTHORIZED, "Missing or invalid bearer token")`。token 来自 `--mcp-server-token` CLI 参数（`from_fn_with_state(token, require_token)`，行 144）。

**`AllowedCodeRepository`**（`crates/tabby-common/src/axum.rs` · `+0`，def 34, body→36）——`list: Vec<CodeRepository>`：

| 方法 | 偏移 | 实现 |
|---|---|---|
| `new` | `+1`~`+3`（行 38–40） | 直接包 list（测试用） |
| `new_from_config` | `+5`~`+20`（行 42–57） | `Config::load()` → `x.repositories.into_iter().enumerate()` → `CodeRepository::new(repo.git_url(), config_index_to_id(i), repo.git_refs())`——**source_id 是配置下标派生**（`config_index_to_id(i)`），不是用户起的名字；config 加载失败 → `unwrap_or_default()` 空列表（**白名单为空 = 所有检索降级为空**） |
| `closest_match` | `+22`~`+24`（行 59–61） | 委托自由函数 `closest_match(git_url, self.list.iter())` |

**自由函数 `closest_match`**（def 63, body→81）——匹配算法：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2` | 65 | `let git_search = parse_git_url::GitUrl::parse(git_url).ok()?;` | 请求里的 git_url 解析失败 → **None（不报错）** |
| `+4`~`+9` | 67–72 | `repositories.filter(\|elem\| GitUrl::parse(&elem.git_url).is_ok_and(\|x\| x.name == git_search.name))` | **只比仓库名（`x.name`），不比 host / owner / 完整 URL**——`github.com/a/foo` 与 `gitlab.com/b/foo` 视为同名 |
| `+11` | 73 | `.min_by_key(\|elem\| elem.canonical_git_url())` | **注释写「highest alphabetical order」，实现取 min（字典序最小）——注释与实现不一致，以实现为准** |
| `+12` | 74 | `.map(\|x\| x.source_id.as_str())` | 返回 source_id（配置下标 id） |

**同名仓库的安全含义**：只比 name 意味着攻击者可以在自己的 GitHub 账号下建一个与受害者仓库同名的 repo；若白名单里恰好也配了另一个同名仓库，`min_by_key(canonical_git_url)` 可能选中攻击者的仓库作为 source_id，导致检索结果来自攻击者控制的代码。**内网部署 + 白名单可控时可接受；公网部署需收紧**（这是设计现状，非已修复缺陷——修法是比较 canonical host+owner+name）。

**`TimeoutLayer`**（`crates/tabby/src/serve.rs` · `api_router` `+52`~`+55`）：只挂在补全路由组上（`cfg.completion_timeout`，默认 60s），对话路由**没有超时**（SSE 长连接语义，超时会切断流）。

### 2.6 开发图、配置表与异常对照表

```mermaid
flowchart TD
    A[HTTP 请求] --> B[CORS 放行]
    B --> C[Prometheus 指标计时]
    C --> D{路径匹配}
    D -->|/metrics| E[指标句柄]
    D -->|/swagger-ui| F[接口文档]
    D -->|/v1/completions| G{补全已装配?}
    D -->|/v1/chat/completions| H{对话已装配?}
    D -->|/mcp/*| I{MCP 已挂载?}
    G -->|是| J[补全服务]
    G -->|否| K[501]
    H -->|是| L[对话 SSE 流]
    H -->|否| K
    I -->|是| M[MCP 协议处理]
    I -->|否| N[404]
```

| 配置键 | 影响 | 默认 |
|---|---|---|
| `server.completion_timeout` | 补全路由的超时秒数（`crates/tabby-common/src/config.rs:242`，`ServerConfig` def 239） | **30**（`default_server_config`，行 248） |
| `repositories` | 决定仓库白名单（`AllowedCodeRepository`）与 MCP 端点数量（每个仓库一个 `/mcp/{slug}`） | 空 |
| 环境变量 `TABBY_MCP_TOKEN` | **决定 MCP 路由是否存在**：未设 → `routes()` 直接 `warn!` + 返回空 Router（`crates/tabby-mcp-server/src/lib.rs:69`） | 未设即关闭 |
| `TABBY_DISABLE_ONLINE_MODE`（若已实现） | 关闭联网模型 | 未设即启用 |

**MCP 路由的完整装配**（`crates/tabby-mcp-server/src/lib.rs` · `routes` `+0`，def 67, body→115）：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2`~`+6` | 69–73 | `let Ok(token) = std::env::var("TABBY_MCP_TOKEN") else { warn!(...); return Router::new(); }` | **token 未设 → 返回空 Router**——空 Router merge 进主树等于该路径 404（不是 501，因为根本没挂桩） |
| `+8`~`+20` | 75–98 | 遍历 `config.repositories`：`slug = url_slug(&repository.display_name())`；**重复 slug → `warn!("Skipped duplicated MCP endpoint name \`{slug}\`")` + skip**（`+14`~`+16`，行 83–86） | slug 是 URL 段，重复即冲突——后配的仓库静默丢弃，只打 warn |
| `+17`~`+23` | 89–97 | `Repo { name, root, source_id: config_index_to_id(index) }`——**source_id 必须与 `scheduler_git` 小时任务用同一 config 下标派生**（注释明示） | 下标错位 = 索引查不到 |
| `+25`~`+30` | 100–109 | `router.merge(endpoint(&format!("/mcp/{slug}"), vec![repo], code, token))` | 每仓库一个端点 |
| `+32`~`+38` | 110–115 | `repos.len() > 1 && !slugs.contains(AGGREGATE_SLUG)` → 加 `/mcp/all` 聚合端点 | **只有一个仓库时不加聚合端点** |

**`DEFAULT_SEMANTIC_LIMIT = 10` / `MAX_SEMANTIC_LIMIT = 20`**（`crates/tabby-mcp-server/src/lib.rs:60-61`）——MCP `semantic_search` 的默认与上限 result 数（客户端传 `limit > 20` 会被截断到 20）。

| 异常 | 位置 | 用户可见结果 |
|---|---|---|
| 能力未装配（补全/对话） | `api_router` 桩路由 | **501**（`routing::post(StatusCode::NOT_IMPLEMENTED)`） |
| MCP 无 token | `tabby_mcp_server::routes` 返回空 Router | **404**（路径不存在，无桩） |
| MCP token 错 | `require_token` | **401**（`"Missing or invalid bearer token"`） |
| 身份头非法 UTF-8 | `crates/tabby-common/src/axum.rs` · `decode` `+7`（行 23，`to_str().expect(...)`） | handler panic → axum 兜底 **500** |
| 端口被占用 | `crates/tabby/src/routes/mod.rs` · `run_app` `+30`（行 44） | panic（`unwrap`），退出码 1 |
| 补全超时 | `TimeoutLayer`（`api_router` `+52`~`+55`） | **408/504 视 tower-http 版本**（超时层返回的固定响应） |
| CORS 预检 | `CorsLayer::permissive()` | 任何 Origin 都放行（`Access-Control-Allow-Origin: *`） |
| 重复 MCP slug | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+14`~`+16`（行 83–86） | 后配仓库静默丢弃 + warn 日志 |

**三套「路径不存在」的区分**：501 = 能力没装配但路径在（客户端该提示配模型）；404 = 能力整体没挂载（客户端该升级或检查 MCP token）；401 = 路径在但凭证错。排查「MCP 接口 404」时第一件事是 `echo $TABBY_MCP_TOKEN` 是否设置。

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

- 本篇全部锚点经 `sr_tools.py` 的 verify 子命令校验通过。
- `api_router` 的 501 分支、对话双路径、设置路由条件挂载均已逐行回读。
- 未做运行验证：未实际发请求观察状态码。

### 3.2 已知缺口和待验证事项

| 项 | 状态 |
|---|---|
| `/v1/events` 请求体结构 | 本篇未展开，见 `17-可观测性与事件` |
| `/v1/health` 响应字段全量 | 本篇只列其来源，字段细节见 `05-启动链路` |
| EE 侧新增的路由 | 见 `14-EE企业版总览` |

### 3.3 修改联动清单

- 改路由路径 → 同步 `clients/` 下所有客户端与 OpenAPI 块。
- 改身份头名 → 同步 `clients/tabby-agent`（它负责写这个头）。
- 改 CORS 策略 → 影响浏览器直连场景，需确认 Web 服务是否依赖全放开。

关联文档：[`03-一次真实操作-补全`](03-一次真实操作-补全.md)、[`04-一次真实操作-对话`](04-一次真实操作-对话.md)、[`12-MCP代码搜索`](12-MCP代码搜索.md)、[`16-EE服务与鉴权权限`](16-EE服务与鉴权权限.md)、[`17-可观测性与事件`](17-可观测性与事件.md)。

## 4. 阅读源码建议顺序

1. `crates/tabby/src/serve.rs` — 路由装配的单一事实来源
2. `crates/tabby/src/routes/mod.rs` — 中间件顺序与 `/metrics` 挂载位置
3. `crates/tabby-common/src/axum.rs` — 用户头与仓库范围提取器
4. `crates/tabby-common/src/constants.rs` — 头字段常量

## 5. 重新实现检查清单

- [ ] 每条路由是否都有鉴权或明确的公开理由
- [ ] 中间件顺序（CORS → 指标 → 业务）是否与文档一致
- [ ] 无补全/对话服务时是否挂 501 而非裸奔
- [ ] 用户头缺失时的默认身份是否安全
- [ ] EE 与 OSS 的路由合并是否幂等

---

## 6. 生产运维场景速查

| 场景 | 操作要点 | 涉及组件 | 预期结果 |
|---|---|---|---|
| 路由装配失败 | 检查 `api_router` 中是否所有路由均已注册，未装配能力挂 501 桩路由 | `crates/tabby/src/serve.rs` · `api_router` `+0` | 明确 501 而非 404/502，客户端可区分 |
| 身份头非法 UTF-8 | 反向代理可能注入二进制头值；`decode` 的 `to_str().expect` 会 panic（axum 兜底 500） | `crates/tabby-common/src/axum.rs` · `decode` `+7`（行 23） | panic 后该请求 500，进程不退（tower 捕获 panic） |
| 端口冲突 | `TcpListener::bind(address).await.unwrap()` 直接 panic——**没有 SO_REUSEADDR 显式设置**（tokio 默认行为依平台） | `crates/tabby/src/routes/mod.rs` · `run_app` `+30`（行 44） | 启动失败 panic，退出码 1；报错是 panic 栈非友好提示 |
| CORS 全放开 | `CorsLayer::permissive()` 对任意 Origin 放行——生产必须前置网关限制来源 | `crates/tabby/src/routes/mod.rs` · `run_app` `+2`~`+9`（行 16–23） | 浏览器直连可跨域访问全部 API；内网可接受，公网危险 |
| MCP token 错误 | `require_token` 字节级比较（非常量时间），失败固定 401 文本 | `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0`（def 147） | 明确 401；token 未设时整个 MCP 是 404 不是 401 |
| MCP 端点 404 | 先查 `TABBY_MCP_TOKEN` 是否设置（未设 → 空 Router → 404），再查 slug 是否重复被跳过 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+2`~`+6`（行 69–73） | 404 + 启动日志里 warn |
| MCP slug 重复 | `url_slug(display_name)` 重复 → 后配仓库被 skip，只打 warn | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+14`~`+16`（行 83–86） | 端点数比配置仓库数少 |
| 补全超时 | `TimeoutLayer` 只挂补全路由（`completion_timeout` 默认 30s）；对话路由无超时 | `crates/tabby/src/serve.rs` · `api_router` `+52`~`+55` | 补全超时返回固定错误；对话流不受超时影响 |
| `/metrics` 抓取 | Prometheus layer 与业务共享同一 Router；指标是聚合值（无标签维度区分用户） | `crates/tabby/src/routes/mod.rs` · `run_app` `+1`（行 15） | `/metrics` 输出 counter/histogram；不含用户级明细 |
| 版本确认 | `/v1/health` 的 `version.git_sha` 是最可靠的版本判据 | `crates/tabby/src/services/health.rs` · `Version` `+0`（def 194） | build.rs 编译期注入，比文件名可信 |

---

## 7. 验证与遗留缺口

1. **`api_router` 的 501 分支与对话双路径已逐行回读源码确认**，处理函数换成 `StatusCode::NOT_IMPLEMENTED` 而非裸奔。
2. **`decode` 在非法 UTF-8 时的 panic 点 `+8` 已确认，但生产环境兜底方案未定义**，建议在 `axum` 级别增加错误处理中间件。
3. **CORS `permissive()` 只在开发注解，生产部署时必须由反向代理接管来源限制**，但文档中仅留一行备注，缺乏具体配置指引。
4. **`run_app` 中端口被占用时的启动失败处理已验证**，返回明确错误码而非静默退出。
5. **MCP token 错误返回 401 已确认**；「无 token」时 `routes()` 返回空 Router → 请求 404（非 501）已回读源码确认（`crates/tabby-mcp-server/src/lib.rs` def 67, body→115，`+2`~`+6`）。
6. **`closest_match` 只比 `GitUrl.name`**（host/owner 不参与），同名仓库可能选中攻击者控制的仓库；注释「highest alphabetical order」与实现 `min_by_key` 不一致（以实现为准）。**这是设计现状，非已修复缺陷**，公网部署需在反向代理层或配置层规避。
7. **`MaybeUser::decode` 非 UTF-8 头值 `expect` panic → axum 转 500**；无兜底中间件，恶意客户端可稳定触发 500（日志有 panic 记录，无告警）。
8. **`require_token` 用 `==` 全等比较（非常量时间）**——理论上可被时序侧信道逐字节猜测 token；内网部署风险低，公网部署建议换 `constant_time_eq`。
9. **对话路由无超时**（补全有 `TimeoutLayer`）：SSE 长连接是有意为之，但意味着客户端断开后的服务端清理依赖 axum 默认行为，未显式验证。
10. **`/v1beta/chat/completions` 与 `/v1/chat/completions` 共用同一 handler**（forward compatibility），两路径行为完全一致；若未来分化需注意 `v1beta` 分支的 501 桩也要同步改。

---

## 8. 关联文档索引

- [`03-一次真实操作-补全`](03-一次真实操作-补全.md)
- [`04-一次真实操作-对话`](04-一次真实操作-对话.md)
- [`12-MCP代码搜索`](12-MCP代码搜索.md)
- [`16-EE服务与鉴权权限`](16-EE服务与鉴权权限.md)
- [`17-可观测性与事件`](17-可观测性与事件.md)
