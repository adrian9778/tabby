# 专题：EE 鉴权与权限模型

> 主题：在 Tabby 企业版（EE）里，token 从哪来、怎么验、`AccessPolicy` 怎么按仓库/组判定「谁能看哪个仓库」、组与成员怎么建模。
> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；本轮新建）。所有文件路径均相对仓库根目录；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> 与既有 [API 服务](topic-api-server.md) 的关系：那篇 §2.8/§2.11 讲的是「进门四层中间件怎么拦」（HTTP 层 `require_login_middleware`、`AuthBearer` 抽取、license 影响、`/v1*` 授权分支）；本篇讲的是**进门之后**——`AccessPolicy` 如何决定「谁能看哪个仓库」，以及它如何作用于检索、仓库列表、页面、对话四类入口。
> 双视角：先讲生产实际效果（用户会看到什么、`curl` 怎么调、什么情况下 403），再讲开发调用图（token 签发校验链、`AccessPolicy` 判定、组与成员建模）。
> 口径提示：EE 鉴权**没有**「权限码」（`repository.read` / `repository.write` / `search` 之类字符串）概念。全仓库 `grep` 不到 `TokenType`/`JwtClaims`/`can_read`/`can_search`/`can_write`/`can_delete`/权限码——实际模型是**「按 `source_id` 的读权限 allow-list」**：每个仓库（source）要么公开、要么授权给一组用户组；**读权限隐含其余一切**（检索、列表、页面、对话都要先过读权限）。这是理解本文所有机制的前提。

---

## 0. 结论速览

EE 的权限模型一句话说清：**token 证明「你是谁」，`AccessPolicy` 决定「你能看哪些 `source_id`」，判断依据是 `source_id_read_access_policies` 表里有没有把该 source 授权给你的任一用户组；没有任何授权行 = 该 source 对所有人公开。**

| # | 结论 | 说明 |
|---|---|---|
| 1 | **token 有三种来源，不是一种** | ① JWT（注册/登录/刷新，30 分钟过期）；② auth token（每用户固定、存 DB、可重置/登出全清）；③ refresh token（7 天，刷新时换新） |
| 2 | **`AccessPolicy` 的判定核心只有 `check_read_source`** | 是 admin 直接放行；否则查 `allow_read_source`；不通过返回 `Forbidden("You are not allowed to read this source")` |
| 3 | **没有 deny 规则，只有 allow-list** | 对某个 source 而言：`source_id_read_access_policies` 无行 = 公开；有行 = 只有被授权的用户组成员可读。不存在「显式拒绝某组」 |
| 4 | **读权限隐含其余一切** | 检索、仓库列表、文件浏览、页面、对话的仓库上下文全部先过 `check_read_source`；`repository_list` 的过滤口径就是「看得到才在列表」 |
| 5 | **`is_admin` 每次从 DB 重建** | `UserSecured::new` 里 `AccessPolicy::new(db, &id, val.is_admin)`——admin 位来自 `users.is_admin` 列，不是 JWT 声明 |
| 6 | **组是唯一授权单位** | 授权对象是 `user_group_id`，不是单个用户；用户经「直接成员」或「所属组的成员」间接获得读权限 |
| 7 | **未配置 AccessPolicy 的默认行为是「公开」** | 有 `test_check_read_source` 实测：无 policy 行 → 所有人都能读；加行 → 仅组成员可读 |
| 8 | **config 仓库是例外** | `resolve_repository` 的 `GitConfig` 分支直接返回、**不过** `check_read_source`——`config.toml` 里声明的仓库永远可读 |

**适用范围**：企业版 `tabby-webserver` 的 `/graphql`（GraphQL）、`/v1*`（REST）、`/repositories/*`、`/subscriptions`（WebSocket）四类入口。
**不做什么**：不做细粒度「写/删/检索/搜索」分权（EE 的仓库访问是单一读权限维度）；不做 `deny` 规则；不做按角色授权（只有 `is_admin`/`is_owner`/`is_group_admin` 三档）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 token 从哪来：三种来源的真实入口

