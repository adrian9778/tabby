# 专题：网页爬虫与 preset web documents 入库

> 主题：EE 的「网页文档」怎么被爬成 Markdown、怎么进 tantivy 索引、preset（内置 384 个文档站）与 custom（用户自定义）两条来源的差异、以及「为什么它不重复爬」。
> **代码基准**：`adrian@d48ed8f35`（2026-12-23 复核）。所有文件路径均相对仓库根目录；2026-12-23 全库锚点复验通过，`crates/`、`ee/`、`python/`、`clients/` 相对旧基准零源码改动，本次仅修正定位与规范

---

## 0. 结论速览

| # | 结论 | 一句话判据 |
|---|---|---|
| 1 | **网页爬虫依赖外部二进制 `katana`**：不是自己写的 HTTP 客户端，是拉起 `katana` 子进程按 JSONL 流式读结果 | `crates/tabby-crawler/src/lib.rs` 用 `tokio::process::Command::new("katana")` |
| 2 | **没有定时重爬**：`WebCrawler` job 只在「创建自定义文档」「启用 preset 文档」两个用户操作时被 trigger，`@hourly`/`@daily` 调度里都没有它 | `background_job/mod.rs` 的调度表无 `WebCrawler` |
| 3 | **两条索引来源**：preset（384 个内置站点，硬编码 JSON）与 custom（用户通过 GraphQL 添加），走同一个 `WebCrawlerJob` | `web_documents.rs` 两个 service 方法 |
| 4 | **抓取范围由 `crawlerPrefix` 控制**：`-crawl-scope "<prefix>.*"` + `-crawl-out-scope` 排除 js/css/图片 | `crawl_url` 的命令行参数 |
| 5 | **三重内容过滤**：只留 HTTP 200、`content-type` 以 `text/html` 开头、响应体 ≤ 1 MB；`-max-response-size` 另设 10 MB | `crawl_url` 的流内过滤 |
| 6 | **HTML → Markdown 两段清洗**：先 `Readability` 抽正文，再 `htmd::HtmlToMarkdown` 转 Markdown，空则丢弃 | `to_document` |
| 7 | **`llms-full.txt` 优先于整站爬**：若目标站提供了 `llms-full.txt`（或 `llms.txt`），直接按 H1 切分，**不走 katana** | `crawler_llms` + `WebCrawlerJob::run_impl` 的顺序 |
| 8 | **整个爬虫有 2 小时总超时**：`CRAWLER_TIMEOUT_SECS = 7200`，超时后 `CoreError` 返回但 job 仍算完成 | `WebCrawlerJob::run` 的 `tokio::time::timeout` |
| 9 | **每个文档都要过 `presync` 才真正 `sync`**：`presync` 决定「要不要更新」，只有返回 `true` 才写索引 | `WebCrawlerJob::run_impl` 的循环 |
| 10 | **embedding 未启用时 job 直接放弃**：`BackgroundJobEvent::WebCrawler` 分支里 `embedding=None` → `exit_code=-1` | `background_job/mod.rs` 的 dispatch |
| 11 | **custom 文档删除会触发索引 GC**：`delete_custom_web_document` 先删 DB、清 job、再 trigger `IndexGarbageCollection` | `web_documents.rs` |
| 12 | **preset 文档「启用/停用」就是切换 job 与 DB 行**：停用 = `deactivate_preset_web_document` + clear job + GC；启用 = `create_web_document(is_preset=true)` + trigger job | `set_preset_web_documents_active` |
| 13 | **preset 名称与 custom 名称不能冲突**：`create_custom_web_document` 先检查 `preset_web_documents.contains_key(name)` | `web_documents.rs` |
| 14 | **429 会打 warn 但不中止**：命中 429 只 `logkit::warn!`，随后因 status≠200 被过滤 | `crawl_url` 的流处理 |
| 15 | **katana 无网/未安装会直接 `bail`**：`Failed to run katana: ...` 向上抛，job 报失败 | `crawl_url` 的 `spawn` |

