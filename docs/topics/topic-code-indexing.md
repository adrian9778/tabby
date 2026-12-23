# 专题：代码/文档索引的「索引侧」——索引怎么建、怎么增量、embedding 怎么算、怎么回收

> 主题：Tabby 的索引**生产侧**——从「一个仓库被 clone 下来」到「tantivy 索引目录里多出一批 chunk 文档」，中间经历了哪些判定、切分、embedding、删除与提交；以及「哪些东西不该被索引」「怎么知道一个文件变了」「谁在什么时候触发」。
> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核；`crates/`、`ee/` 相对旧基准 `0f096c276` 零 diff，本轮为新增篇目）。所有文件路径均相对仓库根目录；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范
> 双视角：本文只讲**索引怎么被造出来**（建库、增量、回收、触发）；**检索侧**（`code_search_query`、`semantic_search` 怎么查、怎么排序、怎么取 top-k）由 [MCP 代码搜索服务](topic-mcp-server.md) 覆盖，本篇仅在「为什么 chunk_tokens 只索引不存储」「为什么 embedding 要二值化」两处一句带过并指向那篇。
> 所有结论均经 `docs/topics/.progress/sr_tools.py` 的 verify 子命令逐条校验（`✗ 0` / `? 0`）；实测项标注「实测 + 时间」，仅读码得出的标注「读码推断、未实测」。

---

## 0. 结论速览

一句话：Tabby 的索引不是「整库重扫」，而是**按 `(corpus, id)` 的增量写**——用 `git` 的 **blob hash** 当「文件是否变化」的判据，用「先 `delete` 再 `add`」的固定写序避免 `failed_chunks_count` 残留，用「`source_id` 是否仍在活跃集合」做整库回收。

| # | 结论 | 说明 |
|---|---|---|
| 1 | **索引是一个共享 tantivy 目录** | 所有 corpus（`code` / `structured_doc`）共用 `<TABBY_ROOT>/index/`，靠 `corpus` 字段区分；schema 只有一份 |
| 2 | **schema 是三层：corpus → document → chunk** | 一个 doc（`id`）配若干 chunk（`chunk_id = "{id}-{n}"`）；doc 级和 chunk 级各有独立的 `attributes` 字段，互不覆盖 |
| 3 | **「增量」的真正判据是 git blob hash** | `SourceFileId = {path, language, git blob hash}`——改一个字节就换 id、该文件重建；一个字节都不改就整体跳过（`require_updates` 返回 false） |
| 4 | **写入顺序必须是「先 delete 再 add」** | 旧 doc 带着上一次的 `failed_chunks_count`，若不先删，新写入的 doc 会继承它并永久被判为「有失败 chunk」→ 每次轮询都重算，增量失效 |
| 5 | **`failed_chunks_count` 只在 >0 时写入** | 字段**存在**即为「有失败 chunk」，`require_updates` 用字段存在性判断，不是判断数值；0 时干脆不写 |
| 6 | **embedding 被二值化成 `embedding_zero_i` / `embedding_one_i`** | 每个 float 按 0.0 分档映射成词项，检索侧用 `ConstScoreQuery` 求交打分（打分细节在 [topic-mcp-server](topic-mcp-server.md)） |
| 7 | **schema 不匹配时整目录删掉重建** | `open` 失败 → `remove_dir_all` → 重新 `open_or_create`；索引是「可重建的派生数据」，不尝试迁移 |
| 8 | **GC 只删「不在活跃 source_id 集合」的整库** | 按 `source_id` 聚合计数，凡不在 `active` 列表就整源删除；GC 不看单个文件 |
| 9 | **两道总闸：embedding 开关 + 分片** | embedding 服务为 `None` 时**所有**索引任务以 `exit_code=-1` 报 `Embedding is disabled`；`>20` 个仓库才按 7 个/片分片轮转 |
| 10 | **5 个阈值过滤「不像代码」的文件** | 单行最长 >300、平均行长 >150、字母数字占比 <0.25、数字占比 >0.5、行数 >100000 —— 任一命中即丢弃该文件，不报错 |
| 11 | **commit 历史被钉在 10000 条** | `MAX_COMMIT_HISTORY_COUNT = 10000`；入库达到该数即停止，GC 侧用同值截断只留最新 |
| 12 | **索引任务是「事件 + cron」双轨** | `SchedulerGitJob` 由事件队列驱动（无任务时空转 5s），索引 GC / pages / ingestion 由 cron 驱动（`@hourly`、`*/10 * * * * *`） |

**适用范围**：`tabby serve`（`--index` 特性）下的代码索引、文档索引、commit 索引、索引 GC 四个后台任务。
**不做什么**：不做跨实例索引同步（索引是本机文件系统）、不做索引压缩/合并策略（tantivy 自行管理 segment）、不做 embedding 模型的在线微调、不做「检索侧」的查询与排序（见 [topic-mcp-server](topic-mcp-server.md)）。

---

## 1. 生产视角：实际怎么用、会得到什么

这一章从「配了仓库」这个用户动作出发，回答四个问题：索引什么时候被拉起来、为什么配了仓库却不出索引、索引落盘后长什么样、改一个字节会发生什么。

- 先给「触发与产物」一览，弄清谁在驱动索引；
- 再讲两道总闸——embedding 开关与分片，这是「配了仓库却不出索引」的两大元凶；
- 然后用「改一个字节」的完整例子走通全流程，最后收一张生产主流程图。

这一章从「配了仓库」这个用户动作出发，先给触发与产物表，再讲两道总闸（为什么配了仓库却不出索引），然后用一个改一个字节的完整例子走通全流程，最后是生产主流程图。

### 1.1 触发与产物一览

这一节回答「索引是被什么拉起来的」。Tabby 的索引没有 HTTP 触发入口，全部由后台任务驱动：一部分走事件队列（有任务即处理，无任务空转），一部分走 cron 表达式（整点级或 10 秒级）。

下表按「你想干什么」列全触发者与产物，是判断「某类索引迟迟没出现」时的第一张对照表。

这一节回答「索引是被什么拉起来的」。Tabby 的索引没有 HTTP 触发入口，全部由后台任务驱动：一部分走事件队列，一部分走 cron 表达式。下表按「你想干什么」列全触发者与产物。

| 你想干什么 | 由谁触发 | 什么时候发生 | 产物 |
|---|---|---|---|
| 让某个 git 仓库可被语义搜索 | `SchedulerGitJob` | 事件队列里有该仓库任务时（约每 10s 检查一次） | `<TABBY_ROOT>/index/` 下新增一批 chunk 文档 |
| 让 `config.toml` 里的 `repositories` 被索引 | `SchedulerGitJob`（cron 分支） | 每小时整点 | `<TABBY_ROOT>/index/` 下新增一批 chunk 文档 |
| 回收已删仓库/已删来源的索引 | `IndexGarbageCollection` | 每小时整点 | 删除不在活跃集合的整个 `source_id` |
| 让 GitHub/GitLab 的 issue、PR、commit、page 入库 | `SchedulerGithubGitlab` / `WebCrawler` / `SyncPageIndexJob` | 每小时（issue/PR/commit）、每 10 秒（page/ingestion） | `structured_doc` corpus 下的文档 |

### 1.2 两道总闸：为什么「配了仓库却不出索引」