| 你想干什么 | 用什么 token | 怎么拿到 | 有效期 | 校验途径 |
|---|---|---|---|---|
| Web UI 登录、IDE 插件首次认证 | **JWT** | `POST /graphql` mutation `register`/`tokenAuth`/`tokenAuthLdap`/`refreshToken` 返回 `access_token` | 30 分钟 | `validate_jwt`（签名 + `exp`） |
| CI / 脚本 / 无浏览器环境 | **auth token** | 用户设置页复制，或 mutation `resetUserAuthToken` 重新生成 | 无（固定，直到重置/登出） | `verify_auth_token`（查 DB，`active` + owner 约束） |
| 刷新过期 JWT、避免重新登录 | **refresh token** | 登录时与 `access_token` 一起返回 | 7 天，刷新时顺延 | `get_refresh_token`（查 DB）→ `renew_refresh_token` |

**前置条件**：GraphQL 端点无 token 也能访问（schema 层无强制鉴权），所以「是否要登录」由**具体 resolver** 决定——`me`/`repositoryList`/`contextInfo` 用 `check_user_allow_auth_token`，`sourceIdAccessPolicies`/`createUserGroup`/`grantSourceIdReadAccess` 用 `check_admin`，`verifyToken`/`refreshToken` 则完全不检查（只验 token 本身）。

### 1.2 生产主流程图：一次请求如何从「进门」走到「谁能看哪个仓库」

```mermaid
flowchart TB
    subgraph HTTP层
        A["请求到达<br/>/graphql / /v1* / /repositories/*"]
        A --> B{"AuthBearer 抽 token?<br/>query access_token → Authorization Bearer"}
        B -->|"有 token"| C{"JWT 校验 validate_jwt"}
        B -->|"无 token"| D["GraphQL: 无 claims 进入<br/>/v1*: authorize_request 拒"]
        C -->|"JWT 有效"| E["claims.sub = user_id<br/>从 DB get_user 重建 UserSecured"]
        C -->|"JWT 无效"| F["退而验 auth token<br/>verify_auth_token"]
        F -->|"有效"| G["以 auth token 身份继续<br/>is_generated_from_auth_token=true"]
        F -->|"无效"| H["401 / Forbidden"]
    end

    subgraph 权限层
        E --> I["UserSecured 里携带<br/>policy: AccessPolicy::new(db, id, is_admin)"]
        G --> I
        I --> J{"check_read_source(source_id)"}
        J -->|"is_admin"| K["放行"]
        J -->|"普通用户"| L{"allow_read_source<br/>查 source_id_read_access_policies"}
        L -->|"该 source 无授权行"| M["公开：放行"]
        L -->|"该 source 有授权行"| N{"当前用户在任一被授权组?"}
        N -->|"是"| K
        N -->|"否"| O["Forbidden: You are not allowed to read this source"]
    end

    subgraph 各类入口
        K --> P["repository_list: 只留 check_read_source 通过的仓库"]
        K --> Q["context_info: 逐 source 过滤后<br/>再补 page/ingested 源"]
        K --> R["resolve_repository: 单仓库先查后判"]
        K --> S["对话/页面: get_source_id 用 can_access_source_id"]
    end
```

### 1.3 谁能看哪个仓库：完整判定表

「谁能看」由 `source_id_read_access_policies` 表（`source_id` → `user_group_id` 集合）决定。对**一个具体仓库（source_id）**，判定如下：

| 条件 | 结果 | 判据来源 |
|---|---|---|
| 当前用户 `is_admin == true` | **放行** | `check_read_source` 首行 `is_admin` 短路 |
| 该 `source_id` 在表中**无任何授权行** | **放行（公开）** | `allow_read_source` 先查有无行，无 → true |
| 该 `source_id` 有授权行，且用户**是任一授权组的成员** | **放行** | `allow_read_source` 的 JOIN |
| 该 `source_id` 有授权行，用户**不在任何授权组** | **拒绝（403）** | `check_read_source` → `Forbidden("You are not allowed to read this source")` |

**为什么这么设计**（而非「默认拒绝、显式授权」）：Tabby 的部署模型是「本机为主、少量协作者」，默认公开能让单机用户零配置直接用；一旦管理员给某个仓库加了授权行，该仓库就从「公开」切换为「仅组内」——**加一行授权 = 锁住这个仓库**。这解释了为什么 `grantSourceIdReadAccess` 之前要校验 source 存在（见 §2.4）。

