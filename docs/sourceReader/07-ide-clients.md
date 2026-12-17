# 第七章：IDE 客户端 & 扩展

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。范围：`clients/` 下 IDE 侧全部客户端（tabby-agent、VS Code、IntelliJ、Vim、Eclipse）与 tabby-openapi。不覆盖：server 侧实现（见第 3、4、5 章）、模型与推理（第 6 章）。

## 0. 结论速览

### 0.1 一句话说清

IDE 客户端不是一个「独立程序」，而是一条 **IDE → tabby-agent → Tabby server** 的链路：tabby-agent 是一个运行在 IDE 进程内的 **LSP server**（TypeScript，Node.js v18+），负责与 Tabby server 的所有 HTTP/SSE 交互，各 IDE 插件只是把它拉起来并包一层 UI。

### 0.2 关键结论表

| # | 结论 | 说明 |
|---|------|------|
| 1 | tabby-agent 是 LSP server，不是 SDK | `index.ts` 只做 `new Server(); server.listen()`，进程以 `vscode-languageserver` 的 `createConnection(ProposedFeatures.all)` 运行 |
| 2 | IDE ↔ agent 走 LSP，agent ↔ server 走 HTTP/SSE | 不存在 IDE 客户端与 server 之间的 WebSocket 通道（`clients/` 五处 grep websocket 无命中） |
| 3 | tabby-agent 不读任何 `TABBY_AGENT_*` 环境变量 | 全仓 `process.env` 只在 `env.ts` 命中内部测试开关 `IS_BROWSER`/`IS_TEST` |
| 4 | 配置是四层合并，优先级由低到高 | default → config.toml → clientProvided（仅 server/proxy/anonymousUsageTracking）→ serverProvided（仅 anonymousUsageTracking.disable） |
| 5 | 补全后处理是 **5 + 10 两条链**，不是 12 个 | `preCacheProcess` 恰好 5 个、`postCacheProcess` 恰好 10 个过滤器，13 个规则文件（12 实现 + `limitScopeByIndentation.ts` 助手） |
| 6 | 缓存 key 不只是 prefix+suffix+language | `calculateCompletionContextHash` 对「当前文档 uri+prefix+suffix」与「其它打开文档 uri+version」做 `object-hash` |
| 7 | contextProviders 没有 `index.ts`，也没有 `DocumentContextProvider`/`LSPContextProvider` | provider 在 `server.ts` · `Server` 里逐个 `new` 后注入 `CompletionProvider` |
| 8 | git 上下文是目录不是单文件 | `contextProviders/git/`（`index.ts` + `gitCommand.ts`），只取仓库根路径 + `git diff`，无 blame |
| 9 | chat 流式是 SSE，不是 EventSource | `fetch` 拿到 `text/event-stream` 后 `readChatStream` 用 `eventsource-parser` 逐块解析 |
| 10 | VS Code 补全开关走 `editor.inlineSuggest.enabled` | `package.json` 只有 4 个顶层配置键，没有 `tabby.autocomplete.enabled` |
| 11 | IntelliJ 是纯 Kotlin | 91 个 `.kt`、0 个 `.java`，`sinceBuild` 231（2023.1），jvmTarget 17 |
| 12 | Vim 发布仓库是 `TabbyML/vim-tabby`，且没有 `setup()` | `require('tabby')` 只返回 `{ lsp = ... }`；配置走 Vim 全局变量 |

**适用范围**：`clients/tabby-agent`、`clients/vscode`、`clients/intellij`、`clients/vim`、`clients/eclipse`、`clients/tabby-openapi`、`clients/tabby-chat-panel`、`clients/tabby-threads`。**不做什么**：server 侧 HTTP 路由、模型推理、prompt 组装（第 5、6 章）；`ee/tabby-ui` 前端（第 4 章）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口

每个客户端插件的**唯一入口**是「启动 tabby-agent」，区别只在怎么启动它：

