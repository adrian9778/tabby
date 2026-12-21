# 第十章：索引系统

> 代码基准：`adrian@7d7bf73`（2026-12-16，工作区含未提交改动）。
> 范围：Tantivy 架构、代码索引管道、语言支持、结构化文档索引、index CLI、后台索引任务、搜索 API、存储布局。
> 不覆盖：管理面如何触发仓库同步（见第九章）、模型推理（见 06）。

---

## 0. 结论速览

### 0.1 一句话说清

本章讲 Tabby 的索引子系统：用一个 Tantivy 索引目录（code 与 structured_doc 共用，靠 `corpus` 字段区分）承载代码与文档；索引写入侧在 `crates/tabby-index` 的 `indexer.rs` 与 EE 后台任务（`background_job/`），检索侧在 `ee/tabby-webserver/src/service/retrieval.rs` 与 `crates/tabby/src/services/`，走 BM25 + embedding 双路召回 + RRF 融合。索引内容靠 EE 后台任务的定时调度（每小时 / 每 10 秒 / 事件触发）增量维护，没有独立的常驻索引进程。

### 0.2 关键结论表

| # | 结论 | 说明 |
|---|------|------|
| 1 | **code 与 structured_doc 共用同一个 Tantivy 索引目录**（`path::index_dir()`），靠 `corpus` 字段区分 | `crates/tabby-common/src/index/mod.rs` · `struct IndexSchema` `+0`；`crates/tabby-common/src/index/mod.rs` · `Const:CODE` / `Const:STRUCTURED_DOC` `+0`；无 `index/code/`、`index/docs/` 分离结构 |
| 2 | 索引写入面在 **EE 同步任务 + `crates/tabby-index/src/indexer.rs`** | EE 侧：`ee/tabby-webserver/src/service/background_job/`（git/index_commits/index_pages/index_ingestion/web_crawler/third_party_integration/index_garbage_collection）；crate 侧：`crates/tabby-index/src/indexer.rs` · `impl Indexer` · `add` `+0` |
| 3 | 检索入口 = `retrieval.rs` + `tantivy_utils.rs` | `ee/tabby-webserver/src/service/retrieval.rs` · `struct RetrievalService` `+0`；`crates/tabby-index/src/tantivy_utils.rs` · `open_or_create_index` `+0` |
| 4 | 检索是 **BM25 + embedding 双路召回 + RRF 融合** | 查询构造见 `crates/tabby-common/src/index/code/mod.rs` · `code_search_query` `+0` |
| 5 | 内置 **15 个** tree-sitter language key | `crates/tabby-index/src/code/languages.rs` · `get` `+0`；key 集合见 §2.6 |
| 6 | CLI 只有 **`inspect` / `bench` / `head`** 三个子命令 | `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0`；重建索引由 `tabby scheduler`（EE 后台任务）完成 |
| 7 | `source_id` = `config:{hash(config 下标)}` | `crates/tabby-common/src/config.rs` · `config_index_to_id` `+0`；调整 `[[repositories]]` 顺序会改变所有 source_id |
| 8 | 两套 `CodeSearchParams` 默认值 | 内置 0.75 / 8.0 / 0.028 / 20 / 40；answer 侧 0.5 / -1.0 / -1.0 / 10 / 100 |
| 9 | CLI 无 `index list/rebuild/delete/gc/health` | 旧文档写的这些子命令不存在 |
| 10 | 结构化文档共 6 类 kind | web / issue / pull / commit / page / ingested（`crates/tabby-index/src/structured_doc/types.rs` · `struct StructuredDoc` `+0` 的 `KIND_*` 常量） |
| 11 | `structured_doc` 模块分 `public.rs`（对外 sync/presync）与 `types.rs`（类型与字段） | 写入走 `crates/tabby-index/src/structured_doc/public.rs` · `impl StructuredDocIndexer` · `sync` `+0` |
| 12 | reader 未就绪时返回 `CodeSearchError::NotReady` | `crates/tabby/src/services/code.rs` · `impl CodeSearch for CodeSearchService` · `search_in_language` `+0` |

**适用范围**：单机自托管 Tabby 的索引与检索。**不做什么**：不覆盖仓库如何被管理员配置（见第九章）、不覆盖 MCP 检索细节（见 topics/topic-mcp-server.md）。

