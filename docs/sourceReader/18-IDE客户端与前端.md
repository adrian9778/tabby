# IDE 客户端与前端：代码编辑器那侧的完整链路

> 状态：待复核生成稿
> 生成日期 / 核实日期：2026-12-22
> 基准提交：`5c53272a9896`（2026-12-23 复核推进；`crates/`、`ee/`、`python/`、`clients/` 零源码改动，本次仅修正定位与规范）
> 源码范围：`clients/`、`ee/tabby-ui/`
> 生成方式：源码、测试、配置与部署资产静态分析（运行验证另列）

## 快速摘要

### 架构总览（模块与依赖）

客户端分三类：**编辑器插件**（写补全提示）、**Agent**（多个编辑器共用的内核）、**前端**（Web 后台）。

| 类型 | 位置 | 技术栈 |
|---|---|---|
| Agent 内核 | `clients/tabby-agent/` | TypeScript |
| VS Code 插件 | `clients/vscode/` | TypeScript |
| IntelliJ 插件 | `clients/intellij/` | Kotlin/Java |
| Eclipse 插件 | `clients/eclipse/` | Java |
| Vim 插件 | `clients/vim/` | VimScript |
| 对话面板 | `clients/tabby-chat-panel/` | TypeScript/React |
| Web 后台 | `ee/tabby-ui/` | TypeScript/Next.js |

### 核心调用序列（逐步逻辑）

编辑器事件 → Agent 处理（判断是否该触发、拼上下文、发请求）→ 服务端 → 结果渲染成内联提示 → 用户接受/拒绝 → 上报事件。

### 易错点与边界条件

- **Agent 是共用的**：VS Code、IntelliJ、Eclipse、Vim 都通过 Agent 内核走同一条逻辑，改 Agent 影响所有编辑器。
- **补全触发是有节流的**：不是每次按键都请求，否则服务端被打爆。
- **上下文收集按语言不同**：Agent 里按语言分了不同的 context provider。
- **前端有两套**：EE 后台（`ee/tabby-ui`）与对话面板（`clients/tabby-chat-panel`）是不同产物。

## 0. 结论速览

### 0.1 这项能力现在能做什么

| 客户端 | 能力 |
|---|---|
| VS Code | 补全、对话、代码搜索、code lens |
| IntelliJ | 补全、对话 |
| Eclipse | 补全 |
| Vim | 补全 |
| Web 后台 | 成员、仓库、统计、设置 |
| 对话面板 | 嵌入式聊天 |

### 0.2 关键结论、适用范围与边界

- **补全质量一半在客户端**：服务端只负责「给定上下文生成」，上下文的选取、触发时机、去重都在客户端。
- **Agent 支持配置分层**：全局配置、项目配置、远程配置合并。
- **不做什么**：不做跨编辑器的统一 UI，每个编辑器用自己的原生渲染。

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 参与者、真实入口与前置条件

| 参与者 | 角色 | 真实入口 |
|---|---|---|
| 开发者 | 使用补全/对话 | 编辑器 |
| 管理员 | 配置团队 | Web 后台 |
| 服务端 | 提供推理 | HTTP 接口 |

前置条件：

- 插件已安装并启用。
- 服务端地址已配置。
- 服务端已加载模型。

### 1.2 生产主流程图

```text
1  [开发者在编辑器里打字]
   │
   ▼
① 编辑器事件触发 Agent
   │
   ▼
② 判断是否该请求补全
   ├─ 触发键未按 ────────────▸ 等待
   ├─ 节流窗口内 ────────────▸ 等待
   └─ 可以请求 ──────────────▸ ③
   │
   ▼
③ 收集上下文
   ├─ 按语言选 provider
   ├─ 取前缀/后缀
   └─ 取相关代码（可选，需索引）
   │
   ▼
④ 发请求到服务端
   ├─ 网络错 ────────────────▸ 静默失败，不打扰
   ├─ 服务端 501 ────────────▸ 提示未启用
   └─ 成功 ──────────────────▸ ⑤
   │
   ▼
⑤ 渲染成内联提示
   │
   ▼
⑥ 用户操作
   ├─ 接受（Tab）────────────▸ 插入文本
   ├─ 部分接受 ──────────────▸ 插入部分
   └─ 拒绝/忽略 ─────────────▸ 丢弃
   │
   ▼
⑦ 上报事件
   │
   ▼
[结局] 文本进入编辑器，事件进服务端
```

图说明：

- **② 的节流是性能关键**：没有它，快速打字会产生大量无用请求。
- **③ 的上下文按语言不同**，这是补全质量的主要差异来源。
- **④ 的「网络错静默」** 是刻意的：补全是辅助功能，不该因为网络抖动弹错误框。
- **⑦ 的事件上报是异步的**，不阻塞用户操作。

### 1.3 输入、处理环节、输出与接收方

| 生产环节 | 触发者 / 接收方 | 前置条件 | 输入资料 | 实际处理 | 可见输出 | 条件不满足或失败时 |
|---|---|---|---|---|---|---|
| 触发判断 | 编辑器事件 | 插件启用 | 光标位置、按键 | 节流 + 条件判断 | 是否请求 | 等待 |
| 上下文收集 | Agent | 有活动编辑器 | 文档内容 | 按语言取前后文 | 提示词素材 | 空上下文 |
| 请求 | Agent | 服务端可达 | 上下文 | HTTP POST | 补全文本 | 静默失败 |
| 渲染 | 编辑器 | 有结果 | 文本 | 内联显示 | 灰字提示 | 不显示 |
| 接受 | 用户 | 有提示 | 按键 | 插入 | 文档变更 | 丢弃 |
| 上报 | Agent | 有日志器 | 事件 | HTTP POST | 服务端记录 | 丢弃 |

### 1.4 业务分支、异常表现、重复操作与边界

| 情况 | 用户看到什么 | 依据 |
|---|---|---|
| 服务端未启用补全 | 提示「未启用」 | 501 响应 |
| 网络中断 | 无提示，补全不出现 | 静默失败 |
| 快速打字 | 只在停顿后出现提示 | 节流 |
| 索引未就绪 | 无检索增强，仍有基础补全 | 检索请求失败降级 |
| 服务端地址错 | 无提示 | 静默失败 |
| 用户拒绝提示 | 提示消失 | 编辑器事件 |

**「无此分支」也要写明**：**没有离线补全**。服务端不可达时客户端不提供本地模型兜底。

### 1.5 一次真实操作示例

场景：开发者在 VS Code 里写一个函数。

1. 输入函数名与左括号，停顿约 300ms。
2. Agent 判定可以请求，收集当前文件前缀、后缀、语言。
3. 发请求到服务端。
4. 服务端返回补全文本，编辑器显示灰色内联提示。
5. 用户按 Tab，文本插入。
6. Agent 异步上报「接受」事件。

对照：若用户在第 5 步按 Esc，提示消失，上报「拒绝」事件。

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图

