# 本地 Tabby 安装与使用说明

本文档记录本机 Tabby 代码补全 / 语义搜索服务的**安装目录、启停命令、配置、MCP 接入与重新部署**。
所有路径、命令、版本号均以写文档时从真实环境核对的结果为准（不是推测）。

> 敏感值说明：MCP 令牌存于 `mcp-token.txt`（权限 600），本文档**只写读取方法，绝不内联令牌**。

---

## 1. 关键路径与固定事实

| 项目 | 值 |
|---|---|
| 安装根目录 | `~/data/tabby`（即 `/Users/vincent/data/tabby`） |
| 数据根目录 | `~/data/tabby/data`（由环境变量 `TABBY_ROOT` 指向） |
| 配置文件 | `~/data/tabby/data/config.toml` |
| launchd 作业 | `com.tabbyml.tabby` |
| launchd plist | `~/Library/LaunchAgents/com.tabbyml.tabby.plist`（源文件 `~/data/tabby/com.tabbyml.tabby.plist`） |
| 实际运行的二进制 | `/opt/homebrew/bin/tabby` → `../Cellar/tabby/0.32.0/bin/tabby` |
| 二进制版本 | `tabby 0.33.0-dev.0`（自定义 fork 构建产物，落在 Homebrew 的 0.32.0 目录里） |
| 源码仓库 | `/Users/vincent/workspace/16_AI/tabby`，分支 `adrian` |
| 服务端口 | `9080`（HTTP / MCP） |
| llama-server 相关端口 | `30888 30889 30890`（Tabby 会拉起 llama-server 子进程） |
| 日志 | `~/data/tabby/data/logs/tabby.log` |
| MCP 令牌 | `~/data/tabby/mcp-token.txt`（权限 600） |
| MCP 冒烟客户端 | `~/data/tabby/mcp-smoke.py` |
| MCP stdio 桥接（给 Qoder） | `~/data/tabby/tabby-mcp-proxy.py` |
| 备份目录 | `~/data/tabby/docs/backup/` |
| 运行方式 | `tabby serve --device metal --model Qwen2.5-Coder-1.5B --chat-model Qwen2.5-Coder-1.5B-Instruct --port 9080` |

### 目录结构（`~/data/tabby`）

```
~/data/tabby/
├── com.tabbyml.tabby.plist      # launchd 作业定义（源）
├── start-tabby.sh               # 启动脚本（复制 plist + load + 等待端口）
├── status-tabby.sh             # 状态脚本（launchd / 进程 / 端口 / 日志末尾）
├── stop-tabby.sh               # 停止脚本（bootout + pkill + 端口校验）
├── mcp-token.txt               # MCP Bearer 令牌（600，勿提交）
├── mcp-qoder-config.json       # Qoder 的 MCP 配置样例（令牌占位）
├── mcp-smoke.py                # MCP Streamable-HTTP 冒烟客户端
├── tabby-mcp-proxy.py          # stdio → HTTP 桥接，令牌不落客户端配置
├── docs/backup/                # 部署前的二进制备份、config/plist 备份
└── data/                       # TABBY_ROOT 指向的数据根
    ├── config.toml             # 服务配置（代码库列表等）
    ├── config.toml.bak-*       # 历史配置备份
    ├── models/TabbyML/         # 本地模型权重
    │   ├── Qwen2.5-Coder-1.5B/ggml/*.gguf          # 补全模型
    │   ├── Qwen2.5-Coder-1.5B-Instruct/ggml/*.gguf # 对话模型
    │   └── Nomic-Embed-Text/ggml/*.gguf            # 向量化（语义搜索）模型
    ├── ee/db.sqlite            # EE 作业记录（job_runs：索引任务等）
    ├── index/                  # 语义搜索索引（tantivy）
    ├── events/                 # 审计事件
    └── logs/tabby.log          # 运行日志
```

> 模型由 `data/models/TabbyML/<模型名>/ggml/` 下的 `.gguf` 提供，Tabby 按目录名匹配 `--model` / `--chat-model` 参数。缺模型时语义搜索与补全都会不可用。

---

## 2. 启停与状态命令（推荐用包装脚本）

三个脚本已封装 launchd 与进程清理细节，日常优先用脚本。

