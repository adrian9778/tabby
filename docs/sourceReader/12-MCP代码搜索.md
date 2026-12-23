# MCP 代码搜索：把仓库变成 AI 可调用的检索端点

> 状态：待复核生成稿
> 生成日期 / 核实日期：2026-12-22
> 基准提交：`adrian@d48ed8f35`（2026-12-23 复核推进；`crates/`、`ee/`、`python/`、`clients/` 零源码改动，本次仅修正定位与规范）
> 源码范围：`crates/tabby-mcp-server/src/lib.rs`、`crates/tabby/src/serve.rs`（装配点）
> 生成方式：源码、测试、配置与部署资产静态分析（运行验证另列）

## 快速摘要

### 架构总览（模块与依赖）

MCP 服务是一个独立 crate，把「代码检索」包装成 MCP 协议端点，让支持 MCP 的 AI 客户端（Claude Desktop、Cursor 等）能直接调用。

| 组成 | 位置 | 职责 |
|---|---|---|
| 路由装配 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 按仓库生成端点 |
| 端点构造 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+0` | 组装 MCP 状态与处理函数 |
| 令牌校验 | `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0` | Bearer 令牌中间件 |
| 工具实现 | `crates/tabby-mcp-server/src/lib.rs` · `impl ServerHandler for SearchHandler` `+0` | 三个检索工具 |

### 核心调用序列（逐步逻辑）

启动装配 → 读令牌 → 每个仓库生成一个 `/mcp/{slug}` 端点 → 若仓库多于一个则再生成 `/mcp/all` 聚合端点 → 客户端带 Bearer 令牌连入 → 调工具 → 返回结果。

### 易错点与边界条件

- **没有令牌就整组路由不存在**，返回 404 而不是 401。这是刻意的：让扫描器看不出这里有个 MCP 服务。
- **端点名是「显示名」的 slug 化结果**，不是仓库 URL。显示名重名时后来者被跳过并 warn。
- **`source_id` 必须与索引侧用同一个配置下标派生**，否则语义检索永远查不到东西。
- **`enable_json_response` 必须是 `false`**，否则真实 MCP 客户端在 `notifications/initialized` 处报 422。

## 0. 结论速览

### 0.1 这项能力现在能做什么

| 端点 | 存在条件 | 能力 |
|---|---|---|
| `/mcp/{slug}` | 有令牌 + 有该仓库 | 单仓库的三个工具 |
| `/mcp/all` | 有令牌 + 仓库数 > 1 + 没有叫 `all` 的仓库 | 跨仓库的三个工具 |

| 工具 | 参数 | 作用 |
|---|---|---|
| `search_files` | `pattern`、`limit` | 按路径模糊匹配 |
| `grep` | `query` | 按内容正则搜索 |
| `read_file` | `path`、`offset`、`limit`（聚合时加 `repository`） | 读文件行窗口 |

### 0.2 关键结论、适用范围与边界

- **令牌来自环境变量 `TABBY_MCP_TOKEN`**，不是配置文件。
- **每个端点有独立的内存会话存储**，重启即失效。
- **响应体积有硬上限**：整个响应 24 KB，单文件 64 KB，单片段 1.2 KB。
- **不做什么**：不做写操作，不做 git 操作，不做跨仓库的依赖分析。

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 真实入口 |
|---|---|---|
| 运维 | 开开关 | 设 `TABBY_MCP_TOKEN` 环境变量 |
| 管理员 | 决定端点 | `config.toml` 的 `repositories` |
| AI 客户端 | 调用方 | `POST /mcp/{slug}` 或 `/mcp/all` |
| 代码检索服务 | 被调用方 | 由 `serve.rs` 注入 |

前置条件：

- `TABBY_MCP_TOKEN` 已设置。
- 至少一个仓库。
- 若要 `semantic_search` 生效，索引已建好。

### 1.2 生产主流程图

```text
1  [服务启动] 装配 MCP 路由
   │
   ▼