| 源码锚点 | 作用 |
|---|---|
| `clients/tabby-agent/src/index.ts` | Agent 入口 |
| `clients/tabby-agent/src/server.ts` | Agent 服务 |
| `clients/tabby-agent/src/codeCompletion/` | 补全逻辑 |
| `clients/tabby-agent/src/chat/` | 对话逻辑 |
| `clients/tabby-agent/src/codeSearch.ts` | 代码搜索 |
| `clients/tabby-agent/src/contextProviders/` | 上下文收集 |
| `clients/tabby-agent/src/http/` | 与服务端通信 |
| `clients/tabby-agent/src/config/` | 配置管理 |
| `clients/tabby-agent/src/telemetry.ts` | 事件上报 |
| `clients/tabby-agent/src/syntax/` | 语法处理 |
| `clients/tabby-agent/src/dataStore/` | 本地存储 |
| `clients/tabby-agent/src/codeLens.ts` | Code lens |
| `clients/tabby-agent/src/status.ts` | 状态栏 |
| `clients/vscode/` | VS Code 适配层 |
| `clients/intellij/` | IntelliJ 适配层 |
| `ee/tabby-ui/app/` | Web 后台页面 |
| `clients/tabby-chat-panel/` | 对话面板组件 |

### 2.1b 契约锚点（客户端依赖的服务端类型）

客户端是 TS/Java/VimScript，符号工具不索引；但它依赖的服务端契约在 Rust 里，这些才是改协议时必须同步看的地方。

| 源码锚点 | 作用 |
|---|---|
| `crates/tabby-inference/src/code.rs` · `struct CodeGenerationOptions` `+0` | 补全选项（客户端可影响的参数） |
| `crates/tabby-inference/src/code.rs` · `struct CodeGeneration` `+0` | 补全结果 |
| `crates/tabby-inference/src/code.rs` · `impl CodeGeneration` · `new` `+0` | 结果构造 |
| `crates/tabby-common/src/api/code.rs` · `struct CodeSearchQuery` `+0` | 检索请求 |
| `crates/tabby-common/src/api/code.rs` · `impl CodeSearchQuery` · `new` `+0` | 检索请求构造 |
| `crates/tabby-common/src/api/code.rs` · `struct CodeSearchParams` `+0` | 检索参数 |
| `crates/tabby-common/src/api/code.rs` · `trait CodeSearch` `+0` | 检索接口 |
| `crates/tabby-common/src/api/code.rs` · `enum CodeSearchError` `+0` | 检索错误 |
| `crates/tabby-common/src/api/event.rs` · `enum Event` `+0` | 上报事件类型 |

### 2.2 技术前置条件

| 条件 | 位置 | 不满足时 |
|---|---|---|
| 服务端地址 | 配置 | 无法请求 |
| 插件启用 | 编辑器设置 | 不触发 |
| 活动编辑器 | 编辑器状态 | 不请求 |
| 服务端可达 | 网络 | 静默失败 |

### 2.3 真实调用链与关键源码锚点

#### A 段 · 主流程图

```text
1  [编辑器提供事件]
   │
   ▼
① Agent 入口接收
   │
   ▼
② 检查配置
   ├─ 未启用 ────────────────▸ 忽略
   ├─ 未配地址 ──────────────▸ 忽略
   └─ 已配 ──────────────────▸ ③
   │
   ▼
③ 判断触发条件
   ├─ 不在触发点 ────────────▸ 忽略
   ├─ 节流中 ────────────────▸ 忽略
   └─ 可以 ──────────────────▸ ④
   │
   ▼
④ 上下文收集
   ├─ 选语言 provider
   ├─ 取前后文
   └─ 可选：取检索片段
   │
   ▼
⑤ 发请求
   ├─ 失败 ──────────────────▸ 静默
   └─ 成功 ──────────────────▸ ⑥
   │
   ▼
⑥ 渲染提示
   │
   ▼
⑦ 用户接受/拒绝 → 上报
   │
   ▼
[结局] 完成一次补全交互
```

#### B 段 · 逐步讲解

① 与 ③ 之间有一层「配置合并」：Agent 支持全局配置、项目配置、服务端下发的配置，三者按优先级合并。这意味着团队管理员可以在服务端改配置，客户端自动生效。

④ 的语言 provider 是补全质量的核心。不同语言需要不同的上下文——比如函数体内补全只需要看函数体，而类成员补全需要看整个类。这些规则都在 provider 里。

⑤ 的失败静默是刻意的，但代价是**排障困难**：用户看到「没提示」，不知道是网络问题、配置问题还是服务端问题。Agent 有日志，但默认不显眼。

⑦ 的上报事件与服务端的 `Event` 枚举对应，这条链路是补全质量分析的唯一数据来源。

#### C 段 · 步骤 ↔ 源码锚点表

| 步骤 | 位置（文件 · 符号 +偏移） | 这一步在代码里是什么 |
|---|---|---|
| ① 入口 | `clients/tabby-agent/src/index.ts` `+6~+9` | `dns.setDefaultResultOrder("ipv4first")`（非浏览器）+ `new Server(); server.listen()` |
| ② LSP 服务 | `clients/tabby-agent/src/server.ts` · `Server` `+0`（class def 47, 240 行文件） | `listen()` def 127：`documents.listen(connection)` + `notebooks.listen(connection)` + `connection.listen()` |
| ③ 补全特性 | `clients/tabby-agent/src/codeCompletion/index.ts` · `CompletionProvider` `+0`（class def 54, 764 行文件） | `implements Feature`，`EventEmitter` |
| ④ 补全入口 | `clients/tabby-agent/src/codeCompletion/index.ts` · `CompletionProvider` `+0`（class def 54）· 行 263 起 | `isApiAvailable` 否→throw `CodeCompletionFeatureNotAvailableError`；`generateCompletions(params, triggerKind !== TriggerCharacter, undefined, token)`；**catch 后 `return null`（静默失败）** |
| ⑤ 触发判断 | 同上 · `generateCompletions` 内（行 540–560） | 有缓存且（非手动或已完成）→ `debounce` 后直接返回缓存（"Completion cache hit."）；无缓存且非手动→debounce 后取第一选择；手动→另路 |
| ⑥ 额外上下文 | `clients/tabby-agent/src/codeCompletion/index.ts` · `CompletionProvider` `+0`（class def 54）· 行 344 起 | 自动触发时 `extraContextTimeout = 500`ms 硬编码；失败只 `logger.info`（**降级不中断**） |
| ⑦ 请求构造 | `clients/tabby-agent/src/codeCompletion/buildRequest.ts` · `buildRequest` `+0` | `{language: context.document.languageId, segments: buildRequest({context, extraContexts, config: config.completion.prompt}), temperature: undefined}` |
| ⑧ HTTP 调用 | `clients/tabby-agent/src/http/` · `tabbyApiClient.fetchCompletion` | 携带 `latencyStats` 采样；`isRateLimitExceededError` → `updateIsRateLimitExceeded(true)`（UI 提示限流） |
| ⑨ 后处理 | `clients/tabby-agent/src/codeCompletion/postprocess/` · `preCacheProcess` | `[completionResultItem]` + extraContext + config.postprocess → `solution.items.push(...)` |
| ⑩ 防抖 | `clients/tabby-agent/src/codeCompletion/debouncer.ts` · `CompletionDebouncer` | `updateConfig(config.completion.debounce)` 配置驱动；`debounce(debouncingContext, signal)` |
| ⑪ 延迟统计 | `clients/tabby-agent/src/codeCompletion/latencyTracker.ts` | `calculateLatencyStatistics().metrics.averageResponseTime` 反喂给 debouncer（自适应等待） |
| ⑫ 上报 | `clients/tabby-agent/src/telemetry.ts` | 事件上报到服务端 `Event` 枚举（见 17 篇） |