| 客户端 | 启动方式 | 依据 |
|--------|---------|------|
| VS Code | 插件 `activate` 时经 `lsp/client.ts` 用 node 拉起 agent 子进程（stdio） | `clients/vscode/src/extension.ts` · `activate` `+0` |
| IntelliJ | `ConnectionService.kt` 用 node 二进制拉起随插件打包的 `…/tabby-agent/node/index.js`（运行期路径，不在仓库源码树里） | `clients/intellij/src/main/kotlin/com/tabbyml/intellijtabby/lsp/ConnectionService.kt` |
| Vim/Neovim | `npx tabby-agent --stdio`，由 `g:tabby_agent_start_command` 指定（默认 `['npx','tabby-agent','--stdio']`） | `clients/vim/autoload/tabby/lsp.vim`（`g:tabby_agent_start_command` 默认值） |
| Eclipse | lsp4e 的 `ConnectionProvider` 从偏好页取 node 可执行路径，拉起 agent | `clients/eclipse/plugin/plugin.xml`（`org.eclipse.lsp4e.languageServer`） |

agent 启动后与 server 的连接参数不是命令行，而是配置（见 1.2）。要手动起一个 agent 看它行为，可以用：

```bash
# 需要先全局安装 tabby-agent（Node.js v18+）
npm install --global tabby-agent
npx tabby-agent --stdio    # 以 LSP server 形态监听 stdio
```

### 1.2 前置条件

| 条件 | 值 | 依据 |
|------|-----|------|
| Node.js | v18+（IntelliJ plugin.xml 描述、vim README、VS Code 引擎均要求） | `clients/intellij/src/main/resources/META-INF/plugin.xml`、`clients/vim/README.md` |
| server 地址 | agent 配置 `[server] endpoint`，默认 `http://localhost:8080` | `clients/tabby-agent/src/config/default.ts` · `defaultConfigData` `+0` |
| server token | agent 配置 `[server] token`（空 = 匿名/无鉴权） | 同上 |
| 模型 | 由 server 侧选定，agent 配置里**没有** `model` 键 | `clients/tabby-agent/src/config/type.d.ts` |
| IDE 侧补全开关 | VS Code 用 `editor.inlineSuggest.enabled`（不是插件自己的开关） | `clients/vscode/src/Config.ts` · `Config` `+103`（`inlineSuggestEnabled` getter） |

### 1.3 用户看到什么

- **补全**：IDE 里出现内联 ghost text（虚影补全）。VS Code 默认 `Tab` 接受整条、`Ctrl+→` 逐词接受、`Alt+\` 手动触发。
- **聊天**：侧栏聊天面板（`tabby.chatView` webview / IntelliJ 的 Tabby tool window / Eclipse ChatView），逐 token 流式显示。
- **状态**：状态栏指示器显示连接状态与 server 侧模型信息（VS Code `StatusBarItem`、IntelliJ `StatusBarWidgetFactory`、Eclipse `statusbar`）。
- **错误**：agent 连不上 server 时，状态栏显示「未连接/需要处理的问题」，IDE 命令不可用。

### 1.4 常见操作路径

| 操作 | 路径 |
|------|------|
| 配置补全触发 | VS Code：`tabby.settings.advanced["inlineCompletion.triggerMode"]`（auto/manual）；Vim：`g:tabby_inline_completion_trigger` |
| 配置 server 地址 | agent 的 `~/.tabby-client/agent/config.toml` `[server] endpoint` |
| 禁用某语言补全 | VS Code：`tabby.settings.advanced["inlineCompletion.disabledLanguages"]` |
| 生成 branch 名 | IDE 命令触发（VS Code `tabby.chat.generateBranchName`），走 `/v1/chat/completions` + branch 命名 prompt + git diff |
| 生成 commit message | IDE 命令触发，chat + diff 上下文 |
| 手动触发补全 | VS Code `Alt+\`；Vim `g:tabby_inline_completion_keybinding_trigger_or_dismiss`（默认 `C-\`） |

### 1.5 生产流程图

```mermaid
flowchart LR
    subgraph IDE[IDE 进程]
        PLUGIN[IDE 插件\nVS Code / IntelliJ / Vim / Eclipse]
        AGENT[tabby-agent\nNode.js LSP server]
        UI[内联补全 ghost text / 聊天面板 / 状态栏]
    end
    SERVER[Tabby server\ncrates/tabby\nHTTP + SSE]

    PLUGIN -- LSP / JSON-RPC over stdio --> AGENT
    AGENT -- POST /v1/completions\nPOST /v1/chat/completions\nGET /v1/health --> SERVER
    SERVER -- JSON / SSE 流 --> AGENT
    AGENT -- 补全候选 / 聊天增量 --> UI
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图：进程、入口、注册点、核心源码与测试

