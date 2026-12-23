# 专题：EE 管理面 GraphQL（/graphql）

> **主题**：`/graphql` 端点的完整 schema 与 resolver——三个根类型（`Query`/`Mutation`/`Subscription`）下的字段全景、各业务域（users/repositories/settings/thread/analytics 等）对应的 resolver 服务、schema 的定义与装配、鉴权门禁如何挂在 resolver 上。
> **代码基准**：adrian@d48ed8f35（2026-12-23 复核）。工作区干净；`crates/`、`ee/` 相对文档旧基准 0f096c276 零 diff。所有行号相对锚点均为该提交实测；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> **配套**：本文是 [API 服务](topic-api-server.md) §1.5/§2.7 的逐域展开。端点/路由/中间件门禁的全局视图见该篇；本文只聚焦 `/graphql` 与 `/subscriptions` 的 schema 与 resolver。

---

## 0. 结论速览

| # | 结论 | 说明 |
|---|---|---|
| 1 | `/graphql` 是 **POST-only**（GET 是 playground）；`/subscriptions` 是 **GET + WebSocket**（graphql-ws / graphql-transport-ws） | 两个端点共用同一份 schema 与 `Context`，但鉴权入口不同：HTTP 走 header/query，WS 走连接初始化 payload 的 `authorization` 字段 |
| 2 | schema 由 `create_schema()` 一次性装配，三根类型是三个 `#[graphql_object]` struct | `Query`/`Mutation`/`Subscription` 各自是 `pub struct`；resolver 方法通过 `ctx.locator.<域>()` 委托给 `*ServiceImpl` |
| 3 | 鉴权门禁**不是中间件**，是每个 resolver 手写的 `check_user*` 调用 | `check_user`/`check_admin`/`check_user_allow_auth_token` 在 `schema/mod.rs` 内定义，是唯一门禁形态 |
| 4 | 所有 resolver 返回 `Result<_, CoreError>`；`CoreError` 通过 `IntoFieldError` 映射成 GraphQL 字段错误 | 失败口径统一：`Unauthorized→UNAUTHORIZED`、`Forbidden→FORBIDDEN`、`NotFound→NOT_FOUND`、`InvalidInput→validation-errors` |
| 5 | 订阅（`Subscription` 根）只有 5 个字段，全部是「创建并运行」类操作 | `create_thread_and_run`/`create_thread_run`/`create_page_run`/`create_thread_to_page_run`/`create_page_section_run` |
| 6 | playground/graphiql **生产不可关** | `routes::create` 无条件挂 `GET /graphql`（playground）与 `/graphiql`（ui 端点），无任何配置开关 |

**适用范围**：EE 部署的 `/graphql` 与 `/subscriptions` 两个端点（tabby-webserver，axum/juniper 栈）。**不涉及**：REST 端点（`/v1`、`/v1beta`，见 topic-api-server.md）、`/hub` SSE、`/repositories` 文件浏览。

---

## 1. 生产视角：客户端怎么用

### 1.1 端点与 HTTP 方法

| 端点 | 方法 | 用途 | 鉴权来源 |
|---|---|---|---|
| `/graphql` | POST | 执行 query/mutation | `Authorization: Bearer <jwt>`，或 `?access_token=`，或 `Authorization: Bearer <auth_token>` |
| `/graphql` | GET | GraphQL playground（GraphiQL 页面） | 无（仅页面） |
| `/subscriptions` | GET | WebSocket 订阅（graphql-ws / graphql-transport-ws） | 连接初始化 payload 的 `authorization` 字段 |
| `/graphiql` | GET | GraphiQL UI | 无（仅页面） |

路由注册见下表（锚点表，`routes::create` 内）：

| 路由 | 锚点 |
|---|---|
| `/graphql` POST | `ee/tabby-webserver/src/routes/mod.rs` · `create` `+54` |
| `/subscriptions` GET | `ee/tabby-webserver/src/routes/mod.rs` · `create` `+59` |
| `/graphql` GET playground | `ee/tabby-webserver/src/routes/mod.rs` · `create` `+63` |
| `/graphiql` | `ee/tabby-webserver/src/routes/mod.rs` · `create` `+79` |

> 关键点：HTTP 的鉴权 token 通过 **`AuthBearer` extractor** 进入 `RequestContext`。`AuthBearer::from_request_parts` 先看 query 的 `access_token` 参数（兼容 GraphiQL 无法设 header 的场景），再看 `authorization` header，要求 `Bearer ` 前缀。见 `ee/tabby-webserver/src/axum/extract.rs` · `AuthBearer` `+0` 与 `extract_bearer_token` `+0`。

### 1.2 一个完整真实例子：`query { repositories { name } }`

在 GraphQL playground（`GET /graphql`）里发起下面这个查询（GraphiQL 允许在 header 里填 `Authorization: Bearer <jwt>`，或把 token 拼到 URL `?access_token=`）：

