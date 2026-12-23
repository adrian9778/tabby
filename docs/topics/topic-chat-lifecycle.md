# 专题：一次对话从输入到输出的完整生命周期

> 主题：用户在 IDE 或 Web UI 发送一条对话消息后，Tabby 如何从"接收请求"走到"流式输出答案"，中间经历了哪些服务、检索、鉴权和持久化。
> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；旧核对 2026-12-16；本轮把「一图总览」重画为 mermaid，并补齐生产视角与验证两章）。所有文件路径均相对仓库根目录。 本次（2026-12-21）按最新 skill 复核：调用链统一为「主流程图 → 编号白话讲解 → 单一锚点表」，锚点记法逐条校验；`crates/`、`ee/` 相对上一基准零 diff；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> 双视角：开源版（OpenAI 兼容 `/v1/chat/completions` 直通推理）与**企业版 Answer Engine**（`/graphql` RAG 编排）是两条不同的链路，本文先总结再分层，先讲生产实际效果，再讲开发调用图。

---

## 0. 结论速览

Tabby 里「一次对话」有**两条完全独立的链路**，共享同一个推理抽象 `ChatCompletionStream`，但上层编排天差地别。

| # | 结论 | 说明 |
|---|---|---|
| 1 | **开源版是无状态直通推理** | `/v1/chat/completions` 收到即转发给 chat 模型，流式 chunk 原样吐回；不鉴权强校验、不落库、不检索 |
| 2 | **企业版是有状态 RAG 编排** | `/graphql` 的 Thread 功能：先落库 → 权限过滤 → 检索代码/文档 → 拼 prompt → 边生成边持久化 → WebSocket 推送 |
| 3 | **两条链路共享 `ChatCompletionStream`** | `chat()` / `chat_stream()` 两方法；`chat_stream` 返回 `Result<Stream, OpenAIError>`，**必须解包** |
| 4 | **企业版检索是「LLM 决定要不要检索」** | 先问一次模型「SNIPPET / FILE_LIST」，再按需检索；不是无条件检索 |
| 5 | **检索失败静默降级** | `CodeSearchError::NotReady` / `DocSearchError::NotReady` 只打 debug 返回空 vec，不报错 |
| 6 | **assistant attachment 回填下一轮 user prompt** | 检索结果挂在 assistant 消息上，但下一轮作为上下文喂给模型——多轮「检索记忆」的实现 |
| 7 | **历史消息必须严格交替** | 强校验 user/assistant 成对，否则 `bail!("User message must be followed by assistant message")` |
| 8 | **`presence_penalty` 默认 0.5** | 企业版 Answer Engine 用于抑制重复，可配置 |
| 9 | **`answer` 服务是 Option** | chat 模型未配置时 `answer` 为 `None`，**所有** `create_run` 直接 bail |
| 10 | **`"Stream ended"` 是正常结束信号** | `OpenAIError::StreamError("Stream ended")` 要 `break`，不能当错误上报 |

**适用范围**：开源版 `tabby serve` 的 chat 端点、企业版 `tabby-webserver` 的 Thread/Page 对话。
**不做什么**：不做对话的跨实例同步、不做向量库外置（embedding 走 tantivy + 本地向量）、不做流式中断恢复（客户端断开即丢）、不做对话内容的加密存储。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 两个真实入口

| 你想干什么 | 用哪条链路 | 怎么调 |
|---|---|---|
| IDE 插件里按 Tab / 在插件 Chat 面板问一句 | **开源版直通** | `POST /v1/chat/completions`（OpenAI 兼容协议） |
| Web UI 里开一个 Thread、多轮追问、要引用代码库 | **企业版 Answer Engine** | GraphQL `createThreadAndRun` / `createThreadRun` |

### 1.2 开源版：一条命令就能看到流式输出

```bash
# 前提：已配置 model.chat，且本地/远程 chat 模型可达
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"","messages":[{"role":"user","content":"用一句话说明 Rust 的 ownership"}],"stream":true}'
```

你会看到一连串 `data:` 行，最后一行是 `data: [DONE]`。**没有**鉴权头要求（`MaybeUser`，匿名也放行），**没有**任何落库——关掉终端就什么都不剩。

**前置条件**：`config.toml` 里必须有 `model.chat`，否则该端点直接返回 **405**（`When chat model is not specified, chat_completion endpoint will be disabled.`）。请求体不合 schema 返回 **422**；推理出错返回 **500**。

### 1.3 企业版：一次 Thread 运行

```graphql
mutation {
  createThreadAndRun(input: { thread: { userMessage: { content: "这个项目怎么跑起来？" } } }) {
    __typename
    ... on ThreadCreated { id }
    ... on ThreadAssistantMessageContentDelta { delta }
    ... on ThreadAssistantMessageCompleted { id }
  }
}
```

