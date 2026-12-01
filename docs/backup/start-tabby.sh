#!/bin/bash
# 启动 Tabby 服务（由 launchd 托管，崩溃自动重启，开机自启）
#
# 用法:
#   ./start-tabby.sh          # 启动（已运行则提示并退出）
#   ./start-tabby.sh --reload # 停止后重新加载（改完 plist 后用这个）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_SRC="$SCRIPT_DIR/com.tabbyml.tabby.plist"
PLIST_DST="$HOME/Library/LaunchAgents/com.tabbyml.tabby.plist"
LAUNCH_LABEL="com.tabbyml.tabby"
GUI_ID="gui/$(id -u)"

# 数据目录：tabby 实际认 TABBY_ROOT 环境变量，指向 data/ 子目录
export TABBY_ROOT="$SCRIPT_DIR/data"
# 禁用匿名遥测（向 app.tabbyml.com 上报使用统计）
export TABBY_DISABLE_USAGE_COLLECTION=1

# 把 plist 复制到用户 LaunchAgents 目录
mkdir -p "$HOME/Library/LaunchAgents"
cp -f "$PLIST_SRC" "$PLIST_DST"

if launchctl print "$GUI_ID/$LAUNCH_LABEL" >/dev/null 2>&1; then
    echo "[start] Tabby 已在运行（$LAUNCH_LABEL）。如需重载请用 --reload。"
    exit 0
fi

# macOS 26 上 launchctl bootstrap 报 errno 5，改用 load + start 组合
# RunAtLoad=true 会让 load 后自动启动，所以 start 失败（返回 3）可忽略
launchctl unload -w "$PLIST_DST" 2>/dev/null || true
launchctl load -w "$PLIST_DST"
launchctl start "$GUI_ID/$LAUNCH_LABEL" 2>/dev/null || true

echo "[start] 已加载 $LAUNCH_LABEL，等待服务就绪..."
# 等待 9080 端口出现（最多 60s）
for i in $(seq 1 60); do
    if lsof -nP -iTCP:9080 -sTCP:LISTEN >/dev/null 2>&1; then
        echo "[start] 服务已启动，监听 http://localhost:9080"
        exit 0
    fi
    sleep 1
done
echo "[start] 警告：9080 端口未就绪，请检查日志：$TABBY_ROOT/logs/tabby.log" >&2
exit 1