```graphql
query {
  repositories {
    name
  }
}
```

它走的路程（对应图中链路 ①→④）：

1. **HTTP 层**：`POST /graphql`，axum 依次抽取 `State`、`Extension(schema)`、`AuthBearer`、`JuniperRequest`。`AuthBearer` 从 header/query 取出 bearer token。
2. **Context 构建**：`S::Context::build(state, bearer)`。若带 token：先 `validate_jwt`（仅认 JWT）；失败则 `verify_auth_token`（认 auth token）并 `generate_jwt_payload(id, true)` 标记 `is_generated_from_auth_token=true`。若无 token，`claims=None`。
3. **执行**：`req.execute(schema.root_node(), &ctx)`，Juniper 匹配 `Query` 的 `repositories` 字段（Rust 方法名 `repository_list`）。
4. **resolver 门禁**：`repository_list` 解析器先 `check_user_allow_auth_token(ctx).await?`——有 claims 且非 auth_token 生成时通过；auth token 调用被拒（`Forbidden("Invoking this API with an auth token is not allowed")`）。
5. **服务委托**：通过后 `ctx.locator.repository().repository_list(Some(&user.policy))`，把 `user.policy`（`AccessPolicy`）传给 `RepositoryServiceImpl.repository_list`。
6. **返回**：`Vec<Repository>` 序列化成 `{ name }`；`Repository` 的 `name` 字段直接读 struct 字段。

```mermaid
flowchart TD
    A["POST /graphql<br/>Authorization: Bearer &lt;jwt&gt;"] --> B["AuthBearer extractor<br/>(query access_token 或 header)"]
    B --> C["FromAuth::build<br/>validate_jwt / verify_auth_token"]
    C --> D["Context { claims, locator }"]
    D --> E["Juniper execute<br/>匹配 Query.repository_list"]
    E --> F["check_user_allow_auth_token"]
    F -->|通过| G["locator.repository().repository_list<br/>(&user.policy)"]
    F -->|失败| H["CoreError::Forbidden<br/>code=FORBIDDEN"]
    G --> I["Vec&lt;Repository&gt; → { name }"]
```

**白话讲解**：

① 客户端把 JWT（或 auth token）放进 `Authorization: Bearer`。若在 GraphiQL 里无法设 header，就用 `?access_token=` query 参数兜底。
② `AuthBearer` 把 token 原样取出，不做任何校验——校验完全在 `Context::build` 里。
③ `Context::build` 做**两段**校验：先当 JWT 解；解不动就试 auth token（仅 EE 有），成功后把 `is_generated_from_auth_token` 置真。这一步决定了后面哪些 resolver 能用 auth token、哪些不能。
④ Juniper 把 GraphQL 字段 `repositories` 映射到 Rust 方法 `repository_list`。
⑤ **门禁在 resolver 内部**，不在中间件。`repository_list` 要求登录且**不允许 auth token**（它暴露全量仓库）。若用 auth token 调它，会得到 FORBIDDEN。
⑥ 通过后把 `user.policy` 一起传下去，`RepositoryServiceImpl` 按 policy 过滤（`repository_list` 的 `policy` 参数为 `None` 时不过滤，但这里恒传 `Some`）。
⑦ 结果就是 `{ name }` 列表；`name` 是 `Repository` 结构体字段，resolver 由 `#[graphql_object]` 宏自动生成。

**单一锚点表**（这条调用链的代码位置）：

| 环节 | 锚点 |
|---|---|
| HTTP handler 组装与执行 | `ee/tabby-webserver/src/axum/mod.rs` · `graphql` `+0` |
| AuthBearer token 提取 | `ee/tabby-webserver/src/axum/extract.rs` · `AuthBearer` `+0` |
| Context::build 两段鉴权 | `ee/tabby-webserver/src/routes/mod.rs` · `FromAuth` · `build` `+0` |
| Query 根对象 | `ee/tabby-schema/src/schema/mod.rs` · `Query` `+0` |
| `repositories` 字段 resolver | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `repository_list` `+0` |
| 门禁守卫 | `ee/tabby-schema/src/schema/mod.rs` · `check_user_allow_auth_token` `+0` |
| 服务委托 | `ee/tabby-webserver/src/service/repository/mod.rs` · `RepositoryServiceImpl` · `repository_list` `+0` |
| Repository 结构体 | `ee/tabby-schema/src/schema/repository/mod.rs` · `Repository` `+0` |
| Repository.name 字段 | `ee/tabby-schema/src/schema/repository/mod.rs` · `Repository` `+5` |

### 1.3 鉴权 token 怎么进 `RequestContext`

`Context` 只有两个字段：