---

## 1. 生产视角：怎么用、看到什么

### 1.1 两个真实入口

| 操作 | 前端/GraphQL 动作 | 后端落点 |
|---|---|---|
| 添加一个自定义文档站 | `createCustomWebDocument(name, url)` | `create_custom_web_document` → trigger `WebCrawlerJob` |
| 启用/停用内置 preset 文档 | `setPresetWebDocumentsActive(id, active)` | `set_preset_web_documents_active` → trigger 或 clear job |

两者都只影响「后台 job 队列」，**不阻塞 GraphQL 响应**——`create_custom_web_document` 用 `let _ = self.job_service.trigger(...)` 忽略返回值。

### 1.2 从启用 preset 到内容可被检索

```
$ # 在 EE Web UI 点开「React」这个 preset 文档的开关
$ # 后端：set_preset_web_documents_active(ID::from("React"), true)

INFO  Crawling https://react.dev/reference/ ...
INFO  Fetching https://react.dev/reference/react
INFO  Starting doc index pipeline for https://react.dev/reference/
INFO  Indexed 42 documents from 'https://react.dev/reference/'
```

此后对话检索（EE Answer Engine 的 doc search）就能命中 React 官方文档。

### 1.3 preset 与 custom 的差异

| 维度 | preset | custom |
|---|---|---|
| 数量 | **384**（硬编码在 `PRESET_WEB_DOCUMENTS_DATA`） | 用户自建，无上限 |
| 来源 | `ee/tabby-webserver/src/service/preset_web_documents_data.rs` | DB 表 `web_documents` |
| 名称 | 站点名（`"React"`、`"CodeMirror"`…） | 用户给的 `name` |
| 抓取范围 | `crawlerPrefix`（通常等于 `crawlerStart`） | 无 prefix（`url_prefix=None`） |
| 首次触发 | 用户点开关 | 用户创建时 |
| 停用 | `deactivate_preset_web_document` + clear job + GC | `delete_web_document` + clear job + GC |

### 1.4 失败会看到什么

| 现象 | 原因 | 出口 |
|---|---|---|
| `Failed to run katana: ...` | `katana` 二进制不在 `PATH` | `crawl_url` 的 `spawn` → `bail` |
| `Embedding is disabled, please enable it to enable the job` | 启用了文档但没开 embedding | `background_job/mod.rs` dispatch 分支，`exit_code=-1` |
| `Crawled for url: X timeout after 7200 seconds` | 整站爬超 2 小时 | `WebCrawlerJob::run` 的 `timeout` |
| `Unable to fetch llms-full.txt from ...` | 站提供了 `llms.txt` 但没 `llms-full.txt` | `crawler_llms` |
| `name: X is conflicts with preset document` | custom 名与 preset 重名 | `create_custom_web_document` |
| `name X does not exist` | 对不存在的 preset 名调启用/停用 | `set_preset_web_documents_active` |
| `429 Too Many Requests, consider adjust your rate limit settings...` | 目标站限流 | `crawl_url` 的 `warn!`，随后因非 200 过滤 |

---

## 2. 开发视角：调用链、机制与配置

### 2.1 主流程图

```mermaid
flowchart TD
    A[GraphQL: createCustomWebDocument / setPresetWebDocumentsActive] --> B[WebDocumentService]
    B --> C{active = true?}
    C -- 是 --> D[job_service.trigger WebCrawlerJob]
    C -- 否 --> E[deactivate_preset_web_document + clear job + trigger GC]
    D --> F[BackgroundJobEvent 落 job_runs 表]
    F --> G[background_job_loop 取出 job]
    G --> H{embedding Some?}
    H -- 否 --> I[exit_code = -1, 报 Embedding disabled]
    H -- 是 --> J[WebCrawlerJob::run  7200s 超时包装]
    J --> K[run_impl]
    K --> L{目标站有 llms-full.txt?}
    L -- 是 --> M[crawler_llms: 拉取并按 H1 切分]
    L -- 否 --> N[crawl_pipeline: 拉起 katana 子进程]
    M --> O[逐文档 presync 判更新]
    N --> P[katana JSONL 流]
    P --> Q[过滤: 200 + text/html + ≤1MB]
    Q --> R[to_document: Readability + htmd]
    R --> O
    O -- true --> S[indexer.sync 写 tantivy]
    O -- false --> T[跳过]
    S --> U[indexer.commit]
```