```bash
cd ~/data/tabby

# 启动（已运行会提示并退出；改过 plist 后用 --reload）
./start-tabby.sh            # 加载并启动，最多等 60s 直到 9080 就绪
./start-tabby.sh --reload   # 改完 plist 后先停再重载

# 状态（launchd 状态 + tabby/llama-server 进程 + 各端口 + 日志末尾 5 行）
./status-tabby.sh

# 停止（bootout + pkill tabby/llama-server + 确认端口释放）
./stop-tabby.sh            # 正常停止
./stop-tabby.sh --force    # 有残留进程时强制 -9
```

`status-tabby.sh` 检查的端口：`9080 30888 30889 30890`。日志路径 `data/logs/tabby.log`。

---

## 3. 直接用 launchctl 命令（脚本之外的底层操作）

macOS 上 launchd 托管，崩溃自动重启（`KeepAlive=true`，`ThrottleInterval=5`，`RunAtLoad=true` 开机自启）。
启动脚本用的是 `launchctl load/unload`（macOS 26 上 `bootstrap` 会报 errno 5，故封装为 load 组合）。

```bash
GUI_ID="gui/$(id -u)"
LABEL="com.tabbyml.tabby"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

# 重新加载 plist（改了 plist 内容或环境变量后需要；kickstart 不会重读 env）
launchctl unload -w "$PLIST" 2>/dev/null || true
launchctl load  -w "$PLIST"

# 仅重启进程（不改 env 时用这个更快）
launchctl kickstart -k "$GUI_ID/$LABEL"

# 查看状态
launchctl print "$GUI_ID/$LABEL"

# 彻底卸载（停服务）
launchctl bootout "$GUI_ID/$LABEL" 2>/dev/null || launchctl unload -w "$PLIST"
```

**重要**：`launchctl kickstart` 不会重新加载 plist 里的环境变量。改了 `EnvironmentVariables`（如 `TABBY_EMBEDDING_ENABLED`）必须走 `unload + load`（或 `bootout + bootstrap`）整体重启。

---

## 4. 从 plist 还原的完整启动命令（命令行直接跑）

把 plist 的 `ProgramArguments` 与 `EnvironmentVariables` 原样还原成一条前台命令，用于手动调试。
launchd 实际执行的是：

- `ProgramArguments`：`/opt/homebrew/bin/tabby serve --device metal --model Qwen2.5-Coder-1.5B --chat-model Qwen2.5-Coder-1.5B-Instruct --port 9080`
- `EnvironmentVariables`：`TABBY_ROOT` / `TABBY_DISABLE_USAGE_COLLECTION` / `TABBY_EMBEDDING_ENABLED` / `TABBY_MCP_TOKEN` / `PATH`

### 完整命令（前台运行）

```bash
cd ~/data/tabby

TABBY_ROOT="$HOME/data/tabby/data" \
TABBY_DISABLE_USAGE_COLLECTION=1 \
TABBY_EMBEDDING_ENABLED=yes \
TABBY_MCP_TOKEN="$(cat ~/data/tabby/mcp-token.txt)" \
PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
/opt/homebrew/bin/tabby serve \
  --device metal \
  --model Qwen2.5-Coder-1.5B \
  --chat-model Qwen2.5-Coder-1.5B-Instruct \
  --port 9080
```

- `TABBY_MCP_TOKEN` 从 `mcp-token.txt` 读入（已核对与 plist 里的值一致），避免把明文令牌落到 shell 历史或文档。
- 这条是**前台运行**（占住终端、日志走 stdout），适合手动调试；日常仍用 launchd 托管（`./start-tabby.sh`）拿崩溃重启与开机自启。

### 最小可跑版本（令牌仅 MCP 鉴权用，可省）

```bash
TABBY_ROOT="$HOME/data/tabby/data" \
TABBY_EMBEDDING_ENABLED=yes \
/opt/homebrew/bin/tabby serve --device metal \
  --model Qwen2.5-Coder-1.5B \
  --chat-model Qwen2.5-Coder-1.5B-Instruct \
  --port 9080
```

### 从 plist 自动生成命令（不手抄参数）

```bash
cd ~/data/tabby
PLIST="$PWD/com.tabbyml.tabby.plist"

# 取 ProgramArguments 数组拼成命令
ARGS=$(plutil -convert json -o - "$PLIST" \
  | python3 -c 'import json,sys; a=json.load(sys.stdin)["ProgramArguments"]; print(" ".join(a))')

# 注入环境变量（令牌从文件读，不用 plist 里的明文）
export TABBY_ROOT="$HOME/data/tabby/data"
export TABBY_DISABLE_USAGE_COLLECTION=1
export TABBY_EMBEDDING_ENABLED=yes
export TABBY_MCP_TOKEN="$(cat ~/data/tabby/mcp-token.txt)"

eval "$ARGS"
```