| 字段 | 锚点 | 含义 |
|---|---|---|
| `claims` | `ee/tabby-schema/src/schema/mod.rs` · `Context` `+1` | `Option<JWTPayload>`：有值=已登录；`None`=匿名 |
| `locator` | `ee/tabby-schema/src/schema/mod.rs` · `Context` `+2` | `Arc<dyn ServiceLocator>`：全局服务定位器 |

- `claims`：**有值** = 已登录（JWT 或 auth token 换来的 payload）；`None` = 匿名。
- `locator`：resolver 靠它拿各域 `*Service`（`ServiceLocator` trait，`ee/tabby-schema/src/schema/mod.rs` · `ServiceLocator` `+0`）。

`Context::build` 的调用点有两处，鉴权逻辑一致但**输入位置不同**：

| 端点 | token 来源 | 锚点 |
|---|---|---|
| `POST /graphql` | `AuthBearer` extractor 提取的 header/query token | `ee/tabby-webserver/src/routes/mod.rs` · `FromAuth` · `build` `+0` |
| `WS /subscriptions` | 连接初始化 payload 的 `authorization` 字段（`params.get("authorization")`） | `ee/tabby-webserver/src/axum/mod.rs` · `subscriptions` `+0` |

> 注意：WS 的 init payload 里 `authorization` 是**不带 `Bearer ` 前缀的裸 token**（`extract_bearer_token` 直接作用在它上面），而 HTTP 是带前缀的 header。两处 token 语义不同，别混用。

---

## 2. 开发视角：schema 与 resolver

### 2.1 schema 的定义与装配

schema 全部在 `ee/tabby-schema/src/schema/mod.rs` 定义并导出，装配在 `create_schema()`：

| 组件 | 锚点 | 说明 |
|---|---|---|
| `ServiceLocator` trait | `ee/tabby-schema/src/schema/mod.rs` · `ServiceLocator` `+0` | 各域服务访问器（`auth()`/`repository()`/`setting()`/`thread()`…） |
| `Context` | `ee/tabby-schema/src/schema/mod.rs` · `Context` `+0` | `{ claims, locator }`，resolver 上下文 |
| `CoreError` | `ee/tabby-schema/src/schema/mod.rs` · `CoreError` `+0` | 统一错误类型（`IntoFieldError` 见 §2.7） |
| `Query` | `ee/tabby-schema/src/schema/mod.rs` · `Query` `+0` | `#[graphql_object(context = Context)]`，40 个字段 |
| `Mutation` | `ee/tabby-schema/src/schema/mod.rs` · `Mutation` `+0` | `#[graphql_object(context = Context)]`，57 个字段 |
| `Subscription` | `ee/tabby-schema/src/schema/mod.rs` · `Subscription` `+0` | `#[graphql_object(context = Context)]`，5 个字段 |
| `create_schema()` | `ee/tabby-schema/src/schema/mod.rs` · `create_schema` `+0` | `Schema::build(Query, Mutation, Subscription).finish()` |

各域类型与 `*Service` trait 拆分在 `schema/{auth,user_group,access_policy,repository,thread,web_documents,setting,page,analytic,notification,job,email,integration,license,retrieval,user_event,worker,ingestion,interface,constants}.rs`。

```mermaid
flowchart LR
    A["create_schema()"] --> B["Schema::build"]
    B --> C["Query"]
    B --> D["Mutation"]
    B --> E["Subscription"]
    C --> F["ctx.locator.&lt;域&gt;().&lt;方法&gt;"]
    D --> F
    E --> G["返回 Stream&lt;Item&gt;"]
```

### 2.2 根 Query：字段全景（40 个）

> 只列关键 resolver 的门禁与返回类型；「→」后是返回类型（`Result<_, CoreError>` 省略）。字段锚点用 `path · Query · 字段 +0`（+0 指该字段方法声明行）。