| 组件 | 入口 | 装配/注册点 | 核心源码 |
|------|------|------------|---------|
| tabby-agent | `clients/tabby-agent/src/index.ts`（`new Server(); server.listen()`） | `clients/tabby-agent/src/server.ts` · `Server` `+0`（`featureComponents` 数组 `+61`） | `codeCompletion/`、`chat/`、`contextProviders/`、`config/`、`http/` |
| VS Code | `clients/vscode/src/extension.ts` · `activate` `+0` | `Config.ts`、`InlineCompletionProvider.ts`、`StatusBarItem.ts`、`CodeActions.ts` | `clients/vscode/src/` |
| IntelliJ | `clients/intellij/src/main/kotlin/com/tabbyml/intellijtabby/lsp/ConnectionService.kt` | `plugin.xml` 声明 `postStartupActivity`/`editorFactoryListener`/`toolWindow` 等 | `clients/intellij/src/main/kotlin/` |
| Vim | `clients/vim/autoload/tabby/lsp.vim` | `autoload/tabby/inline_completion/{events,service,virtual_text,utils,keybindings}.vim` | `clients/vim/autoload/tabby/` |
| Eclipse | `clients/eclipse/plugin/plugin.xml` | `org.eclipse.lsp4e.languageServer`（`ConnectionProvider`/`LanguageClientImpl`/`ILanguageServer`） | `clients/eclipse/plugin/src/com/tabbyml/tabby4eclipse/` |
| tabby-openapi | `clients/tabby-openapi/package.json`（纯类型包） | `scripts/codegen.js`（openapi-typescript） | `lib/**/*.d.ts`、`compatible/**/*.d.ts` |

### 2.2 技术前置条件

- **运行时**：Node.js v18+（所有客户端统一）；agent 以 `vscode-languageserver` 的 `createConnection(ProposedFeatures.all)` 建立 LSP 连接（`clients/tabby-agent/src/server.ts` · `Server` `+0`）。
- **构建**：`clients/` 是 pnpm workspace；VS Code/IntelliJ 各自打包；Eclipse 走 `node scripts/copy-dependencies.js` 把构建出的 agent/chat-panel 拷进插件目录。
- **协议**：`clients/tabby-agent/src/protocol.ts` 定义扩展协议——`InitializeRequest` `+0`、`InitializationOptions` `+0`、`ConfigurationRequest` `+0`、`ServerCapabilities`/`ChatFeatures`（注册类型 `tabby/chat`）。
- **数据**：`~/.tabby-client/agent/config.toml`（配置，chokidar watch）、`~/.tabby-client/agent/data.json`（DataStore 落盘）、`~/.tabby-client/agent/logs/`（轮转日志，保留 30 天）。

### 2.3 开发调用图

```mermaid
sequenceDiagram
    participant IDE as IDE 插件
    participant AGENT as tabby-agent Server
    participant COMP as CompletionProvider
    participant API as TabbyApiClient
    participant SRV as Tabby server

    IDE->>AGENT: initialize(initializationOptions.clientInfo / .config)
    AGENT->>AGENT: 初始化 dataStore / configurations / apiClient
    AGENT->>AGENT: featureComponents 逐个 initialize()
    AGENT->>IDE: initialized + serverInfo
    IDE->>AGENT: textDocument/inlineCompletion（含 textDocument + position + context）
    AGENT->>COMP: 触发补全
    COMP->>COMP: buildCompletionContext + buildRequest（segments）
    COMP->>API: POST /v1/completions
    API->>SRV: HTTP POST
    SRV-->>API: JSON（整条）
    API-->>COMP: CompletionSolution
    COMP->>COMP: preCacheProcess → cache → postCacheProcess
    COMP-->>IDE: 补全候选
```