---

## 5. 配置文件 `data/config.toml`

配置文件用**内联表**声明代码库；本地路径必须带 `file://` 前缀。

```toml
repositories = [
    { git_url = "file:///Users/vincent/workspace/90_PROJECTS/vgame/leisure", name = "leisure" },
    { git_url = "file:///Users/vincent/workspace/16_AI/tabby", name = "tabby" },
    { git_url = "file:///Users/vincent/workspace/90_PROJECTS/chain/chainEth", name = "chainEth" },
]
```

- `name` 是库的友好显示名，同时决定 MCP 子路径 slug（`/mcp/<name>`）。改名会改 MCP URL。
- 当前已配置三个库：`leisure`、`tabby`、`chainEth`。
- `name` 只在**从本 fork 编译的二进制**里生效；Homebrew 官方构建会忽略它（见第 7 节）。
- 数组顺序决定 `source_id`（`config_index_to_id(index)` = 数组下标），调整顺序会重排 id。
- 改前先备份：`cp data/config.toml docs/backup/config.toml.bak-$(date +%Y%m%d-%H%M%S)`。

> 环境变量 `TABBY_DISABLE_USAGE_COLLECTION=1` 在 plist 里设置，关闭匿名遥测；`config.toml` 里没有对应字段。

---

## 6. 验证服务是否就绪

```bash
# 1) HTTP 根路径（200/3xx 即进程活着）
curl -s -o /dev/null -w 'root HTTP %{http_code}\n' http://localhost:9080/

# 2) 端口监听
lsof -nP -iTCP:9080 -sTCP:LISTEN

# 3) 进程启动时间（确认跑的是新部署的二进制，而非旧进程）
ps -o lstart= -p "$(pgrep -f 'tabby serve')"

# 4) 日志
tail -f ~/data/tabby/data/logs/tabby.log
```

`/v1/*` 与 `/v1beta/server_setting` 在 EE 开启时返回 401 属既有行为，不是故障。
`/mcp/all`（聚合端点）只有在**多于一个库**时才出现；404 且 `/mcp/<name>` 正常，通常说明活着的进程早于该端点上线——应重启进程，而不是改配置。

---

## 7. 重新编译并部署自定义二进制

改过源码（分支 `adrian`）后要让服务真正生效，必须**重新编译**并**覆盖 Homebrew Cellar 里的二进制**——launchd 跑的是 `/opt/homebrew/bin/tabby`，不是 `target/` 下的产物。

```bash
# 1) 编译（prod 特性必须带，否则缺 EE/MCP 代码，/mcp/* 会消失）
cd /Users/vincent/workspace/16_AI/tabby
cargo build --features prod

# 2) 验证改动确实进了产物
strings target/debug/tabby | grep -F '<你新增的字符串>'

# 3) 备份当前 Cellar 二进制并覆盖（Cellar 文件只读，需先 chmod u+w）
cd ~/data/tabby
BIN=$(readlink -f /opt/homebrew/bin/tabby)
cp "$BIN" docs/backup/tabby.bak-$(date +%Y%m%d-%H%M%S)
chmod u+w "$BIN"
cp /Users/vincent/workspace/16_AI/tabby/target/debug/tabby "$BIN"
ls -l "$BIN"     # 记下 mtime，重启后用于比对

# 4) 重启并验证（见第 6 节）
./start-tabby.sh --reload
```

- 检查 `target/debug/` 和 `target/release/` 两个产物，**部署实际存在的那个**，别假设发的是 release。
- 只覆盖 `target/debug/tabby` 而不覆盖 Cellar → 改动「不生效」。

---

## 8. MCP 接入

### 端点

每个库一个端点：`/mcp/<name>`（`leisure` / `tabby` / `chainEth`），另有聚合端点 `/mcp/all`。
鉴权：`Authorization: Bearer <mcp-token.txt 内容>`。Streamable-HTTP，需带
`Accept: application/json, text/event-stream`。

### 令牌读取（不外泄）

```bash
cat ~/data/tabby/mcp-token.txt
```

### 冒烟测试

```bash
cd ~/data/tabby
python3 mcp-smoke.py tabby       # 探测 /mcp/tabby：initialize → tools/list → 几个调用
python3 mcp-smoke.py leisure
```