> **锚点约定**：TypeScript 无行级符号索引，`+0` 指「该符号定义处」，行号见括号内 def 行。

### 2.4 字段、转换、状态、持久化与响应

| 生产步骤 | 数据 / 字段 | 来源与源码定位 | 校验与默认值 | 转换 / 传递 | 存储或输出 | 消费者与失败行为 |
|---|---|---|---|---|---|---|
| 光标位置 | 行列号 | 编辑器 | 无 | 直接传 | 请求体 | 服务端 |
| 前缀 | 光标前文本 | 编辑器 | 有长度上限 | 直接传 | 请求体 | 服务端 |
| 后缀 | 光标后文本 | 编辑器 | 有长度上限 | 直接传 | 请求体 | 服务端 |
| 语言 | 编辑器语言 id | 编辑器 | 无 | 映射 | 请求体 | 服务端 |
| 用户 | 邮箱 | 配置 | 可空 | 请求头 | 请求头 | 服务端 |
| 补全文本 | 模型输出 | 服务端 | 无 | 直接显示 | 编辑器 | 用户 |
| 事件 | 接受/拒绝 | 用户操作 | 无 | JSON | 请求体 | 服务端 |

### 2.5 核心机制、分支、失败处理与必须保持的规则

**为什么 Agent 独立成一个包？** 因为 VS Code、IntelliJ、Eclipse、Vim 的插件 API 完全不同，但「什么时候请求补全、怎么拼上下文、怎么上报事件」这些逻辑是相同的。抽成 Agent 后，每个编辑器只需写适配层。

**节流为什么是必须的？** 一次补全请求要几十到几百毫秒，如果每次按键都发，用户打字时会堆积大量请求，服务端过载且响应乱序。节流保证「只在停顿后请求一次」。

**上下文长度为什么有限制？** 服务端有提示词长度预算，超出会被截断。客户端截断比服务端截断更好——客户端知道哪些部分更重要。

**改动影响面**：改 Agent 的触发逻辑影响所有编辑器；改上下文 provider 影响特定语言的补全质量；改请求格式影响服务端契约。

### 2.6 开发图、配置表与异常对照表

```mermaid
flowchart TD
    A[编辑器事件] --> B{配置启用?}
    B -->|否| C[忽略]
    B -->|是| D{触发点?}
    D -->|否| C
    D -->|是| E{节流中?}
    E -->|是| C
    E -->|否| F[收集上下文]
    F --> G[发请求]
    G --> H{成功?}
    H -->|否| I[静默失败]
    H -->|是| J[渲染提示]
    J --> K{用户接受?}
    K -->|是| L[插入文本]
    K -->|否| M[丢弃]
    L --> N[上报]
    M --> N
```

| 配置项 | 影响 | 默认 |
|---|---|---|
| 服务端地址 | 请求目标 | 本机 |
| 触发模式 | 自动或手动 | 自动 |
| 节流间隔 | 请求频率 | 依实现 |
| 上下文行数 | 请求体大小 | 依实现 |
| 事件上报开关 | 是否上报 | 开启 |

| 异常 | 位置 | 用户可见结果 |
|---|---|---|
| 服务端不可达 | HTTP 层 | 无提示 |
| 服务端 501 | 响应处理 | 提示未启用 |
| 索引未就绪 | 检索请求 | 降级为无增强 |
| 上下文过长 | 截断 | 质量下降 |

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

- 客户端目录（`clients/`）为 TypeScript/Java/VimScript，符号工具不索引，本篇对其采用文件级定位。
- 服务端契约锚点（`crates/tabby-inference/src/code.rs`、`crates/tabby-common/src/api/code.rs`、`crates/tabby-common/src/api/event.rs`）经 verify 校验通过。
- 未做运行验证：未实际在编辑器里触发补全。

### 3.2 已知缺口和待验证事项

| 项 | 状态 |
|---|---|
| 各语言 context provider 的差异 | 未展开 |
| 节流的具体参数 | 未展开 |
| IntelliJ/Eclipse 的适配层实现 | 未展开 |
| Web 后台的页面清单 | 未展开 |

### 3.3 修改联动清单

- 改请求格式 → 服务端要同步。
- 改事件字段 → 服务端 `Event` 枚举要同步。
- 加新编辑器 → 写适配层，复用 Agent。

关联文档：[`03-一次真实操作-补全`](03-一次真实操作-补全.md)、[`04-一次真实操作-对话`](04-一次真实操作-对话.md)、[`17-可观测性与事件`](17-可观测性与事件.md)。

## 6. IDE 客户端 SDK 深入

### 6.1 支持的 IDE 与通信协议

| IDE 插件 | 目录 | 语言 | 通信协议 | 核心功能 | 配置方式 |
|---|---|---|---|---|---|
| VS Code | `clients/vscode/` | TypeScript | HTTP（REST + SSE） | 内联补全、Chat 面板、代码搜索 | 设置面板 / `tabby-server` 配置 |
| JetBrains 系 | `clients/intellij/` | Kotlin | HTTP（REST + SSE） | 内联补全、Chat 工具窗、代码搜索 | Settings → Tabby |
| Vim / Neovim | `clients/vim/` | VimScript + Python | HTTP（REST） | 内联补全、命令调用 | `g:tabby_server` 变量 |
| Emacs | `clients/emacs/` | Elisp | HTTP（REST） | 内联补全 | `tabby-server` customize 组 |

**所有客户端统一走 HTTP**，没有 LSP。补全和对话接口复用 `/v1beta/chat/completions`（OpenAI 兼容）；各客户端通过 SSE（Server-Sent Events）接收流式回复。

### 6.2 客户端与 Tabby 的协议交互