### 2.4 机制：补全管道（IDE → agent → server → agent → IDE）

**做什么**：把光标处的代码上下文（prefix/suffix、声明、最近改动、git 信息）打包成 `segments`，POST 到 `/v1/completions`，server 返回整条 JSON，agent 后处理后再给 IDE 显示。

**代码在哪**：
- 上下文采集：`clients/tabby-agent/src/codeCompletion/contexts.ts` · `buildCompletionContext` `+0`（`selectedCompletionInsertion` `+22`、`notebookCellsPrefix` `+24`、`documentPrefix` `+62`、`documentCurrentLineSuffix` `+72`、`documentSuffix` `+85`）；`buildCompletionContextWithAppend` `+0`。
- 请求构造：`clients/tabby-agent/src/codeCompletion/buildRequest.ts` · `buildRequest` `+0`（把 prefix/suffix/relativeRootUri/gitUrl/repo/remote/declarations/recentlyChangedCodeSearchResult/lastViewedSnippets 组装进 body）。
- HTTP：`clients/tabby-agent/src/http/tabbyApiClient.ts` · `TabbyApiClient` `+0`（`openapi-fetch` 的 `createClient`）。
- 缓存：`clients/tabby-agent/src/codeCompletion/cache.ts` · `CompletionCache` `+0`（继承 `LRUCache<string, CompletionSolution>`，`max=100`、`ttl=5min`）；key 由 `calculateCompletionContextHash` `+0` 计算（对当前文档 uri+prefix+suffix 与其它打开文档 uri+version 做 `object-hash`）。

**关键分支**：补全默认**非流式**（整条返回），与 chat 的 SSE 流式不同。

### 2.5 机制：补全后处理（preCacheProcess 5 个 / postCacheProcess 10 个）

**做什么**：在写缓存前、取缓存后各跑一批过滤器，去除重复/冗余/过短候选，规整缩进。

**代码在哪**：`clients/tabby-agent/src/codeCompletion/postprocess/index.ts` · `preCacheProcess` `+0`、`postCacheProcess` `+0`。过滤器基类 `clients/tabby-agent/src/codeCompletion/postprocess/base.ts` · `PostprocessFilter` `+0`。

**两条链的构成（实测）**：

| 阶段 | 个数 | 过滤器 |
|------|------|--------|
| preCacheProcess | 5 | `trimMultiLineInSingleLineMode`、`removeLineEndsWithRepetition`、`dropDuplicated`、`trimSpace`、`dropMinimum` |
| postCacheProcess | 10 | `removeRepetitiveBlocks`、`removeRepetitiveLines`、`limitScope`、`removeDuplicatedBlockClosingLine`、`formatIndentation`、`normalizeIndentation`、`dropDuplicated`、`trimSpace`、`removeDuplicateSuffixLines`、`dropMinimum` |

规则文件共 **13 个**（12 个实现 + `limitScopeByIndentation.ts` 助手，被 `limitScope` 复用；`base.ts`/`index.ts`/`testUtils.ts` 是基础设施，`*.test.ts` 不计）。

**测试**：postprocess 有 **13 个 `*.test.ts`**（每规则一个 + `postprocess.test.ts`），另有 `golden/` 4 个黄金用例目录（basic_fibonacci_test、limit_scope、remove_duplication、replace_range）。

### 2.6 机制：Chat（多模式，统一走 `/v1/chat/completions`）