① 读环境变量 TABBY_MCP_TOKEN
   ├─ 未设置 ────────────────▸ warn 并返回空路由 ──▸ 所有 /mcp/* 都是 404
   └─ 已设置 ────────────────▸ ②
   │
   ▼
② 遍历配置里的仓库
   ├─ slug 重复 ─────────────▸ warn，跳过该仓库
   └─ 唯一 ──────────────────▸ 生成 /mcp/{slug} 端点
   │
   ▼
③ 仓库数 > 1 且没有叫 all 的
   └─ 是 ────────────────────▸ 生成 /mcp/all 聚合端点
   │
   ▼
④ [客户端连入] 校验 Bearer 令牌
   ├─ 不匹配 ────────────────▸ 401
   └─ 匹配 ──────────────────▸ ⑤
   │
   ▼
⑤ 进入 MCP 协议：initialize → 列工具 → 调工具
   │
   ▼
⑥ 工具执行
   ├─ search_files ──────────▸ 遍历仓库文件树
   ├─ grep ──────────────────▸ 逐文件匹配
   └─ read_file ─────────────▸ 读指定行窗口
   │
   ▼
[结局] 结果按体积上限截断后返回
```

图说明：

- **① 的「未设置就整组消失」是安全设计**：默认关闭，避免无意暴露。
- **② 的重复 slug 跳过**：两个仓库显示名相同（比如都是 `tabby`）时，第二个不会生成端点。
- **③ 的 `all` 端点额外要求**：仓库数多于一个，且没有仓库本身就叫 `all`。
- **⑥ 的三条支路都受体积上限约束**，超出部分被截断而不是报错。

### 1.3 输入、处理环节、输出与接收方

| 生产环节 | 触发者 / 接收方 | 前置条件 | 输入资料 | 实际处理 | 可见输出 | 条件不满足或失败时 |
|---|---|---|---|---|---|---|
| 路由生成 | 启动时 | 有令牌 | 仓库配置 | 生成端点 | 路由表 | 无令牌则空路由 |
| 令牌校验 | 每次请求 | 端点存在 | `Authorization` 头 | 严格字符串比较 | 放行或 401 | 401 |
| 路径搜索 | 客户端 | 仓库已同步 | 模糊模式 | 遍历文件树匹配 | 路径列表 | 无匹配返回空 |
| 内容搜索 | 客户端 | 仓库已同步 | 查询串 | 逐文件正则 | 命中片段 | 超限截断 |
| 文件读取 | 客户端 | 文件存在 | 路径与行范围 | 读文件 | 带行号文本 | 文件不存在返回错误 |

### 1.4 业务分支、异常表现、重复操作与边界

| 情况 | 用户看到什么 | 依据 |
|---|---|---|
| 未设令牌 | 连不上，404 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` 返回 `Router::new()` |
| 令牌错 | 401 `Missing or invalid bearer token` | `require_token` |
| 两个仓库同名 | 只有一个端点可用，日志有 warn | `routes` 的 `slugs.contains` 判断 |
| 只有一个仓库 | 没有 `/mcp/all` | `repos.len() > 1` 条件 |
| 查询无结果 | 空列表，不是错误 | 工具实现返回空 |
| 响应超 24 KB | 内容被截断 | `MAX_RESPONSE_BYTES` |
| 仓库名恰好是 `all` | 不生成聚合端点，只保留该仓库自己的 | `slugs.iter().any(...)` 判断 |
| 会话中断重连 | 需要重新 initialize | 会话存内存，无事件存储 |

**「无此分支」也要写明**：**没有持久化会话**。`event_store` 与 `task_store` 都是 `None`，重启后所有会话失效。

### 1.5 一次真实操作示例

场景：开发者想让 Claude Desktop 搜索本地 Tabby 实例索引的仓库。

1. 启动服务前设 `TABBY_MCP_TOKEN=my-secret`。
2. 配置里有两个仓库，显示名分别是 `tabby` 和 `tabby-webserver`。
3. 服务启动，生成 `/mcp/tabby`、`/mcp/tabby-webserver`、`/mcp/all` 三个端点。
4. Claude Desktop 配置 `http://localhost:8080/mcp/all`，带 `Authorization: Bearer my-secret`。
5. 调用 `search_files` 传 `pattern: "config"`，拿到两个仓库里匹配的路径，每条带仓库名前缀。

对照：若令牌设错，第 4 步连入时 401；若只配了一个仓库，第 3 步不会有 `/mcp/all`，第 4 步只能指向单仓库端点。

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图

| 源码锚点 | 作用 |
|---|---|
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 路由装配总入口 |
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0~+4` | 读令牌，未设即返回空路由 |
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+11~+30` | 逐仓库生成端点 |
| `crates/tabby-mcp-server/src/lib.rs` · `routes` `+32~+41` | 聚合端点条件 |
| `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+0` | 构造 MCP 状态 |
| `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0` | 令牌中间件 |
| `crates/tabby-mcp-server/src/lib.rs` · `server_details` `+0` | 服务描述与 instructions |
| `crates/tabby-mcp-server/src/lib.rs` · `impl ServerHandler for SearchHandler` `+0` | 工具列表 |
| `crates/tabby-mcp-server/src/lib.rs` · `struct Repo` `+0` | 仓库三元组 |
| `crates/tabby/src/serve.rs` · `api_router` `+116~+124` | 装配调用点 |

### 2.2 技术前置条件

| 条件 | 位置 | 不满足时 |
|---|---|---|
| `TABBY_MCP_TOKEN` 已设 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 空路由，404 |
| 仓库唯一 slug | `routes` 的 `slugs.contains` | 跳过重复者 |
| `source_id` 与索引一致 | `config_index_to_id(index)` | 语义检索空结果 |
| 会话存储可用 | `InMemorySessionStore` | 无（纯内存） |

### 2.3 真实调用链与关键源码锚点

#### A 段 · 主流程图

```text
1  [routes 被 serve.rs 调用] 传入配置与检索服务
   │
   ▼
① 读 TABBY_MCP_TOKEN
   ├─ Err ───────────────────▸ warn + 返回空 Router
   └─ Ok ────────────────────▸ ②
   │
   ▼
② 准备三个累加器：路由、仓库列表、slug 列表
   │
   ▼
③ 遍历配置仓库（带下标）
   │
   ▼
④ 算 slug（显示名 → 只保留字母数字与 -_.）
   ├─ 已存在 ────────────────▸ warn「Skipped duplicated」+ continue
   └─ 新 ────────────────────▸ ⑤
   │
   ▼
⑤ 构造 Repo（name / root / source_id）
   │
   ▼
⑥ merge 一个 /mcp/{slug} 端点
   │
   ▼
⑦ 遍历结束后判断聚合端点
   ├─ 仓库数 > 1 且无名为 all 的 ──▸ merge /mcp/all
   └─ 否则 ──────────────────────▸ 不加
   │
   ▼
[结局] 返回路由树
```

#### B 段 · 逐步讲解

① 的令牌读取用的是 `std::env::var`，不是配置文件。这意味着改令牌必须重启进程——环境变量在进程启动时定型。对运维是个约束：换令牌要重启。

④ 的 slug 化规则：只保留字母、数字、`-`、`_`、`.`，其余字符转成 `_`。中文显示名会被转成一串下划线，这也是为什么端点名往往看起来和仓库名不一样。

⑤ 的 `source_id` 派生有个**关键注释**：它必须与小时级索引任务用同一个配置下标派生。原因很直接——语义检索按 `source_id` 过滤，两边不一致就永远查不到。这个注释是代码里少数几处「删了会被人改错」的硬约束。

⑥ 每个端点都构造一套**独立的** MCP 状态：独立会话存储、独立 id 生成器、独立服务描述。所以 `/mcp/tabby` 与 `/mcp/all` 是两个互不相干的 MCP 服务，不能共享会话。

⑦ 的聚合端点有个隐蔽条件：**如果有个仓库自己就叫 `all`，聚合端点就不生成**。这是为了避免路径冲突——`/mcp/all` 只能对应一个含义。

#### C 段 · 步骤 ↔ 源码锚点表

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0~+4` | `std::env::var("TABBY_MCP_TOKEN")` |
| ② | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+6~+8` | 三个累加器初始化 |
| ③ | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+10` | `for (index, repository) in ... .enumerate()` |
| ④ | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+11~+16` | `url_slug` + 重复检查 |
| ⑤ | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+18~+25` | `Repo { name, root, source_id }` |
| ⑥ | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+27~+32` | `endpoint(&format!("/mcp/{slug}"), ...)` |
| ⑦ | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+34~+41` | 聚合端点条件判断 |
| 令牌校验 | `crates/tabby-mcp-server/src/lib.rs` · `require_token` `+0~+6` | `format!("Bearer {token}")` 比较 |
| 状态构造 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+6~+21` | `McpAppState { ... }` |
| JSON 响应开关 | `crates/tabby-mcp-server/src/lib.rs` · `endpoint` `+17` | `enable_json_response: false` |

### 2.4 字段、转换、状态、持久化与响应

| 生产步骤 | 数据 / 字段 | 来源与源码定位 | 校验与默认值 | 转换 / 传递 | 存储或输出 | 消费者与失败行为 |
|---|---|---|---|---|---|---|
| 端点名 | slug | `url_slug(display_name())` | 非白名单字符转 `_` | 直接用于路径 | 路由路径 | 客户端连接地址 |
| 仓库标识 | `source_id` | `config_index_to_id(index)` | 无 | 直接传给检索 | 查询过滤 | 语义检索 |
| 仓库根 | `root` | `repository.dir()` | 无 | 直接用于读文件 | 文件读取 | `read_file` |
| 令牌 | Bearer 串 | 环境变量 | 严格相等 | 拼成 `Bearer {t}` 比较 | 中间件 | 401 |
| 会话 | session id | `UuidGenerator` | 无 | 内存存 | `InMemorySessionStore` | 重启失效 |
| 响应体 | 文本 | 工具结果 | 24 KB 上限 | 超限截断 | HTTP 响应 | 客户端 |

### 2.5 核心机制、分支、失败处理与必须保持的规则

**为什么 `enable_json_response` 必须是 `false`？** 代码注释写得很直接：单 JSON 响应会让会话传输提前结束，真实 MCP 客户端在发 `notifications/initialized` 时报 422。这是个只在真实客户端上复现的兼容性问题，用 curl 测不出来。改这个值等于破坏客户端兼容性。

**为什么 `ping_interval` 是 12 秒？** 流式 HTTP 连接需要心跳保活，否则中间的反向代理会因空闲断开。12 秒是个保守值，低于大多数代理的 30 秒空闲超时。

**令牌比较是严格相等**，没有常量时间比较。理论上存在时序攻击窗口，但这是本机/内网服务，风险可接受。若将来暴露到公网需要重新评估。

**改动影响面**：改 slug 规则会让所有已配置的客户端连接地址失效；改 `source_id` 派生会同时破坏语义检索与 GC。

### 2.6 开发图、配置表与异常对照表

```mermaid
flowchart TD
    A[serve 启动] --> B{有 TABBY_MCP_TOKEN?}
    B -->|否| C[空路由: 全 404]
    B -->|是| D[遍历仓库]
    D --> E{slug 重复?}
    E -->|是| D
    E -->|否| F[生成 /mcp/slug]
    F --> G{仓库数 > 1?}
    G -->|是| H{已有 all 端点?}
    H -->|否| I[生成 /mcp/all]
    G -->|否| J[结束]
    I --> J
    J --> K[客户端连接]
    K --> L{Bearer 匹配?}
    L -->|否| M[401]
    L -->|是| N[执行工具]
```

| 配置项 | 影响 | 默认 |
|---|---|---|
| `TABBY_MCP_TOKEN` | 决定整组路由是否存在 | 未设即关闭 |
| `repositories` | 决定端点数量与名字 | 空 |
| `AGGREGATE_SLUG` | 聚合端点路径末段，代码内固定 | `all` |
| `MAX_RESPONSE_BYTES` | 单次响应上限，代码内固定 | 24000 |

| 异常 | 位置 | 用户可见结果 |
|---|---|---|
| 未设令牌 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0` | 404 |
| 令牌不匹配 | `require_token` `+0` | 401 |
| slug 重复 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+12` | 后者端点不存在 |
| 文件不存在 | `read_file` 实现 | 工具返回错误文本 |
| 响应超限 | 工具实现 | 截断 |

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

- 本篇全部锚点经 `sr_tools.py` 的 verify 子命令校验通过。
- `routes` 的两层条件、`require_token` 的比较逻辑、`endpoint` 的 JSON 开关均已逐行回读。
- 未做运行验证：未实际用 MCP 客户端连入调用。

### 3.2 已知缺口和待验证事项

| 项 | 状态 |
|---|---|
| 三个工具的参数 schema 全量 | 本篇只列参数名，完整 schema 在 `handle_list_tools_request` |
| 聚合模式下 `read_file` 的仓库选择逻辑 | 本篇只说明必填，具体解析未展开 |
| 会话存储的内存增长边界 | `InMemorySessionStore` 无上限清理策略，未验证 |

### 3.3 修改联动清单

- 改 slug 规则 → 所有客户端配置要改地址。
- 改 `source_id` 派生 → 同步 `tabby-index` 侧，否则语义检索失效。
- 改令牌校验 → 若支持多令牌需重写中间件。
- 改体积上限 → 影响客户端能否拿到完整结果。

关联文档：[`11-代码索引与检索`](11-代码索引与检索.md)、[`10-HTTP接口与鉴权`](10-HTTP接口与鉴权.md)、[`18-IDE客户端与前端`](18-IDE客户端与前端.md)。

## 4. 阅读源码建议顺序

1. `crates/tabby-mcp-server/src/lib.rs` — 路由、令牌门禁、工具实现的全部内容

## 5. 重新实现检查清单

- [ ] slug 派生规则与仓库名变更时的兼容
- [ ] 未设令牌时的行为是否与文档一致（开放还是拒绝）
- [ ] 聚合路由 `/mcp/all` 的启用条件
- [ ] 工具返回体是否受体积上限约束
- [ ] 会话存储是否无界增长