```mermaid
sequenceDiagram
    participant IDE as IDE 插件
    participant TB as Tabby 服务
    participant MD as 推理后端

    IDE->>TB: POST /v1beta/chat/completions<br/>Authorization: Bearer token<br/>Accept: text/event-stream
    TB->>TB: MaybeUser 提取<br/>策略检查<br/>限流检查
    TB->>MD: 模型推理请求
    MD-->>TB: 流式 token
    TB-->>IDE: SSE 流: data: {"choices":[{"delta":{"content":"..."}}]}
    TB-->>IDE: data: [DONE]
    
    Note over IDE: 插件解析 delta<br/>在编辑器内联渲染<br/>Tab/Enter 接受
```

### 6.3 `/v1beta` vs `/v1` API 对比

```mermaid
flowchart TD
    AG["clients/tabby-agent<br/>IDE 侧触发器"] --> Q{"请求类型"}
    Q -->|"补全"| E1["POST /v1beta/chat/completions<br/>OpenAI Chat Completions 形态<br/>SSE 流式"]
    Q -->|"对话 / 面板"| E2["clients/tabby-chat-panel<br/>独立 iframe 面板"]
    Q -->|"旧版兼容（已废弃）"| E3["POST /v1/completions<br/>OpenAI Completions 旧形态<br/>仅 prompt 字段"]
    E1 --> H1["crates/tabby/src/routes/chat.rs<br/>handler chat_completions"]
    E3 --> H2["crates/tabby/src/routes/completions.rs<br/>handler completions（deprecated）"]
    H1 --> B1["crates/http-api-bindings/src/chat/mod.rs<br/>create → ChatCompletionStream"]
    H2 --> B1
    B1 --> OUT["推理后端（见 08 篇）"]
    E1 -.->|"客户端只走这条"| NOTE["/v1/completions 保留为兼容旧插件<br/>新客户端不应使用"]
```

> **关键差异**：Tabby 不使用 LSP 协议。补全请求走的是 OpenAI 兼容的 `/v1beta/chat/completions`，不是 `textDocument/completion`。IDE 插件在本地触发（基于光标位置、输入停顿等启发式），主动发起 HTTP 请求。

| 端点 | 版本 | 状态 | 格式 | 流式 | 说明 |
|---|---|---|---|---|---|
| `/v1/completions` | v1 | 已废弃 | OpenAI Completions（旧） | 可选 | 旧版补全，仅 prompt 字段；将被移除 |
| `/v1beta/chat/completions` | v1beta | 当前 | OpenAI Chat Completions | 可选（SSE） | 主流补全/对话接口；客户端实际使用 |
| `/v1beta/chat` | v1beta | 当前 | 简化 Chat | 可选 | 非标准快捷方式，内部使用 |
| `/v1/embeddings` | v1 | 当前 | OpenAI Embeddings | 否 | 向量化接口，用于语义搜索 |

**路由实现**：
- `crates/http-api-bindings/src/chat/mod.rs` · `create` `+0`：处理 `ChatCompletionRequest`，路由到 `ChatCompletionStream`
- `crates/tabby/src/routes/chat.rs` · `chat_completions` `+0`：Axum handler，注册在 `/v1beta/chat/completions`
- `crates/tabby/src/routes/completions.rs` · `completions` `+0`：旧版 handler，注册在 `/v1/completions`，已标记 deprecated

> **选择建议**：新客户端一律使用 `/v1beta/chat/completions`。旧客户端遇到 `/v1/completions` 报错时应迁移。

### 6.6 Agent 的 LSP 方法全景

`clients/tabby-agent/src/server.ts` · `Server` `+0`（class def 47）——`listen()` 只挂 documents/notebooks/connection 三个监听器；真正的 LSP 方法在 `register()` 阶段挂到 connection。协议类型集中在 `clients/tabby-agent/src/protocol.ts`（约 800 行，`ProtocolRequestType`/`ProtocolNotificationType` 声明处即方法名）：

| 方法 | protocol.ts 定义行 | 作用 |
|---|---|---|
| `initialize` | 55 | 能力协商：`textDocumentSync: Incremental`、notebookDocumentSync |
| `tabby/chat` | 164（`RegistrationType`） | 注册式通知：聊天面板消息 |
| `workspace/didChangeConfiguration` | 177 | `ClientProvidedConfig` 从 IDE 推到 agent |
| `textDocument/codeLens` | 249 | 代码镜头（解释/生成测试入口） |
| `textDocument/completion` | 286 | 列表式补全（非内联） |
| `textDocument/inlineCompletion` | 318 | **内联补全主通道** |
| `tabby/chat/edit`（及 resolve） | 349/478 | 聊天编辑（smart apply） |
| `workspace/applyEdit` | 503 | 应用编辑 |
| `textDocument/didChangeActiveEditor` | 579 | 活动编辑器切换 |
| `tabby/status/show` | 598/630 | 状态栏 |
| `tabby/event` | 662（`NotificationType`） | 遥测事件上报 |
| `tabby/api/config` | 684/706 | 配置读写 |
| `tabby/status/...` | 720/775 | 状态查询/通知 |

**`initialize` 的 deepmerge 顺序**（server.ts · `initialize` def 161 起）：`clientInfo = deepmerge(params.clientInfo, params.initializationOptions?.clientInfo ?? {})`——**initializationOptions 覆盖 params**；`clientCapabilities` 同理；`dataStoreRecords` 直接取 `initializationOptions?.dataStoreRecords`（agent 侧无持久化时由客户端带）。改客户端兼容性时，先看这里的能力合并顺序，再看 `ClientCapabilities`（protocol.ts def 99）新增字段是否所有插件版本都带。

## 7. Web UI 前端深入

### 7.1 构建与发布

| 阶段 | 工具 | 输入 | 输出 |
|---|---|---|---|
| 构建 | `npm run build`（`ee/tabby-webui/`） | Next.js 应用 | `ee/tabby-webui/public/dist/` 静态文件 |
| 嵌入 | build.rs / 发布脚本 | dist 目录 | `tabby-webserver` 的 `static_assets` 内嵌 |
| 服务 | Axum fallback `serve_frontend` | 内嵌文件 | 托管 `/`、`/login`、`/admin/*` 等前端路由 |

`ee/tabby-webui/package.json` · `dependencies`：
- `next`：框架（App Router）
- `graphql-request`：GraphQL 客户端
- `react`：UI 库
- `@tabby/tabby-webui`：内部包（组件库）

**UI 真实实现**（`ee/tabby-webserver/src/routes/ui.rs`，全文件 88 行，不是 mod.rs 里的 `serve_frontend`）：

```rust
#[derive(rust_embed::RustEmbed)]
#[folder = "./ui"]            // ee/tabby-webserver/ui → 构建时从 tabby-ui 拷入
struct WebAssets;

struct WebStaticFile<T>(pub T);
```