---

## 1. 生产视角：实际怎么用、会得到什么

### 1.1 真实入口

```bash
# 全局参数 -i/--index-dir 覆盖索引目录（默认 path::index_dir() = ~/.tabby/index/）

# 打印索引结构统计
cargo run -p tabby-index-cli -- inspect

# 展示前 N 个文档（-n 默认 1；-c 选 corpus：code / structured_doc）
cargo run -p tabby-index-cli -- head -n 3 -c code

# 用查询文件回放检索并计时（-q 查询文件，-r 重复次数）
cargo run -p tabby-index-cli -- bench -q queries.txt -r 3
```

**重要**：CLI **没有** `list` / `rebuild` / `delete` / `gc` / `health`。重建索引由 `tabby scheduler`（EE 后台任务，见 §2.7）完成。

### 1.2 前置条件

| 前置条件 | 说明 |
|---------|------|
| 嵌入模型 | 多数 EE 索引任务（scheduler git、pages、web crawler、ingestion）**要求嵌入模型已加载**，否则在调度循环里直接 skip 并打日志 |
| 仓库可达 | `[[repositories]]` 里的 git URL 必须可 clone / pull |
| 磁盘 | 索引目录 `~/.tabby/index/` 需有写入空间；仓库克隆在 `~/.tabby/repositories/` |
| License | 语义索引相关能力属 EE；无有效 license 时语义检索不可用 |

### 1.3 用户看到什么（输出样例）

- `inspect`：打印索引的 schema、字段、corpus 分布与文档计数。
- `head -n 3 -c code`：列出 code corpus 前 3 个 doc 的 doc 级属性与 chunk 概要。
- 检索未就绪时：调用方拿到 `CodeSearchError::NotReady`（reader 未装载，见 `crates/tabby/src/services/code.rs` · `impl CodeSearch for CodeSearchService` · `search_in_language` `+0`）。
- 配置了但索引里没有该 `source_id` 时：**静默返回空列表**（按 source_id 精确过滤，匹配不上就是 0 条，不报错）。

### 1.4 常见操作路径（表格）

| 目标 | 做法 | 结果 |
|------|------|------|
| 查看索引是否非空 | `tabby-index-cli inspect` | 看到 doc 计数与字段统计 |
| 抽几个 doc 验证切分 | `tabby-index-cli head -n 5 -c structured_doc` | 列出 doc 级 + chunk 级字段 |
| 回归检索质量 | `tabby-index-cli bench -q queries.txt -r 3` | 每条查询的召回与耗时 |
| 重建索引 | 触发 `tabby scheduler`（EE 后台任务） | 重新 pull + upsert 到 Tantivy |
| 按仓库过滤检索 | 传 `source_id = config:{hash(index)}` | 精确过滤到该仓库 |
| 让新语言参与切分 | config.toml `[[additional_languages]]` | 只影响停止词 / 行注释 / chunk 大小，**不能注册新 grammar** |

### 1.5 生产流程图

```mermaid
flowchart TD
    A["配置 [[repositories]] / Admin 配置仓库"] --> B{定时调度 - tabby scheduler}
    B -- hourly --> C[SchedulerGitJob::cron]
    B -- hourly --> D[SyncPageIndexJob::cron]
    B -- */10s --> E[SyncIngestionIndexJob::cron]
    B -- WebCrawler 事件 --> F[web_crawler.rs]
    B -- SyncThirdPartyRepositories 事件 --> G[third_party_integration.rs]

    C --> C1[pull 仓库]
    C1 --> C2[index_commits::refresh 写 commit 索引]
    C --> C3[CodeIndexer::refresh 重建代码索引]

    D --> D1[遍历 pages → StructuredDocIndexer]
    E --> E1[拉 pending ingested docs → StructuredDocIndexer]
    F --> F1[crawl_pipeline 抓取 → StructuredDocIndexer]
    G --> G1[issues/pulls/commits → StructuredDocIndexer]

    C3 --> H[共享 Tantivy 索引 ~/.tabby/index]
    D1 --> H
    E1 --> H
    F1 --> H
    G1 --> H

    H --> I[retrieval.rs 检索]
    I --> I1[BM25 chunk_tokens]
    I --> I2[embedding 相似度]
    I1 --> J[RRF 融合]
    I2 --> J
    J --> K[Top-K 返回给补全 / Answer Engine]
```

