# sourceReader 文档库校对规范（UPDATE-SPEC）— 2026-12-16 轮

> 基准：分支 `adrian` @ `7d7bf73c74d593e74db2885fd733e950205730c6`（2026-12-16），workspace 版本 `0.33.0-dev.0`
> 上一轮文档基准：`3424897`（2026-12-13）。本轮任务日期：2026-12-16
> **代码侧零漂移**：`3424897..HEAD` 无任何提交触碰 `crates/` `ee/` `python/` `Cargo.toml`（`git diff --name-only 3424897..HEAD -- crates ee python Cargo.toml` 为空）

## 0. 本轮性质

用户已确认：**23 篇全量重生成**（16 篇 sourceReader + 7 篇 topics），不因漂移小降档。
- 代码事实以当前工作区为准（含未提交改动，本轮工作区除 `.progress/` 外干净）。
- 重生成的含义是：按规范骨架重排 + 回源码重新核实每条断言 + 补齐覆盖缺口；**不是**把正确内容改坏。

## 1. 定位记法（强制）

一律「**文件 · 符号 `+N`**」：
- 自由函数/类型：`crates/tabby/src/serve.rs` · `fn main` `+0`
- impl 内方法（Rust 硬规则，必须写明所属 impl）：`ee/tabby-db/src/lib.rs` · `impl DbConn` · `backup_db` `+0`
- 常量/静态：`crates/tabby-common/src/path.rs` · `Const:NAME`
- **禁止裸行号** `file.rs:123`。索引类文档只给「符号 → 文件」映射。

## 2. 内容红线

1. 严禁编造文件名、配置项、API、默认值、数量。任何数字必须实测（`ls`/`wc`/`grep`/sqlite）后写入。
2. 示例/占位路径必须显式标注「示例」，不得写成仓库已有文件。
3. 禁止「同上/略」顶替核心内容。
4. 每篇必须：结论速览 → 生产视角 → 开发视角 → 证据与缺口；生产视角整体位于开发视角之前。
5. 实质性专题必须有生产流程图 + 开发实现图（Mermaid），以及结论速览表、生产条件结果表、开发源码映射表。
6. 术语首次出现配大白话解释；专用词统一收编在 `15-glossary.md`。
7. 生产实测与代码确认分栏；未实测标 `[待运行验证]`。

## 3. 已核实的仓库底账（可直接用）

- Rust workspace members = **19**：`crates/*` **15** 个 + `ee/*` **4** 个。
  实测：`crates/` 下 15 个目录全部在 members 内（含 `tabby-mcp-server`）；`ee/` 4 个 Rust crate（`tabby-email` 无 Cargo.toml、`tabby-ui` 是前端，均非 crate）。
  旧文档「19 个 crate = crates/* 15 + ee/* 4」**正确，勿改**。
- `ee/tabby-db/src/` **27** 个 `.rs`；**167** 个 pub fn。
- `ee/tabby-db/migrations/` **49** 组 up/down（**98** 个 `.sql`），编号 `0001`→`0050`，**缺 0032**。
- `ee/tabby-db/schema/schema.sql` 有 **28** 个 `CREATE TABLE`，减去 `_sqlx_migrations`、`sqlite_sequence` = **26 张业务表**。
  ⚠️ 旧文档写「24 张业务表」是**错的**（5 处 + topics/README 1 处），本轮必须改为 26。
- `crates/tabby-mcp-server/src/lib.rs` = 711 行。
- `crates/tabby/src/routes/` 8 个 `.rs`；`crates/http-api-bindings/src/` 12 个 `.rs`。
- `ee/tabby-webserver/src/` 78 个 `.rs`。

## 4. 校验工具

- `python3 docs/sourceReader/.progress/anchor.py verify <docs...>` — Rust/TS/Go 感知锚点校验（**本项目必用**，`sr_tools.py` 只认 Go，会把所有 Rust 符号误判为 MISS）
- `anchor.py convert <doc> [--apply]` — 裸行号 → 符号+偏移
- `anchor.py offset FILE SYM` / `anchor.py syms FILE` — 取符号定义行与函数体范围

## 5. 处理顺序

1. `15-glossary.md`（五件套重构建，编号保持 15）
2. sourceReader `01`→`14`
3. topics 7 篇
4. 导航（`00-文档总览.md`、`topics/README.md`）
5. 全库校验

## 6. 本轮已知缺陷（必须修）

1. 「24 张业务表」→ **26 张**（`topic-database-storage.md` 5 处、`topics/README.md` 1 处）
2. `15-glossary.md` 缺五件套（消歧表/术语表/模块索引/源码查找手册/检索配方）
3. topics 裸行号 → 符号+偏移（已转换 324 处，余 110 处同名歧义引用需逐篇按上下文判定）