**闸一：embedding 服务**。`is_embedding_service_enabled()` 只在环境变量 `TABBY_EMBEDDING_ENABLED` **恰好等于** `yes` 时返回 true，否则 `embedding = None`，进而：

- `code`、`docsearch` 两个 MCP 服务**全部**为 `None`（`serve.rs` 里是 `embedding.zip(index_reader_provider).map(...)`，embedding 为 `None` 时 `zip` 直接给 `None`）；
- 启动日志打一行 `warn!("Embedding service is disabled: MCP semantic_search is not available")`；
- **所有**索引任务返回 `exit_code=-1`，日志写 `Embedding is disabled: <job> is not running`——git / issue / PR / page / crawler / ingestion 六个任务全在这张清单里。

**闸二：分片**。仓库数 **> 20** 时才启用分片：每片 7 个仓库，当前片号由「当前小时数 mod 片数」决定，于是每个分片只处理自己那份。分片由环境变量 `TABBY_INDEX_REPO_IN_SHARD` 触发（非空即启用），否则不分片、每个节点处理全量。

**为什么这样设计**：embedding 是语义检索的唯一前置，且是「启动即一次性」的装配产物，运行时无法补装；与其让任务跑到一半才发现没有 embedding，不如在任务入口统一拦下并写死 `-1` 退出码，运维一眼看出「缺 embedding」而不是「索引变慢了」。**不这样会怎样**：若只拦 MCP 服务不拦后台任务，`CodeIndexer::refresh` 会在没有 embedding 的情况下把每个 chunk 的 embedding 调用全部跳过，产出一堆「正文在、语义空」的 chunk，检索侧静默召回 0 条——比报错更糟。

**失效条件**：`TABBY_EMBEDDING_ENABLED` 写成 `Yes` / `true` / `1` 一律视为关闭（严格字符串比较）；分片依赖「当前小时的 UTC 时间」，若部署里各节点时钟不同步，同一小时窗口内不同节点可能算出不同片号，出现重复处理或漏处理。

### 1.3 索引长什么样：一个共享目录、一个 schema、三层文档

索引侧的所有写入最终落到一个目录、一套 schema。理解「共享目录 + 单 schema + 分层文档」这三个事实，就能解释为什么 `corpus` 是检索侧第一个过滤条件、为什么 `doc` 与 `chunk` 各有一套 `attributes`。

产物是一个目录 `<TABBY_ROOT>/index/`（`TABBY_ROOT` 未设置时默认 `~/.tabby`），里面是标准 tantivy 目录（`meta.json`、`segments_*`）。**一个目录承载所有 corpus**，靠 `corpus` 字段区分。

```
~/.tabby/index/                      ← path::index_dir()
├─ corpus = "code"
│    ├─ doc  id = "repo1:::crates/llama-cpp-server/src/lib.rs"   (字段: corpus, source_id, id, updated_at, attributes)
│    ├─ chunk chunk_id = "<id>-0" … "<id>-3"                     (字段: corpus, source_id, id, chunk_id, chunk_attributes, chunk_tokens)
│    └─ (每个 chunk 一个 doc；id 不变、chunk_id 变)
└─ corpus = "structured_doc"
     ├─ doc  id = "github/owner/repo/issues/123"
     └─ (与 code 同构：doc + chunk 两层)
```

### 1.4 一个完整真实例子：改一个字节会发生什么

以下按源码语义逐步走一遍，**全程为读码推断、未实测**（未起真实仓库压测），文中出现的 blob hash、路径与 id 形态均为示意值，实际取值以你本地 `git` 与仓库为准。

**前置**：`config.toml` 配了 `repositories = ["https://example.com/acme/server.git"]`，`TABBY_EMBEDDING_ENABLED=yes` 已设。

**第 1 步：clone 与 commit 解析**。任务先同步裸仓库，再按配置的 `refs`（缺省 `HEAD`）解析每个 ref 的 commit sha。若解析不到任何 commit，任务直接 `bail!("No valid commits found for repository: ...")` 并返回——**这是「配了仓库但 index 目录里一个 code 文档都没有」的第一排查点**。

**第 2 步：逐文件算 id**。checkout 到该 commit 后遍历工作目录，对每个候选文件算 `SourceFileId`：

```
SourceFileId {
  path:      "crates/llama-cpp-server/src/lib.rs",
  language:  "rust",
  git_hash:  "a3f9c1d0e4b7c2a5f8e9d1b0c3a6f2e5d7a9b0c4"   ← git 对该文件内容算的 blob hash
}
```

`to_index_id` 把它拼成 tantivy 的 `id`：

```
id = "repo1:::crates/llama-cpp-server/src/lib.rs"
```

> 这里用 `:::` 分隔而非路径分隔，正是为了让 `source_file_id_from_id` 能从 id 反解出 `SourceFileId`；分隔符一旦与路径里的 `:` 冲突就会解析错。

**第 3 步：判定要不要重建**。`require_updates` 查两件事实：

1. `is_indexed(corpus, id)` —— 该 `id` 已存在；
2. `!has_failed_chunks(corpus, id)` —— 上次没有失败的 chunk。

两条都成立 → 返回 `false` → 该文件被跳过（可能走一次 `backfill_commit_in_doc_if_needed` 补上 `commit` 属性）。**这就是「增量」的实际效果：没改动的文件不重算 embedding、不重写文档。**

**第 4 步：改动落地**。现在你把 `lib.rs` 里一行 `let x = 1;` 改成 `let x = 2;` 并推了个新 commit：

- blob hash 从 `a3f9c1d…` 变成 `7c4b2e9…`，`SourceFileId` 整体不同；
- 该文件的 `id` 不变（id 只含 path，不含 hash），所以 tantivy 里还是同一个 doc；
- `require_updates` 这次返回 true → `build` 重算 → **先 `delete(id)` 再 `add`**。

**为什么必须先删再加**：tantivy 的 `delete` 是「按 term 标记删除」，不删的话新 doc 会和旧 doc 同时可被检索到，且旧 doc 携带的 `failed_chunks_count` 会继续存在。若反过来「先 add 再 delete」，删除按 `id` 命中会把**刚写入的新 doc 一起删掉**——先删后加是把「删除作用在旧版本」这一时序钉死的唯一稳妥写法。

**第 5 步：切分与 embedding**。`chunks()` 按语言配置选切分器（`code` 走 `CodeSplitter`，未知语言走 `TextSplitter`），`chunk_size` 缺省 512；每个 chunk 算出 `start_line`（用累计 offset 反查行号），正文被改写为

```
 ```crates/llama-cpp-server/src/lib.rs
<chunk 正文>
```
```

再交给 `build_binarize_embedding_tokens`：embedding 向量的每个分量按 `<= 0.0` 还是 `> 0.0` 分档，生成词项 `embedding_zero_i` / `embedding_one_i`（`i` 为维度序号），写入只索引、**不存储**的 `chunk_tokens` 字段。检索时靠 `ConstScoreQuery` 求交，命中越多分越高——这解释了为什么这个字段「不存储」：它只用于被匹配，不需要被取回。

**第 6 步：失败计数与提交**。`build_chunks` 里每个 chunk 是并发执行的，任何一次 embedding 失败都会向通道发一个信号，`build` 在末尾收到失败数后**只在 `>0` 时**写 `failed_chunks_count`。随后 `Indexer::commit` 落盘。**若失败数为 0**，字段根本不写；下一轮 `has_failed_chunks` 返回 false，该 doc 被视为「健康」，增量判定重新生效。