| 域 | 字段 | 返回类型 | 门禁 | 锚点 |
|---|---|---|---|---|
| auth | `registration_token` | `String` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `registration_token` `+0` |
| auth | `me` | `UserSecured` | `check_user_allow_auth_token` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `me` `+0` |
| users | `users` | `Connection<UserValue>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `users` `+0` |
| users | `invitations` | `Vec<Invitation>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `invitations` `+0` |
| jobs | `job_runs` | `Connection<JobRun>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `job_runs` `+0` |
| jobs | `job_run_stats` | `JobRunStats` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `job_run_stats` `+0` |
| jobs | `jobs` | `Vec<String>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `jobs` `+0` |
| settings | `email_setting` | `EmailSetting` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `email_setting` `+0` |
| settings | `network_setting` | `NetworkSetting` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `network_setting` `+0` |
| settings | `security_setting` | `SecuritySetting` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `security_setting` `+0` |
| settings | `branding_setting` | `BrandingSetting` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `branding_setting` `+0` |
| repositories | `git_repositories` | `Vec<GitRepository>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `git_repositories` `+0` |
| repositories | `repository_search` | `Vec<FileEntrySearchResult>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `repository_search` `+0` |
| repositories | `repository_grep` | `RepositoryGrepOutput` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `repository_grep` `+0` |
| repositories | `repositories`（Rust `repository_list`） | `Vec<Repository>` | `check_user_allow_auth_token` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `repository_list` `+0` |
| repositories | `read_repository_related_questions` | `Vec<String>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `read_repository_related_questions` `+0` |
| auth | `auth_providers` | `Vec<AuthProvider>` | 无（匿名可用） | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `auth_providers` `+0` |
| settings | `oauth_credential` | `OAuthCredential` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `oauth_credential` `+0` |
| settings | `ldap_credential` | `LdapCredential` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `ldap_credential` `+0` |
| system | `server_info` | `ServerInfo` | 无（匿名可用） | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `server_info` `+0` |
| analytics | `daily_stats_in_past_year` | `Vec<DailyStats>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `daily_stats_in_past_year` `+0` |
| analytics | `daily_stats` | `Vec<DailyStats>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `daily_stats` `+0` |
| user_event | `user_events` | `Vec<UserEvent>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `user_events` `+0` |
| notification | `notifications` | `Vec<Notification>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `notifications` `+0` |
| system | `disk_usage_stats` | `DiskUsageStats` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `disk_usage_stats` `+0` |
| context | `context_info` | `ContextInfo` | `check_user_allow_auth_token` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `context_info` `+0` |
| integration | `integrations` | `Vec<Integration>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `integrations` `+0` |
| integration | `integrated_repositories` | `Vec<ContextSourceIdValue>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `integrated_repositories` `+0` |
| ingestion | `ingestion_status` | `IngestionStatus` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `ingestion_status` `+0` |
| thread | `threads` | `Connection<Thread>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `threads` `+0` |
| thread | `my_threads` | `Connection<Thread>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `my_threads` `+0` |
| thread | `thread_messages` | `Connection<ThreadMessage>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `thread_messages` `+0` |
| page | `pages` | `Connection<Page>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `pages` `+0` |
| page | `page_sections` | `Connection<PageSection>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `page_sections` `+0` |
| web_documents | `custom_web_documents` | `Vec<CustomWebDocument>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `custom_web_documents` `+0` |
| web_documents | `preset_web_documents` | `Vec<PresetWebDocument>` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `preset_web_documents` `+0` |
| user_group | `user_groups` | `Vec<UserGroup>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `user_groups` `+0` |
| access_policy | `source_id_access_policies` | `Vec<AccessPolicy>` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `source_id_access_policies` `+0` |
| model | `test_model_connection` | `TestModelConnectionOutput` | `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `Query` · `test_model_connection` `+0` |
| license | `license` | `License` | `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `Query.license` `+0` |

> 门禁规律：**admin** 字段（settings/ingestion/integration/user_group/access_policy/analytics 管理端）一律 `check_admin`；**普通登录**字段（users/thread/page/notification/web_documents 读）用 `check_user`；**跨来源读**（repository_list/context_info/me）用 `check_user_allow_auth_token`。`auth_providers`/`server_info` 两个是唯一**匿名可用**的。

### 2.3 根 Mutation：字段全景（57 个，按域归类）

> 字段锚点全部为 `ee/tabby-schema/src/schema/mod.rs` · `Mutation` · `字段` `+0`（+0 指该字段方法声明行），为省版面下表只列字段名与门禁。

| 域 | 字段（锚点形式 `Mutation.字段 +0`，均在 `ee/tabby-schema/src/schema/mod.rs`） | 门禁 |
|---|---|---|
| auth | `reset_registration_token` · `request_invitation_email` · `generate_reset_password_url` · `request_password_reset_email` · `password_reset` · `password_change` · `reset_user_auth_token` · `logout_all_sessions` · `update_user_active` · `update_user_role` · `upload_user_avatar_base64` · `update_user_name` · `register` · `token_auth` · `token_auth_ldap` · `verify_token` · `refresh_token` · `create_invitation` · `delete_invitation` | 见下（admin/匿名/登录分组） |
| notification | `mark_notifications_read` | `check_user` |
| repositories | `create_git_repository` · `delete_git_repository` · `update_git_repository` | `check_admin` |
| settings | `update_oauth_credential` · `delete_oauth_credential` · `test_ldap_connection` · `update_ldap_credential` · `delete_ldap_credential` · `update_email_setting` · `update_security_setting` · `update_network_setting` · `update_branding_setting` · `delete_email_setting` | `check_admin` |
| license | `upload_license` · `reset_license` | `check_admin` |
| integration | `create_integration` · `update_integration` · `delete_integration` · `update_integrated_repository_active` · `update_integrated_repository_refs` | `check_admin` |
| jobs | `trigger_job_run` | `check_admin` |
| thread | `delete_thread_message_pair` · `delete_thread` · `set_thread_persisted` · `update_thread_message` | `check_user` |
| page | `update_page_title` · `update_page_content` · `update_page_section_title` · `update_page_section_content` · `delete_page` · `delete_page_section` · `move_page_section` | `check_user` |
| web_documents | `create_custom_document` · `delete_custom_document` · `set_preset_document_active` | `check_admin` |
| user_group | `create_user_group` · `delete_user_group` · `upsert_user_group_membership` · `delete_user_group_membership` | `check_admin` |
| access_policy | `grant_source_id_read_access` · `revoke_source_id_read_access` | `check_admin` |