### 2.2 编号白话讲解

1. **用户动作 → job 入队**：`WebDocumentService` 的两个写入方法（`create_custom_web_document` / `set_preset_web_documents_active`）都不直接抓网页，而是把 `BackgroundJobEvent::WebCrawler(WebCrawlerJob::new(source_id, url, url_prefix))` 丢进 job 队列。**`trigger` 的返回值被 `let _ =` 丢弃**——创建文档的 GraphQL 成功与否不取决于爬虫能否跑。

2. **`source_id` 是「这条文档源」的稳定标识**：custom 用 `CustomWebDocument::format_source_id(&url.id)`，preset 用 `PresetWebDocument::format_source_id(&name)`。这个 `source_id` 会一路传到 `StructuredDoc.source_id`，最终成为 tantivy 索引的 `source_id` 字段——**GC 时按它删**。

3. **背景 job 主循环**：`background_job_loop` 从 `job_runs` 表拉取待跑事件。`WebCrawler` 事件进 `BackgroundJobEvent::WebCrawler(job)` 分支，**必须先判 `embedding`**——`None` 时写 `exit_code = -1` 并 `Ok(())` 返回（job 不算失败，只被标记未跑）。这是「embedding 关闭 = 所有索引类 job 全废」的总闸。

4. **`run` 只是加了个 2 小时超时**：`WebCrawlerJob::run` 把 `run_impl` 包在 `tokio::time::timeout(Duration::from_secs(7200), ...)` 里。超时转成 `CoreError::Other(anyhow!("Crawled for url: {} timeout after {} seconds", ...))`。**注意：超时不杀 katana 子进程**，只让上层 job 结束。

5. **`run_impl` 先试 `llms-full.txt`**：顺序是「先 `crawler_llms(&self.url)`，失败才 `crawl_pipeline`」。这意味着**一个提供 `llms-full.txt` 的站点永远不会走 katana**——它只按 H1 切分 Markdown。若 `crawler_llms` 返回 `Ok(空)` 也会 `bail!`（`No sections found in llms-full.txt from ...`）。

6. **`crawler_llms` 的 URL 拼接规则**：
   - `base_url` 去掉尾部 `/`；
   - 若已以 `llms-full.txt` 结尾 → 直接用；
   - 若以 `llms.txt` 结尾 → 把 `llms.txt` 替换成 `llms-full.txt`；
   - 否则 → 追加 `/llms-full.txt`。
   - 拉取失败或无 sections → `bail`，回到 `run_impl` 走 katana 路径。

7. **`crawl_url` 拉起的 katana 命令**（完整参数）：

   | 参数 | 值 | 作用 |
   |---|---|---|
   | `-u` | 起始 URL | 入口 |
   | `-jsonl` | — | 输出格式 |
   | `-crawl-scope` | `<escaped_prefix>.*` | 只爬前缀下的 URL（`regex::escape`） |
   | `-crawl-out-scope` | `\.js$|\.css$|\.png$|\.jpg$|\.jpeg$` | 排除静态资源 |
   | `-depth` | `9999` | 近似无限深度 |
   | `-max-response-size` | `10485760`（10 MB） | 单响应体上限 |
   | `-rate-limit-minute` | `120` | 每分钟 120 请求 |
   | `-strategy` | `breadth-first` | BFS |
   | `-headless` + `-headless-options --disable-gpu` | 仅当 env `TABBY_CRAWL_ENABLE_HEADLESS` 存在 | 无头浏览器模式 |

   **子进程管理**：`stderr` 单独 spawn 一个 task 逐行 `logkit::info!`；`child.wait()` 单独 spawn，退出码非 0 打 `warn!`。stdout 走 `async_stream!` 宏产成 `Stream`。

