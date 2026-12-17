# 第九章：系统管理

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。
> 范围：用户管理、认证 SSO、RBAC、License、文档摄入、代码仓库集成、SMTP、服务器设置、用量分析、Web 页面/Thread、通知。
> 不覆盖：索引写入管道（见第十章）、模型提供商配置（见 06）、部署与二进制（见 08）。

---

## 0. 结论速览

### 0.1 一句话说清

本章讲 Tabby 的管理面：管理员通过 `POST /graphql` 管理用户、登录方式（密码 / OAuth / LDAP）、按用户组做读权限、上传 License、配置 SMTP 与服务器设置、推送待索引正文、接入 Git 仓库与第三方集成、查看用量，以及 Answer Engine 产生的页面与会话。所有管理操作都是 GraphQL Query / Mutation / Subscription，没有独立的 REST 管理接口；除文档推送走 `POST /v1beta/ingestion` 外，管理面全部落在 Admin UI 背后那一个端点。

### 0.2 关键结论表

| # | 结论 | 说明 |
|---|------|------|
| 1 | 用户表**没有 `role` 列**，只有 `is_admin: bool` | `ee/tabby-db/src/users.rs` · `struct UserDAO` `+0`；GraphQL 侧暴露 `isAdmin` |
| 2 | **不存在 `deleteUser`**，停用用户只能 `updateUserActive(id:, active:false)` | `ee/tabby-schema/src/schema/mod.rs` · `impl Mutation` · `update_user_active` `+0` |
| 3 | 授权维度**只有**「某 source_id 对某用户组可读」 | 真实 API 名是 `grantSourceIdReadAccess` / `revokeSourceIdReadAccess` / `sourceIdAccessPolicies`，无 `grantAccessPolicy` |
| 4 | 自助注册是**双条件同时满足**才放开，不是「默认关闭」 | SMTP 已配置 **且** `allowed_register_domain_list` 非空；`ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `allow_self_signup` `+0` |
| 5 | Access token **30 分钟**、Refresh token **7 天** | `JWT_DEFAULT_EXP = 30 * 60`（lazy_static）；refresh SQL 写死 `+7 days` |
| 6 | License 三档 **Community / Team / Enterprise**（座位 5 / 50 / 无限） | `ee/tabby-schema/src/schema/license.rs` · `enum LicenseType` `+0`；无 Free/Pro |
| 7 | License 是 **JWT（RS512）**，不是 PEM 文件 | `ee/tabby-webserver/src/service/license.rs` · `validate_license` `+0`；`iss == "tabbyml.com"` |
| 8 | License 校验**完全离线、每天一次**，Community 档跳过 | `ee/tabby-webserver/src/service/background_job/license_check.rs` · `impl LicenseCheckJob` · `cron` `+0`；无任何激活服务器 HTTP 调用 |
| 9 | **不存在 `createPage`**，页面由 `createPageRun` 订阅产生 | `ee/tabby-schema/src/schema/mod.rs` · `impl Subscription` · `create_page_run` `+0`；页面 mutation 只有 updatePageTitle / updatePageContent / updatePageSectionTitle / updatePageSectionContent / deletePage / deletePageSection |
| 10 | **无 Redis**；本项目**没有 `metal` feature** | 全仓唯一 Redis 命中是爬虫种子 URL；`crates/tabby/Cargo.toml` 只有 cuda/rocm/vulkan |
| 11 | OAuth 凭据与 LDAP 凭据都是**单行表** | `oauth_credential`、`ldap_credential`；OIDC 只支持 OpenID Connect，**不涉及 SAML** |
| 12 | 26 张业务表、49 组迁移（0001→0050 缺 0032）、167 个 pub fn、23 个 ServiceLocator 访问器 | 已核实底账（见 `REWRITE-SPEC.md` §4） |

**适用范围**：单机 / 自托管 Tabby 的管理员运维。**不做什么**：不覆盖索引写入管道（见第十章）、不覆盖模型 / LLM 提供商（见 06）、不覆盖部署拓扑与二进制（见 08）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口

所有管理操作都走同一个 HTTP 端点：

```bash
# GraphQL 端点（自托管默认 8080）
curl -s http://localhost:8080/graphql \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <access-token>' \
  -d '{"query":"query { me { email isAdmin isOwner active isSsoUser isPasswordSet } }"}'