**失效条件 / 影响面**：
- 一个仓库的授权行全部删除 → 该仓库**回到公开**（不是拒绝）。
- 用户不在任何组，但仓库公开 → 仍可读；仓库一旦被授权给某个组而该用户不在组内 → 立刻 403。
- **config.toml 声明的仓库（`config:` source_id）在 `resolve_repository` 里不过 policy**——即使你给别的组授权了别的仓库，config 仓库始终可读（见 §2.4 陷阱）。

### 1.4 一次完整真实例子：从授权到检索（含输入与可见结果）

**场景**：管理员给 git 仓库 `git:2` 授权给「开发组」，然后普通用户 `alice`（不在开发组）和 `bob`（在开发组）分别检索。

**步骤 1（管理员）**——用 admin 身份调 GraphQL，给 `git:2` 授权给组 `g_dev`：

```graphql
mutation {
  grantSourceIdReadAccess(sourceId: "git:2", userGroupId: "g_dev") {
    __typename
  }
}
```

结果：`source_id_read_access_policies` 新增一行 `(source_id='git:2', user_group_id='g_dev')`。此刻 `git:2` 从公开变为「仅开发组可读」。

**步骤 2（普通用户）**——`alice`（不在开发组）调 `repositoryList`：

```graphql
query { repositoryList { id sourceId name } }
```

结果：`git:2` **不在返回列表里**——`repository_list` 逐仓库 `check_read_source` 过滤，`alice` 不通过，被剔除。这就是「列表口径 = 看得到才在列表」。

**步骤 3（`alice` 强制访问）**——`alice` 直接调检索或文件列表指定 `git:2`：

```graphql
query { searchFiles(kind: GIT, id: "2", pattern: "main", topN: 10) { path } }
```

结果：**GraphQL 返回错误** `You are not allowed to read this source`——`resolve_repository` 在拿到仓库后、读文件前调 `policy.check_read_source("git:2")`，`alice` 不通过即 403。

**步骤 4（`bob`，在开发组）**——同样的 `repositoryList` 和 `searchFiles`：

结果：`git:2` **在列表里**；`searchFiles` 正常返回文件。`allow_read_source` 的 JOIN 命中 `bob` 属于 `g_dev` 且 `g_dev` 被授权 `git:2`。

**步骤 5（`alice` 的对话上下文）**——`alice` 发起带 `git:2` 上下文的对话：

结果：`get_source_id` 用 `context.read(Some(policy))` 得到的 `helper.can_access_source_id("git:2")` 为 `false`，该 source 被静默丢弃——对话**不报错**，只是检索不到这个仓库（区别于单仓库入口的硬 403）。

**可见结果总结**：

| 操作 | 仓库公开时 | `alice`（不在组） | `bob`（在组） |
|---|---|---|---|
| `repositoryList` | 出现 | **不出现** | 出现 |
| `searchFiles` / `listFiles` / `grep` | 正常 | **403** | 正常 |
| 对话 `context_info` / `get_source_id` | 可用 | **静默丢弃** | 可用 |

---

## 2. 开发视角：当前代码怎样实现

### 2.0 一图总览：鉴权与权限的分层

```mermaid
flowchart LR
    subgraph 凭证层
        T1["JWT<br/>jwt.rs"]
        T2["auth token<br/>db/users.rs"]
        T3["refresh token<br/>db/refresh_tokens.rs"]
    end
    subgraph 解析层
        B["FromAuth::build<br/>routes/mod.rs<br/>JWT→auth token 降级"]
        C["Context.claims<br/>check_user / check_admin"]
    end
    subgraph 权限核心
        AP["AccessPolicy<br/>policy.rs<br/>check_read_source"]
        DB["allow_read_source<br/>db/access_policy.rs"]
    end
    subgraph 判定应用层
        RL["repository_list<br/>service/repository/mod.rs"]
        CTX["ContextServiceImpl::read<br/>service/context.rs"]
        RES["resolve_repository<br/>单仓库判"]
        GS["get_source_id<br/>service/utils/mod.rs"]
    end
    T1 --> B --> C --> AP --> DB
    T2 --> B
    T3 --> C
    AP --> RL & CTX & RES & GS
```

### 2.1 token 的签发与校验链（三段式）

**① 主流程图**