正常返回 `initialize 200`、`tools/list` 列出工具。工具数量取决于嵌入是否开启：
`TABBY_EMBEDDING_ENABLED=yes`（plist 内已设）时语义搜索工具可用。

若日志出现 `Embedding service is disabled`，检查 plist 的 `TABBY_EMBEDDING_ENABLED=yes`，
它是环境变量，不是 `--embedding` 命令行参数。

### 客户端接入（Qoder 等 stdio 客户端）

用 `tabby-mcp-proxy.py` 桥接，令牌留在服务端文件、不写进客户端配置。客户端只需把某个库 pin 给本次 spawn：

```bash
python3 ~/data/tabby/tabby-mcp-proxy.py http://localhost:9080/mcp/tabby
```

`mcp-qoder-config.json` 是可直接参考的客户端配置样例（令牌处为占位符）。
改名或换库时，客户端 URL 与 `/mcp/<name>` 要同步。

---

## 9. 模型管理

当前 plist 指定的模型与磁盘路径：

| 用途 | 参数 | 权重目录 |
|---|---|---|
| 补全 | `--model Qwen2.5-Coder-1.5B` | `data/models/TabbyML/Qwen2.5-Coder-1.5B/ggml/` |
| 对话 | `--chat-model Qwen2.5-Coder-1.5B-Instruct` | `data/models/TabbyML/Qwen2.5-Coder-1.5B-Instruct/ggml/` |
| 嵌入 | （EE 语义搜索） | `data/models/TabbyML/Nomic-Embed-Text/ggml/` |

用 `tabby download` 子命令可下载语言模型。CLI 顶层子命令：`serve` / `download` / `help`。

---

## 10. 备份与回滚

### 回滚二进制

```bash
cd ~/data/tabby
BIN=$(readlink -f /opt/homebrew/bin/tabby)
chmod u+w "$BIN"
cp docs/backup/tabby.bak-<时间戳> "$BIN"
./start-tabby.sh --reload
```

### 回滚配置 / plist

```bash
cp docs/backup/config.toml.bak-<时间戳> ~/data/tabby/data/config.toml
cp docs/backup/com.tabbyml.tabby.<时间戳>.plist ~/Library/LaunchAgents/com.tabbyml.tabby.plist
./start-tabby.sh --reload
```

`docs/backup/` 里通常有：`tabby.bak-*`（二进制备份）、`config.toml.bak-*`、`com.tabbyml.tabby.*.plist`、`db.sqlite.bak-*`。

---

## 11. 已知陷阱

| 陷阱 | 后果 | 正解 |
|---|---|---|
| 用错数据根（`TABBY_DATA_HOME`） | Tabby 静默读默认目录，改了 config 像没生效 | 认 `TABBY_ROOT=~/data/tabby/data` |
| `repositories` 写成纯字符串数组 | 能跑但没有友好显示名 | 用内联表 `{ git_url=..., name=... }` |
| 部署前就设 `name` | 官方构建忽略 `name` | 先部署 fork 二进制再配 `name` |
| 编译漏 `--features prod` | `/mcp/*` 消失，像配置错 | `cargo build --features prod` |
| 只覆盖 `target/debug/tabby` | 改动「不生效」 | 覆盖 Cellar 里的 `/opt/homebrew/bin/tabby` |
| 改 plist env 后只 `kickstart` | 环境变量不重载 | `unload + load` 整体重启 |
| 重启撞上索引任务 | 白跑一轮，下次等整点（UTC） | 先查 `job_runs` 再重启 |

### 重启前检查索引任务

```bash
sqlite3 ~/data/tabby/data/ee/db.sqlite \
  "select id, job, start_ts, end_ts, exit_code from job_runs order by id desc limit 5;"
du -sh ~/data/tabby/data/index
```

`end_ts` 为 NULL 且 `start_ts` 较新 = 任务仍在写 `data/index`，此时重启会丢掉本轮，
下一个整点（UTC）才会重试。

---

## 12. 备注：源码改动与分支

- 源码改动走 `adrian` 分支；**绝不提交或推送令牌**。
- 编译产物落 `target/debug/tabby`（或 `target/release/`），部署到 Cellar 才被 launchd 执行。
- 语义搜索「index not ready」类深度问题另见 `tabby-semantic-index-diagnosis` 流程（不在本篇范围）。