```

浏览器入口是 Admin UI（`/settings` 下的 `team` / `sso` / `access` / `license` / `email` / `general` / `providers` / `integration` / `analytics` 等页面），所有页面最终落到上述 GraphQL。REST 侧只有一处与本章相关：`POST /v1beta/ingestion` 用于推送待索引正文（见 §2.7）。

### 1.2 前置条件

| 前置条件 | 说明 |
|---------|------|
| 系统已初始化 | 首个管理员由 `register` 建立；未初始化时 `serverInfo.isAdminInitialized == false` |
| 管理员身份 | 除 `me` / `serverInfo` / `testModelConnection` 外，几乎所有管理 Query / Mutation 都被 `check_admin` 门控 |
| License 档位 | OAuth / LDAP / 安全设置被 `check_license(&[Enterprise])` 硬门控；Community 档只能做基础用户管理 |
| 网络可达 | OAuth 回调地址、LDAP 主机、SMTP 主机、Git 仓库地址必须从服务器可达 |
| 邮件 | 邀请码、自助注册、找回密码都依赖 SMTP；`sendTestEmail` 是唯一的连通性探针 |

### 1.3 用户看到什么（输出样例）

```graphql
# 用户列表（Relay 分页；isAdmin 是 Boolean 而非 role 枚举）
query {
  users(first: 20, after: null) {
    edges {
      node { id email name isAdmin isOwner active isSsoUser createdAt }
      cursor
    }
    pageInfo { hasNextPage endCursor }
  }
}
```

License 查询样例（字段名以 `LicenseInfo` 为准）：

```graphql
query {
  license {
    type          # COMMUNITY | TEAM | ENTERPRISE
    status        # Ok | Expired | SeatsExceeded
    seats         # 不是 maxUsers
    seatsUsed
    issuedAt
    expiresAt
    features      # [CUSTOM_LOGO]
  }
}
```

### 1.4 常见操作路径（表格）

每个操作都给出 GraphQL 名与源码位置。Q=query，M=mutation，S=subscription。

| 管理任务 | 入口 | API | 源码位置 |
|---------|------|-----|---------|
| 用户注册 | 自助 / 邀请 | M `register` | `ee/tabby-schema/src/schema/mod.rs` · `impl Mutation` · `register` `+0` |
| 邀请码 | Admin → Users | M `createInvitation` / `deleteInvitation` / `requestInvitationEmail`；Q `invitations` | `impl Mutation` · `create_invitation` / `delete_invitation` / `request_invitation_email` `+0` |
| 停用 / 角色 / 资料 | Admin → Users | M `updateUserActive` / `updateUserRole` / `updateUserName` / `resetUserAuthToken` / `logoutAllSessions` | `impl Mutation` · `update_user_active` / `update_user_role` / `update_user_name` / `reset_user_auth_token` / `logout_all_sessions` `+0` |
| 找回密码 | 登录页 | M `passwordReset` / `requestPasswordResetEmail` / `generateResetPasswordUrl` | `impl Mutation` · `password_reset` / `request_password_reset_email` / `generate_reset_password_url` `+0` |
| SSO/OAuth 配置 | Admin → SSO | Q `authProviders` / `oauthCredential` / `oauthCallbackUrl`；M `updateOauthCredential` / `deleteOauthCredential` | `impl Mutation` · `update_oauth_credential` / `delete_oauth_credential` `+0` |
| LDAP 配置 | Admin → SSO | Q `ldapCredential`；M `updateLdapCredential` / `deleteLdapCredential` / `testLdapConnection` | `impl Mutation` · `update_ldap_credential` / `delete_ldap_credential` / `test_ldap_connection` `+0` |
| 用户组 / 访问策略 | Admin → Access Control | M `createUserGroup` / `deleteUserGroup` / `upsertUserGroupMembership` / `deleteUserGroupMembership` / `grantSourceIdReadAccess` / `revokeSourceIdReadAccess`；Q `userGroups` / `sourceIdAccessPolicies` | `impl Mutation` · `create_user_group` / `delete_user_group` / `upsert_user_group_membership` / `delete_user_group_membership` / `grant_source_id_read_access` / `revoke_source_id_read_access` `+0` |
| License 管理 | Admin → License | Q `license`；M `uploadLicense` / `resetLicense` | `impl Mutation` · `upload_license` / `reset_license` `+0` |
| Email / SMTP | Admin → Email | Q `emailSetting`；M `updateEmailSetting` / `deleteEmailSetting` / `sendTestEmail` | `impl Mutation` · `update_email_setting` / `delete_email_setting` / `send_test_email` `+0` |
| 安全 / 网络 / 品牌设置 | Admin → Settings | M `updateSecuritySetting` / `updateNetworkSetting` / `updateBrandingSetting`；Q `securitySetting` / `networkSetting` / `brandingSetting` | `impl Mutation` · `update_security_setting` / `update_network_setting` / `update_branding_setting` `+0` |
| Git 仓库 | Admin → Repositories | M `createGitRepository` / `updateGitRepository` / `deleteGitRepository` / `triggerJobRun`；Q `gitRepositories` | `impl Mutation` · `create_git_repository` / `update_git_repository` / `delete_git_repository` / `trigger_job_run` `+0` |
| 第三方集成 | Admin → Integration | M `createIntegration` / `updateIntegration` / `deleteIntegration` / `updateIntegratedRepositoryActive` / `updateIntegratedRepositoryRefs`；Q `integrations` / `integratedRepositories` | `impl Mutation` · `create_integration` / `update_integration` / `delete_integration` / `update_integrated_repository_active` / `update_integrated_repository_refs` `+0` |
| 自定义文档 | Admin → Documents | M `createCustomDocument` / `deleteCustomDocument` / `setPresetDocumentActive`；Q `customWebDocuments` / `presetWebDocuments` | `impl Mutation` · `create_custom_document` / `delete_custom_document` / `set_preset_document_active` `+0` |
| 文档推送 | REST | `POST /v1beta/ingestion`；Q `ingestionStatus` | `ee/tabby-webserver/src/service/ingestion.rs` · `impl IngestionService` · `stats` `+0` |
| 用量分析 | Admin → Analytics | Q `dailyStats` / `chatDailyStats` / `userEvents` | `impl Query` · `daily_stats` / `chat_daily_stats` / `user_events` `+0` |
| Web 页面 | Web UI → Pages | Q `pages`；M `updatePageTitle` / `updatePageContent` / `updatePageSectionTitle` / `updatePageSectionContent` / `deletePage` / `deletePageSection`；S `createPageRun`（**无 `createPage`**） | `impl Mutation` · `update_page_title` / `update_page_content` / `update_page_section_title` / `update_page_section_content` / `delete_page` / `delete_page_section` `+0` |
| Chat 会话 | Chat Panel | Q `threads` / `myThreads`；M `deleteThreadMessagePair` / `setThreadPersisted`；S `createThreadRun` | `impl Mutation` · `delete_thread_message_pair` / `set_thread_persisted` `+0` |
| 通知 | 通知铃铛 | Q `notifications`；M `markNotificationsRead`（**复数**） | `impl Mutation` · `mark_notifications_read` `+0` |

### 1.5 生产流程图

```mermaid
flowchart TD
    A[管理员登录 /graphql] --> B{check_admin 通过?}
    B -- 否 --> X1[CoreError::Forbidden]
    B -- 是 --> C[进入 Admin UI 对应页面]
    C --> D1[用户管理]
    C --> D2[SSO/LDAP 配置]
    C --> D3[License 上传/查看]
    C --> D4[SMTP 配置]
    C --> D5[Git 仓库 / 集成]
    C --> D6[文档摄入]
    C --> D7[用量分析]
    C --> D8[Web 页面/会话]

    D1 --> E1[users / updateUserActive / updateUserRole]
    D2 --> E2[updateOauthCredential / updateLdapCredential]
    D3 --> E3[uploadLicense / resetLicense]
    D4 --> E4[updateEmailSetting / sendTestEmail]
    D5 --> E5[createGitRepository / createIntegration / triggerJobRun]
    D6 --> E6[createCustomDocument / ingestionStatus]
    D7 --> E7[dailyStats / userEvents]
    D8 --> E8[pages / threads / createPageRun]

    E3 --> F1{License 档位}
    F1 -- Community --> G1[仅基础用户管理]
    F1 -- Team/Enterprise --> G2[可配置 OAuth/LDAP/安全设置]
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图（源码映射表）