---

## 2. 开发视角：当前代码怎样实现

### 2.1 实现地图（源码映射表）

| 关注面 | 核心源码 | 说明 |
|--------|---------|------|
| 索引目录打开 | `crates/tabby-index/src/tantivy_utils.rs` · `open_or_create_index` `+0` | 校验 schema 后返回 writer |
| 索引核心 | `crates/tabby-index/src/indexer.rs` · `struct Indexer` `+0`；`crates/tabby-index/src/indexer.rs` · `impl Indexer` · `add` `+0` | doc + chunk 写入 |
| 代码切分 / 索引 | `crates/tabby-index/src/code/mod.rs` · `struct CodeIndexer` `+0`；`crates/tabby-index/src/code/index.rs` · `index_repository` `+0` | tree-sitter 切分 + upsert |
| 语言配置 | `crates/tabby-index/src/code/languages.rs` · `get` `+0` | 15 个 language key |
| 结构化文档 | `crates/tabby-index/src/structured_doc/public.rs` · `impl StructuredDocIndexer` · `sync` `+0`；同文件 · `presync` `+0` | web/issue/pull/commit/page/ingested |
| 字段定义 | `crates/tabby-common/src/index/mod.rs` · `struct IndexSchema` `+0`；`crates/tabby-common/src/index/code/mod.rs` · `fields` `+0`；`crates/tabby-common/src/index/structured_doc.rs` · `fields` `+0` | 骨架字段 + 各 corpus 字段 |
| 垃圾回收 | `crates/tabby-index/src/indexer.rs` · `struct IndexGarbageCollector` `+0`；同文件 · `impl IndexGarbageCollector` · `garbage_collect` `+0` | 删已不存在的 source_id |
| CLI | `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0` | inspect / bench / head |
| 检索（EE 侧） | `ee/tabby-webserver/src/service/retrieval.rs` · `struct RetrievalService` `+0` | collect_relevant_code / docs |
| 检索（代码搜索） | `crates/tabby/src/services/code.rs` · `impl CodeSearchImpl` · `search_in_language` `+0`；`crates/tabby-common/src/index/code/mod.rs` · `code_search_query` `+0` | BM25 + embedding + RRF |
| Reader 装载 | `crates/tabby/src/services/tantivy.rs` · `struct IndexReaderProvider` `+0` | 后台 open_in_dir 到 RwLock |
| 调度 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0`；`ee/tabby-webserver/src/service/background_job/git.rs` · `impl SchedulerGitJob` · `cron` `+0` | @hourly / @daily / 10s 三流 |

### 2.2 技术前置条件

| 条件 | 细节 |
|------|------|
| 依赖 | `tantivy`（全文引擎）；15 个 `tree-sitter-*` grammar（`crates/tabby-index/Cargo.toml`） |
| 配置 | `[[repositories]]` 数组下标 → `config_index_to_id` → `source_id` |
| 目录 | `tabby_root`（`TABBY_ROOT` 或 `~/.tabby`）；索引 = `tabby_root/index/`；仓库 = `tabby_root/repositories/` |
| Schema | code 与 structured_doc 共用；doc 级 `corpus/source_id/id/updated_at/attributes/failed_chunks_count`；chunk 级 `chunk_id/chunk_attributes/chunk_tokens` |
| Embedding | 各 chunk 的 token 由嵌入模型算出后写 `chunk_tokens`；未加载时写入跳过 |

### 2.3 开发调用图

```mermaid
flowchart TD
    subgraph EE[EE 后台任务 ee/tabby-webserver/src/service/background_job/]
        MOD[mod.rs start - cron 循环]
        GIT[git.rs SchedulerGitJob::cron]
        IC[index_commits.rs refresh]
        IP[index_pages.rs SyncPageIndexJob::cron]
        II[index_ingestion.rs SyncIngestionIndexJob::cron]
        WC[web_crawler.rs]
        TP[third_party_integration.rs]
        GC[index_garbage_collection.rs]
    end

    subgraph Crate[crates/tabby-index]
        TI[tantivy_utils.rs open_or_create_index]
        IDX[indexer.rs struct Indexer]
        CX[code/mod.rs struct CodeIndexer]
        CXI[code/index.rs index_repository]
        SDI[structured_doc/public.rs StructuredDocIndexer]
        GCG[indexer.rs IndexGarbageCollector]
    end

    subgraph Common[crates/tabby-common]
        SCH[index/mod.rs IndexSchema]
        CF[code/mod.rs fields / code_search_query]
        CFIG[config.rs config_index_to_id]
    end

    subgraph Serve[crates/tabby/src/services]
        TANT[tantivy.rs IndexReaderProvider]
        CODE[code.rs CodeSearchService::search_in_language]
    end

    MOD --> GIT
    MOD --> IP
    MOD --> II
    MOD --> WC
    MOD --> TP
    MOD --> GC
    GIT --> IC
    GIT --> CX
    IP --> SDI
    II --> SDI
    WC --> SDI
    TP --> SDI
    GC --> GCG
    IC --> IDX
    CX --> CXI
    IDX --> TI
    SDI --> TI
    CXI --> SCH
    CX --> CFIG
    TI --> TANT
    TANT --> CODE
    CODE --> CF