**第 7 步：你看得到的结果**。索引目录变大、`updated_at` 前进。下面这条命令是「自检探针」，本轮**未实际执行**，供你在自己环境里复现上面的第 3 步：

```bash
# 用 tabby-index-cli 直接看索引（不依赖服务是否在跑）
cargo run --bin tabby-index-cli -- inspect \
  --index-dir "$HOME/.tabby/index" \
  --corpus code --id "repo1:::crates/llama-cpp-server/src/lib.rs"
# 期望：打出该 doc 的 chunk 数与 chunk_attributes（含 body / git_url / language / filepath）
```

> `tabby-index-cli` 的参数与子命令见 [命令行参数与子命令](topic-cli-args-subcommands.md)；本篇只关心它作为「验证索引侧产物」的探针。

### 1.5 生产主流程图

下图是索引侧的主流程，从触发层到写盘再到回收层。两条总闸（embedding 开关、分片判定）在流程最前，任何一条不通过都不会产生索引；写入侧的「先 delete 再 add」与「失败计数只在 >0 时写」是流程图里最容易被忽略却最关键的两个节点。

```mermaid
flowchart TB
    subgraph TRIG["触发层"]
        E1["仓库事件进队列"] --> L["后台主循环<br/>每 10s 检查一次"]
        C1["@hourly 整点"] --> L
        C2["*/10 * * * * * 每 10s"] --> L
    end

    L --> G{"两道总闸"}
    G -->|"embedding 服务缺失"| X["exit_code = -1<br/>Embedding is disabled"]
    G -->|"分片判定<br/>>20 个仓库才分片"| S{"该仓库在本片？"}
    S -->|"否"| SKIP["跳过本轮"]
    S -->|"是"| R["同步裸仓库<br/>按 refs 解析 commit"]

    R --> RC{"解析到 commit？"}
    RC -->|"否"| ERR["报错并返回<br/>该仓库不产出任何索引"]
    RC -->|"是"| CH["checkout 到 commit<br/>遍历文件"]

    CH --> FL{"is_valid_file<br/>五个阈值全过？"}
    FL -->|"否"| DROP["静默丢弃该文件"]
    FL -->|"是"| ID["算 SourceFileId<br/>path + language + blob hash"]

    ID --> JU{"require_updates<br/>已索引且无失败 chunk？"}
    JU -->|"是"| BAK["只补 commit 属性<br/>不重算 embedding"]
    JU -->|"否"| BLD["切 chunk<br/>算 embedding 并二值化<br/>统计失败 chunk 数"]

    BLD --> W["先 delete(id)<br/>再 add 新 doc + chunks"]
    BAK --> W2["commit 落盘"]
    W --> W2

    subgraph GC["回收层（@hourly）"]
        GA["取当前活跃 source_id 集合"] --> GB["按 source_id 聚合计数"]
        GB --> GC2{"source_id 不在活跃集合？"}
        GC2 -->|"是"| GDEL["整源删除"]
        GC2 -->|"否"| GKEEP["保留"]
    end

    W2 --> DONE["索引就绪<br/>检索侧可用"]
    GKEEP --> DONE
    GDEL --> DONE
```

---

## 2. 开发视角：当前代码怎样实现

这一章从实现地图开始，按「先静态结构、后动态行为」的顺序展开：

- 先讲 schema 与 id 形态（§2.1、§2.2），这是理解一切的静态骨架；
- 再给完整调用链的三段式（§2.3），把「一次索引」从触发到提交讲透；
- 随后补触发方式（§2.4）、结构化文档侧分工（§2.5）、一次写入的时序图（§2.6）；
- 最后集中列出必须保持的规则（§2.7）与可配项（§2.8）。

这一章从实现地图开始，先讲 schema 与 id 形态，再给完整调用链的三段式（主流程图 → 编号讲解 → 锚点表），随后补触发方式、结构化文档侧分工、一次写入的时序图，最后集中列出必须保持的规则与可配项。

### 2.0 实现地图

索引侧横跨三个 crate：`tabby-common` 提供 schema、路径与开关，`tabby-index` 提供写入/增量/GC 的核心逻辑，`ee/tabby-webserver` 提供触发调度。下图按数据流方向画了模块依赖，箭头是「被谁使用」而非「谁调用谁」。

```mermaid
flowchart LR
    subgraph COMMON["tabby-common"]
        SCH["index/mod.rs<br/>IndexSchema + 字段常量<br/>binarize_embedding / *_query 构造器"]
        CODEQ["index/code/mod.rs<br/>code 字段常量 / language_query"]
        PATH["path.rs<br/>index_dir / repositories_dir"]
        CONF["config.rs<br/>is_embedding_service_enabled"]
    end

    subgraph INDEX["tabby-index"]
        IXR["indexer.rs<br/>TantivyDocBuilder / Indexer<br/>IndexGarbageCollector / iter_ids"]
        TU["tantivy_utils.rs<br/>open_or_create_index"]
        CIMPL["code/index.rs<br/>index_repository / add_changed_documents<br/>require_updates / is_valid_file"]
        CIMOD["code/mod.rs<br/>CodeIndexer::refresh / CodeBuilder"]
        IQR["code/repository.rs<br/>sync_repository / resolve_commits / checkout"]
        INTEL["code/intelligence.rs<br/>chunks / compute_source_file"]
        SID["code/intelligence/id.rs<br/>SourceFileId"]
        TY["code/types.rs<br/>to_index_id"]
        SDP["structured_doc/public.rs<br/>StructuredDocState / sync / GC"]
        LIB["lib.rs<br/>run_index_garbage_collection"]
    end

    subgraph EE["ee/tabby-webserver"]
        MOD["background_job/mod.rs<br/>BackgroundJobEvent / start 主循环<br/>calculate_current_shard"]
        GITJ["background_job/git.rs<br/>SchedulerGitJob::run / cron"]
        GCJ["background_job/index_garbage_collection.rs"]
        INJ["background_job/index_ingestion.rs"]
        PJ["background_job/index_pages.rs"]
        CJ["background_job/index_commits.rs"]
        EMB["service/embedding.rs<br/>EmbeddingServiceImpl::embed"]
    end

    SCH --> IXR
    CIMOD --> CIMPL
    CIMPL --> INTEL
    INTEL --> SID
    CIMPL --> TY
    IXR --> TU
    PATH --> IXR
    CONF --> MOD
    MOD --> GITJ
    GITJ --> CIMOD
    MOD --> GCJ
    MOD --> INJ
    MOD --> PJ
    MOD --> CJ
    GCJ --> LIB
    LIB --> IXR
    EMB --> IXR
    SDP --> IXR
```

### 2.1 三层 schema：corpus → document → chunk

`IndexSchema::new` 一次性声明 9 个字段，前 6 个属 doc 级，后 3 个属 chunk 级：