| 关注面 | 核心源码 | 说明 |
|--------|---------|------|
| 用户 | `ee/tabby-db/src/users.rs` · `struct UserDAO` `+0`；`ee/tabby-schema/src/schema/auth.rs` · `struct UserSecured` `+0` | `is_admin: bool`，无 role 列 |
| 认证服务 | `ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `register` `+0`；`allow_self_signup` | 注册、自助注册条件、邀请 |
| JWT | `ee/tabby-webserver/src/jwt.rs` · `generate_jwt` `+0`；`validate_jwt` | access 30 分钟；密钥环境变量或进程内随机 |
| Refresh token | `ee/tabby-db/src/refresh_tokens.rs` · `impl DbConn` · `create_refresh_token` `+0`；`renew_refresh_token`；`delete_expired_token` | 7 天 SQL 写死 |
| 授权检查 | `ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `authorize_request` `+0`；`check_admin` | `/v1/*` 与 `/v1beta/*` 的 token 校验 |
| Access policy | `ee/tabby-webserver/src/service/access_policy.rs` · `impl AccessPolicyService` · `list_source_id_read_access` `+0` | source_id ↔ 用户组 读权限 |
| License | `ee/tabby-schema/src/schema/license.rs` · `enum LicenseType` `+0`；`ee/tabby-webserver/src/service/license.rs` · `validate_license` `+0` | RS512 JWT；离线校验 |
| 后台任务 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` | `@hourly` / `@daily` / `*/10` 三个 cron 流 |
| SMTP | `ee/tabby-webserver/src/service/email/mod.rs` · `impl EmailService` · `update_setting` `+0` | 模板在 `ee/tabby-email/emails/`（.tsx） |
| 设置 | `ee/tabby-schema/src/schema/setting.rs` · `struct SecuritySetting` `+0` | security / network / branding 三类 |
| 页面 / 会话 | `ee/tabby-schema/src/schema/mod.rs` · `impl Subscription` · `create_page_run` `+0`；`impl Query` · `threads` | 页面由订阅产生，无 `createPage` |
| 通知 | `ee/tabby-schema/src/schema/notification.rs` · `trait NotificationService` `+0` | `NotificationRecipient::Admin` / `AllUser` |

### 2.2 技术前置条件

| 条件 | 细节 |
|------|------|
| 数据库 | SQLite（`ee/tabby-db`），26 张业务表；迁移 0001→0050 缺 0032 |
| 依赖 | 无 Redis、无 metal feature；认证依赖 `jsonwebtoken`（RS512） |
| 初始化 | 首个用户由 `register` 建为 admin（`is_admin = !is_admin_initialized`） |
| 权限 | 管理操作 `check_admin`；OAuth / LDAP / 安全设置额外 `check_license(&[Enterprise])` |
| 邮件 | 模板在 `ee/tabby-email`（**非 crate**，TSX 组件）；发送经 `EmailServiceImpl` |
| GraphQL 规模 | 43 Queries / 62 Mutations / 5 Subscriptions；`ServiceLocator` 暴露 23 个服务访问器 |

### 2.3 开发调用图

```mermaid
flowchart TD
    subgraph Resolvers[GraphQL resolvers - ee/tabby-schema/src/schema/mod.rs]
        Q[impl Query]
        M[impl Mutation]
        S[impl Subscription]
    end
    subgraph Locator[ServiceLocator - 23 个访问器]
        L[ServiceLocator]
    end
    subgraph Services[服务实现 - ee/tabby-webserver/src/service]
        AUTH[auth.rs]
        EMAIL[email/mod.rs]
        LIC[license.rs]
        POL[access_policy.rs]
        BG[background_job/mod.rs]
    end
    subgraph DB[数据层 - ee/tabby-db/src]
        USERS[users.rs]
        REFRESH[refresh_tokens.rs]
        POLDB[access_policy.rs]
        SETTING[server_setting.rs]
    end
    Q --> L
    M --> L
    S --> L
    L --> AUTH
    L --> EMAIL
    L --> LIC
    L --> POL
    L --> BG
    AUTH --> USERS
    AUTH --> REFRESH
    POL --> POLDB
    LIC --> SETTING
    EMAIL --> SETTING