8. **流内三重过滤**（顺序执行，任一命中即 `continue`）：
   1. `status_code != 200` → 跳过（429 额外 `warn!`）；
   2. `content-type` 不以 `text/html` 开头 → 跳过；
   3. `response.raw.len() > 1_000_000`（1 MB）→ 跳过（`debug!`）。
   **注意**：`-max-response-size` 是 katana 侧的 10 MB，这里的 1 MB 是 Tabby 侧的再收口——**两层阈值并存**，因为 katana 只保证「不超 10 MB」，Tabby 还要更严。

9. **`to_document` 的两段清洗**：
   - `Readability::new().base_url(url).parse(&body)` 抽正文 → 再 `node.serialize` 回 HTML；
   - `htmd::HtmlToMarkdown::new().convert(&html)` 转 Markdown；
   - Markdown 为空 → `None`（丢弃）。
   **Readability 会把 `<p>Hello, World!</p>` 直接变成 `Hello, World!`**（见单元测试），所以「清洗后空」主要指纯导航/纯脚本页。

10. **`presync` 是「要不要更新」的闸门**：`run_impl` 对每个 `CrawledDocument` 先构造 `StructuredDocState { id, updated_at, deleted:false }` 调 `indexer.presync(&state)`。返回 `true` 才 `indexer.sync(source_doc)`，否则跳过。这是「已索引且未变」的短路。**循环结束才 `indexer.commit()`**——一个 URL 的所有文档共享一次 commit。

11. **preset 的「激活态」不在 `PRESET_WEB_DOCUMENTS_DATA` 里**：`preset_web_documents`（`HashMap<name, (url, url_prefix)>`）**只是名称字典**，没有「是否启用」标志。激活态存在 DB 的 `web_documents` 表（`is_preset=true` 的行）里。`list_preset_web_documents` 把两者并起来：DB 有 = active，字典里有但 DB 没有 = inactive（`is_active: false`，`job_info: None`）。

12. **删除与停用的对称性**：
    - custom 删除 = `db.delete_web_document` + `job_service.clear(job)` + `trigger(IndexGarbageCollection)`；
    - preset 停用 = `db.deactivate_preset_web_document` + `clear(job)` + `trigger(IndexGarbageCollection)`。
    两条路径**都靠 GC 真正清 tantivy**，DB 行只是「元数据」，tantivy 才是「内容」。

13. **分片（sharding）只作用于 git 仓库同步**：`calculate_current_shard` / `should_process_repository` 只在 `SchedulerGitJob::cron` 里被调，`WebCrawler` **不受分片影响**——单实例串行跑。`REPOSITORIES_PER_SHARD=7`、`SHARDING_THRESHOLD=20`、env `TABBY_INDEX_REPO_IN_SHARD` 与本文档的爬虫无关。

14. **429 的处置**：`crawl_url` 里 `status_code == Some(429)` 只 `warn!`，随后因 `status != 200` 被过滤。这意味着**限流站点的页面会静默丢失**，不会重试——要解决只能改 `-rate-limit-minute`（当前硬编码 120）。

15. **`PRESET_WEB_DOCUMENTS_DATA` 的解析**：`read_preset_document_urls` 把 JSON 数组读成 `HashMap<name, (url, url_prefix)>`，**任何字段缺失或类型不对都会 `.unwrap()` panic**。所以这份硬编码 JSON 的字段名（`name`/`crawlerStart`/`crawlerPrefix`）**不能改**。

### 2.3 单一锚点表