**Mutation 的 auth 域细分门禁**（同一 `mod.rs` 文件，锚点均 `Mutation.字段 +0`）：

| 分组 | 字段 | 门禁 |
|---|---|---|
| 匿名可用 | `request_password_reset_email` · `password_reset` · `register` · `token_auth` · `token_auth_ldap` · `verify_token` · `refresh_token` | 无 |
| 登录用户 | `password_change` · `logout_all_sessions` · `upload_user_avatar_base64` · `update_user_name` | `check_user` |
| 管理员 | `reset_registration_token` · `request_invitation_email` · `generate_reset_password_url` · `reset_user_auth_token` · `update_user_active` · `update_user_role` · `create_invitation` · `delete_invitation` | `check_admin` |

### 2.4 根 Subscription：订阅怎么走（5 个字段）

`Subscription` 全部是「创建实体并订阅其事件流」的复合操作，客户端**不能只发一个 query**——它们通过 `/subscriptions` 的 WebSocket 连接建立，字段返回一个事件流（`Stream<Item = Result<T>>`）。

| 字段 | 返回流 | 说明 |
|---|---|---|
| `ee/tabby-schema/src/schema/mod.rs` · `Subscription.create_thread_and_run` `+0` | `ThreadRunStream`（`Thread`+`Stream<ThreadMessage>`） | 创建 thread 并立即跑一轮 |
| `ee/tabby-schema/src/schema/mod.rs` · `Subscription.create_thread_run` `+0` | `ThreadRunStream` | 对既有 thread 再跑一轮 |
| `ee/tabby-schema/src/schema/mod.rs` · `Subscription.create_page_run` `+0` | `PageRunStream` | 创建 page 并跑 |
| `ee/tabby-schema/src/schema/mod.rs` · `Subscription.create_thread_to_page_run` `+0` | `ThreadRunStream` | thread 转 page 并跑 |
| `ee/tabby-schema/src/schema/mod.rs` · `Subscription.create_page_section_run` `+0` | `PageSectionRunStream` | page 内 section 跑 |

**订阅链路**（以 `create_thread_and_run` 为例）：

1. 客户端连 `GET /subscriptions`，协议协商 `graphql-transport-ws` 或 `graphql-ws`（`ee/tabby-webserver/src/axum/mod.rs` · `subscriptions` `+0`）。
2. 连接初始化时，`init` 闭包从 init payload 取 `authorization` 字段，`extract_bearer_token` 后 `Context::build`——鉴权与 HTTP 一致（但**允许 auth token**，源码注释明示「Allow auth token for websocket connection」）。
3. 字段 resolver 调 `thread_service.create(...)` + `create_run(...)`，返回 `ThreadRunStream`——一个 `Stream`，Juniper 的 `subscriptions::serve_ws` 逐项推给客户端。

```mermaid
flowchart TD
    A["GET /subscriptions (WebSocket)"] --> B["协议: graphql-transport-ws / graphql-ws"]
    B --> C["init payload 取 authorization<br/>extract_bearer_token"]
    C --> D["Context::build (允许 auth token)"]
    D --> E["字段: create_thread_and_run"]
    E --> F["thread_service.create + create_run"]
    F --> G["ThreadRunStream (Stream&lt;Result&lt;...&gt;&gt;)"]
    G --> H["serve_ws 逐项推送"]
```

### 2.5 resolver 到 `*ServiceImpl` 的映射

每个 `*Service` trait 定义在 `schema/<域>.rs`，实现是 `tabby-webserver/src/service/<域>.rs` 的 `*ServiceImpl`。resolver 通过 `ctx.locator.<域>()` 拿 `Arc<dyn *Service>`，再调方法。trait 与 impl 的对应关系（示例）：