```

### 2.4 机制详解：用户管理与认证

**用户注册**（`ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `register` `+0`）：

1. 先查邀请（`check_invitation`）——有邀请码则走 `create_user_with_invitation`，否则普通 `create_user`。
2. email 唯一性校验，失败 `bail!`。
3. `password_hash` 后落库；`is_admin = !is_admin_initialized`（首个注册者为管理员）。
4. `create_refresh_token` + `generate_jwt` 签发双 token；`mail.send_signup` 失败仅 warn，不阻断注册。

**自助注册开关**（同文件 · `allow_self_signup` `+0`）：返回 `security_setting.allowed_register_domain_list` 非空 **且** `mail.read_setting().is_some()`（SMTP 已配）。两个条件同时为 true 才放开。

**JWT 生命周期**（`ee/tabby-webserver/src/jwt.rs` · `generate_jwt` `+0` / `validate_jwt`）：

- Access token TTL = `JWT_DEFAULT_EXP = 30 * 60`（30 分钟，lazy_static）。
- Refresh token 存 `refresh_tokens` 表，SQL 写死 `datetime('now', '+7 days')`；`renew_refresh_token` 顺延。
- 密钥来自环境变量 `TABBY_WEBSERVER_JWT_TOKEN_SECRET`；未设置则进程内随机 `Uuid::v4`，重启即失效（格式非法直接 `exit(1)`）。