| 模式 | 实现 | server API | 触发 |
|------|------|-----------|------|
| Inline Edit | `chat/inlineEdit.ts` · `ChatEditProvider` `+0` | `/v1/chat/completions` + edit 响应解析 | IDE 选中 + 命令 |
| Smart Apply | `chat/smartApply.ts` · `SmartApplyFeature` `+0`（+ `smartRange.ts` 定位区间） | chat → 解析生成代码 → 应用 | IDE 命令 |
| Branch 命名 | `chat/generateBranchName.ts` · `BranchNameGenerator` `+0` | chat + branch 命名 prompt + git diff | VS Code `tabby.chat.generateBranchName` |
| Commit 消息 | `chat/generateCommitMessage.ts` · `CommitMessageGenerator` `+0` | chat + diff 上下文 | IDE 命令 |
| Chat 面板 | `chat/index.ts` · `ChatFeature` `+0` | SSE 流式 `/v1/chat/completions` | 侧栏面板 |

**流式解析**：`clients/tabby-agent/src/http/stream.ts` · `readChatStream` `+0`——`fetch` 拿到 `text/event-stream` 响应体后用 `eventsource-parser` 的 `EventSourceParserStream` 逐块解析（不是浏览器 `EventSource`，后者无法带 POST body 与自定义鉴权头）。

**Prompt 模板**：`chat/prompts/` 下 **10 个 `.md`** + 1 个 `index.d.ts`。这些模板在 `config/default.ts` 顶部 `import` 后塞进对应配置项的 `promptTemplate`（不是运行时读文件）。绑定关系（实测）：

| 模板文件 | 绑定配置项 |
|---------|-----------|
| `edit-command-insert.md` | `chat.edit.promptTemplate.insert` |
| `edit-command-replace.md` | `chat.edit.promptTemplate.replace` |
| `fix-spelling-and-grammar.md` | `chat.edit.presetCommands["/fix"]` |
| `generate-docs.md` | `chat.edit.presetCommands["/doc"]` |
| `generate-smart-apply.md` | `chat.smartApply.promptTemplate` |
| `provide-smart-apply-line-range.md` | `chat.smartApplyLineRange.promptTemplate` |
| `generate-branch-name.md` | `chat.generateBranchName.promptTemplate` |
| `generate-commit-message.md` | `chat.generateCommitMessage.promptTemplate` |
| `include-file-context-list.md` | `chat.edit.fileContext.promptTemplate[0]` |
| `include-file-context-item.md` | `chat.edit.fileContext.promptTemplate[1]` |

### 2.7 机制：Context Providers（上下文来源）

**做什么**：收集 IDE 上下文，丰富发送给 server 的 request。

**注册**：没有 `contextProviders/index.ts`；provider 在 `clients/tabby-agent/src/server.ts` · `Server` `+0` 里逐个 `new` 并注入 `CompletionProvider`，再加入 `featureComponents` 数组统一初始化。

| Provider | 文件 · 类 | 提供什么 |
|----------|----------|---------|
| Workspace | `contextProviders/workspace.ts` · `WorkspaceContextProvider` `+0` | 工作区信息 |
| 文档内容 | `contextProviders/documentContexts.ts` · `TextDocumentReader` `+0` | 打开文档的文本（用于补全上下文） |
| Editor Options | `contextProviders/editorOptions.ts` · `EditorOptionsProvider` `+0` | tabSize 等编辑器选项 |
| Editor Visible Ranges | `contextProviders/editorVisibleRanges.ts` · `EditorVisibleRangesTracker` `+0` | 可见区间 |
| Declaration Snippets | `contextProviders/declarationSnippets.ts` · `DeclarationSnippetsProvider` `+0` | 符号/声明片段 |
| Recently Changed Code | `contextProviders/recentlyChangedCodeSearch.ts` · `RecentlyChangedCodeSearch` `+0` | 最近改动代码搜索 |
| Git | `contextProviders/git/index.ts` · `GitContextProvider` `+0` | 仓库根路径 + `git diff`（经 `gitCommand.ts` · `GitCommandRunner` `+0`） |

> 注意：`contextProviders/` 里**没有** `DocumentContextProvider`/`LSPContextProvider` 类；符号/声明类上下文由 `declarationSnippets.ts` 承担，不是独立的 "lsp" provider。

### 2.8 机制：配置系统（四层合并）

