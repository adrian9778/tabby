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
| ⑧ | `crates/tabby/src/routes/mod.rs` · `run_app` `+0~+15` | CORS、指标、`/metrics` |
| ⑧ 合并 UI | `crates/tabby/src/routes/mod.rs` · `run_app` `+10~+15` | `app.merge(ui)` |
| ⑧ 绑定 | `crates/tabby/src/routes/mod.rs` · `run_app` `+31~+39` | 打印横幅 + `TcpListener::bind` |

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
| `server.completion_timeout` | 补全路由的超时秒数 | 30 |
| `repositories` | 决定仓库白名单与 MCP 端点数量 | 空 |
| 环境变量 `TABBY_MCP_TOKEN` | 决定 MCP 路由是否存在 | 未设即关闭 |

| 异常 | 位置 | 用户可见结果 |
|---|---|---|
| 能力未装配 | `api_router` 桩路由 | 501 |
| MCP 无 token | `tabby_mcp_server::routes` | 404 |
| MCP token 错 | `require_token` | 401 |
| 身份头非法 UTF-8 | `crates/tabby-common/src/axum.rs` · `decode` `+8` | 线程 panic |
| 端口被占用 | `run_app` `+32` | 启动失败 |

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