```mermaid
flowchart TB
    A["三种 token 的签发点"] --> B["登录/注册：register / tokenAuth 生成 JWT + refresh"]
    A --> C["CI：resetUserAuthToken 生成 auth token 写 DB"]
    A --> D["JWT 30 分钟到期：refreshToken 用 refresh token 换新"]
    B --> E["JWT 存内存/客户端<br/>refresh token 落 DB 7 天"]
    C --> F["auth token 固定、可登出全清"]
    E --> G["请求带 token"]
    F --> G
    G --> H["FromAuth::build：先验 JWT"]
    H -->|"JWT 有效"| I["claims.sub = user_id"]
    H -->|"JWT 无效/缺失"| J["退而验 auth token"]
    J -->|"auth token 有效"| K["以 auth token 身份继续"]
    J -->|"都无效"| L["401"]
    I --> M["get_user 重建 UserSecured"]
    K --> M
```

**② 编号白话讲解**

1. **JWT 只活 30 分钟**：`generate_jwt_payload` 把 `iat + 30*60` 写进 `exp`。这么短是为了让「改权限/踢人」在半小时内自然生效；代价是过期后必须刷新。
2. **refresh token 解决「JWT 太短」**：登录时同时发 refresh（DB 里 7 天）。`refreshToken` 校验 DB 里的 token 未过期、用户未停用，然后**换发新 refresh（顺延 7 天）+ 新 JWT**——形成滚动刷新。`logoutAllSessions` 按 user_id 删掉全部 refresh，实现「一处登出全部失效」。
3. **auth token 是「无过期、可撤销」的兜底**：存 `users.auth_token` 列，`verify_auth_token` 查 `WHERE auth_token=? AND active AND (id==owner OR NOT requires_owner)`——owner（id=1）的 token 在 `requires_owner=true`（如受限路径）时才可用，防止非 owner 借用。`resetUserAuthToken` 改值即令旧 token 全部失效。
4. **为什么 `FromAuth::build` 先 JWT 后 auth token**：JWT 是首选凭证（无 DB 往返）；JWT 无效才落到 DB 查 auth token。这决定了「用 auth token 调接口时 `is_generated_from_auth_token=true`」，于是 `check_user_and_auth_token` 会拒绝某些「不允许用 auth token」的接口（见 §2.4）。
5. **JWT 密钥来自环境变量**：`TABBY_WEBSERVER_JWT_TOKEN_SECRET`，必须是 UUID，未设置则生成随机 UUID 并打警告——**未设置时重启服务所有 JWT 失效**（这常被误认为「登录被清了」）。
6. **`verify_token`/`refreshToken` 两个 mutation 不检查登录**：它们只做「给定 token 是否有效」，所以匿名也能调——这没问题，因为它们不泄露任何用户数据，只返回 token 本身的验证结果。

**③ 单一锚点表**

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1 | JWT 签发（30 分钟） | `ee/tabby-webserver/src/jwt.rs` · `generate_jwt_payload` `+0` |
| 2 | JWT 校验（签名 + exp） | `ee/tabby-webserver/src/jwt.rs` · `validate_jwt` `+0` |
| 3 | 注册/登录生成 JWT + refresh | `ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `register` `+0` |
| 4 | 登录（密码）生成 JWT + refresh | `ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `token_auth` `+0` |
| 5 | refresh token 换新 | `ee/tabby-webserver/src/service/auth.rs` · `impl AuthenticationService` · `refresh_token` `+0` |
| 6 | refresh token 落库（7 天） | `ee/tabby-db/src/refresh_tokens.rs` · `create_refresh_token` `+0` |
| 7 | refresh token 滚动刷新 | `ee/tabby-db/src/refresh_tokens.rs` · `renew_refresh_token` `+0` |
| 8 | auth token 校验（owner 约束） | `ee/tabby-db/src/users.rs` · `verify_auth_token` `+0` |
| 9 | auth token 重置 | `ee/tabby-db/src/users.rs` · `reset_user_auth_token_by_id` `+0` |
| 10 | 登出清空 refresh | `ee/tabby-db/src/refresh_tokens.rs` · `delete_tokens_by_user_id` `+0` |
| 11 | 请求时 JWT→auth token 降级解析 | `ee/tabby-webserver/src/routes/mod.rs` · `impl FromAuth` · `build` `+0` |
| 12 | token 过期 GC | `ee/tabby-webserver/src/service/background_job/db.rs` · `impl DbMaintenanceJob` · `cron` `+0` |