| 层 | 字段 | 类型与标志 | 为什么这么设 |
|---|---|---|---|
| doc | `corpus` | STRING，`FAST` + `STORED` | 整库筛选的顶层分区键；FAST 让它能做等值 term 过滤而不用取存储 |
| doc | `source_id` | STRING，`FAST` + `STORED` | GC 的聚合键：按它 term-agg 就能算出「哪个来源还剩几个 doc」 |
| doc | `id` | STRING，`STORED` | 唯一键。`delete` 和 `add` 都靠它精确定位 |
| doc | `updated_at` | DATE，`INDEXED` + `STORED` | 时间范围查询（`doc_indexed_after`）用它做 `RangeQuery` |
| doc | `attributes` | JSON，stored + fast + indexed（raw tokenizer，`Basic` 记录，开 fieldnorms） | doc 级元数据：`commit`、`author_email` 这类可按 `attributes.xxx` 精确检索 |
| doc | `failed_chunks_count` | u64，`INDEXED` + `FAST` + `STORED` | 「该 doc 上次有没有 chunk 失败」的落盘标志；判断只看字段存在性 |
| chunk | `chunk_id` | STRING，`FAST` + `STORED` | 与 `chunk_id` 是否存在，共同区分「doc 文档」和「chunk 文档」 |
| chunk | `chunk_attributes` | JSON，stored + indexed（raw，`Basic`，fieldnorms） | chunk 级元数据：`body`、`git_url`、`filepath`、`language`、`start_line` |
| chunk | `chunk_tokens` | STRING，**仅 STRING** | 二值化 embedding 的词项。只索引不存储——它只被匹配，从不被取回 |

**为什么 doc 级和 chunk 级各有一套 attributes**：doc 的 attributes 描述「这个文档是谁」，chunk 的 attributes 描述「这一片是什么」。检索需要按 chunk 排序（body/git_url/filepath 都在 chunk 上），但删除和增量判定要按 doc 做（`id` 在 doc 上）。若只有一套，就无法同时满足「按 chunk 检索」和「按 doc 增删」。

**怎么区分 doc 文档与 chunk 文档**：`doc_query` 用 `MustNot(Exists(chunk_id))` 显式排除 chunk；`doc_query_with_chunks` 则不排除，用来一次性命中 doc 及其全部 chunk（`delete` 正是用它删干净）。

### 2.2 数据模型与 id 形态

「文件身份」与「tantivy 文档键」是两套东西，却由同一个 `SourceFileId` 打通。先讲清三种 id 的形态，再给出实现细节，重点是「为什么 id 里不含 hash」——这是增量写与 GC 对账的共同支点。

「文件身份」与「tantivy 文档键」是两套东西，却由同一个 `SourceFileId` 打通。这里先讲清三种 id 的形态与「为什么 id 里不含 hash」，再展开实现细节。

| 概念 | 形态 | 含义 |
|---|---|---|
| `SourceFileId` | `{ path, language, git_hash }`，`to_string` 为 serde_json 序列化 | 「文件身份」：path + 语言 + git blob hash |
| `SourceCode` 的 `id` | `"{source_id}:::{source_file_id}"` | tantivy 里的 doc `id` |
| chunk `chunk_id` | `"{id}-{chunk_idx}"` | chunk 级唯一键，`chunk_idx` 从 0 起 |
| `structured_doc` 的 `id` | `"{source}/{id}"`（如 `github/owner/repo/issues/123`） | 文档侧沿用同一套三层 schema |

`SourceFileId` 的实现细节：`git_hash` 由 `git2::Oid::hash_file` 按 blob 内容算出——**纯内容哈希，不含路径、不含修改时间**。`TryFrom<&Path>` 要求三件事同时成立：是常规文件、有扩展名、且扩展名对应的语言在受支持列表内；任一不成立返回 `Err`，该文件被上游当成「不算有效源文件」直接跳过（读文件失败也会 `warn!` 后跳过）。

### 2.3 一次索引调用的完整调用链（三段式）

#### 2.3.1 主流程图

```mermaid
flowchart TB
    A["后台任务决定处理某个仓库"] --> B["同步裸仓库<br/>按 refs 解析 commit 列表"]
    B --> C{"有 commit 吗？"}
    C -->|"否"| E0["报错返回"]
    C -->|"是"| D["逐个 checkout 到 commit"]
    D --> W["遍历目录，取每 100 个文件一批"]
    W --> J["对每个文件：算 SourceFileId → to_index_id"]
    J --> U{"require_updates？"}
    U -->|"已索引且无失败 chunk"| F["只补 commit 属性"]
    U -->|"需要更新"| V{"is_valid_file 五阈值？"}
    V -->|"不通过"| G["跳过该文件"]
    V -->|"通过"| H["CodeBuilder::build<br/>切 chunk + 算 embedding + 二值化<br/>统计失败 chunk 数"]
    H --> I["先 delete(id) 再 add"]
    I --> K["buffer_unordered 并发提交"]
    K --> L["Indexer::commit"]
    F --> L
    L --> M["回收：仓库 GC + 全库 GC"]
```

#### 2.3.2 编号白话讲解

1. **入口在后台任务，不在 HTTP 层。** 没有任何「请求触发索引」的接口——索引只由后台任务触发（事件队列或 cron）。所以「点了按钮却不出索引」要先看任务是不是根本没跑，而不是查 HTTP 日志。
2. **同步与解析分两步。** 先确保本地裸仓库与远端一致，再按 `refs` 解析 commit。**解析不到 commit 就直接报错返回**，不 clone、不遍历、不写任何文档。这是最常见的「静默不索引」形态：任务报错了但索引目录一个字节没变。
3. **逐 commit checkout。** 对 `(ref, sha)` 对逐个 checkout，然后 `Walk::new(dir)` 遍历该 commit 的完整文件树。索引的是 **commit 时刻的文件状态**，不是工作区当前状态。
4. **每 100 个文件一批。** 遍历结果按 100 个一组喂给 `add_changed_documents`，控制单批内存与并发度。
5. **每个文件先算身份再谈更新。** `compute_source_file_id` 给出 `{path, language, git_hash}`，`to_index_id` 拼成 `{source_id}:::{source_file_id}` 作为 tantivy `id`。**id 不含 hash**——所以内容变了 id 不变，这为「按 id 先删后加」提供了稳定键。
6. **增量判定只看两件事。** 已索引 **且** 无失败 chunk → 不需要更新。此时若 doc 缺 `commit` 属性，会走一次「补属性」：先 `delete_doc`（只删 doc 文档，不碰 chunk），再 `add` 一个带 commit 属性的新 doc。补属性本身也重新过一遍 `is_valid_file`，不通过就不补。
7. **五个阈值在判定之后才筛。** 顺序是「先算身份、再判更新、再筛有效性」，所以一个超过阈值的大文件即便从未索引过，也只会被跳过而不报错。
8. **build 是「文档级」的。** `CodeBuilder::build` 内部：读文件内容（读不到就 `bail!`）→ 逐 chunk 组装 `chunk_attributes`（`body`、`git_url`、`filepath`、`language`，且仅当切片后长度不等于原文件长度时才加 `start_line`）→ 把正文包成围栏代码块算 embedding → 二值化成词项。最后统一产出一个 doc（含 `id`/`source_id`/`corpus`/`attributes`/`updated_at`）加一串 chunk。
9. **embedding 缺失是「跳过」而非「失败」。** 构建 chunk 前先看 embedding 服务，`None` 时 `warn!` 后 `bail!`，该文件整体不产出；这与「某个 chunk 算 embedding 失败」是两回事——后者会计入 `failed_chunks_count`。
10. **先删后加是硬约束。** `add_changed_documents` 里对每个待写 id 先 `delete(&id)` 再进缓冲队列 `add`。理由见 1.4 第 4 步：先加后删会连新 doc 一起删掉；不删则旧 doc 的 `failed_chunks_count` 残留，导致该 doc 永远被判为「需要更新」，增量彻底失效。
11. **并发提交 + 显式 commit。** `buffer_unordered` 上限取 `max(parallel*4, 64)`，最后 `Indexer::commit` 落盘。tantivy 的写入是「commit 才可见」，所以任务中途崩掉等于本轮没写。
12. **回收分两层。** 仓库层：`CodeIndexer::garbage_collection` 用 `iter_ids` 枚举本 source 的 id，反解 `source_file_id`，用 `check_source_file_id_matched` 校验「用 blob hash 重建身份是否等于索引里存的」——不等就说明文件已被 `git rm` 或改动，删掉；仓库级 `garbage_collection` 还负责删掉仓库本身遗留的临时工作目录。**注意它不 checkout**：只靠 blob id 判断，避免把索引仓库 checkout 到某个历史 commit。全库层：`run_index_garbage_collection` 按 `source_id` 聚合，凡不在活跃集合就整源删。
13. **失败计数只在 >0 时写。** `build` 末尾统计并发 chunk 的失败数，`>0` 才 `add_u64(field_failed_chunks_count, n)`。这个「只在异常时写」的约定是整个增量体系的支点：它让「字段存在」等价于「有失败」。