```

### 2.4 机制：Tantivy 架构与字段

**共用目录**：code 与 structured_doc 不分开建目录，全部写进 `path::index_dir()`（`crates/tabby-common/src/path.rs` · `index_dir` `+0`），doc 上带 `corpus` 字段区分（`corpus::CODE` / `corpus::STRUCTURED_DOC`）。

**骨架字段**（`crates/tabby-common/src/index/mod.rs` · `struct IndexSchema` `+0`）：

| 级别 | 字段 |
|------|------|
| Doc | `corpus`、`source_id`、`id`、`updated_at`、`attributes`（JSON）、`failed_chunks_count` |
| Chunk | `chunk_id`、`chunk_attributes`（JSON）、`chunk_tokens`（倒排 token） |

**代码字段**（`crates/tabby-common/src/index/code/mod.rs` · `fields` `+0`）：

| 字段 | 级别 | 用途 |
|------|------|------|
| `commit` | Doc | 被索引文件所属的 commit ref |
| `chunk_git_url` | Chunk | 可跳转源码 URL（含行号区间） |
| `chunk_filepath` | Chunk | 相对仓库根路径（精确过滤） |
| `chunk_language` | Chunk | 语言过滤（js/ts 归并 `javascript-typescript`） |
| `chunk_body` | Chunk | 代码段内容（BM25 分词源） |
| `chunk_start_line` | Chunk | 起始行；缺省 = 覆盖整个文件 |

**结构化文档字段**（`crates/tabby-common/src/index/structured_doc.rs` · `fields` `+0`）：按 kind 分 `web / issue / pull / commit / page / ingested` 六组，各定义 `KIND`、`TITLE`、`LINK`、`BODY` / `DIFF` / `CLOSED` / `MERGED` 等常量。

### 2.5 机制：代码索引管道

`index_repository`（`crates/tabby-index/src/code/index.rs` · `index_repository` `+0`）按阈值过滤文件（`MAX_LINE_LENGTH_THRESHOLD` / `AVG_LINE_LENGTH_THRESHOLD` / `MIN_ALPHA_NUM_FRACTION` / `MAX_NUMBER_OF_LINES` / `MAX_NUMBER_FRACTION`），再用 `ignore` crate 按 gitignore 语义遍历，tree-sitter 切分成 chunk，按 `source_id + id` upsert。增量判断在 `require_updates`（同文件 · `require_updates` `+0`）；commit 信息回填在 `backfill_commit_in_doc_if_needed`（同文件 · `backfill_commit_in_doc_if_needed` `+0`）。

### 2.6 机制：语言支持

内置 15 个 key（`crates/tabby-index/src/code/languages.rs` · `get` `+0`）：python、rust、javascript-typescript、java、scala、kotlin、go、ruby、c、cpp、csharp、solidity、lua、gdscript、elixir。`get` 按语言名查，`TagsConfigurationSync`（同文件 · `struct TagsConfigurationSync` `+0`）持有语法配置。

`additional_languages` 配置（`crates/tabby-common/src/languages.rs` · `struct Language` `+0`）字段是 `languages / exts / top_level_keywords / line_comment / chunk_size`——**只影响补全侧停止词、行注释与 chunk 大小，不能注册新 grammar**（grammar 集合硬编码在 `languages.rs`）。

### 2.7 机制：后台索引任务

调度入口 `start`（`ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0`）：`@hourly` / `@daily` / `*/10 * * * * *`（10 秒）三条 CronStream。多数分支要求 `embedding` 为 `Some`，否则 skip。

| 任务文件 | 调度 | 职责 |
|----------|------|------|
| `ee/tabby-webserver/src/service/background_job/git.rs` · `impl SchedulerGitJob` · `cron` `+0` | hourly | 逐 repo pull → `CodeIndexer::refresh` |
| `ee/tabby-webserver/src/service/background_job/index_commits.rs` · `refresh` `+0` | 随 hourly（git pull 后调用） | commit 索引构建 / 刷新 |
| `ee/tabby-webserver/src/service/background_job/index_pages.rs` · `impl SyncPageIndexJob` · `cron` `+0` | hourly 事件 | 自建 page 文档索引 |
| `ee/tabby-webserver/src/service/background_job/index_ingestion.rs` · `impl SyncIngestionIndexJob` · `cron` `+0` | 10 秒 | ingestion 文档索引 |
| `ee/tabby-webserver/src/service/background_job/index_garbage_collection.rs` · `impl IndexGarbageCollection` · `run` `+0` | HourlyJob 内执行 | 清理已删除仓库 / 文档的索引条目 |
| `web_crawler.rs` | WebCrawler 事件 | URL 抓取（超时 7200s） |
| `third_party_integration.rs` | hourly 事件 | issues / pulls / commits 同步 |

### 2.8 机制：source_id 计算

```rust
// crates/tabby-common/src/config.rs · config_index_to_id
let id = HASHER.encode(&[index as u64]);
format!("config:{id}")            // 例：config:XXXXXX