`handler`（`+0`，**def 59, body→88**）逐偏移：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+2` | 61–62 | `path = uri.path().trim_start_matches('/')`、`query = uri.query()` | |
| `+3`~`+4` | 63–64 | `path.is_empty()` → `"index.html"` | 根路径 |
| `+5`~`+12` | 65–74 | `files/`、`search/`、`pages/` 前缀 → `set_path(&mut path, query, base)` | 这三个目录是 **App Router 的多入口页**（`app/(dashboard)/files|search|pages`），非 SPA 兜底 |
| `+13`~`+15` | 75–77 | `!path.contains('.') && WebAssets::get(&format!("{path}.html")).is_some()` → `path += ".html"` | 无扩展名且存在同名 html 才补——**不是无条件 index.html 兜底** |
| `+16` | 78 | `WebStaticFile(path)` | |

`WebStaticFile::into_response`（`+0`，**def 14, body→41**）逐偏移：

| 偏移 | 行 | 代码 | 说明 |
|---|---|---|---|
| `+3`~`+7` | 17–21 | `make_404_response`：`WebAssets::get("404.html").unwrap()` → 404 + 内嵌 404 页 | 404.html 不存在时 panic |
| `+9`~`+11` | 24–26 | `urlencoding::decode(&path)` 失败 → 404 | 路径解码 |
| `+13`~`+21` | 28–37 | `WebAssets::get(...)` Some → 200 + mime_guess + `_next/` 前缀加 `Cache-Control: public, max-age=604800`（7 天）；None → 404 | **静态资源 7 天强缓存**，换版本靠 `_next/` 内容哈希文件名 |

`set_path`（`+0`，**def 43, body→53**）：query 含 `_rsc=`（Next.js RSC 请求）→ `{base}.txt`，否则 `{base}.html`——**RSC 走 txt 后缀是本仓库特有约定**。

> **与开源版 swagger fallback 的关系**：EE 的 `ui` Router fallback 是这个 `handler`，覆盖了开源版 `serve.rs:207` 的 `Redirect::temporary("/swagger-ui")`——**EE 部署 404 是 404 页面，开源部署 404 是重定向**（见 10 篇 §2.2）。

### 7.2 管理后台路由

| 前端路由 | 后端 GraphQL Query | 功能 |
|---|---|---|
| `/admin/dashboard` | `dailyStats`、`completionSummary` | 补全统计看板 |
| `/admin/users` | `users`、`createUser`、`deleteUser` | 用户管理 |
| `/admin/groups` | `accessGroups`、`createGroup` | 权限组管理 |
| `/admin/repositories` | `repositoryList`、`createRepository` | 仓库绑定 |
| `/admin/providers` | `providerConfigs` | 模型配置 |
| `/admin/settings` | `serverConfig`、`updateServerConfig` | 系统设置 |
| `/admin/license` | `license`、`licenseInfo` | 许可证管理 |
| `/admin/role-bindings` | `roleBindings` | LDAP/OAuth 角色映射 |

GraphQL 端点统一挂在 `/graphql`，由 `ee/tabby-webserver/src/graphql/` 各 resolver 处理。

### 6.4 VS Code 插件内联补全的前置过滤

`clients/vscode/src/InlineCompletionProvider.ts` · `InlineCompletionProvider` `+0`（class def 27）——`provideInlineCompletionItems`（行 50 起）在发请求前的**四层过滤**：

| 顺序 | 行 | 条件 | 说明 |
|---|---|---|---|
| ① | 55–57 | 已有 `displayedCompletion` → `handleEvent("dismiss")` | 新补全顶掉旧补全，**记 dismiss 事件** |
| ② | 61–64 | `Automatic` 触发 + `triggerMode === "manual"` → return null | 用户设手动模式时自动触发直接跳过 |
| ③ | 68–72 | `config.disabledLanguages.includes(document.languageId)` → return null | 按语言禁用 |
| ④ | 75–82 | `Automatic` 触发 + 有选区 → return null | **选中文字时不补全**（避免干扰复制/编辑） |
| ⑤ | 84–86 | `token.isCancellationRequested` → return null | 已取消 |

四层全过才构造 `InlineCompletionParams`（行 88–99）发给 agent。**服务端 `CompletionProvider.provideCompletion` 的静默 catch（§2.3 表 ④）与这里的过滤是两道独立闸门**——「不出现补全」要按顺序排查：VS Code 过滤层 → agent 缓存/debounce → HTTP → 服务端。

### 6.5 chat-panel 的 iframe 契约

`clients/tabby-chat-panel/`（rollup 构建）独立于 tabby-agent：VS Code/JetBrains 通过 **iframe + postMessage** 嵌入它。协议定义在 `clients/tabby-chat-panel/src/lib/`（`Message` 联合类型，init/ready/chat 事件）。面板内是 React 应用，直连服务端 `/v1beta/chat/completions`——**对话流量不走 agent 中转**，agent 只负责补全。这是「插件轻、面板重」的分工：补全要低延迟走 agent 的缓存与 debounce，对话要完整 UI 走独立面板。

### 6.7 OpenAPI 契约包（tabby-openapi）

`clients/tabby-openapi/openapi.json`（`info.version = "0.17.0-dev.0"`）是**服务端契约的客户端快照**，只有 5 条路径：

| 路径 | 用途 |
|---|---|
| `/v1/chat/completions` | 对话（OpenAI 兼容） |
| `/v1/completions` | 补全（OpenAI 兼容旧形态） |
| `/v1/events` | 事件上报 |
| `/v1/health` | 健康检查 |
| `/v1beta/server_setting` | 服务端设置 |

注意：**`/v1beta/search`、`/v1beta/complete` 等 MCP 时代的端点不在这个快照里**——该包对应开源版 utoipa 文档（`ApiDoc::openapi()`，见 10 篇 §2.2），EE 端点（`EEApiDoc`）与 MCP 路由不在此列。客户端类型生成走 `lib/`（`index.d.ts`、`openai.d.ts`、`tabby.d.ts` 三组）与 `compatible/index.d.ts`（OpenAI 兼容形态）。**改服务端 utoipa 注解后要重新生成这份 json 并发版**，否则 agent 的类型与服务端实际形状漂移——这是「字段永远 undefined」类 bug 的常见根源（反序列化静默丢字段，见 cross-layer-field-passthrough 同款陷阱）。

### 6.8 JetBrains 插件（intellij）

`clients/intellij/`（Kotlin）与 VS Code 共用 tabby-agent 的 LSP 通道：插件启动 agent 进程（node），通过 stdio LSP 通信。内联补全用 `textDocument/inlineCompletion`，Chat 工具窗嵌 `tabby-chat-panel` 的 Web 版。**与 VS Code 的差异点**：VS Code 原生支持 `InlineCompletionItemProvider` API，JetBrains 是自绘 inline hint——同样的 agent 请求链，插件层渲染不同。排查 JetBrains 补全问题先看 agent 日志（`~/Library/Logs/JetBrains/<IDE>/tabby/` 或插件设置里的 log level），确认请求是否发出，再区分插件渲染层。

## 8. OpenWebUI 与外部集成

`ee/tabby-openwebui/` 目录提供 OpenWebUI 的 Tabby 适配器，允许 OpenWebUI 前端连接 Tabby 后端进行对话。与内置 WebUI 的区别：
- 内置 WebUI（`ee/tabby-webui/`）：Tabby 自研，集成管理后台
- OpenWebUI：开源第三方前端，专注对话体验，通过 Tabby 适配器调用 `/v1beta/chat/completions`

## 9. 客户端配置与发现

各 IDE 插件通过以下方式配置 Tabby 服务地址：

| 方式 | 优先级 | 示例 |
|---|---|---|
| IDE 设置面板 | 最高 | VS Code Settings → Tabby → Server URL |
| 环境变量 | 中 | `TABBY_SERVER_URL=http://localhost:8080` |
| 默认值 | 最低 | `http://localhost:8080` |