两个 mutation 的差异只有入参：

| Mutation | 用途 | 入参 |
|---|---|---|
| `createThreadAndRun(input: CreateThreadAndRunInput!)` | 新建线程并立即生成第一轮回答 | `thread` + `user_message` |
| `createThreadRun(input: CreateThreadRunInput!)` | 在已有线程上追加消息继续对话 | `thread_id` + `additional_user_message` |

两者都返回 `ThreadRunStream`，通过 GraphQL Subscription（WebSocket `/subscriptions`）推送。

### 1.4 用户会看到什么（企业版事件序列）

一次带代码库的对话，客户端按这个顺序收到事件：

```
ThreadCreated
ThreadUserMessageCompleted
ThreadAssistantMessageReadingCode { snippet, file_list }   ← 模型自己判断要不要检索
ThreadAssistantMessageAttachmentsCodeFileList               ← 可选：最多 300 个文件路径
ThreadAssistantMessageAttachmentsCode                      ← 可选：代码片段 + citation
ThreadAssistantMessageReadingDoc                           ← 若指定了 doc_query
ThreadAssistantMessageAttachmentsDoc                       ← 文档片段
ThreadRelevantQuestions                                    ← 若开了 generate_relevant_questions
ThreadAssistantMessageContentDelta { delta } × N           ← 逐 token
ThreadAssistantMessageCompleted                            ← 结束（可带 debug_data）
```

**注意**：`ReadingCode` 里的 `snippet` / `file_list` 是**模型判断出来的**，不是配置项。模型说不要就不检索，看起来像「检索坏了」其实模型决定跳过了。

### 1.5 两条链路的生产流程图

```mermaid
flowchart TB
    U["用户敲回车"] --> P{"想拿代码库上下文？"}

    P -->|"IDE 插件：不需要"| O1["POST /v1/chat/completions<br/>SSE 流式"]
    P -->|"Web UI / Thread：需要"| E1["GraphQL createThreadAndRun"]

    O1 --> O2["ChatCompletionStream<br/>chat_stream()"]
    O2 --> R1["逐 token 返回<br/>不落库、不鉴权强校验"]

    E1 --> E2["① 落 user message 到 DB<br/>② 建占位 assistant message"]
    E2 --> E3["③ 权限过滤 ContextInfoHelper"]
    E3 --> E4["④ 让模型决定要不要检索<br/>SNIPPET / FILE_LIST"]
    E4 --> E5["⑤ 检索代码 + 文档<br/>NotReady 时静默降级"]
    E5 --> E6["⑥ build_user_prompt<br/>注入 [[citation:N]]"]
    E6 --> E7["⑦ chat_stream() 边生成边写 DB"]
    E7 --> R2["GraphQL Subscription 推送<br/>逐 token + 引用来源"]

    O2 -.共享.-> E7
```

---

## 2. 开发视角：当前代码怎样实现

### 2.0 一图总览


```mermaid
flowchart TB
    U["用户敲回车<br/>IDE / Web UI"] --> A["Axum HTTP Server"]

    A -->|"OSS: POST /v1/chat/completions"| O1["ChatState<br/>（chat 服务）"]
    A -->|"EE: POST /graphql"| E1["鉴权中间件<br/>JWT + UserRateLimiter"]

    O1 --> O2["ChatCompletionStream::chat_stream()"]
    O2 --> M["模型后端<br/>llama.cpp / Ollama / OpenAI 兼容"]

    E1 --> E2["ThreadServiceImpl.create_run()"]
    E2 --> E2a["① 写入 user message"]
    E2 --> E2b["② 占位 assistant 消息"]
    E2 --> E2c["③ 调 AnswerService.answer()"]
    E2c --> E3["AnswerService.answer()"]
    E3 --> E3a["decide_need_codebase_context()"]
    E3 --> E3b["RetrievalService<br/>code / doc / serper"]
    E3 --> E3c["build_user_prompt()<br/>注入 citation"]
    E3 --> E3d["chat.chat_stream()"]

    E3d --> M
    O2 --> S1["SSE 流式 chunk"]
    E3d --> S2["SSE chunk 循环<br/>yield ThreadRunItem<br/>边生成边写 DB"]

    S1 --> C1["客户端<br/>（IDE 插件）"]
    S2 --> C2["客户端<br/>（GraphQL Subscription / WebSocket）"]
```