**分层与优先级（低 → 高）**：`clients/tabby-agent/src/config/index.ts` · `mergeConfig` `+0`：

| 层 | 来源 | 能覆盖的键 |
|----|------|-----------|
| default | `config/default.ts` · `defaultConfigData` `+0` | — |
| configFile | `~/.tabby-client/agent/config.toml`（`configFile.ts` · `getConfigFile` `+0`，chokidar watch） | 全部 |
| clientProvided | IDE 扩展经 LSP `ClientProvidedConfig` 传入 | 仅 `server`/`proxy`/`anonymousUsageTracking` |
| serverProvided | server 下发并存在 dataStore | 仅 `anonymousUsageTracking.disable`（由 `disable_client_side_telemetry` 映射） |

**关键值**（`defaultConfigData`）：`server.endpoint` 默认 `"http://localhost:8080"`，`token ""`，`requestTimeout` 2 分钟；`completion.prompt.maxPrefixLines`/`maxSuffixLines` = 20，`fillDeclarations.enabled` = true（`maxSnippets` 5、`maxCharsPerSnippet` 500）。

**环境变量**：agent 不读任何 `TABBY_AGENT_*` 变量（`process.env` 只在 `env.ts` 命中 `IS_BROWSER`/`IS_TEST`）。配置路径三个 OS 同一条规则：`~/.tabby-client/agent/config.toml`（`os.homedir()` 拼出；浏览器形态下 `getConfigFile` 返回 `undefined`）。

### 2.9 机制：各客户端插件怎么包 agent

**VS Code**（`clients/vscode/`）：
- `extension.ts` · `activate` `+0`：装配 `createClient`、`Config`、`ContextVariables`、`InlineCompletionProvider`、`GitProvider`、`ChatSidePanelProvider`（webview `tabby.chatView`）、`StatusBarItem`、`Commands`、`KeyBindingManager`、`CodeActions`。
- `InlineCompletionProvider.ts` · `InlineCompletionProvider` `+0` 实现 `vscode.InlineCompletionItemProvider`，`provideInlineCompletionItems` 经 `lsp/client.ts` 向 agent 请求。
- `Config.ts` · `Config` `+0` 监听 `tabby`/`editor.inlineSuggest`/`http.proxy` 变化，`buildClientProvidedConfig`（`Config` `+145`）生成 `ClientProvidedConfig` 传给 agent（返回 `proxy{url,authorization}`、`server{endpoint,token}`、`inlineCompletion.triggerMode`、`keybindings`、`anonymousUsageTracking{disable}`）。
- 配置项（`package.json` contributes）：只有 4 个顶层键——`tabby.endpoint`、`tabby.keybindings`、`tabby.config.telemetry`、`tabby.settings.advanced`（含 `inlineCompletion.triggerMode`/`disabledLanguages`、`chatEdit.history`）。补全开关走 `editor.inlineSuggest.enabled`。
- `activationEvents`：`onStartupFinished`（不是 `workspaceContains`）。

**IntelliJ**（`clients/intellij/`）：
- 纯 Kotlin（91 `.kt`、0 `.java`）；`build.gradle.kts` 用 `org.jetbrains.intellij.platform` 2.0.0 + Kotlin 1.9.25，`jvmTarget = "17"`，`sinceBuild.set("231")`。
- 运行时是 LSP 客户端：`ConnectionService.kt` 用 node 拉起 `…/tabby-agent/node/index.js` 子进程走 stdio。
- `plugin.xml`：id `com.tabbyml.intellij-tabby`；`depends com.intellij.modules.platform` + 可选 `Git4Idea`/`org.jetbrains.kotlin`；扩展点 `languageSupportProvider`；扩展包括 `postStartupActivity`、`editorFactoryListener`、`actionPromoter`、`statusBarWidgetFactory`、`projectService`（GitProvider/DummyGitProvider）、`toolWindow`（Tabby，右锚点）、`intentionAction`/`codeVisionProvider`（inline chat，非 `lineDataCollector`）、`highlightingPassFactory`（DiffHighlighterRegister）、`projectConfigurable`。