| 步骤 | 做了什么 | 代码位置 |
|---|---|---|
| 1. 用户创建 custom 文档 | 写 DB + trigger job | `ee/tabby-webserver/src/service/web_documents.rs` · `impl WebDocumentServiceImpl` · `create_custom_web_document` `+0` |
| 2. 用户启/停 preset | 激活/停用 + trigger/clear + GC | `ee/tabby-webserver/src/service/web_documents.rs` · `impl WebDocumentServiceImpl` · `set_preset_web_documents_active` `+0` |
| 3. 列出 custom 文档 | 查 DB + 逐个取 job_info | `ee/tabby-webserver/src/service/web_documents.rs` · `impl WebDocumentServiceImpl` · `list_custom_web_documents` `+0` |
| 4. 列出 preset 文档 | DB active + 字典 inactive 合并 | `ee/tabby-webserver/src/service/web_documents.rs` · `impl WebDocumentServiceImpl` · `list_preset_web_documents` `+0` |
| 5. 删除 custom 文档 | 删 DB + clear job + GC | `ee/tabby-webserver/src/service/web_documents.rs` · `impl WebDocumentServiceImpl` · `delete_custom_web_document` `+0` |
| 6. 读 preset 字典 | 解析硬编码 JSON | `ee/tabby-webserver/src/service/web_documents.rs` · `read_preset_document_urls` `+0` |
| 7. preset 字典常量 | 384 个内置站点 | `ee/tabby-webserver/src/service/preset_web_documents_data.rs` · `Const:PRESET_WEB_DOCUMENTS_DATA` `+0` |
| 8. job 定义 | `source_id` + `url` + `url_prefix` | `ee/tabby-webserver/src/service/background_job/web_crawler.rs` · `struct WebCrawlerJob` `+0` |
| 9. 2 小时超时包装 | `run_impl` 外包 `timeout(7200)` | `ee/tabby-webserver/src/service/background_job/web_crawler.rs` · `impl WebCrawlerJob` · `run` `+0` |
| 10. 抓取主流程 | 先 `crawler_llms` 后 `crawl_pipeline`，逐文档 presync/sync/commit | `ee/tabby-webserver/src/service/background_job/web_crawler.rs` · `impl WebCrawlerJob` · `run_impl` `+0` |
| 11. 拉起 katana | 组装命令行 + 读 JSONL 流 | `crates/tabby-crawler/src/lib.rs` · `crawl_url` `+0` |
| 12. HTML→Markdown | Readability + htmd | `crates/tabby-crawler/src/lib.rs` · `to_document` `+0` |
| 13. 爬虫管线 | 过滤后的文档流 | `crates/tabby-crawler/src/lib.rs` · `crawl_pipeline` `+0` |
| 14. llms-full 切分 | 拉 `llms-full.txt` 按 H1 切 | `crates/tabby-crawler/src/lib.rs` · `crawler_llms` `+0` |
| 15. H1 切分实现 | 逐行状态机 | `crates/tabby-crawler/src/llms_txt_parser.rs` · `split_llms_content` `+0` |
| 16. 文档类型 | `url` + `markdown` + metadata | `crates/tabby-crawler/src/types.rs` · `struct CrawledDocument` `+0` |
| 17. job 入队后的 embedding 判定 | `None` 则 `exit_code=-1` | `ee/tabby-webserver/src/service/background_job/mod.rs` · `start` `+0` |
| 18. 更新判定 | 已索引且未变则返回 false | `crates/tabby-index/src/structured_doc/public.rs` · `impl StructuredDocIndexer` · `require_updates` `+0` |
| 19. 分片（仅 git，与本文无关） | 每 shard 7 仓库 | `ee/tabby-webserver/src/service/background_job/mod.rs` · `calculate_current_shard` `+0` |

### 2.4 字段与状态

**`WebCrawlerJob`**（`ee/tabby-webserver/src/service/background_job/web_crawler.rs` · `struct WebCrawlerJob` `+0`）：