| 域 | trait（schema） | impl（service） | 代表性 resolver 方法 |
|---|---|---|---|
| auth | `AuthenticationService` · `schema/auth.rs` +0 | `AuthenticationServiceImpl` · `service/auth.rs` +0 | `token_auth`/`verify_access_token`/`list_users` |
| settings | `SettingService` · `schema/setting.rs` +0 | `SettingServiceImpl` · `service/setting.rs` +0 | `read_security_setting`/`update_security_setting` |
| repositories | `RepositoryService` · `schema/repository/mod.rs` +0 | `RepositoryServiceImpl` · `service/repository/mod.rs` +0 | `repository_list`/`search_files`/`grep` |
| thread | `ThreadService` · `schema/thread.rs` +0 | `ThreadServiceImpl` · `service/thread.rs` +0 | `create`/`create_run`/`list_owned` |
| page | `PageService` · `schema/page.rs` +0 | `PageServiceImpl` · `service/page.rs` +0 | `create_run` |
| analytic | `AnalyticService` · `schema/analytic.rs` +0 | `AnalyticServiceImpl` · `service/analytic.rs` +0 | `daily_stats` |
| context | `ContextService` · `schema/context.rs` +0 | `ContextServiceImpl` · `service/context.rs` +0 | `read` |
| access_policy | `AccessPolicyService` · `schema/access_policy.rs` +0 | `AccessPolicyServiceImpl` · `service/access_policy.rs` +0 | `list_source_id_read_access` |
| user_group | `UserGroupService` · `schema/user_group.rs` +0 | `UserGroupServiceImpl` · `service/user_group.rs` +0 | `list`/`upsert_membership` |
| web_documents | `WebDocumentService` · `schema/web_documents.rs` +0 | `WebDocumentServiceImpl` · `service/web_documents.rs` +0 | `list_custom_web_documents` |
| notification | `NotificationService` · `schema/notification.rs` +0 | `NotificationServiceImpl` · `service/notification.rs` +0 | `list`/`mark_read` |
| job | `JobService` · `schema/job.rs` +0 | `JobControllerImpl` · `service/job.rs` +0 | `list`/`trigger` |
| email | `EmailService` · `schema/email/mod.rs` +0 | `EmailServiceImpl` · `service/email/mod.rs` +0 | `read_setting` |
| integration | `IntegrationService` · `schema/integration.rs` +0 | `IntegrationServiceImpl` · `service/integration.rs` +0 | `list_integrations` |
| ingestion | `IngestionService` · `schema/ingestion.rs` +0 | `IngestionServiceImpl` · `service/ingestion.rs` +0 | `stats` |
| license | `LicenseService` · `schema/license.rs` +0 | `LicenseServiceImpl` · `service/license.rs` +0 | `read` |
| user_event | `UserEventService` · `schema/user_event.rs` +0 | `UserEventServiceImpl` · `service/user_event.rs` +0 | `list` |

> 规律：`*ServiceImpl` 都实现了 `ServiceLocator` 上对应 `*()` 访问器返回的 trait 对象；`ServiceLocator` 的每个方法都是「按需返回 `Arc<dyn ...>`」。`ServerContext` 构造时把各服务**注入**到字段，`impl ServiceLocator for ArcServerContext` 逐个 `self.server_context.<域>.clone()` 返回（`ee/tabby-webserver/src/service/mod.rs` · `ArcServerContext` `+0`，impl 在 `+316` 起）。

### 2.6 鉴权门禁在 resolver 层怎么挂

门禁是**每个 resolver 方法体第一行的手写调用**，不是 proc-macro 属性。四个守卫函数都在 `schema/mod.rs`：

| 守卫 | 锚点 | 逻辑 | 失败错误 |
|---|---|---|---|
| `check_claims` | `ee/tabby-schema/src/schema/mod.rs` · `check_claims` `+0` | `ctx.claims.as_ref().ok_or(...)` | `Unauthorized("You're not logged in")` |
| `check_admin` | `ee/tabby-schema/src/schema/mod.rs` · `check_admin` `+0` | `check_user` 后 `!user.is_admin` | `Forbidden("You must be admin to proceed")` |
| `check_user` | `ee/tabby-schema/src/schema/mod.rs` · `check_user` `+0` | `check_user_and_auth_token(ctx, false)` | 见下 |
| `check_user_allow_auth_token` | `ee/tabby-schema/src/schema/mod.rs` · `check_user_allow_auth_token` `+0` | `check_user_and_auth_token(ctx, true)` | 见下 |
| `check_user_and_auth_token` | `ee/tabby-schema/src/schema/mod.rs` · `check_user_and_auth_token` `+0` | claims 必须存在；`!allow_auth_token && claims.is_generated_from_auth_token` 拒绝；再 `auth().get_user(&claims.sub)` | `Forbidden("Invoking this API with an auth token is not allowed")` / `Unauthorized` |
| `check_license` | `ee/tabby-schema/src/schema/mod.rs` · `check_license` `+0` | 读 license，`!license_type.contains(&license.r#type)` 拒绝，再 `ensure_valid_license` | `InvalidLicense("Your plan doesn't include support for this feature.")` |

关键语义（`check_user_and_auth_token`）：