**Vim/Neovim**（`clients/vim/`）：
- 发布仓库 `TabbyML/vim-tabby`（不是 `tabby-vim`）；`require('tabby')` 只返回 `{ lsp = require 'tabby.lsp' }`，**没有 `setup()`**。
- 配置是初始化前设置的 Vim 全局变量（默认值实测）：`g:tabby_agent_start_command` = `['npx','tabby-agent','--stdio']`、`g:tabby_inline_completion_trigger` = `"auto"`、`g:tabby_inline_completion_keybinding_accept` = `"<Tab>"`、`g:tabby_inline_completion_keybinding_trigger_or_dismiss` = `"<C-\>"`、`g:tabby_inline_completion_insertion_leading_key` = `"<C-R><C-O>="`。
- 只支持 Neovim 内置 LSP + `nvim-lspconfig`（`autoload/tabby/lsp/nvim_lsp.vim`），其余标注 in development；渲染要求 Neovim 或带 `+textprop` 的 Vim 9.0+。**没有 chat 面板**。
- 定义处：`autoload/tabby/lsp.vim`（start command / lsp client）、`autoload/tabby/inline_completion/service.vim`（trigger / insertion key）、`autoload/tabby/inline_completion/keybindings.vim`（两个 keybinding）。

**Eclipse**（`clients/eclipse/`）：
- 构建走 Eclipse PDE + pnpm/turbo，**没有** `build.gradle`；`plugin.xml` 在 `plugin/` 子目录。
- `plugin.xml` 声明 `org.eclipse.lsp4e.languageServer`：server class = `lsp.ConnectionProvider`、clientImpl = `lsp.LanguageClientImpl`、serverInterface = `lsp.protocol.ILanguageServer`——即 lsp4e 语言客户端，补全/chat 逻辑仍在被 node 拉起的 tabby-agent 里。
- `scripts/copy-dependencies.js` 把 pnpm 构建出的 tabby-agent / tabby-chat-panel 拷进插件目录。

### 2.10 机制：tabby-openapi（纯类型包）

- 包名 `tabby-openapi`（**无** `@tabbyml/` scope，不提供运行时 SDK）；`files` 只收 `lib/**/*.d.ts` 与 `compatible/**/*.d.ts`，`types` 指向 `lib/index.d.ts`。
- 类型由 `scripts/codegen.js` 用 `openapi-typescript` 从 `clients/tabby-openapi/openapi.json` 生成；`pnpm codegen:fetch` 先从 `http://127.0.0.1:8080/api-docs/openapi.json` 拉最新 schema。
- `compatible/index.d.ts` 叠上对 server 0.2.x（`/v1/health`）与 0.10.x（`/v1beta/chat/completions`）的向后兼容。
- 真实用法：tabby-agent 在 `http/tabbyApiClient.ts` 顶部 `import type { paths as TabbyApi } from "tabby-openapi/compatible"`，HTTP 由 `openapi-fetch` 负责。

### 测试

| 模块 | 单测 | 说明 |
|------|------|------|
| `codeCompletion/postprocess/` | ✅ 13 个 `*.test.ts` | 每规则一个 + `postprocess.test.ts`；`golden/` 4 个黄金用例 |
| `codeCompletion/`（非 postprocess） | ❌ 无 | `cache.ts`/`contexts.ts`/`buildRequest.ts`/`index.ts` 无测试 |
| `contextProviders/` | ❌ 无 | 各 provider 无测试 |
| `config/` | ✅ 仅 `default.test.ts` | `index.ts`/`configFile.ts` 无测试 |
| `chat/` | ❌ 无 | 无测试 |
| `clients/vscode/src/` | ❌ 无 | 无测试 |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|------|---------|------|
| postprocess 是 5 + 10 两条链 | `grep` `preCacheProcess`/`postCacheProcess` 调用 + `ls postprocess/` 非测试文件 | ✅ 确认（旧文「12 个」需纠正） |
| 无 WebSocket 于 IDE 客户端 | `grep -rni websocket clients/{tabby-agent,vscode,intellij,eclipse,vim}` | ✅ 五处均无命中 |
| agent 不读 `TABBY_AGENT_*` | `grep -rn process.env clients/tabby-agent/src/` | ✅ 只命中 `env.ts` 的 `IS_BROWSER`/`IS_TEST` |
| VS Code 4 个顶层配置键 | 读 `clients/vscode/package.json` contributes.configuration | ✅ |
| IntelliJ 纯 Kotlin | `ls clients/intellij/src/main/kotlin/` 统计 | ✅ 91 `.kt` / 0 `.java` |
| vim 无 `setup()` | 读 `clients/vim/autoload/tabby.vim` | ✅ 只返回 `{lsp=...}` |
| chat 流式走 SSE 非 EventSource | 读 `http/stream.ts` · `readChatStream` | ✅ |
| prompts 绑定 | 读 `config/default.ts` 顶部 import 清单 + `ls chat/prompts/` | ✅ 10 `.md` + `index.d.ts` |