#### 2.3.3 锚点表

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1 | 后台任务主循环：取下一个待执行任务，空转 5s | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` |
| 2 | 分片判定：仓库数 >20 才按 7 个/片轮转 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `calculate_current_shard` `+0` |
| 3 | 是否处理某仓库 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `should_process_repository` `+0` |
| 4 | git 任务入口：`CodeIndexer::refresh` 后再刷 commit 索引 | `ee/tabby-webserver/src/service/background_job/git.rs` · `impl SchedulerGitJob` · `run` `+0` |
| 5 | git 任务 cron：合并 `config.toml` 的 `repositories` 与 DB 仓库列表 | `ee/tabby-webserver/src/service/background_job/git.rs` · `impl SchedulerGitJob` · `cron` `+0` |
| 6 | 编排：同步仓库 → 索引 → 回收 | `crates/tabby-index/src/code/mod.rs` · `impl CodeIndexer` · `refresh` `+0` |
| 7 | 同步裸仓库 | `crates/tabby-index/src/code/repository.rs` · `sync_repository` `+0` |
| 8 | 解析 commit（解析不到即报错返回） | `crates/tabby-index/src/code/repository.rs` · `resolve_commits` `+0` |
| 9 | checkout 到指定 commit | `crates/tabby-index/src/code/repository.rs` · `checkout` `+0` |
| 10 | 遍历 commit 文件树、每 100 个文件一批 | `crates/tabby-index/src/code/index.rs` · `index_repository` `+0` |
| 11 | 算 `SourceFileId`（path + language + blob hash） | `crates/tabby-index/src/code/intelligence.rs` · `impl CodeIntelligence` · `compute_source_file_id` `+0` |
| 12 | `SourceFileId` 结构定义 | `crates/tabby-index/src/code/intelligence/id.rs` · `SourceFileId` `+0` |
| 13 | blob hash 重建身份后与索引里存的对账 | `crates/tabby-index/src/code/intelligence.rs` · `impl CodeIntelligence` · `check_source_file_id_matched` `+0` |
| 14 | 计算 `SourceCode`（含五指标与 tags） | `crates/tabby-index/src/code/intelligence.rs` · `impl CodeIntelligence` · `compute_source_file` `+0` |
| 15 | `SourceCode` → `{source_id}:::{source_file_id}` | `crates/tabby-index/src/code/types.rs` · `impl SourceCode` · `to_index_id` `+0` |
| 16 | 增量判定：已索引且无失败 chunk 即跳过 | `crates/tabby-index/src/code/index.rs` · `require_updates` `+0` |
| 17 | 缺失 `commit` 属性时先删 doc 再补 | `crates/tabby-index/src/code/index.rs` · `backfill_commit_in_doc_if_needed` `+0` |
| 18 | 五阈值有效性过滤 | `crates/tabby-index/src/code/index.rs` · `is_valid_file` `+0` |
| 19 | 单行最长阈值（300） | `crates/tabby-index/src/code/index.rs` · `Const:MAX_LINE_LENGTH_THRESHOLD` `+0` |
| 20 | 平均行长阈值（150） | `crates/tabby-index/src/code/index.rs` · `Const:AVG_LINE_LENGTH_THRESHOLD` `+0` |
| 21 | 字母数字占比下限（0.25） | `crates/tabby-index/src/code/index.rs` · `Const:MIN_ALPHA_NUM_FRACTION` `+0` |
| 22 | 数字占比上限（0.5） | `crates/tabby-index/src/code/index.rs` · `Const:MAX_NUMBER_FRACTION` `+0` |
| 23 | 行数上限（100000） | `crates/tabby-index/src/code/index.rs` · `Const:MAX_NUMBER_OF_LINES` `+0` |
| 24 | 组装 chunk 元数据（body/git_url/filepath/language/start_line） | `crates/tabby-index/src/code/mod.rs` · `impl CodeBuilder` · `build_chunk_attributes` `+0` |
| 25 | embedding → 二值化词项 | `crates/tabby-index/src/code/mod.rs` · `build_binarize_embedding_tokens` `+0` |
| 26 | 产出 doc + chunks，统计失败 chunk 数 | `crates/tabby-index/src/indexer.rs` · `impl TantivyDocBuilder` · `build` `+0` |
| 27 | 逐 chunk 组装并 spawn 计算 | `crates/tabby-index/src/indexer.rs` · `impl TantivyDocBuilder` · `build_chunks` `+0` |
| 28 | 写入 doc 与 chunk 文档 | `crates/tabby-index/src/code/index.rs` · `add_changed_documents` `+0` |
| 29 | 先按 id 删除旧 doc 及其全部 chunk | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `delete` `+0` |
| 30 | 写入新文档 | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `add` `+0` |
| 31 | 落盘 | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `commit` `+0` |
| 32 | 判断某 id 是否已索引 | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `is_indexed` `+0` |
| 33 | 判断某 id 是否有失败 chunk | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `has_failed_chunks` `+0` |
| 34 | 仓库层回收：按 blob hash 对账后删 | `crates/tabby-index/src/code/index.rs` · `garbage_collection` `+0` |
| 35 | 枚举某 source 下全部 doc id | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `iter_ids` `+0` |
| 36 | 只删 doc 文档、保留 chunk | `crates/tabby-index/src/indexer.rs` · `impl Indexer` · `delete_doc` `+0` |
| 37 | 全库 GC 编排（活跃集合 + 三个 GC） | `ee/tabby-webserver/src/service/background_job/index_garbage_collection.rs` · `run` `+0` |
| 38 | 全库 GC 入口封装 | `crates/tabby-index/src/lib.rs` · `run_index_garbage_collection` `+0` |
| 39 | 按 `source_id` 聚合计数后删非活跃源 | `crates/tabby-index/src/indexer.rs` · `impl IndexGarbageCollector` · `garbage_collect` `+0` |
| 40 | 按 `source_id` 整源删除 | `crates/tabby-index/src/indexer.rs` · `impl IndexGarbageCollector` · `delete_by_source_id` `+0` |
| 41 | 仓库工作目录层的回收 | `crates/tabby-index/src/code/repository.rs` · `garbage_collection` `+0` |
| 42 | 切 chunk（code 走 CodeSplitter，未知语言走 TextSplitter） | `crates/tabby-index/src/code/intelligence.rs` · `impl CodeIntelligence` · `chunks` `+0` |

### 2.4 谁在什么时候触发：cron 与事件双轨

| 任务 | 触发方式 | 前置门禁 | 缺 embedding 时 |
|---|---|---|---|
| `SchedulerGitJob`（代码 + commit） | 事件队列；队列空则睡 5s | `SourceId` 非空 + 分片判定 | `exit_code=-1`，`Embedding is disabled: …git job…` |
| `SchedulerGithubGitlab`（issue / PR / commit） | 事件队列 | 队列有待处理任务时（约每 10s 检查一次） | `structured_doc` corpus 下新增 issue/PR/commit 文档 |
| `WebCrawler` | 事件队列 | 队列有待处理任务时（约每 10s 检查一次） | `structured_doc` corpus 下新增 web 抓取文档 |
| `SyncPageIndexJob` | `@hourly` | 每小时整点 | `structured_doc` corpus 下新增 page 文档 |
| `SyncIngestionIndexJob` | `*/10 * * * * *`（每 10 秒） | 额外要求 `should_ingest()` 为 true（否则 cron 直接返回 false） | `structured_doc` corpus 下新增 ingested 文档 |
| `IndexGarbageCollection` | `@hourly` | 收集各 `SourceId` 的活跃 id 集合 | 不依赖 embedding（可正常跑） |
| `HourlyJob` / `DailyJob` | `@hourly` / `@daily` | 无 | — |

**为什么 `@hourly` 的任务也要过 embedding 闸**：它们同样会产出语义 chunk，只是触发频率低。若漏拦，`SyncPageIndexJob` 会在没有 embedding 的情况下把 page 文档写成「正文在、语义空」的 chunk。

**为什么 GC 不过闸**：GC 是纯 tantivy 读写，不调用 embedding 模型；让它不受闸约束，才能在「embedding 服务坏了」时仍然把已删仓库的索引清掉，避免磁盘无限增长。

**为什么 ingestion 是 10 秒级**：ingestion 是「用户上传文档」这类需要近实时可见的操作，其余都是低频同步；同一主循环里按 cron 表达式分派，10 秒级的只有它一个。

### 2.5 结构化文档侧：`presync` 与 `sync` 的分工

结构化文档（issue / PR / commit / page / ingested / web）复用同一套三层 schema，但把「要不要更新」拆成两个函数，便于区分「同步」与「补写」两种语义：

- `presync`：先判断是否已被标记删除（是则删并返回 false），再判断「索引时间晚于 `updated_at` 且无失败 chunk」——成立则跳过。这是 `run` 里 `presync(source_id, item)` **且** `sync(source_id, item)` 同时为真才写的依据。
- `sync`：内部再调 `require_updates`（考虑 `should_skip`、`should_backfill`，以及 commit 类型已存在 doc 则视为无需更新）；需要更新时 `build` → **先 `delete(id)`** → `buffer_unordered`（上限 `max(parallel*2, 32)`）→ `add`。
- `should_backfill`：issue / PR 缺 `author_email` 时返回 true，触发一次「重新写入以补属性」。

**失效条件**：`presync` 的跳过判据依赖 `doc_indexed_after` 用 `updated_at` 做 `RangeQuery`。若某条数据在入库时被写入了错误的 `updated_at`（早于实际修改时间），后续修改会一直被判为「索引比内容新」而跳过，表现为「改了 issue 但检索结果不变」。

### 2.6 开发实现图：一次写入在 tantivy 里的形态

上一节的调用链是横向的「任务 → 写盘」；这张时序图是纵向的「一次写入」：`Indexer::add` 内部如何调 `TantivyDocBuilder::build`、如何并发算 chunk embedding、以及为什么「commit 前不可见」。理解这张图能解释「任务崩掉为什么等于本轮没写」。

```mermaid
sequenceDiagram
    participant T as 后台任务
    participant I as Indexer
    participant W as TantivyIndexWriter
    participant D as TantivyDocBuilder
    participant E as Embedding 服务

    T->>I: add(index_id, source_id, corpus, attributes, doc_builder)
    I->>W: 打开 writer
    I->>D: build(index_id)
    D->>D: 写 doc 主字段<br/>id / source_id / corpus / attributes / updated_at
    par 每个 chunk 并发
        D->>E: embed(围栏包裹的正文)
        E-->>D: 向量
        D->>D: binarize → embedding_zero_i / embedding_one_i
        D->>D: 写 chunk 字段<br/>chunk_id / chunk_attributes / chunk_tokens
    end
    D-->>I: (doc, chunks, failed_count)
    I->>I: failed_count > 0 时<br/>add_u64(failed_chunks_count, n)
    I->>W: 先 delete(id) 再 index(doc + chunks)
    T->>I: commit()
    I->>W: writer.commit()
    W-->>T: 落盘（commit 前不可见）