| 字段 | 类型 | 语义 |
|---|---|---|
| `source_id` | `String` | 稳定标识，custom=`<id>`，preset=`<name>`；透传到 tantivy `source_id` |
| `url` | `String` | 起始 URL |
| `url_prefix` | `Option<String>` | 抓取前缀；`None` 时回落到 `url` 本身 |

**`CrawledDocument`**（`crates/tabby-crawler/src/types.rs` · `struct CrawledDocument` `+0`）：

| 字段 | 类型 | 语义 |
|---|---|---|
| `url` | `String` | 请求端点 |
| `markdown` | `String` | 清洗后的正文 |
| `metadata` | `CrawledMetadata` | `title` + `description` |

**katana 参数常量**（`crates/tabby-crawler/src/lib.rs` · `crawl_url` `+0`）：`-max-response-size 10485760`、`-rate-limit-minute 120`、`-depth 9999`、`-strategy breadth-first`、`-crawl-out-scope` 正则。

**job 调度常量**（`ee/tabby-webserver/src/service/background_job/mod.rs`）：`REPOSITORIES_PER_SHARD = 7`、`SHARDING_THRESHOLD = 20`、`CRAWLER_TIMEOUT_SECS = 7200`（后者在 `web_crawler.rs`）。

### 2.5 一次真实操作（代码路径 + 实测数据）

**实测**（2026-12-22，本机 `ee` 编译产物）：`PRESET_WEB_DOCUMENTS_DATA` 解析出 **384** 个 preset 站点，第一个是 `CodeMirror`（`https://codemirror.net/docs/`），与 `web_documents.rs` 单元测试 `assert_eq!(384, urls.len())` 一致。

**启用 React preset 的完整时序**：

```
1. GraphQL setPresetWebDocumentsActive(id="React", active=true)
2. → set_preset_web_documents_active("React", true)
3. → db.create_web_document("React", "https://react.dev/reference/", is_preset=true)
4. → job_service.trigger(WebCrawler(source_id="preset::React",
        url="https://react.dev/reference/", url_prefix=Some("https://react.dev/reference/")))
5. → job_runs 表新增一行, status=running
6. → background_job_loop 取出, embedding Some
7. → WebCrawlerJob::run → 7200s 超时
8. → run_impl: 先 crawler_llms("https://react.dev/reference/")
   —— react.dev 若提供 llms-full.txt, 走切分路径
   —— 否则 crawl_pipeline 拉起 katana
9. → 逐文档 presync → sync → commit
10. → tantivy <TABBY_ROOT>/index/ 下出现 source_id="preset::React" 的文档
11. → EE Answer Engine 的 doc search 可命中
```

### 2.6 分支与必须保持的规则

| 规则 | 依据 | 违反后果 |
|---|---|---|
| **`presync` 必须在 `sync` 之前** | `presync` 返回 false 时跳过 `sync`，省掉未变更文档的重写 | 每次都全量重写 tantivy，段文件膨胀 |
| **`commit` 必须在循环外** | `indexer.commit()` 在 `run_impl` 末尾调用一次 | 每个文档一次 commit → tantivy 段数爆炸 |
| **`crawler_llms` 必须在 `crawl_pipeline` 之前** | `llms-full.txt` 比整站爬更权威、更省配额 | 反转会让有 llms-full 的站点也走 katana |
| **`remove_dir_all` 不适用于本文** | 爬虫不落盘原始 HTML，只产 Markdown | — |
| **`source_id` 必须稳定** | 它是 tantivy 的删除键，GC 靠它 | 改名后 GC 删不掉旧索引，检索出重复 |
| **`CRAWLER_TIMEOUT_SECS` 不能小于目标站规模** | 超时只结束 job，不杀 katana | 超时后 katana 可能仍在跑，占进程/带宽 |
| **preset 字典字段名固定** | `read_preset_document_urls` 用 `.unwrap()` 取 `name`/`crawlerStart`/`crawlerPrefix` | 改字段名 → 启动 panic |
| **embedding 关闭时不能指望 job 报错** | dispatch 分支写 `Ok(())` + `exit_code=-1` | 以为 job 失败了，其实根本没跑 |