### 3.2 已知缺口和待验证事项

- [ ] **server 侧补全 prompt 组装**未在本章展开（属第 6 章模型提供 / 第 5 章 API），补全请求里 `language` 与 `segments` 的完整字段契约未逐一回 server 路由核对。
- [ ] `clients/tabby-agent/src/codeCompletion/index.ts` · `CompletionProvider` 的方法级调用图（fetchWorkspaceContext / fetchGitContext / fetchDeclarations / fetchRecentlyChangedCodeSearchResult / fetchLastViewedSnippets / fetchEditorOptions）未绘制时序。
- [ ] VS Code `code-action/`（InlineEditCodeActionProvider、QuickFixCodeActionProvider）与 IntelliJ/Eclipse 的命令绑定未逐一对照 UI 文案。
- [ ] 各客户端的版本兼容矩阵（VS Code 最低引擎、IntelliJ sinceBuild、Vim 9.0+ / Neovim）未做跨版本实测，仅按 plugin.xml/README 声明记录。
- [ ] tabby-openapi 的 `compatible/` 类型与 server 实际返回的 JSON 字段未做运行时 diff。

### 3.3 本篇纠正清单（相对旧版）

| 旧版 | 新版 |
|------|------|
| 后处理算子「12 个」 | `preCacheProcess` 5 个 + `postCacheProcess` 10 个（两链共 15 处调用，13 个规则文件） |
| contextProviders 有 `index.ts`/`DocumentContextProvider`/`LSPContextProvider` | 不存在；provider 在 `server.ts` · `Server` 里逐个 `new` |
| git 是单文件 `git.ts` | 目录 `contextProviders/git/`（`index.ts` + `gitCommand.ts`） |
| `config/defaults.ts`、`http/websocket.ts` | 不存在；默认配置是 `config/default.ts`（单数），聊天流式走 `http/stream.ts` |
| `TABBY_AGENT_SERVER_URL`/`TABBY_AGENT_TOKEN`/`TABBY_AGENT_CONFIG_FILE` | 不存在；agent 不读任何 `TABBY_AGENT_*` 变量 |
| 缓存 key = prefix+suffix+language | 缓存 key = 当前文档 uri+prefix+suffix + 其它文档 uri+version（`object-hash`） |
| VS Code `tabby.server.url`、`tabby.autocomplete.enabled` | 不存在；只有 4 个顶层键，补全开关走 `editor.inlineSuggest.enabled` |
| IntelliJ「Java + Kotlin」、sinceBuild 2022+ | 纯 Kotlin、`sinceBuild` 231 |
| Vim 发布仓库 `TabbyML/tabby-vim`、有 `setup()` | `TabbyML/vim-tabby`、无 `setup()`（只返回 `{lsp=...}`） |
| Eclipse 有 `build.gradle`、`plugin.xml` 在顶层 | 无 `build.gradle`（PDE + pnpm/turbo），`plugin.xml` 在 `plugin/` 子目录 |
| tabby-openapi 有运行时 SDK API | 纯类型包；HTTP 由 `openapi-fetch` 负责 |