### 2.2 `AccessPolicy` 的判定语义（三段式）

**① 主流程图**

```mermaid
flowchart TB
    A["check_read_source(source_id)"] --> B{"is_admin?"}
    B -->|"是"| OK["Ok(())"]
    B -->|"否"| C["allow_read_source(user_id, source_id)"]
    C --> D{"source_id_read_access_policies<br/>有该 source 的行?"}
    D -->|"无行 = 公开"| OK
    D -->|"有行"| E["JOIN user_groups + user_group_memberships<br/>+ source_id_read_access_policies"]
    E --> F{"当前 user_id 在任一被授权组?"}
    F -->|"是"| OK
    F -->|"否"| ERR["Err(Forbidden)<br/>You are not allowed to read this source"]
```

**② 编号白话讲解**

1. **`check_read_source` 是唯一权限判定入口**：admin 直接短路，其余都走 `allow_read_source`。**没有** `can_read`/`can_write`/`can_search` 之分——「能读」就「能搜、能列、能看」，分权维度不存在。
2. **allow/deny 合并顺序**：本代码**只有 allow，没有 deny**。「公开」是 `source_id_read_access_policies` 无行的自然结果；「授权」是加一行。合并即「先查有无行，再查成员关系」两步。
3. **为什么是「组」而非「用户」**：授权对象是 `user_group_id`。这样管理员一次授权整组，避免逐用户维护；`UserGroupExt::new` 把组成员展开成 `members`，但判定时走 SQL JOIN，不依赖展开结果。
4. **`is_admin` 必须从 DB 取**：`UserSecured::new` 里 `AccessPolicy::new(db, &id, val.is_admin)`——若从 JWT 取，改角色后旧 token 半小时内仍带旧 admin 位，且 auth token 无 admin 声明。从 DB 取保证「改角色即时生效（除 JWT 里的 `sub` 外无角色信息）」。
5. **未配置时的默认行为**：`test_check_read_source`（policy.rs 测试）实测——无 policy 行 → 两个用户都 `Ok`；加行后仅组成员 `Ok`、非成员 `Err`。**判据明确：默认公开，不是拒绝。**

**③ 单一锚点表**

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1 | `AccessPolicy` 结构（db/user_id/is_admin） | `ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `new` `+0` |
| 2 | 唯一权限判定入口 | `ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `check_read_source` `+0` |
| 3 | 组管理员校验（授权成员时） | `ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `check_upsert_user_group_membership` `+0` |
| 4 | 组管理员校验（删除成员时） | `ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `check_delete_user_group_membership` `+0` |
| 5 | 组管理员判定实现 | `ee/tabby-schema/src/policy.rs` · `impl AccessPolicy` · `is_user_group_admin_impl` `+0` |
| 6 | 公开/授权 SQL 判定 | `ee/tabby-db/src/access_policy.rs` · `allow_read_source` `+0` |
| 7 | 默认公开行为实测 | `ee/tabby-schema/src/policy.rs` · `test_check_read_source` `+0` |

### 2.3 组与成员建模

**表结构**（migration `0038_add-access-control-tables.up.sql`）：

| 表 | 关键列 | 约束 |
|---|---|---|
| `user_groups` | `id`, `name` | `name UNIQUE` |
| `user_group_memberships` | `user_id`, `user_group_id`, `is_group_admin` | `UNIQUE(user_id, user_group_id)`，外键 CASCADE |
| `source_id_read_access_policies` | `source_id`, `user_group_id` | `UNIQUE(source_id, user_group_id)`，外键 CASCADE |

**建模要点**：
- `source_id` 是**字符串**（`git:{id}` / `provided_repository:{id}` / `config:{index}` / `page` / `internal-public-web` / `ingested:*`），**没有外键约束**到仓库表——靠 `DbMaintenanceJob::cron` 里 `delete_unused_source_id_read_access_policy(active_source_ids)` 清理孤儿授权行。
- 组名 `name` 2–20 位、符合 `USER_GROUP_NAME_REGEX`（`CreateUserGroupInput`）。
- 成员带 `is_group_admin` 标记；`UserGroupExt::new` 按 `(is_group_admin desc, updated_at)` 排序展开。
- **组管理员能做什么**：`check_upsert_user_group_membership`——是 admin 放行；否则**必须是本组组长**；且**不能授予 `is_group_admin`**（`"You are not allowed to grant group admin privileges"`）、**不能增删已是组 admin 的成员**。这防止「组长把自己人提成组 admin」的越权。