// 反向：config_id_to_index 先 strip_prefix("config:") 再 decode().first()
```

| 使用方 | 调用点 | 作用 |
|--------|--------|------|
| 索引写入 | `ee/tabby-webserver/src/service/background_job/git.rs` · `impl SchedulerGitJob` · `cron` `+0`（`CodeRepository::new(git_url, &config_index_to_id(index), git_refs)`） | 每小时按 ref 建索引，doc 的 `source_id` 用这个值 |
| 检索 | `crates/tabby-mcp-server/src/lib.rs` · `routes` `+0`（`Repo { source_id: config_index_to_id(index), .. }`） | `semantic_search` 按 source_id 精确过滤 |

⚠️ **调整 `[[repositories]]` 顺序会改变所有 source_id**，等于换了一套索引命名空间：旧索引因 source_id 不匹配查不到，需等下一轮 hourly job 重建。往数组**中间**插入比**追加**影响更大（后面所有仓库 id 全部位移）。

### 2.9 机制：检索与搜索 API

**BM25 + embedding + RRF**（`crates/tabby-common/src/index/code/mod.rs` · `code_search_query` `+0`；`crates/tabby/src/services/code.rs` · `impl CodeSearchImpl` · `search_in_language` `+0`）：

- reader 未就绪 → `CodeSearchError::NotReady`。
- BM25 打 `chunk_tokens`（即 `chunk_body` 的分词倒排）；embedding 路按向量相似度；两路分数经 RRF 融合，`merge_code_responses_by_rank` 再按 `RANK_CONSTANT` 排序、`retain_at_most_two_hits_per_file` 每文件最多留 2 条。

**两套参数默认值**（`crates/tabby-common/src/api/code.rs` · `struct CodeSearchParams` `+0`）：

| 参数 | 内置 Default（completion 用） | `answer.code_search_params` 默认 |
|------|--------|------|
| `min_embedding_score` | 0.75 | 0.5 |
| `min_bm25_score` | 8.0 | -1.0（不限制） |
| `min_rrf_score` | 0.028 | -1.0 |
| `num_to_return` | 20 | 10 |
| `num_to_score` | 40 | 100 |

answer 侧见 `crates/tabby-common/src/config.rs` · `default_answer_code_search_params` `+0`。

### 2.10 测试覆盖（回源码确认）

| 源码 | 单测 |
|------|------|
| `crates/tabby-index/src/code/index.rs` | `test_code_splitter` |
| `crates/tabby/src/services/code.rs` | `test_retain_at_most_two_hits_per_file` |
| `ee/tabby-webserver/src/service/retrieval.rs` | `collect_relevant_code` / `collect_relevant_docs`（含 `test_*`） |
| `crates/tabby-index/src/indexer.rs` | `mod indexer_tests` |
| `crates/tabby-index/src/structured_doc/public.rs` | 无独立单测（依赖 indexer 集成路径） |

---

## 3. 验证、缺口与后续修改

### 3.1 代码回核与生产实测记录

| 结论 | 核验方式 | 结果 |
|------|---------|------|
| code / structured_doc 共用索引目录 | 读 `path::index_dir`、`IndexSchema::new` | 确认 |
| 15 个 language key | 读 `languages.rs` `LANGUAGE_TAGS` HashMap::from 列表 | 确认 |
| CLI 仅 3 子命令 | 读 `crates/tabby-index-cli/src/main.rs` · `enum Commands` `+0` | 确认 |
| 两套 CodeSearchParams 默认值 | 读 `api/code.rs` Default 与 `config.rs` `default_answer_code_search_params` | 确认 |
| `config_index_to_id` = `config:{hash}` | 读 `config.rs` | 确认 |
| 6 类结构化文档 kind | 读 `crates/tabby-index/src/structured_doc/types.rs` · `struct StructuredDoc` `+0` 与 `crates/tabby-common/src/index/structured_doc.rs` · `fields` `+0` | 确认 |
| 15 个 tree-sitter grammar 依赖 | 读 `crates/tabby-index/Cargo.toml` | 确认 |
| 无 Redis / 无 metal | SPEC §4 底账 | 直接用 |

### 3.2 已知缺口和待验证事项

- [ ] 索引体积估算表（旧版 10K SLoC ≈ 5MB 等）**无源码依据**，标注为待实测，未写入本版。
- [ ] `inspect` / `head` / `bench` 的实际 stdout 格式未在本机逐字实测（`[待运行验证]`）。
- [ ] RRF 融合的 `k` 常量与分数归一化细节见 `merge_code_responses_by_rank`，未展开公式。
- [ ] `tabby scheduler` 与 EE cron 的完整交互在 12-configuration-reference.md 侧，本篇只记索引相关分支。
- [ ] `Const:LANGUAGE_TAGS` 的常量名在 `anchor.py syms` 下被识别为 `Const:ref`（lazy_static 包裹），故本稿改用 `get` + 文字列表引用，未直接锚定常量。

### 3.3 本篇纠正清单（相对旧版）

| 旧版 | 新版 |
|------|------|
| §10.5 写 `tabby index list/rebuild/delete/gc/health` | 修正：CLI 只有 `inspect` / `bench` / `head`；重建走 `tabby scheduler` |
| §10.6 写 `service/job/` 目录 | 修正：调度入口在 `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0`，无 `service/job/` |
| §10.8 写 `index/code/tantivy/`、`index/docs/tantivy/` 分离结构 | 修正：单一 `index/` 目录，靠 `corpus` 字段区分 |
| §10.2 Step 4 写「import/dependency graph / symbol scope analysis / cross-file reference tracking」 | 修正：无此类依赖图分析；管道只做 tree-sitter 切分 + upsert |
| §10.7 写 `TantivyIndexProvider` / index+searcher 双字段 | 修正：实际是 `IndexReaderProvider`（`Option<IndexReader>` 于 RwLock） |
| 末尾「索引体积估算表」无源码依据 | 移入 §3.2 待验证项，不再当事实陈述 |
| 多处锚点格式不合规（裸 basename、`impl X` 无 `+N`、`Const:LANGUAGE_TAGS` 被识别为 `Const:ref`） | 全部改成 `文件` · [`impl Type` ·] `符号` `+N` 正规范 |