**结论先行**：开源版与 IDE 插件用的是**无状态直通推理**——请求进来直接丢给 chat 模型，流式 chunk 原样吐回。企业版 Answer Engine 是**有状态 RAG 编排**——先把消息落库、再检索代码/文档、再拼 prompt、再调模型、再边生成边持久化、最后通过 GraphQL Subscription 推给客户端。两条链路共享同一个 `ChatCompletionStream` 抽象，但上层编排完全不同。

---

### 2.1 开源版：无状态直通推理路径

适用于 IDE 插件的 Tab completion / Chat（走 OpenAI 兼容协议），无会话持久化、无检索增强。

#### 2.1.1 入口 Handler

**文件**：`crates/tabby/src/routes/chat.rs` · `struct ChatState` `+0`

```rust
#[utoipa::path(
    post,
    path = "/v1/chat/completions",
    operation_id = "chat_completions",
    tag = "v1beta",
    responses(
        (status = 200, description = "Successfully returned stream", content_type = "text/event-stream"),
        (status = 405, description = "When chat model is not specified, chat_completion endpoint will be disabled."),
        (status = 422, description = "The requested prompt is invalid."),
        (status = 500, description = "Error in the chat completion.")
    )
)]
pub async fn chat_completions(
    State(state): State<Arc<ChatState>>,
    TypedHeader(MaybeUser(user)): TypedHeader<MaybeUser>,
    Json(mut request): Json<async_openai_alt::types::CreateChatCompletionRequest>,
) -> Result<Sse<impl Stream<Item = Result<Event, anyhow::Error>>>, StatusCode>
```

执行序列（13 行代码浓缩版）：

1. **鉴权（可选）**：`TypedHeader<MaybeUser>` 从 `Authorization: Bearer <token>` 提取用户身份。开源版允许匿名（`MaybeUser`），企业版会强制校验。
2. **限流/审计**：`state.logger.log(user, LoggerEvent::ChatCompletion {})` 记录本次调用。
3. **流式推理**：`state.chat_completion.chat_stream(&request)` 得到 `BoxStream<ChatCompletionChunk>`。
4. **SSE 包装**：`async_stream::stream!` 把每个 chunk 包成 `Event::default().json_data(event)?`，末尾遇 `OpenAIError::StreamError("Stream ended")` 视为正常结束。
5. **返回**：`Sse::new(s).keep_alive(KeepAlive::default())`——长连接 + 心跳。

> 关键点：开源版**不做** RAG 检索、**不做**消息落库、**不区分**用户。它是纯代理转发。

#### 2.1.2 ChatState 与 ChatCompletionStream 抽象

**文件**：`crates/tabby/src/serve.rs` · `main` `+0`（构造）+ `crates/tabby-inference/src/chat.rs` · `trait ChatCompletionStream` `+0`（抽象）

```rust
pub struct ChatState {
    pub chat_completion: Arc<dyn ChatCompletionStream>,
    pub logger: Arc<dyn EventLogger>,
}
```

`ChatCompletionStream` trait 定义在 `crates/tabby-inference/src/chat.rs` · `trait ChatCompletionStream` `+0`：

```rust
#[async_trait]
pub trait ChatCompletionStream: Sync + Send {
    async fn chat(
        &self,
        request: CreateChatCompletionRequest,
    ) -> Result<CreateChatCompletionResponse, OpenAIError>;

    async fn chat_stream(
        &self,
        request: CreateChatCompletionRequest,
    ) -> Result<ChatCompletionResponseStream, OpenAIError>;
}
```

> `chat_stream` 返回的是 `Result<ChatCompletionResponseStream, OpenAIError>`，需要调用方解包 `Ok(s)` 拿到流（见下文 answer 步骤⑦）。

两种实现路径由 `ExtendedOpenAIConfig::kind` 决定（`crates/tabby-inference/src/chat.rs` · `struct ExtendedOpenAIConfig` `+4`）：

| kind | 后端 | 特殊处理 |
|------|------|---------|
| `local/llama.cpp` | llama-server 子进程 | 复用 completion 服务的 supervisor，共享 GGUF |
| `openai/chat` | OpenAI / Ollama / vLLM | o1/o3-mini 清空 presence/frequency penalty |
| `mistral/chat` | Mistral API | 清空 presence_penalty / user / stream_options |

构造工厂：`crates/http-api-bindings/src/chat/mod.rs` · `create` `+0`，最后包一层 `rate_limit::new_chat(engine, rate_limit.request_per_minute)`。

#### 2.1.3 模型从哪来

**文件**：`crates/tabby/src/serve.rs` · `merge_args` `+0` merge_args()

优先级：**CLI 参数 > config.toml > Admin UI**。`--model` 覆盖 `model.completion`，`--chat-model` 覆盖 `model.chat`（覆盖时打 warn）。GGUF 文件在启动时由 `load_model()` 下载到 `~/.tabby/models/<registry>/<name>/`。