**锚点表**：

| 做了什么 | 代码位置 |
|---|---|
| 组/成员/授权三表建模（`user_groups` / `user_group_memberships` / `source_id_read_access_policies`） | 见 migration `0038_add-access-control-tables.up.sql`（SQL，非 Rust 符号，故不附锚点） |
| 列出组（可按成员过滤） | `ee/tabby-db/src/user_groups.rs` · `list_user_groups` `+0` |
| 列出组成员 | `ee/tabby-db/src/user_groups.rs` · `list_user_group_memberships` `+0` |
| 建组 | `ee/tabby-db/src/user_groups.rs` · `create_user_group` `+0` |
| 增改成员（upsert is_group_admin） | `ee/tabby-db/src/user_groups.rs` · `upsert_user_group_membership` `+0` |
| 删成员 | `ee/tabby-db/src/user_groups.rs` · `delete_user_group_membership` `+0` |
| 组成员展开与排序 | `ee/tabby-webserver/src/service/mod.rs` · `impl UserGroupExt` · `new` `+0` |
| UserGroup GraphQL 类型 | `ee/tabby-schema/src/schema/user_group.rs` · `UserGroup` `+0` |
| 授权行列表（GraphQL） | `ee/tabby-schema/src/schema/access_policy.rs` · `impl AccessPolicyService` · `list_source_id_read_access` `+0` |
| 授权（先验 source 存在） | `ee/tabby-webserver/src/service/access_policy.rs` · `impl AccessPolicyService` · `grant_source_id_read_access` `+0` |
| 撤销授权 | `ee/tabby-webserver/src/service/access_policy.rs` · `impl AccessPolicyService` · `revoke_source_id_read_access` `+0` |

### 2.4 各入口的权限检查点

**GraphQL resolver 入口**（`ee/tabby-schema/src/schema/mod.rs`，schema 层用 `ctx.check_*`）：

| 入口 | 检查 | 说明 |
|---|---|---|
| `me` | `check_user_allow_auth_token` | 允许 auth token |
| `repositoryList` / `contextInfo` | `check_user_allow_auth_token` | 之后把 `user.policy` 传给 service |
| `userGroups` | `check_user` | 普通登录即可看组 |
| `sourceIdAccessPolicies` | `check_admin` | 只有 admin 能看授权 |
| `grantSourceIdReadAccess` / `revokeSourceIdReadAccess` | `check_admin` | 只有 admin 能改授权 |
| `createUserGroup` / `deleteUserGroup` | `check_admin` | 只有 admin 管组 |
| `upsertUserGroupMembership` | `check_user` + `policy.check_upsert_user_group_membership` | 组长约束见 §2.3 |
| `deleteUserGroupMembership` | `check_user` + `policy.check_delete_user_group_membership` | 组长约束见 §2.3 |
| `updateUserRole` / `updateUserActive` | `check_admin`（且不能改自己） | 角色/停用管理 |
| `verifyToken` / `refreshToken` | **无** | 只验 token 本身 |

**`check_user` 家族语义**（`check_claims` / `check_user` / `check_user_allow_auth_token` / `check_user_and_auth_token`）：无 claims → `Unauthorized("You're not logged in")`；若是 auth token 来源（`is_generated_from_auth_token=true`）且接口不允许 auth token → `Forbidden("Invoking this API with an auth token is not allowed")`。所以**同一份 `UserSecured`，用 JWT 调通过、用 auth token 调某些接口会被拒**——这是「CI 凭证 vs 交互凭证」的设计分界。

**service 层权限应用**：