**REST 授权**（`ee/tabby-webserver/src/service/mod.rs` · `impl ServerContext` · `authorize_request` `+0`）：仅 `/v1/` 与 `/v1beta/` 路径；需 `Authorization: Bearer`；先 `JWT verify_access_token`（放行不看 license），否则要求 `ensure_valid_license` 成功；license 无效时 `requires_owner = true`，只有 owner 的 auth token 能过。

### 2.5 机制详解：RBAC 与访问策略

真实模型只有一个维度：**source_id（代码 / 文档 / Page 的检索源）对某个用户组可读**。

- 表：`source_id_read_access_policies`（`(source_id, user_group_id)` 唯一）、`user_groups`（无 description）、`user_group_memberships`（`is_group_admin`）。迁移 `0038_add-access-control-tables.up.sql`。
- DAO：`ee/tabby-db/src/access_policy.rs` · `impl DbConn` · `allow_read_source` `+0`；`ee/tabby-db/src/user_groups.rs` · `impl DbConn` · `upsert_user_group_membership` `+0`。
- 服务：`ee/tabby-webserver/src/service/access_policy.rs` · `impl AccessPolicyService` · `grant_source_id_read_access` `+0` / `revoke_source_id_read_access` / `list_source_id_read_access`。
- 不存在 `grantAccessPolicy` / `revokeAccessPolicy` / `accessPolicies`；真实名是 `grantSourceIdReadAccess` / `revokeSourceIdReadAccess` / `sourceIdAccessPolicies`。