---

### 2.2 企业版：Answer Engine RAG 编排路径

适用于 Web UI / 企业版 IDE 的 Thread（对话线程）功能，带持久化、检索增强、权限控制。

#### 2.2.1 请求入口：GraphQL Mutation

**文件**：`ee/tabby-schema/src/schema/mod.rs` · `impl Subscription` · `create_thread_and_run` `+0`

```graphql
mutation {
  createThreadAndRun(input: { thread: { userMessage: { content: "..." } } }) {
    __typename
    ... on ThreadCreated { id }
    ... on ThreadAssistantMessageContentDelta { delta }
    ... on ThreadAssistantMessageCompleted { id }
  }
}
```

两个 mutation：

| Mutation | 用途 | 入参 |
|----------|------|------|
| `createThreadAndRun(input: CreateThreadAndRunInput!)` | 新建线程并立即生成第一轮回答 | thread + user_message |
| `createThreadRun(input: CreateThreadRunInput!)` | 在已有线程上追加消息并继续对话 | thread_id + additional_user_message |

两者都返回 `ThreadRunStream`，通过 GraphQL Subscription 推流。

#### 2.2.2 鉴权与限流中间件

**文件**：`ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `new` `+0`

```
请求 → authorize_request(uri, headers)
        ↓ 校验 JWT / auth token → JWTPayload
      → UserRateLimiter.check()  限流
        ↓
      → 注入 USER_HEADER_FIELD_NAME
        ↓
      → Context { claims, locator }