```

### 2.7 分支与必须保持的规则

这一节把「删了注释就会被人改错」的硬约束集中成表。每条都写成「规则 / 为什么 / 破坏后现象」，因为索引侧的多数故障表现为「静默不生效」而非报错：写序错、失败计数错、id 形态错，三者都不抛异常，只能靠对规则的坚持来防。

- 「先 delete 再 add」与「失败计数只在 >0 时写」是增量体系的两大支点，改动它们等于重建索引语义；
这一节把「删了注释就会被人改错」的硬约束集中成表。每条都写成「规则 / 为什么 / 破坏后现象」，因为索引侧的多数故障都表现为「静默不生效」而非报错：写序错、失败计数错、id 形态错，三者都不抛异常。

| 规则 | 为什么 | 破坏后会怎样 |
|---|---|---|
| 先 `delete` 再 `add` | 删除按 `id` 命中；先加后删会把新 doc 一起删掉 | 本轮写入静默消失，索引看起来「没生效」 |
| `failed_chunks_count` 只在 >0 时写 | 「字段存在」即「有失败」，是增量判定的支点 | 若写成 0 也写，则 `has_failed_chunks` 恒真，每个 doc 每轮都重算，增量退化为全量 |
| `id` 不含 blob hash | 让「内容变了」成为原地更新而非新增 | 若把 hash 编进 id，则改一行就留一堆旧 id，GC 侧对不上账，索引只增不缩 |
| `chunk_tokens` 只索引不存储 | 词项只用于匹配，取回无意义 | 若开启 `STORED`，目录体积随 chunk 数线性膨胀而无收益 |
| 阈值不通过只跳过不报错 | 生成文件（minified js、lock 文件、二进制）本就不可索引 | 若改成报错，单个 lock 文件就能让整个仓库索引任务失败 |
| GC 按 `source_id` 整源删 | 单文件级删除要靠 blob hash 对账，成本高且易漏 | 若改成逐文件删，需要频繁 `iter_ids` 全量扫描，索引规模大时 GC 成为瓶颈 |
| schema 不匹配即删目录重建 | 索引是可重建派生数据 | 若尝试迁移旧 segment，会引入版本兼容矩阵，而收益只是省一次重建 |
| commit 历史上限 10000 | 控制单仓库 commit 文档规模 | 若取消上限，大型仓库的 commit 文档会挤爆索引并拖慢 GC（GC 侧同样按 10000 截断） |

### 2.8 配置与环境变量

索引侧真正可配的项很少：两个环境变量、一个根目录、一个配置文件段，其余阈值（分片阈值、commit 上限、五阈值）全是硬编码常量。调「不出索引」问题时，可配项只有这几个入口，别去改阈值常量。

- `TABBY_EMBEDDING_ENABLED` 是全索引面的一号开关，写法不严格就会「静默关闭」；
索引侧真正可配的项很少：两个环境变量、一个根目录、一个配置文件段，其余阈值全是硬编码常量。这一点很重要——调「不出索引」问题时，可配项只有这几个入口，别去改阈值常量。

| 名称 | 作用 | 生效条件 |
|---|---|---|
| `TABBY_EMBEDDING_ENABLED` | 决定 embedding 服务是否装配，进而决定 code/docsearch MCP 与全部索引任务 | **必须恰好等于 `yes`**；其它值一律视为关闭 |
| `TABBY_INDEX_REPO_IN_SHARD` | 启用仓库分片（7 个/片，按小时轮转） | 非空 **且** 仓库数 > 20 才实际分片 |
| `TABBY_ROOT` | 根目录，索引落在 `<TABBY_ROOT>/index` | 未设置时默认 `~/.tabby` |
| `repositories`（`config.toml`） | cron 侧的仓库来源，与 DB 仓库列表合并去重 | 与 DB 仓库合并，`name` 缺省用 `git_url` |
| 分片阈值 20、每片 7 | 仓库数超过 20 才分片 | 硬编码常量，不可配 |
| `MAX_COMMIT_HISTORY_COUNT = 10000` | commit 文档入库上限与 GC 保留量 | 硬编码常量，不可配 |

---

## 3. 验证、缺口与后续修改

这一章做三件事：把正文每条结论回核到源码（§3.1）、列出关键文件清单（§3.2）、把「现象 → 原因 → 排查落点」（§3.3）与「已知缺口」（§3.4）「修改联动」（§3.5）收口，供后续维护者定位与跟进。

- 实测与读码推断严格分开：凡未起真实环境验证的一律进 §3.4，不冒充「已回核」；
这一章做三件事：把正文每条结论回核到源码（§3.1）、列出关键文件清单（§3.2）、把「现象 → 原因 → 排查落点」与「已知缺口」「修改联动」收口，供后续维护者定位与跟进。

### 3.1 代码回核记录

本节的每行对应一条正文结论，标注了回核位置与读到的关键源码片段。全部为读码回核；未做生产环境实测的部分已单独列在 §3.4，不与这里混写，遵守「实测与推断分开」的契约。

- 每行给出「结论 / 回核方式 / 结果」三列，结果列写读到的关键源码片段，便于二次核对；
本节的每行对应一条正文结论，标注了回核位置与读到的关键源码片段。全部为读码回核；未做生产环境实测的部分已单独列在 §3.4，不与这里混写。

| 结论 | 回核方式 | 结果 |
|---|---|---|
| 索引目录是 `index_dir()` | 读 `crates/tabby-common/src/path.rs` · `index_dir` `+0` | ✅ `tabby_root().join("index")`，与 `repositories_dir()` 平级 |
| embedding 开关键是严格字符串比较 | 读 `crates/tabby-common/src/config.rs` · `is_embedding_service_enabled` `+0` | ✅ `.filter(|x| x == "yes")` |
| embedding 缺失时 MCP 报 warn | 读 `crates/tabby/src/serve.rs` · `api_router` `+105` | ✅ `warn!("Embedding service is disabled: MCP semantic_search is not available")` |
| 先删后加的写序 | 读 `crates/tabby-index/src/code/index.rs` · `add_changed_documents` `+0` | ✅ `delete(&id)` 在 `buffer_unordered` 之前；源码注释说明「否则 failed_chunks_count 残留」 |
| `failed_chunks_count` 只在 >0 时写 | 读 `crates/tabby-index/src/indexer.rs` · `impl TantivyDocBuilder` · `build` `+0` | ✅ `failed_count > 0` 才 `add_u64` |
| 二值化分档以 0.0 为界 | 读 `crates/tabby-common/src/index/mod.rs` · `binarize_embedding` `+0` | ✅ `<= 0.0` → `embedding_zero_{i}`，否则 `embedding_one_{i}` |
| 分片阈值 20、每片 7 | 读 `ee/tabby-webserver/src/service/background_job/mod.rs` · `calculate_current_shard` `+0` | ✅ 仓库数 > 20 才分片；`chunk_size = 7` |
| commit 历史上限 10000 | 读 `ee/tabby-webserver/src/service/background_job/index_commits.rs` · `garbage_collection` `+0` | ✅ `MAX_COMMIT_HISTORY_COUNT = 10000`，入库 `count >= 10000` 即停 |
| ingestion 的 cron 表达式 | 读 `ee/tabby-webserver/src/service/background_job/index_ingestion.rs` · `impl SyncIngestionIndexJob` · `cron` `+0` | ✅ `"*/10 * * * * *"`，且先过 `should_ingest()` |
| schema 不匹配删目录重建 | 读 `crates/tabby-index/src/tantivy_utils.rs` · `open_or_create_index` `+0` | ✅ `open` 失败 → `remove_dir_all` → 重新创建 |
| chunk_size 缺省 512 | 读 `crates/tabby-index/src/code/intelligence.rs` · `impl CodeIntelligence` · `chunks` `+0` | ✅ `unwrap_or(CHUNK_SIZE)`，`CHUNK_SIZE = 512` |

### 3.2 关键文件清单

索引侧横跨 `tabby-common`（schema/路径/开关）、`tabby-index`（写入/增量/GC）、`ee/tabby-webserver`（触发调度）三层。这张清单按职责列出每个文件与其关键符号，是「从结论反查代码」的入口。

- 若某符号不在清单里，说明它不是本篇的主线，去对应 crate 目录按名搜索即可；

| 文件 | 关键符号 | 职责 |
|---|---|---|
| `crates/tabby-common/src/index/mod.rs` | `IndexSchema`、`binarize_embedding`、`embedding_tokens_query`、`doc_query`、`doc_has_failed_chunks` | schema 单一来源 + 全部查询构造器 |
| `crates/tabby-common/src/index/code/mod.rs` | `code_search_query`、`language_query` | 代码检索侧字段常量与查询（详见 [topic-mcp-server](topic-mcp-server.md)） |
| `crates/tabby-common/src/path.rs` | `index_dir`、`repositories_dir` | 索引与仓库落盘路径 |
| `crates/tabby-index/src/indexer.rs` | `TantivyDocBuilder`、`Indexer`、`IndexGarbageCollector` | 写入编排、tantivy 读写、整源 GC |
| `crates/tabby-index/src/code/index.rs` | `index_repository`、`add_changed_documents`、`require_updates`、`is_valid_file` | 代码侧增量主逻辑与阈值 |
| `crates/tabby-index/src/code/intelligence.rs` | `chunks`、`compute_source_file_id`、`check_source_file_id_matched` | 切分、身份计算与对账 |
| `crates/tabby-index/src/code/intelligence/id.rs` | `SourceFileId` | 文件身份（path + language + blob hash） |
| `crates/tabby-index/src/code/types.rs` | `SourceCode`、`to_index_id` | `id` 形态 `{source_id}:::{source_file_id}` |
| `crates/tabby-index/src/code/repository.rs` | `sync_repository`、`resolve_commits`、`checkout`、`garbage_collection` | 裸仓库同步、commit 解析、工作目录回收 |
| `crates/tabby-index/src/code/mod.rs` | `CodeIndexer::refresh`、`CodeBuilder::build_chunk_attributes`、`build_binarize_embedding_tokens` | 编排入口与 chunk 元数据组装 |
| `crates/tabby-index/src/structured_doc/public.rs` | `presync`、`sync`、`require_updates`、`should_backfill`、`StructuredDocGarbageCollector::run` | 结构化文档侧的同构增量 |
| `crates/tabby-index/src/tantivy_utils.rs` | `open_or_create_index` | 打开或删目录重建 |
| `crates/tabby-index/src/lib.rs` | `run_index_garbage_collection` | 全库 GC 入口封装 |
| `ee/tabby-webserver/src/service/background_job/mod.rs` | `start`、`calculate_current_shard`、`should_process_repository` | 主循环、cron 分派、分片闸 |
| `ee/tabby-webserver/src/service/background_job/git.rs` | `SchedulerGitJob::run`、`cron` | 代码索引任务的触发与仓库合并 |
| `ee/tabby-webserver/src/service/background_job/index_commits.rs` | `refresh`、`indexing`、`garbage_collection` | commit 历史索引与 10000 上限 |
| `ee/tabby-webserver/src/service/background_job/index_garbage_collection.rs` | `run` | GC 任务编排 |
| `ee/tabby-webserver/src/service/background_job/index_ingestion.rs` | `SyncIngestionIndexJob::cron`、`run` | ingestion 索引（10 秒级） |
| `ee/tabby-webserver/src/service/background_job/index_pages.rs` | `SyncPageIndexJob::cron`、`run` | page 索引（整点级） |
| `ee/tabby-webserver/src/service/embedding.rs` | `EmbeddingServiceImpl::embed` | embedding 调用的输入长度截断 |

### 3.3 边界与陷阱对照

这是「现象 → 原因 → 排查落点」的反查表，用于把上文的机制点翻译成运维可见的症状。多数条目是「静默不生效」，所以排查落点写的是日志或 CLI 探针，而不是报错文本。

- 排查顺序建议：先确认两道总闸（§1.2），再看触发是否发生（§2.4），最后才看写序与阈值；

| 现象 | 真正原因 | 排查落点 |
|---|---|---|
| 配了仓库，索引目录里一个 code 文档都没有 | `resolve_commits` 没解析到任何 commit，任务报错返回 | 看任务日志里的 `No valid commits found` |
| 改了文件但检索结果不变 | `require_updates` 判为「已索引且无失败 chunk」被跳过——通常是 `updated_at`/内容哈希未变 | 用 `tabby-index-cli inspect` 看该 id 的 `updated_at` |
| 某个文件永远每轮都重算 | `failed_chunks_count` 残留（例如先加后删被改过、或字段被写成 0） | 查该 id 的 doc 是否带 `failed_chunks_count` 字段 |
| MCP 里没有 `semantic_search` | `TABBY_EMBEDDING_ENABLED` 不是 `yes`，embedding 为 `None` | 启动日志找 `Embedding service is disabled` |
| 分片节点上「有的仓库不出索引」 | 仓库数 >20 时按 7 个/片轮转，当前小时不属于它 | 确认 `TABBY_INDEX_REPO_IN_SHARD` 与当前小时 |
| 生成文件/lock 文件不出索引 | `is_valid_file` 五阈值不通过，静默丢弃 | 属预期行为，不是故障 |
| 仓库删除后索引仍在涨 | `IndexGarbageCollection` 的活跃集合没含该 source，或 GC 任务未跑 | 确认 `@hourly` 的 GC 任务在跑 |
| 升级后索引目录打不开 | schema 不匹配，`open` 失败后整目录被删重建 | 属预期行为，索引会重建但耗时 |

### 3.4 已知缺口

本节只列「读码能指出、但本机未实测」的项目。凡属「未实测」一律不在 §3.1 出现，避免「回核记录」与「实测」混写；后续补测后应把对应行挪入 §3.1 或标注实测结论。

- 5 条缺口均属「需要真实环境」的量化或多节点行为，不阻塞本篇结论的成立；

| # | 缺口 | 说明 | 状态 |
|---|---|---|---|
| 1 | 分片依赖各节点时钟一致 | 当前分片号取自小时数，跨节点时钟漂移会导致同窗口内片号不一致 | 读码推断、未实测（未起多节点） |
| 2 | 单节点 tantivy 并发写上限 | 多个后台任务对同一 `Indexer` 的 writer 串行化行为，本文未逐一验证锁粒度 | 未实测 |
| 3 | `CodeSplitter` 与 `TextSplitter` 的 chunk_size 实际取值差异 | 语言配置里的 `chunk_size` 覆盖 `CHUNK_SIZE = 512`，具体语言表未逐条核对 | 部分回核 |
| 4 | 索引目录体积随 chunk 数的实测增长曲线 | 需要实际大仓库压测，本文只给了机制不含量化数据 | 未实测 |
| 5 | `iter_ids` 在大索引上的扫描耗时 | GC 依赖全量 term 枚举，规模大时成本未量化 | 未实测 |

### 3.5 修改联动清单

改动索引侧任一硬编码常量或写序，都会牵动本篇多个章节；这张清单标注了「改哪 → 同步哪」，供后续维护者按图索骥，避免「代码改了、文档锚点悬空」的漂移。

改动索引侧任一硬编码常量或写序，都会牵动本篇多个章节；这张清单标注了「改哪 → 同步哪」，供后续维护者按图索骥。

| 改动 | 联动 |
|---|---|
| 新增/删除 `IndexSchema` 字段 | §2.1 三层 schema 表、§3.2 清单 |
| 调整 `is_valid_file` 阈值或增删阈值 | §0 结论 #10、§1.4 第 3 步、§2.3.3 锚点表第 19–23 行 |
| 改变 `require_updates` 判据 | §0 结论 #3/#5、§1.4 第 3 步、§2.7 规则表 |
| 修改 `to_index_id` 的 `{source_id}:::{source_file_id}` 形态 | §2.2 id 形态表、§1.4 第 2 步（分隔符约定） |
| 分片阈值 20 / 每片 7 调整 | §1.2 闸二、§2.4 配置表、§2.8 |
| `MAX_COMMIT_HISTORY_COUNT` 调整 | §0 结论 #11、§2.7 规则表、§3.1 回核记录 |
| embedding 开关判定逻辑变化 | §1.2 闸一、§2.4、§2.8 |
| GC 判据从「source_id 整源删」改为逐文件 | §0 结论 #8、§2.3.2 第 12 步、§2.7 规则表 |
| `*/10 * * * * *` 或其它 cron 表达式变化 | §2.4 触发表 |

---

**本文档基于当前工作区代码（`adrian@25131952b`，2026-12-22 复核）生成，所有引用为「文件 · 符号 +N」记法，并经校验工具（`docs/topics/.progress/sr_tools.py`）逐条通过。**