- `claims` 为 `None`（匿名）→ **Unauthorized**（401 语义）。
- `allow_auth_token=false` 且 token 是 auth token 生成（`is_generated_from_auth_token=true`）→ **Forbidden**。这就是为什么 `users`、`repository_search` 等「只允许真 JWT」的字段会拒绝 auth token 调用，而 `repository_list`/`context_info`/`me` 用 `check_user_allow_auth_token` 放行。
- `claims` 存在且（要么非 auth token，要么 allow）→ `auth().get_user(&claims.sub)`，返回 `UserSecured`。`UserSecured` 内嵌 `policy: AccessPolicy`，供后续服务过滤。

`AccessPolicy` 是数据级门禁的第二层：`user_id`/`is_admin` 字段决定该用户能看到哪些 source。例如 thread 读取时按 `is_ephemeral`/`author_id` 做额外判断（`ee/tabby-schema/src/schema/policy.rs` · `check_read_thread` `+5` 是 `is_ephemeral && self.user_id != *author_id` 分支）。

```mermaid
flowchart TD
    A["resolver 入口"] --> B{"check_claims"}
    B -->|"claims=None"| C["Unauthorized<br/>You're not logged in"]
    B -->|"有 claims"| D{"check_user_and_auth_token"}
    D -->|"auth token 且 !allow"| E["Forbidden<br/>auth token not allowed"]
    D -->|"允许"| F["auth().get_user(claims.sub)"]
    F --> G["UserSecured + policy"]
    G --> H["调域服务 (&user.policy)"]
```

### 2.7 「resolver 抛错 vs 返回 Ok(Err)」的失败口径

所有 resolver 返回 `Result<T, CoreError>`。`CoreError` 的**每个变体**都实现了 `IntoFieldError`（`ee/tabby-schema/src/schema/mod.rs` · `CoreError` `+0`），映射成 GraphQL 字段错误：

| `CoreError` 变体 | 锚点（`ee/tabby-schema/src/schema/mod.rs` · `CoreError` `+N`） | GraphQL 表现 | 业务语义 |
|---|---|---|---|
| `Unauthorized(msg)` | `+2` | `FieldError`，`extensions.code = "UNAUTHORIZED"` | 未登录 / claims 缺失 |
| `Forbidden(msg)` | `+3` | `FieldError`，`code = "FORBIDDEN"` | 权限不足 / auth token 受限 |
| `NotFound(msg)` | `+4` | `FieldError`，`code = "NOT_FOUND"` | 资源不存在 |
| `InvalidID` | `+6` | `FieldError`，`code = "INVALID_ID"` | ID 非法 |
| `InvalidInput(#[from] ValidationErrors)` | `+7` | 走 `from_validation_errors`，`code = "VALIDATION_ERROR"` 且 `extensions["validation-errors"]` 带 path/message | 参数校验失败 |
| `EmailNotConfigured` | `+16` | 走 `self.into()`（默认 `FieldError`） | 邮件未配置 |
| `InvalidLicense(msg)` | `+18` | 走 `self.into()` | 许可证不匹配/失效 |
| `Other(anyhow)` | 末变体 | 走 `self.into()` | 任意内部错误（默认 `InternalError`） |

> **为什么这样设计**：GraphQL 的字段错误天然携带 `extensions`，客户端能据 `code` 精确分支（如 FORBIDDEN 直接引导登录，VALIDATION_ERROR 渲染字段级提示），而不用解析 message 字符串。**不这样会怎样**：若把错误塞进 `Result::Ok(Err)` 的嵌套或返回普通 message，客户端就得靠字符串匹配，且 `CoreError` 里的结构化字段（如 `ValidationErrors` 的 path/message 列表）会丢失——所以 `CoreError` 用 `#[from]` 自动转换，resolver 里 `?` 直接传播，统一在 `IntoFieldError` 出口映射。

> 注意：resolver **不会** `Ok(Err(...))`——错误一律 `Err(CoreError::...)` 返回，由 Juniper 转成字段错误。不存在「成功但带错误」的双通道。

### 2.8 playground / introspection 在生产是否可关

**不可关**。`routes::create` 无条件挂载：

- `GET /graphql` → `playground(...)`（`ee/tabby-webserver/src/routes/mod.rs` · `create` `+63`）
- `GET /graphiql` → 另一个 playground（`ee/tabby-webserver/src/routes/mod.rs` · `create` `+79`）

两者都直接用 `Extension(schema)` 里的 schema 渲染 GraphiQL 页面，**没有任何 feature 开关或配置项控制**。`introspection` 也默认开启（Juniper `Schema::build` 不传 `disable_introspection`）。

> **影响面**：生产环境会暴露完整的 introspection 结果（含所有字段与类型）。这是已知取舍——管理面需要开发者快速探查 schema，且 `check_*` 门禁保证了即使匿名能看 introspection 也拿不到受保护数据（`auth_providers`/`server_info` 之外的字段都在 resolver 层拦截）。

---

## 3. 关键机制：为什么这么设计

### 3.1 鉴权放在 resolver 而非中间件