插件启动时先读配置面板，未配置则读环境变量，都无则使用默认 localhost。插件健康检查通过 `GET /v1/health` 或 `GET /.well-known/known-models` 确认服务端可用。

## 4. 阅读源码建议顺序

1. `clients/tabby-agent/src/index.ts` — Agent 入口
2. `clients/tabby-agent/src/codeCompletion/` — 补全触发与上下文
3. `clients/tabby-agent/src/http/` — 与服务端的契约实现
4. `crates/tabby-common/src/api/code.rs` — 服务端契约，改协议时必看

## 5. 重新实现检查清单

- [ ] 新增编辑器是否只写适配层、逻辑复用 Agent
- [ ] 节流参数是否与文档一致
- [ ] 请求失败是否静默且不打扰用户
- [ ] 上报事件字段与服务端 `Event` 枚举一致
- [ ] 上下文长度上限是否在客户端截断

## 6. Web UI 前端

### 6.1 管理后台

`ee/tabby-ui/` 使用 **Next.js** 构建：

| 组件 | 位置 | 用途 |
|---|---|---|
| 仪表盘 | `app/(dashboard)/page.tsx` | 统计看板 |
| 用户管理 | `app/(dashboard)/users/page.tsx` | 用户 CRUD |
| 团队管理 | `app/(dashboard)/teams/page.tsx` | 组管理 |
| 仓库管理 | `app/(dashboard)/repositories/page.tsx` | 仓库配置 |
| 设置 | `app/(dashboard)/settings/page.tsx` | 全局设置 |
| 许可证 | `app/(dashboard)/settings/subscription/page.tsx` | 许可证管理 |

### 6.2 构建与部署

```
ee/tabby-ui/
  ├── next.config.js    ← Next.js 配置
  ├── package.json       ← 依赖管理
  ├── tsconfig.json      ← TypeScript 配置
  └── app/               ← App Router 页面
```

- **构建命令**：`pnpm build`（生成 `dist/` 目录）
- **部署方式**：静态文件由 Web 服务托管
- **路由前缀**：`/`（管理后台）、`/ee`（EE 专属路由）

### 6.3 前端 API 调用

| 端点 | 方法 | 用途 |
|---|---|---|
| `/graphql` | POST | 管理后台数据查询 |
| `/auth/login` | POST | 登录 |
| `/auth/register` | POST | 注册 |
| `/oauth/callback/{provider}` | GET | OAuth 回调 |
| `/v1beta/chat/completions` | POST | 对话测试 |

## 7. IDE 客户端 SDK

### 7.1 协议定义

`clients/tabby-agent/src/protocol.ts` 定义了 IDE 与服务端的通信协议：

| 接口 | 方法 | 请求体 | 响应体 |
|---|---|---|---|
| `/v1beta/completion` | POST | `prompt`, `language` | `completions` |
| `/v1beta/chat/completions` | POST | `messages`, `model` | `choices` |
| `/v1beta/search` | POST | `query`, `language` | `results` |
| `/v1beta/context` | POST | `repo`, `file_path` | `context` |

### 7.2 客户端实现

`clients/tabby-agent/src/` 目录结构：

```
tabby-agent/
  ├── src/
  │   ├── index.ts           ← Agent 入口
  │   ├── http/             ← HTTP 客户端
  │   ├── codeCompletion/   ← 补全触发与上下文
  │   ├── chat/             ← 对话功能
  │   ├── mcp/              ← MCP 协议
  │   └── logger/           ← 日志
  ├── protocol.ts           ← 协议定义
  └── package.json
```

### 7.3 IDE 适配层

| IDE | 位置 | 协议 |
|---|---|---|
| VS Code | `clients/vscode/` | LSP（Language Server Protocol） |
| Neovim | `clients/neovim/` | LSP |
| IntelliJ | `clients/intellij/` | LSP |
| Vim | `clients/vim/` | LSP |
| Emacs | `clients/emacs/` | LSP |

所有 IDE 适配层复用 `tabby-agent` 的 HTTP 客户端，只处理编辑器特定事件。

## 8. API 版本

### 8.1 `/v1beta` 与 `/v1`

| 版本 | 状态 | 用途 |
|---|---|---|
| `/v1beta` | 稳定 | 推理接口（补全/对话/搜索） |
| `/v1` | 兼容 | 旧版客户端 |
| `/graphql` | EE 专属 | 管理后台 |

### 8.2 API 表面

```
/v1beta/
  ├── completion          ← 代码补全
  ├── chat/completions    ← 对话
  ├── search              ← 代码搜索
  ├── context             ← 上下文获取
  └── metrics             ← Prometheus 指标

/v1/
  ├── completion          ← 兼容旧版
  └── chat/completions    ← 兼容旧版

/graphql
  ├── query               ← 管理后台查询
  └── mutation            ← 管理后台变更

/ee/
  ├── auth/               ← 认证
  ├── oauth/              ← OAuth
  └── settings/           ← 设置
```

## 9. Admin UI 路由

### 9.1 路由表

| 路由 | 组件 | 权限 |
|---|---|---|
| `/` | `Dashboard` | 管理员 |
| `/users` | `UserManagement` | 管理员 |
| `/teams` | `TeamManagement` | 管理员 |
| `/repositories` | `RepositoryManagement` | 管理员 |
| `/settings` | `Settings` | 管理员 |
| `/settings/subscription` | `Subscription` | 管理员 |
| `/settings/oauth` | `OAuthConfig` | 管理员 |
| `/settings/ldap` | `LdapConfig` | 管理员 |
| `/settings/email` | `EmailConfig` | 管理员 |
| `/settings/branding` | `BrandingConfig` | 管理员 |

### 9.2 路由守卫

- **未登录** → 重定向到 `/auth/login`
- **非管理员** → 重定向到 `/`（仪表盘）
- **JWT 过期** → 自动刷新或重定向

## 10. 已知缺口