| 入口 | 怎么用 policy | 代码位置 |
|---|---|---|
| 仓库列表（GraphQL `repositoryList`） | `repository_list(Some(policy))` 逐仓库 `check_read_source` 过滤 | `ee/tabby-webserver/src/service/repository/mod.rs` · `impl RepositoryServiceImpl` · `repository_list` `+0` |
| 单仓库解析（`searchFiles`/`listFiles`/`grep` 共用） | `resolve_repository` 拿到仓库后 `check_read_source` | `ee/tabby-webserver/src/service/repository/mod.rs` · `impl RepositoryServiceImpl` · `resolve_repository` `+0` |
| 上下文（`contextInfo` / 对话） | `ContextServiceImpl::read` 逐 source `check_read_source` 过滤，**再**补 page/ingested 源 | `ee/tabby-webserver/src/service/context.rs` · `impl ContextService` · `read` `+0` |
| 对话/页面入口 | `get_source_id` 用 `can_access_source_id` 决定 source 可用性 | `ee/tabby-webserver/src/service/utils/mod.rs` · `get_source_id` `+0` |
| 检索前的仓库过滤 | `collect_file_list_by_source_id` / `collect_relevant_code_by_source_id` 内部 `repository_list(Some(policy))` | `ee/tabby-webserver/src/service/retrieval.rs` · `collect_relevant_code_by_source_id` `+0` |
| 文档检索过滤 | `collect_relevant_docs` 用 `can_access_source_id` retain 可访问 source | `ee/tabby-webserver/src/service/retrieval.rs` · `collect_relevant_docs` `+0` |

**陷阱与边界**：
- **`GitConfig` 仓库不过 policy**：`resolve_repository` 的 `RepositoryKind::GitConfig` 分支**直接 `return`**，不调 `check_read_source`——`config.toml` 里声明的仓库对所有登录用户可读。这是有意为之（config 仓库是管理员显式声明的），但**它绕过了授权**，若与第三方仓库混用需注意。
- **page / ingested 源永远公开**：`ContextServiceImpl::read` 在 policy 过滤**之后**才 `push(PageContextSource)` 和 ingested 源——它们的 `source_id`（`page` / `ingested:*`）没有授权行，永远不经过 `check_read_source`。
- **`context.read(None)`（不带 policy）用于 admin 侧**：`grant_source_id_read_access` 先 `context.read(None)` 拿全部 source 再 `can_access_source_id` 校验 source 存在——admin 授权必须针对真实存在的 source，否则 `bail!("source_id {} not found")`。

### 2.5 检索侧与仓库列表侧的口径

**两处口径必须分清**（这是最容易写混的地方）：

| 维度 | 仓库列表侧 | 检索侧 |
|---|---|---|
| 判定函数 | `check_read_source`（列表过滤） | `can_access_source_id`（helper 查询） |
| 数据来源 | `repository_list(Some(policy))` 先过滤再返回 | `context.read(Some(policy))` 构建 `ContextInfoHelper` 后查 `sources` map |
| 找不到时的行为 | **列表里直接没有**（不报错） | `collect_file_list_by_source_id` 内部 `repository_list` 后 `find`，找不到 → `NotFound` |
| 对话中丢失 source | — | `get_source_id` 返回 `None`，**静默丢弃**（不报错） |
| 依赖关系 | 列表是检索的上游 | 检索先过 `repository_list` 再按 `source_id` 找 |

**关键区别**：列表侧「看不到 = 直接没有这项」；单仓库检索侧「看不到 = 403 或 NotFound」；对话上下文侧「看不到 = 静默跳过」。同一个权限模型，三种呈现——因为列表是「枚举你可读的」，单仓库是「强制访问一个具体仓库」，对话是「尽力而为的上下文收集」。

---

## 3. 验证、缺口与后续

### 3.1 对比与边界

| 问 | 答 |
|---|---|
| EE 有「权限码」概念吗 | **没有**。只有 `source_id_read_access_policies` 单一读维度；`repository.read`/`write`/`delete`/`search` 等在 `ee/`、`crates/` 全量 grep 无结果 |
| `TokenType` / `JwtClaims` 在哪 | **不存在**。JWT 载荷是 `JWTPayload { exp, iat, sub, is_generated_from_auth_token }` |
| 未配置 AccessPolicy 默认行为 | **公开（allow all）**，有 `test_check_read_source` 实测，非读码推断 |
| 写/删/检索是否有独立权限 | 无。`check_read_source` 是唯一仓库权限判定；`write`/`delete` 对仓库不存在，线程/页面的删除另由 `check_delete_thread`（属主校验）控制 |
| `is_admin` 来源 | DB `users.is_admin`，每次 `get_user` 重建（`UserSecured::new`） |
| config 仓库 | 不过 `check_read_source`，始终可读 |