| 维度 | 说明 |
|---|---|
| **为什么** | resolver 需要细粒度控制：同一域名下不同字段权限不同（`users` 仅真 JWT，`repository_list` 允许 auth token），中间件只能按「路径/端点」粗粒度拦截 |
| **不这样会怎样** | 若只靠中间件，要么所有 `/graphql` 请求都要登录（匿名没法用 `auth_providers`），要么所有都匿名（管理字段裸奔）。resolver 级门禁才能逐字段控制 |
| **失效条件** | 新增字段若忘记调 `check_*`，会以匿名身份直接访问服务——但匿名 `claims=None` 时 `check_claims` 会兜底拦截；真正的风险是「用了 `check_user` 但该字段本应 `check_admin`」，导致普通用户可越权 |
| **影响面** | 每个 resolver 首行是门禁；`UserSecured.policy` 是数据级过滤的载体，传给 `*ServiceImpl` |

### 3.2 订阅与普通 query 的鉴权差异

| 维度 | 说明 |
|---|---|
| **为什么** | WS 连接建立时没有 HTTP header，token 只能走连接初始化 payload 的 `authorization` 字段；且订阅常是「长连接 + 持续推流」，token 在**连接建立时**校验一次，之后流内不再鉴权 |
| **不这样会怎样** | 若把订阅当普通 POST 处理，`/subscriptions` 的 WebSocket 握手无法带 `Authorization` header，鉴权全挂 |
| **失效条件** | 客户端必须在 init payload 里带 `authorization`（裸 token，非 `Bearer ` 前缀）；否则 `claims=None`，`create_thread_and_run` 等字段会 Unauthorized |
| **影响面** | WS 连接**允许 auth token**（源码注释明示），而 HTTP 的 `create_thread_and_run` 走 POST 时也允许——但若用户想用 JWT，`Context::build` 先试 `validate_jwt`，失败再 `verify_auth_token` |

### 3.3 根类型拆分与「创建即跑」的订阅设计

| 维度 | 说明 |
|---|---|
| **为什么** | `Subscription` 之所以只有 5 个「创建+运行」字段，是因为 Tabby 的聊天/页面生成是**流式**的——客户端必须通过订阅拿到逐步推送的消息流（`ThreadRunStream`），而非一次性返回完整结果 |
| **不这样会怎样** | 若用普通 `Mutation` 返回，长生成任务会阻塞 HTTP 请求或需轮询，丢失流式体验 |
| **失效条件** | 客户端不订阅就发不了这些操作；订阅连接断开即终止流 |
| **影响面** | `create_thread_and_run` 等字段依赖 `ThreadService`/`PageService` 的 `create`+`create_run` 组合，`ServerContext::new`（`ee/tabby-webserver/src/service/mod.rs` · `ServerContext` `+0`，构造在 `+111`）里 thread/page 服务是**条件构造**的（page 仅当 chat 与 answer 服务都有 Some） |

---

## 4. 术语与查找手册

| 术语 | 大白话解释 | 查找位置 |
|---|---|---|
| `Query`/`Mutation`/`Subscription` | 三个根对象，各自是 `#[graphql_object]` struct | `ee/tabby-schema/src/schema/mod.rs` · `Query` `+0` / `Mutation` `+0` / `Subscription` `+0` |
| `CoreError` | 全站统一的 GraphQL 错误枚举 | `ee/tabby-schema/src/schema/mod.rs` · `CoreError` `+0` |
| `ServiceLocator` | 各域服务的定位器 trait | `ee/tabby-schema/src/schema/mod.rs` · `ServiceLocator` `+0` |
| `Context` | resolver 上下文 `{ claims, locator }` | `ee/tabby-schema/src/schema/mod.rs` · `Context` `+0` |
| `check_user`/`check_admin` | resolver 级鉴权守卫 | `ee/tabby-schema/src/schema/mod.rs` · `check_user` `+0` / `check_admin` `+0` |
| `AuthBearer` | axum extractor，从 header/query 取 token | `ee/tabby-webserver/src/axum/extract.rs` · `AuthBearer` `+0` |
| `create_schema` | 装配三根类型并 build schema | `ee/tabby-schema/src/schema/mod.rs` · `create_schema` `+0` |
| `ThreadRunStream` | 订阅返回的流类型 | `ee/tabby-schema/src/schema/thread.rs` · `ThreadRunStream` `+0` |

**检索配方**：
- 想知道某字段属于哪个域、门禁是什么 → 查 §2.2/§2.3/§2.4 表格，按字段名反查。
- 想知道某 `*ServiceImpl` 的 resolver 实现 → 用 `codegraph explore`（`<ServiceImpl>.<method>`），或定位 `ee/tabby-webserver/src/service/<域>.rs`。
- 想改某个字段的权限 → 改对应 resolver 首行的 `check_*` 调用，再用 `docs/topics/.progress/sr_tools.py` 的 `verify` 子命令校验锚点。