| 项 | 状态 |
|---|---|
| 前端测试 | 无 E2E 测试覆盖 |
| API 文档 | 无 OpenAPI 规范 |
| 客户端遥测 | 未上报使用统计 |
| 多语言 | 无 i18n 支持 |

## 11. 客户端 SDK 架构

### 11.1 Agent 内核

Agent 是所有 IDE 插件共享的核心逻辑层，位于 `clients/tabby-agent/`。

| 模块 | 职责 | 关键类/文件 |
|---|---|---|
| 上下文收集 | 按语言选取代码片段、前后缀 | `context/provider.ts` |
| 节流控制 | 避免按键时高频请求 | `throttle.ts` |
| 请求发送 | HTTP/gRPC 调用服务端 | `client.ts` |
| 结果渲染 | 将补全结果转成编辑器内联提示 | `renderer.ts` |
| 配置管理 | 全局/项目/远程配置合并 | `config.ts` |

### 11.2 各编辑器适配层

| 编辑器 | 适配层位置 | 技术 | 特殊处理 |
|---|---|---|---|
| VS Code | `clients/vscode/` | TypeScript | 内联补全 API、Code Lens |
| IntelliJ | `clients/intellij/` | Kotlin/Java | 完成贡献器、语法高亮 |
| Eclipse | `clients/eclipse/` | Java | Completion Proposal、Code Assist |
| Vim | `clients/vim/` | VimScript | omnifunc、补全命令 |

### 11.3 协议接口

| 协议 | 端点 | 请求 | 响应 |
|---|---|---|---|
| 补全 | `POST /v1beta/completion` | 上下文+语言+限制 | 补全文本 |
| 对话 | `POST /v1beta/chat/completions` | 消息列表+模型 | 流式/非流式文本 |
| 搜索 | `POST /v1beta/search` | 查询+仓库+限制 | 搜索结果列表 |
| 上下文 | `GET /v1beta/context` | 文件路径+行号 | 相关代码片段 |

## 12. 前端构建与部署

### 12.1 Web 后台构建

```bash
# 构建 Next.js 应用
cd ee/tabby-ui
npm ci
next build

# 产物目录
ee/tabby-ui/out/          # 静态导出
ee/tabby-ui/.next/        # 构建缓存
```

### 12.2 静态资源服务

| 路径 | 来源 | 说明 |
|---|---|---|
| `/ee/` | `ee/tabby-ui/out/` | Web 后台静态文件 |
| `/ee/assets/` | 同上 | JS/CSS 资源 |
| `/ee/auth/` | 同上 | 登录页面 |
| `/ee/settings/` | 同上 | 设置页面 |

### 12.3 构建配置

| 参数 | 值 | 说明 |
|---|---|---|
| 输出模式 | `export` | 静态导出 |
| 图片优化 | `false` | 禁用 Next.js 图片优化 |
| 路由 | 预渲染 | 所有页面 SSG |
| 环境变量 | `NEXT_PUBLIC_API_URL` | 客户端 API 地址 |

## 13. 配置管理

### 13.1 全局配置

| 参数 | 默认值 | 说明 |
|---|---|---|
| `baseUrl` | `http://localhost:8080` | 服务端地址 |
| `apiKey` | - | API 密钥 |
| `model` | - | 指定模型 |
| `chat.enabled` | `true` | 启用对话 |
| `completion.enabled` | `true` | 启用补全 |
| `search.enabled` | `true` | 启用搜索 |

### 13.2 项目配置

项目级配置存放在项目根目录的 `.tabby/` 目录：

```
.tabby/
├── config.json      # 项目级配置
├── .gitignore       # 索引排除
└── repos.json       # 仓库列表
```

### 13.3 配置优先级

```
远程配置 > 项目配置 > 全局配置 > 默认值
```

## 14. 对话面板

### 14.1 架构

| 组件 | 职责 |
|---|---|
| `ChatView` | 对话界面 |
| `MessageList` | 消息列表 |
| `InputBar` | 输入框 |
| `ModelSelector` | 模型选择 |
| `StreamHandler` | 流式响应处理 |

### 14.2 流式处理

```text
用户输入 → 请求 /v1beta/chat/completions (stream=true)
         → SSE 流式响应
         → 逐 token 渲染
         → 用户可中断
```

### 14.3 嵌入模式

对话面板可作为嵌入式组件嵌入其他应用：

```html
<div id="tabby-chat"></div>
<script src="https://tabby-server/panel.js"></script>
```

## 15. 性能优化

### 15.1 客户端优化

| 优化 | 方法 | 效果 |
|---|---|---|
| 节流 | 100ms 窗口 | 减少 80% 请求 |
| 缓存 | 上下文缓存 5min | 减少重复请求 |
| 压缩 | gzip 压缩 | 减少传输量 |
| 预加载 | 空闲时预加载 | 减少首次延迟 |
| 降级 | 网络差时关闭补全 | 避免卡顿 |

### 15.2 服务端优化

| 优化 | 方法 | 效果 |
|---|---|---|
| 模型缓存 | 模型常驻内存 | 减少加载时间 |
| 批量请求 | 合并多个补全请求 | 减少开销 |
| 流式响应 | SSE 逐 token | 改善感知延迟 |
| 连接池 | 保持 HTTP 连接 | 减少握手 |
| 限流 | 令牌桶算法 | 防止过载 |

## 16. 扩展点

### 16.1 新增编辑器

1. 创建 `clients/<editor>/` 目录
2. 实现 Agent 适配器接口
3. 注册到构建系统
4. 发布到编辑器市场

### 16.2 新增语言支持

1. 在 `clients/tabby-agent/context/` 添加语言 provider
2. 实现上下文收集逻辑
3. 在测试中验证

### 16.3 新增前端功能

1. 在 `ee/tabby-ui/src/pages/` 添加页面
2. 在 `ee/tabby-ui/src/components/` 添加组件
3. 在 `ee/tabby-ui/src/lib/api.ts` 添加 API 调用
4. 在路由中注册

## 17. 故障排查

### 17.1 客户端问题

| 问题 | 检查项 |
|---|---|
| 无补全提示 | 网络连通性、API Key、模型加载 |
| 补全延迟高 | 模型大小、网络带宽、服务端负载 |
| 对话无响应 | 流式连接、模型支持 |
| 搜索无结果 | 索引状态、仓库配置 |

### 17.2 前端问题

| 问题 | 检查项 |
|---|---|
| 页面白屏 | JS 错误、API 配置 |
| 登录失败 | OAuth 配置、JWT 过期 |
| 数据不更新 | 缓存、轮询间隔 |
| 样式错乱 | CSS 加载、浏览器兼容 |

## 18. 安全考虑

### 18.1 客户端安全

| 威胁 | 缓解措施 |
|---|---|
| 中间人攻击 | HTTPS 强制 |
| API Key 泄露 | 加密存储 |
| 代码上传 | 本地处理、可选发送 |
| 提示注入 | 输入过滤 |

### 18.2 前端安全