### 2.6 机制详解：License

**档位**（`ee/tabby-schema/src/schema/license.rs` · `enum LicenseType` `+0`）：Community（`min(seats,5)`，最多 1 管理员）、Team（`min(seats,50)`，最多 3）、Enterprise（`seats` 原值，不限）。`enum LicenseStatus` = Ok / Expired / SeatsExceeded；`enum LicenseFeature` 目前只有 `CustomLogo`。

**格式**：JWT，`RS512` 签名；公钥来自 `ee/tabby-webserver/keys/license.key.pub`；必填 `exp/iat/sub/iss`，`iss == "tabbyml.com"`。

**上传**（`ee/tabby-schema/src/schema/mod.rs` · `impl Mutation` · `upload_license` `+0`）：先 `count_active_users()`，状态非 Ok 直接 `bail!`，不写库；demo 模式禁止修改。

**每日校验**（`ee/tabby-webserver/src/service/background_job/license_check.rs` · `impl LicenseCheckJob` · `cron` `+0`）：Community 直接 `return Ok(())`；其余在 `0 < expire_in_days < 7` 时给 Admin 发到期提醒。完全离线（本地读 JWT 比对 `expires_at`）。链路：`ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` 的 `@daily` → `BackgroundJobEvent::Daily` → `ee/tabby-webserver/src/service/background_job/daily.rs` · `impl DailyJob` · `run` `+0` → `LicenseCheckJob::cron`。

### 2.7 机制详解：文档摄入与网页

**两条链路，不要混**：

- (A) 文档推送（ingestion）：`POST /v1beta/ingestion` → 写 `ingested_documents`（status=PENDING）→ 每 10 秒 `SyncIngestionIndexJob::cron` → `StructuredDocIndexer` 写 Tantivy → INDEXED / FAILED。
- (B) URL 抓取（web crawler）：`createCustomDocument` → `BackgroundJobEvent::WebCrawler` → `web_crawler.rs`（超时 `CRAWLER_TIMEOUT_SECS=7200`）→ 写 Tantivy。

状态只有 PENDING / INDEXED / FAILED（`ee/tabby-db/src/ingestion.rs` · `enum IngestedDocumentStatusDAO` `+0`）。source_id 前缀：`custom_web_document:{id}` / `preset_web_document:{name}`（`ee/tabby-schema/src/schema/web_documents.rs` · `impl CustomWebDocument` · `format_source_id` `+0`）。

### 2.8 机制详解：代码仓库与集成

Git 仓库存 `repositories` 表（`RepositoryDAO`）；服务 `ee/tabby-webserver/src/service/repository/git.rs` · `impl GitRepositoryService` · `create` `+0`。检索源 id = `git:{id}`（`ee/tabby-schema/src/schema/repository/git.rs` · `impl GitRepository` · `format_source_id` `+0`）。`refs` 列是 0050 迁移加的。

第三方集成存 `integrations`（`IntegrationDAO`：kind / display_name / access_token / api_base / error / synced）；同步下来的仓库存 `provided_repositories`（**这张表才有 `active`**）。`triggerJobRun` 的 `command` 是 `BackgroundJobEvent` 的 serde JSON（externally tagged），不存在 `jobType: TRIGGER_REPO_SYNC` 写法。

### 2.9 测试覆盖（回源码确认）