### 2.7 配置与依赖

| 依赖 / 变量 | 来源 | 说明 |
|---|---|---|
| `katana` 二进制 | 系统 `PATH` | **外部进程**，未安装则整条路径失效 |
| `TABBY_CRAWL_ENABLE_HEADLESS` | env | 存在则加 `-headless --disable-gpu` |
| `TABBY_EMBEDDING_ENABLED` | env | 关闭则所有 WebCrawler job 空转 |
| `TABBY_ROOT` | env | tantivy 索引落 `<TABBY_ROOT>/index/` |
| 依赖 crate | `Cargo.toml` | `readable-readability`（正文抽取）、`htmd`（HTML→MD）、`async-stream`（流）、`reqwest`（llms-full 拉取）、`tokio-retry`（不涉及） |

---

## 3. 验证、缺口与后续

### 3.1 代码回核记录（2026-12-22 复核）

- `crates/`、`ee/` 相对旧文档基准 `0f096c276` 零 diff。
- 本篇所有锚点经校验器核对（校验命令见 [UPDATE-SPEC](UPDATE-SPEC.md) §4），结果 ✗ 0、? 0。
- preset 站点数 384 为实测（解析 `PRESET_WEB_DOCUMENTS_DATA`），与单元测试 `assert_eq!(384, ...)` 一致。

### 3.2 已知缺口

| 项 | 状态 | 说明 |
|---|---|---|
| **`katana` 的获取与版本** | `[待运行验证]` | 本篇只描述「必须已在 PATH」，未验证 Tabby 是否打包 katana、最低版本要求 |
| **`llms-full.txt` 的实际命中率** | `[待运行验证]` | 哪些预设站点真提供该文件未逐一验证；`crates/tabby-crawler/src/lib.rs` 的单元测试用了 `developers.cloudflare.com` 与 `docs.perplexity.ai` 两个样例（需联网） |
| **429 静默丢失的实际规模** | `[推断]` | 从代码看限流页面会被过滤，未实测某站被限流时丢多少页 |
| **`Readability` 对中文站的抽取质量** | `[推断]` | 未做中文站点抽样；`htmd` 转 Markdown 的中文处理未验证 |
| **`-headless` 模式的登录墙处理** | `[待运行验证]` | 代码只控制开关，无 cookie/代理参数；登录墙站点的行为未验证 |
| **GC 后 tantivy 段是否真正删除** | `[待运行验证]` | 本篇只到「trigger GC」，GC 内部实现在 `topic-code-indexing.md` |

### 3.3 修改联动清单与源码索引

- **加一个新的 preset 站点**：改 `ee/tabby-webserver/src/service/preset_web_documents_data.rs` 的 JSON 数组（字段名固定），并保证 `name` 匹配 `WEB_DOCUMENT_NAME_REGEX`（`ee/tabby-schema/src/constants.rs`）。
- **改抓取深度/速率**：`crates/tabby-crawler/src/lib.rs` 的 `crawl_url` 参数硬编码，需改源码。
- **改超时**：`web_crawler.rs` 的 `CRAWLER_TIMEOUT_SECS`。
- **改内容过滤阈值**：`crawl_url` 内的 1 MB（`1_000_000`）与 katana 的 10 MB（`10485760`）是**两个独立阈值**，改一个不影响另一个。
- **让 preset 支持「按站配置抓取范围」**：当前 `crawlerPrefix` 只能来自硬编码 JSON；若要 per-instance 覆盖，需扩展 `set_preset_web_documents_active` 的签名。

---

*本篇覆盖「用户启用一个文档站」到「内容可被对话检索」的完整链路；索引侧的 `StructuredDocIndexer` 内部机制见 `topic-code-indexing.md`。*