### 3.2 关键文件清单

| 文件 | 角色 |
|---|---|
| `ee/tabby-schema/src/policy.rs` | `AccessPolicy` 权限判定核心 |
| `ee/tabby-db/src/access_policy.rs` | `source_id_read_access_policies` 的公开/授权 SQL |
| `ee/tabby-schema/src/schema/access_policy.rs` | `AccessPolicyService` GraphQL trait |
| `ee/tabby-schema/src/schema/auth.rs` | `JWTPayload`、`UserSecured`、`AuthenticationService` trait |
| `ee/tabby-schema/src/schema/context.rs` | `ContextInfoHelper` / `can_access_source_id` |
| `ee/tabby-schema/src/schema/user_group.rs` | 组/成员 GraphQL 类型与 trait |
| `ee/tabby-schema/src/schema/mod.rs` | GraphQL resolver 入口（`check_*` + 各 mutation/query） |
| `ee/tabby-webserver/src/service/auth.rs` | 登录/刷新/校验实现 |
| `ee/tabby-webserver/src/service/mod.rs` | `ServerContext`、`UserSecuredExt::new`、`authorize_request` |
| `ee/tabby-webserver/src/service/repository/mod.rs` | 仓库列表/单仓库的权限过滤 |
| `ee/tabby-webserver/src/service/context.rs` | `ContextServiceImpl::read`（逐 source 过滤） |
| `ee/tabby-webserver/src/service/retrieval.rs` | 检索前的仓库过滤 |
| `ee/tabby-webserver/src/routes/mod.rs` | `FromAuth::build`（JWT→auth token 降级） |
| `ee/tabby-db/migrations/0038_add-access-control-tables.up.sql` | 三张表结构 |

### 3.3 边界与陷阱

1. **`grantSourceIdReadAccess` 前置校验**：必须先 `context.read(None)` 验证 source 存在，否则 `bail`。改接口签名时不要跳过。
2. **授权行清理靠 GC**：`source_id` 无外键，孤儿行由 `DbMaintenanceJob::cron` 的 `delete_unused_source_id_read_access_policy` 清理；若删除仓库后未跑 GC，残留授权行无危害但会留在表里。
3. **auth token 与 JWT 的分界**：auth token 来源的请求在 `check_user_and_auth_token` 处可能被拒；用 auth token 测试接口时若报 `Invoking this API with an auth token is not allowed`，是设计行为不是 bug。
4. **JWT 密钥未配置**：`TABBY_WEBSERVER_JWT_TOKEN_SECRET` 未设时生成随机 UUID 并警告——重启后旧 JWT 全失效。生产务必显式配置。

### 3.4 代码回核记录

| 日期 | 基准 | 回核内容 |
|---|---|---|
| 2026-12-22 | `adrian@25131952b` | 逐条核对 `check_read_source`、`allow_read_source`、`repository_list`、`resolve_repository`、`ContextServiceImpl::read`、`get_source_id`、`FromAuth::build`、`UserSecuredExt::new`、`verify_auth_token`、refresh token 生命周期；`test_check_read_source` 确认默认公开；`ee/`、`crates/` 相对上一基准 `0f096c276` 零 diff |

### 3.5 已知缺口与后续

- **[推断]** 授权与 `is_group_admin` 的并发竞态未实测：两个管理员同时 grant/revoke 同一 `source_id` 时，`UNIQUE(source_id, user_group_id)` 保证不重复行，但「判断无行→公开」与「插入授权行」之间无事务，极端并发下可能短暂不一致。
- **[推断]** `config.toml` 仓库绕过 `check_read_source` 是**有意设计**（config 仓库是管理员显式声明、无授权概念），但若未来引入「按仓库隐藏」需求，此分支需一并改造。
- **[待运行验证]** 本文全部锚点已用仓库自带的源码校验脚本（`docs/topics/.progress/` 下的 verify 子命令）校验至 `✗ 0 | ? 0`（见 §3.4 复核行）；真实 HTTP 流程（curl 登录 → `repositoryList` → `searchFiles` 403）需在运行中的 EE 实例上补测。