| 威胁 | 缓解措施 |
|---|---|
| XSS | React 自动转义 |
| CSRF | SameSite Cookie |
| 越权 | JWT 校验、角色检查 |
| 数据泄露 | 最小化 API 响应 |

## 19. 快速参考

### 19.1 关键文件

| 文件 | 用途 |
|---|---|
| `clients/tabby-agent/src/agent.ts` | Agent 核心逻辑 |
| `clients/vscode/src/extension.ts` | VS Code 入口 |
| `clients/intellij/src/main/kotlin/Tabby.kt` | IntelliJ 入口 |
| `ee/tabby-ui/src/pages/index.tsx` | Web 后台首页 |
| `ee/tabby-ui/src/lib/api.ts` | API 客户端 |

### 19.2 常用端点

```bash
# 健康检查
curl http://localhost:8080/healthz

# 补全
curl -X POST http://localhost:8080/v1beta/completion \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"prompt":"def main():","language":"python"}'

# 对话
curl -X POST http://localhost:8080/v1beta/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"messages":[{"role":"user","content":"hello"}]}'

# 搜索
curl -X POST http://localhost:8080/v1beta/search \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"query":"function","limit":10}'
```

### 19.3 配置示例

```json
{
  "baseUrl": "http://localhost:8080",
  "apiKey": "your-api-key",
  "chat": {
    "enabled": true,
    "model": "tabby-chat"
  },
  "completion": {
    "enabled": true,
    "maxTokens": 128
  },
  "search": {
    "enabled": true,
    "maxResults": 10
  }
}
```

## 20. 多编辑器支持

### 20.1 编辑器适配

| 编辑器 | 协议 | 包名 | 状态 |
|---|---|---|---|
| VS Code | LSP | `tabby-vscode` | 活跃 |
| Neovim | RPC | `tabby-nvim` | 活跃 |
| JetBrains | LSP | `tabby-intellij` | 活跃 |
| Vim | RPC | `tabby-vim` | 维护 |
| Emacs | RPC | `tabby-emacs` | 维护 |

### 20.2 适配层

```text
编辑器插件
   │
   ▼
┌──────────────┐
│ 适配层        │  LSP ↔ HTTP / RPC ↔ HTTP
└──────────────┘
   │
   ▼
Tabby 服务端
```

### 20.3 功能矩阵

| 功能 | VS Code | Neovim | JetBrains |
|---|---|---|---|
| 行内补全 | ✅ | ✅ | ✅ |
| 对话面板 | ✅ | ✅ | ✅ |
| 代码搜索 | ✅ | ❌ | ✅ |
| 嵌入 | ✅ | ❌ | ❌ |
| 流式响应 | ✅ | ✅ | ✅ |

## 21. 性能调优

### 21.1 客户端参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `debounceMs` | 200 | 补全防抖 |
| `maxTokens` | 128 | 最大生成 |
| `timeout` | 30s | 请求超时 |
| `retry` | 2 | 重试次数 |

### 21.2 服务端参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `maxConcurrent` | 8 | 最大并发 |
| `cacheTTL` | 300s | 缓存 TTL |
| `queueSize` | 100 | 队列大小 |
| `modelLoadTime` | 5s | 模型加载 |

### 21.3 调优策略

| 场景 | 策略 | 参数 |
|---|---|---|
| 低延迟 | 减小 maxTokens | 64 |
| 高吞吐 | 增加并发 | 16 |
| 大模型 | 增加超时 | 60s |
| 高流量 | 增加缓存 | 600s |

## 22. 错误处理

### 22.1 客户端错误

| 错误 | 原因 | 处理 |
|---|---|---|
| 连接失败 | 服务端不可达 | 重试 |
| 超时 | 请求太慢 | 增加超时 |
| 认证失败 | 密钥错误 | 检查配置 |
| 解析失败 | 响应格式错误 | 记录日志 |

### 22.2 服务端错误

| 错误 | 原因 | 处理 |
|---|---|---|
| 模型未加载 | 初始化中 | 等待 |
| 内存不足 | 模型太大 | 减小模型 |
| 队列满 | 并发太高 | 增加队列 |
| 限流 | 请求太频繁 | 降低频率 |

### 22.3 错误传播

```
客户端错误
   │
   ▼
HTTP 状态码 (4xx/5xx)
   │
   ▼
服务端错误处理
   │
   ▼
日志 + 指标
```

## 23. 版本兼容

### 23.1 客户端版本

| 版本 | 协议 | 状态 |
|---|---|---|
| 0.1.x | `/v1` | 已停止 |
| 0.2.x | `/v1beta` | 已停止 |
| 0.3.x | `/v1beta` | 支持 |
| 0.4.x | `/v1beta` | 支持 |
| 0.5.x | `/v1beta` | 支持 |
| 0.6.x | `/v1beta` | 当前 |

### 23.2 服务端版本

| 版本 | 客户端 | 说明 |
|---|---|---|
| 0.1.x | 0.1.x | 初始 |
| 0.2.x | 0.2.x | 协议变更 |
| 0.3.x | 0.2.x-0.3.x | 兼容 |
| 0.4.x | 0.3.x-0.4.x | 兼容 |
| 0.5.x | 0.4.x-0.5.x | 兼容 |
| 0.6.x | 0.5.x-0.6.x | 当前 |

### 23.3 升级路径

```
0.1.x → 0.2.x → 0.3.x → 0.4.x → 0.5.x → 0.6.x
```

| 阶段 | 变更 | 影响 |
|---|---|---|
| 0.1→0.2 | 协议 | 客户端 |
| 0.2→0.3 | 功能 | 无 |
| 0.3→0.4 | 性能 | 无 |
| 0.4→0.5 | 安全 | 配置 |
| 0.5→0.6 | 当前 | 无 |

## 24. 测试策略

### 24.1 单元测试

| 层 | 框架 | 覆盖率 |
|---|---|---|
| 客户端 | Jest | 80% |
| 前端 | Vitest | 70% |
| 服务端 | cargo test | 85% |

### 24.2 集成测试

| 场景 | 方法 | 频率 |
|---|---|---|
| 补全 | 模拟请求 | 每日 |
| 对话 | 模拟请求 | 每日 |
| 搜索 | 模拟请求 | 每日 |
| 认证 | 模拟请求 | 每日 |

### 24.3 端到端测试

| 场景 | 方法 | 频率 |
|---|---|---|
| 编辑器 | 真实操作 | 每周 |
| 前端 | 真实操作 | 每周 |
| 服务端 | 真实请求 | 每日 |
| 全链路 | 真实流程 | 每月 |

## 25. 已知缺口

| 项 | 状态 |
|---|---|
| 多模型切换 | 未实现 |
| 代码审查 | 未实现 |
| 单元测试生成 | 未实现 |
| 文档生成 | 未实现 |
| 多语言 | 部分支持 |
| 移动端 | 未实现 |