```

**文件**：`ee/tabby-webserver/src/routes/mod.rs` · `create` `+0`

```rust
// /graphql 路由装配
"/graphql",
routing::post(graphql::<Arc<Schema>, Arc<dyn ServiceLocator>>).with_state(ctx.clone()),
// GET /graphql → Juniper Playground
// /subscriptions → WebSocket (Juniper Subscription)
```

`distributed_tabby_layer` 包在 `/v1/*` 和 `/v1beta/*` 路由前面，`require_login_middleware` 校验 JWT。

#### 2.2.3 ThreadService：消息持久化与流编排

**文件**：`ee/tabby-webserver/src/service/thread.rs` · `impl ThreadService` · `create_run` `+0` ThreadServiceImpl::create_run()

```rust
async fn create_run(
    &self,
    user: &UserSecured,
    thread_id: &ID,
    options: &ThreadRunOptionsInput,
    attachment_input: Option<&MessageAttachmentInput>,
    yield_last_user_message: bool,
    yield_thread_created: bool,
) -> Result<ThreadRunStream>
```

**七步执行序列**：

1. **校验 answer 服务可用**：`let Some(answer) = self.answer.clone() else { bail!("Answer service is not available"); }`
2. **取全部历史消息**：`get_thread_messages(thread_id)` → 必须末条是 user，否则 `bail!("Last message in thread is not from user")`
3. **占位 assistant 消息**：`db.create_thread_message(thread_id, Assistant, "", ...)` 建一条空消息，拿到 `assistant_message_id`（后续生成内容会填进去）
4. **绑定 code source**：若 `options.code_query` 有值且 `get_source_id()` 能解析出 `source_id`（从 `input.source_id` 或 `git_url` 经 `closest_match`），则 `db.update_thread_message_code_source_id(assistant_message_id, &source_id)`
5. **启动生成流**：`answer.answer(user, &messages, options, attachment_input).await?`
6. **流包装（边生成边持久化）**：`async_stream::stream!` 循环：
   - 首先按需 yield `ThreadCreated` / `ThreadUserMessageCreated` / `ThreadAssistantMessageCreated`
   - 对 answer 流每个 item：
     - `ThreadAssistantMessageContentDelta(x)` → `db.append_thread_message_content(assistant_message_id, &x.delta)`（**实时落库**）
     - `ThreadAssistantMessageAttachmentsCodeFileList` → `db.update_thread_message_code_file_list_attachment`
     - `ThreadAssistantMessageAttachmentsCode` → `db.update_thread_message_code_attachments`
     - `ThreadAssistantMessageAttachmentsDoc` → `db.update_thread_message_doc_attachments`
     - `ThreadRelevantQuestions` → `db.update_thread_relevant_questions`
   - 每条 item 都原样 yield 给客户端

> **关键设计**：持久化与 SSE 下发**同步进行**，不是等生成完再写库。这保证了断流后也能恢复已生成内容。

#### 2.2.4 AnswerService：RAG 核心编排

**文件**：`ee/tabby-webserver/src/service/answer.rs` · `struct AnswerService` `+0` AnswerService::answer()

```rust
pub async fn answer(
    &self,
    user: &UserSecured,
    messages: &[thread::Message],
    options: &ThreadRunOptionsInput,
    attachment_input: Option<&MessageAttachmentInput>,
) -> Result<BoxStream<'static, ThreadRunItem>>
```

返回 `BoxStream<ThreadRunItem>`。完整 9 步：

#### 步骤 ① split_last 取用户消息

```rust
let Some((last_message, history)) = messages.split_last() else {
    bail!("No message provided");
};
```

`last_message` 是最新 user 消息，`history` 是之前的轮次。

#### 步骤 ② 读上下文访问策略

```rust
let context_info = self.context.read(Some(&user.policy)).await?;
let helper = context_info.helper();
```

`ContextInfoHelper` 提供：
- `can_access_source_id(&str)` —— 用户能否访问某仓库/文档源
- `rewrite_tag(&str)` —— 把 `[[source:xxx]]` 标签改写成可读名称
- `allowed_code_repository()` —— 供 `closest_match` 做 git URL 模糊匹配

#### 步骤 ③ 代码库检索（条件触发）

```rust
if let Some(code_query) = options.code_query.as_ref() {
    // 1. 解析 source_id
    if let Some(source_id) = get_source_id(...) {
        // 2. 找到 Repository
        let repo = self.retrieval.repository...find source_id == source_id;
        
        // 3. 问 LLM 要不要检索代码库上下文
        let need_context = pipeline_decide_need_codebase_context(
            self.chat.clone(), 
            &query
        ).await?;
        
        yield ThreadRunItem::ThreadAssistantMessageReadingCode(need_context);
        
        // 4. 按需检索
        if need_context.file_list {
            let (files, truncated) = self.retrieval
                .collect_file_list(&user.policy, &repo, None, Some(300))
                .await?;
            yield ThreadRunItem::ThreadAssistantMessageAttachmentsCodeFileList(...);
        }
        
        if need_context.snippet {
            let hits = self.retrieval
                .collect_relevant_code(&repo, &helper, code_query, ...)
                .await;
            yield ThreadRunItem::ThreadAssistantMessageAttachmentsCode(...);
        }
    }
}
```

**`pipeline_decide_need_codebase_context`**（`ee/tabby-webserver/src/service/answer/prompt_tools.rs` · `pipeline_decide_need_codebase_context` `+0`）：

调用一次 LLM 分类，prompt 是：

```
You are a helpful assistant that helps the user to decide the types of context needed to answer the question. Currently, the following two kinds of context are supported:
SNIPPET: Snippets searched from codebase given the question.
FILE_LIST: File list of the codebase.

Your answer shall only contains raw string of context type, separated by comma.

Here's a few examples:
"How to implement an embedding api?" -> SNIPPET
"Which file contains http api definitions" -> SNIPPET,FILE_LIST
...
```

返回 `ThreadAssistantMessageReadingCode { snippet: bool, file_list: bool }`。

**`collect_relevant_code`**（`ee/tabby-webserver/src/service/retrieval.rs` · `impl RetrievalService` · `collect_relevant_code` `+0`）：

```rust
let query = CodeSearchQuery::new(
    input.filepath.clone(),
    input.language.clone(),
    helper.rewrite_tag(&input.content),  // [[source:xxx]] → 可读名
    repository.source_id.clone(),
);

// params 来自 config.answer.code_search_params，默认：
// num_to_return: 10, num_to_score: 100, min_embedding_score: 0.5
code.search_in_language(query, params).await?
  .map(|docs| merge_code_snippets(repository, docs.hits).await)
  .unwrap_or_default()  // NotReady → 静默降级
```

索引引擎：Tantivy（本地 SQLite + tantivy segment）+ 嵌入向量（仅 `TABBY_EMBEDDING_ENABLED=yes` 时启用）。

#### 步骤 ④ 文档检索（条件触发）

```rust
if let Some(doc_query) = options.doc_query.as_ref() {
    yield ThreadRunItem::ThreadAssistantMessageReadingDoc;
    
    let hits = self.retrieval.collect_relevant_docs(&helper, doc_query).await;
    yield ThreadRunItem::ThreadAssistantMessageAttachmentsDoc(...);
}
```

**`collect_relevant_docs`**（`ee/tabby-webserver/src/service/retrieval.rs` · `impl RetrievalService` · `collect_relevant_docs` `+0`）：

1. 过滤 `doc_query.source_ids`，只保留 `helper.can_access_source_id(x)` 为 true 的
2. `rewrite_tag` 改写内容里的 `[[source:xxx]]` 标签
3. 调 `doc.search(&source_ids, &content, 5)` —— Tantivy 文档索引
4. 若有 `SERPER_API_KEY`，用 Serper 补充 web 搜索结果
5. 给 `Page.link` 前置 `settings.external_url`，供 IDE 插件打开

支持四类附件文档：
- `AttachmentPageDoc` —— 站内 Page
- `AttachmentIssueDoc` —— Git 仓库 Issue
- `AttachmentPullDoc` —— Pull Request
- `AttachmentCommitDoc` —— Git Commit
- `AttachmentWebDoc` —— 外部 Web 文档
- `AttachmentIngestedDoc` —— 手动上传的文档

#### 步骤 ⑤ 相关问题生成（可选）

```rust
if options.generate_relevant_questions {
    let rewritten = helper.rewrite_tag(&query);
    let context = format_context(attachments);
    let questions = pipeline_related_questions(
        self.chat.clone(), 
        &context, 
        &rewritten
    ).await?;
    yield ThreadRunItem::ThreadRelevantQuestions(questions);
}
```

Prompt 模板（`ee/tabby-webserver/src/service/answer/prompt_tools.rs` · `pipeline_related_questions` `+0`）：

```
You are a helpful assistant that helps the user to ask related questions...
Please make sure that specifics, like events, names, locations, are included 
in follow up questions so they can be asked standalone.
...
suggest three such further questions. Do NOT repeat the original question.
Each related question should be no longer than 20 words.
```

#### 步骤 ⑥ 拼 ChatCompletionRequest

**文件**：`ee/tabby-webserver/src/service/utils/mod.rs` · `convert_messages_to_chat_completion_request` `+0`

```rust
let prompt_messages = convert_messages_to_chat_completion_request(
    Some(&self.config.system_prompt),  // 默认 system prompt
    &helper,
    &messages,
)?;

let user_message = convert_user_message_to_chat_completion_request(
    &helper,
    &last_message.content,
    &last_message.attachment,
    attachment_input,
)?;

prompt_messages.push(user_message);

let request = CreateChatCompletionRequestArgs::default()
    .messages(prompt_messages)
    .model(options.model_name.as_deref().unwrap_or(""))  // 来自 ThreadRunOptionsInput
    .presence_penalty(self.config.presence_penalty)  // 默认 0.5
    .build()
    .expect("Failed to build chat completion request");
```

**`convert_messages_to_chat_completion_request`**（`ee/tabby-webserver/src/service/utils/mod.rs` · `convert_messages_to_chat_completion_request` `+0`）逻辑：

- 可选 system 消息在最前
- 历史消息必须 user/assistant **严格交替**（`if i % 2 != 0` 时 bail）
- 每对 (user, assistant) 中，assistant 的 attachment 会被**回填到 user 消息的 prompt** 里（这是关键——检索结果挂在 assistant 消息上，但下次对话时要作为上下文喂给模型）

**`build_user_prompt`**（`ee/tabby-webserver/src/service/utils/mod.rs` · `build_user_prompt` `+0`）—— 最核心的 prompt 构造：

无附件时直接返回用户原文。有附件时构造如下结构：

````
You are given a user question, and please write clean, concise and accurate 
answer to the question. You will be given a set of related contexts to the 
question, each starting with a reference number like [[citation:x]], where x 
is a number. Please use the context and cite the context at the end of each 
sentence if applicable.

Here is the list of files in the workspace available for reference:
crates/tabby-index-cli/src/main.rs
crates/hash-ids/src/lib.rs
...

Here are the set of contexts:

[[citation:1]]
```rust title="crates/tabby-inference/src/chat.rs"
pub async fn chat(...) { ... }
```

[[citation:2]]
```python title="examples/demo.py"（示例占位，仓库内无此文件）
import tabby
...
```

...

User question:
{用户原始问题}
````

附件顺序：
1. **assistant_attachment.doc** —— 文档检索结果（```content```）
2. **user_attachment_input.code** —— 用户手动贴的代码片段（```filepath\ncontent```）
3. **assistant_attachment.code** —— 代码检索结果（```language title="filepath"\ncontent```）

每个 snippet 前加 `[[citation:N]]`，方便模型在答案里引用。

#### 步骤 ⑦ 流式推理

实际代码（`ee/tabby-webserver/src/service/answer.rs` · `impl AnswerService` · `answer` `+0`，已核对）：

```rust
let s = match self.chat.chat_stream(request.clone()).await {
    Ok(s) => s,
    Err(err) => {
        warn!("Failed to create chat completion stream: {:?}", err);
        return;
    }
};

for await chunk in s {
    let chunk = match chunk {
        Ok(chunk) => chunk,
        Err(err) => {
            if let OpenAIError::StreamError(content) = &err {
                if content == "Stream ended" { break; }
            }
            error!("Failed to get chat completion chunk: {:?}", err);
            yield Err(anyhow!("Failed to get chat completion chunk: {:?}", err).into());
            return;
        }
    };

    let content = chunk.choices.first().and_then(|x| x.delta.content.as_deref());
    if let Some(content) = content {
        yield Ok(ThreadRunItem::ThreadAssistantMessageContentDelta(
            ThreadAssistantMessageContentDelta { delta: content.to_owned() }
        ));
    }
}

// debug_data 挂在 Completed 消息上，不是独立 yield
let debug_data = if options.debug_options
    .map(|x| x.return_chat_completion_request).unwrap_or_default() {
    Some(ThreadAssistantMessageCompletedDebugData {
        chat_completion_messages: request.messages.into_iter().map(|x| x.into()).collect(),
    })
} else {
    None
};

yield Ok(ThreadRunItem::ThreadAssistantMessageCompleted(
    thread::ThreadAssistantMessageCompleted { debug_data },
));

logger.log(Some(user.id.to_string()), Event::ChatCompletion {});
```

要点：
- `chat_stream()` 返回 `Result<ChatCompletionResponseStream, OpenAIError>`（不是直接返回流），所以有 `match ... { Ok(s) => s }` 解包。
- 模型名来自 `options.model_name.as_deref().unwrap_or("")`，不是 `self.config`。
- `OpenAIError::StreamError("Stream ended")` 是**正常结束信号**，`break` 退出循环，不当作错误。
- `logger.log(...)` 在流被 yield 出去**之后**（`Ok(Box::pin(s))` 前）调用，即流建立即审计，不等生成完。

#### 2.2.5 服务装配全景

**文件**：`ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `attach` `+0` Webserver::attach()

启动时按序构造：

```
1. 读取 SERPER_API_KEY（可选，用于 web 搜索）
2. 初始化基础服务：job / integration / repository / web_documents / 
   ingestion / context / mail / license / setting / auth / embedding
3. RetrievalService {
       code: Option<Arc<dyn CodeSearch>>,     // Tantivy 代码索引
       doc: Option<Arc<dyn DocSearch>>,        // Tantivy 文档索引
       serper: Option<Box<dyn DocSearch>>,     // Serper web 搜索
       repository: Arc<dyn RepositoryService>,
       settings: Arc<dyn SettingService>,
   }
4. AnswerService {
       logger,
       config: answer_config,    // code_search_params + presence_penalty + system_prompt
       auth,
       chat,                     // Arc<dyn ChatCompletionStream>
       retrieval,
       context,
   }
5. create_service_locator(...) → ServerContext
6. ThreadService { db, auth, answer, context }
7. PageService（chat + answer 都就绪时才建）
8. background_job::start() —— 启动定时任务（索引刷新等）
```

---

---

## 3. 验证、缺口与后续修改

### 3.1 两条链路对比

| 维度 | 开源版 `/v1/chat/completions` | 企业版 `/graphql` Answer Engine |
|------|------------------------------|--------------------------------|
| 状态管理 | 无状态 | 有状态（Thread 持久化） |
| 鉴权 | 可选（MaybeUser） | 强制（JWT + UserRateLimiter） |
| 检索增强 | 无 | Tantivy code + doc + Serper |
| Prompt 构造 | 原样透传 | build_user_prompt 注入 citation |
| 持久化 | 无 | 边生成边写 DB |
| 审计 | EventLogger | EventLogger + DB 完整记录 |
| 权限控制 | 无 | ContextInfoHelper per-source 过滤 |
| 流式协议 | SSE | GraphQL Subscription (WebSocket) |
| 多模态 | 不支持 | 支持 attachment (code + doc) |
| 典型客户端 | IDE 插件 Tab/Chat | Web UI / 企业版 IDE Thread |

---

### 3.2 关键文件清单

| 文件 | 作用 |
|------|------|
| `crates/tabby/src/routes/chat.rs` · `struct ChatState` `+0` | 开源版 chat handler |
| `crates/tabby-inference/src/chat.rs` · `trait ChatCompletionStream` `+0` | `ChatCompletionStream` trait + OpenAI/Mistral 适配 |
| `crates/tabby/src/serve.rs` · `main` `+0` | 服务启动与 ChatState 构造 |
| `ee/tabby-schema/src/schema/mod.rs` · `impl Subscription` · `create_thread_and_run` `+0` | GraphQL mutation 入口 |
| `ee/tabby-webserver/src/service/thread.rs` · `impl ThreadService` · `create_run` `+0` | Thread 编排 + 边生成边持久化 |
| `ee/tabby-webserver/src/service/answer.rs` · `struct AnswerService` `+0` | Answer Engine RAG 编排核心 |
| `ee/tabby-webserver/src/service/answer/prompt_tools.rs` · `pipeline_related_questions` `+0` | decide_need_codebase_context + related_questions pipeline |
| `ee/tabby-webserver/src/service/retrieval.rs` · `impl RetrievalService` · `new` `+0` | 代码/文档检索服务 |
| `ee/tabby-webserver/src/service/utils/mod.rs` · `convert_messages_to_chat_completion_request` `+0` | convert_messages + build_user_prompt |
| `ee/tabby-webserver/src/webserver.rs` · `impl Webserver` · `attach` `+0` | 服务装配 |
| `ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `new` `+0` | ServerContext + 鉴权中间件 |

---

### 3.3 边界与陷阱

1. **开源版无 RAG**：IDE 插件走 `/v1/chat/completions` 时拿不到代码库上下文，要 RAG 必须走企业版 `/graphql`。
2. **`answer` 服务可选**：ThreadService 构造时 `answer: Option<Arc<AnswerService>>`，若 chat 模型未配置，`answer` 为 None，所有 `create_run` 都会 bail。
3. **历史消息必须严格交替**：`convert_messages_to_chat_completion_request` 强校验 `i % 2 == 0`，否则 `bail!("User message must be followed by assistant message")`。
4. **检索静默降级**：`CodeSearchError::NotReady` / `DocSearchError::NotReady` 时只打 debug，返回空 vec，不报错——这可能导致"看起来能检索但结果永远是空"的静默故障。
5. **assistant attachment 回填到下一轮 user prompt**：这是设计上最反直觉的地方——检索结果挂在 assistant 消息上，但下一轮对话时会作为上下文喂给模型，实现"多轮对话 + 检索记忆"。
6. **presence_penalty 默认 0.5**：企业版 Answer Engine 默认用 0.5 的 presence_penalty 减少重复，可通过 `answer.presence_penalty` 配置。

---

### 3.4 代码回核记录

| 结论 | 核验方式 | 结果 |
|---|---|---|
| 开源版无落库、无 RAG | 读 `crates/tabby/src/routes/chat.rs` · `impl ChatState` · `chat_completions` `+0` | ✅ 函数体只有 logger.log + chat_stream + SSE 包装 |
| `chat_stream` 需解包 | 读 `crates/tabby-inference/src/chat.rs` · `trait ChatCompletionStream` `+0` | ✅ 返回 `Result<ChatCompletionResponseStream, OpenAIError>` |
| `"Stream ended"` 是正常结束 | 读 `ee/tabby-webserver/src/service/answer.rs` · `impl AnswerService` · `answer` `+0` | ✅ `if content == "Stream ended" { break; }` |
| 模型名来自 `options.model_name` 而非 `self.config` | 同上 | ✅ `options.model_name.as_deref().unwrap_or("")` |
| 检索 `NotReady` 静默降级 | 读 `ee/tabby-webserver/src/service/retrieval.rs` · `impl RetrievalService` · `collect_relevant_code` `+0` | ✅ `.unwrap_or_default()` 吞掉错误 |
| 历史消息强校验交替 | 读 `ee/tabby-webserver/src/service/utils/mod.rs` · `convert_messages_to_chat_completion_request` `+0` | ✅ `i % 2 != 0` 时 bail |
| `answer` 为 Option | 读 `ee/tabby-webserver/src/service/thread.rs` · `impl ThreadService` · `create_run` `+0` | ✅ `let Some(answer) = self.answer.clone() else { bail!(...) }` |
| 事件名 `ChatCompletion` 审计 | 读 `ee/tabby-webserver/src/service/answer.rs` · `impl AnswerService` · `answer` `+0` | ✅ `logger.log(Some(user.id.to_string()), Event::ChatCompletion {})` |

### 3.5 已知缺口与后续修改

- [ ] **无流式中断恢复**：客户端断开后已生成的内容仍写库，但没有断点续传接口，前端只能重发整轮。
- [ ] **`answer` 为 None 时报错信息不友好**：`"Answer service is not available"` 不说明是「没配 chat 模型」，排障要反查配置。
- [ ] **检索静默降级缺可观测性**：`NotReady` 只打 debug，生产默认级别下完全看不见。建议至少 warn 一次并打指标。
- [ ] **开源版与 EE 版错误码不对齐**：开源版 405/422/500 是三档 HTTP 码，EE 版走 GraphQL 错误语义，排障手册得两套。

---

**本文档基于当前工作区代码（`adrian@0f096c276`）生成，所有引用为「文件 · 符号 `+N`」记法。**