| 源码 | 单测 |
|------|------|
| `ee/tabby-webserver/src/service/auth.rs` | `test_register_email`、`test_allow_self_signup` |
| `ee/tabby-webserver/src/jwt.rs` | `test_generate_jwt`、`test_validate_jwt` |
| `ee/tabby-webserver/src/service/license.rs` | `test_validate_license`、`test_expired_license`、`test_missing_field`、`test_license_mutations` |
| `ee/tabby-webserver/src/service/repository/git.rs` | `test_duplicate_repository_error`、`test_repository_mutations` |
| `ee/tabby-webserver/src/service/email/mod.rs` | `test_update_email_with_service`、`test_send_email`、`test_send_test_email` |
| `ee/tabby-webserver/src/service/access_policy.rs` | 无独立单测（依赖 `access_policy` 表集成路径） |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|------|---------|------|
| 无 `role` 列，只有 `is_admin: bool` | `anchor.py syms` 读 `users.rs` | 确认 |
| 无 `deleteUser` | 全仓 grep `delete_user` / `deleteUser` | 确认（只命中 userGroup / db 清理） |
| 无 `createPage` | 全仓 grep `create_page` / `createPage` | 确认（只命中 `create_page_run` + db 内部） |
| 无 `grantAccessPolicy` 系列 | 读 `access_policy.rs` 与 mod.rs | 确认真实名 |
| 自助注册双条件 | 读 `allow_self_signup` 函数体 | 确认 |
| JWT 30min / refresh 7d | 读 `jwt.rs`、`refresh_tokens.rs` | 确认 |
| License RS512 + iss | 读 `license.rs` | 确认 |
| License 每日离线校验 | 读 `license_check.rs` | 确认（Community 跳过） |
| SMTP 模板是 4 个 .tsx | `ls ee/tabby-email/emails/` | 确认（invitation / password_reset / signup_success / test） |
| server_setting 是单数表名 | grep `INSERT INTO server_setting` | 确认（旧版误写 `_server_settings`） |
| 26 表 / 49 迁移 / 167 fn / 23 访问器 | SPEC §4 底账 | 直接用 |

### 3.2 已知缺口和待验证事项

- [ ] `uploadLicense` 的 JWT 签发（激活服务器侧）未在本仓库验证，只有校验侧代码。
- [ ] 生产实测 `POST /v1beta/ingestion` 完整链路未在本机跑通（依赖嵌入模型与 Tantivy）。
- [ ] SMTP 模板的 `inviteUrl` / `resetUrl` 变量名以 `ee/tabby-email/emails/*.tsx` 为准，未做邮件渲染实测。
- [ ] `sourceIdAccessPolicies` 的嵌套返回结构以 `AccessPolicyService::list_source_id_read_access` 为准，未逐字段跑 GraphQL。
- [ ] `markNotificationsRead` 的可选 `notification_id` 行为未做端到端 GraphQL 实测。

### 3.3 本篇纠正清单（相对旧版）

| 旧版 | 新版 |
|------|------|
| §9.1 写 `Role` 枚举、`updateUserRole(id:, isAdmin:)` 无来源 | 明确无 role 列，`is_admin: bool`；`update_user_role` 签名带 `impl Mutation` 定位 |
| §9.2 JWT 写 `Module:ee/.../jwt.rs`（路径错） | 修正为 `ee/tabby-webserver/src/jwt.rs` · `generate_jwt` `+0` |
| §9.7 邮件模板写 `invitation.html` / `password_reset.html` / `welcome.html` | 修正为 `ee/tabby-email/emails/*.tsx`（invitation / password_reset / signup_success / test） |
| §9.9 用量分析写 `dailyStats` 用于 chat | 修正为 `chatDailyStats` 才是 chat 用量；`dailyStats` 是补全用量 |
| §9.10 写存在 `createPage` mutation | 修正：**不存在**，页面由 `createPageRun` 订阅产生 |
| §9.11 写 `markNotificationRead`（单数） | 修正：**`markNotificationsRead`**（`mark_notifications_read`，可选 `notification_id`） |
| §9.12 汇总表把 `createPage` 列入 | 移除；页面对应 `createPageRun`（S） |
| 数据库表名写 `_server_settings` | 修正为 **`server_setting`**（单数） |
| 12 处锚点格式不合规（`impl X` 无 `+N`、裸 basename） | 全部改成 `文件` · `impl Type` · `符号` `+N` 正规范 |
