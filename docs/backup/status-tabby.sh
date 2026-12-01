#!/bin/bash
# 查看 Tabby 服务状态（launchd + 进程 + 端口 + 日志末尾）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LAUNCH_LABEL="com.tabbyml.tabby"
GUI_ID="gui/$(id -u)"
PORTS="9080 30888 30889 30890"
LOG="$SCRIPT_DIR/data/logs/tabby.log"

echo "=== launchd 状态 ==="
if launchctl print "$GUI_ID/$LAUNCH_LABEL" >/dev/null 2>&1; then
    launchctl print "$GUI_ID/$LAUNCH_LABEL" | grep -E "state|active count|program" | head -4
else
    echo "  未加载（未运行）"
fi

echo "=== 相关进程 ==="
pgrep -fl "tabby serve" || echo "  无 tabby 进程"
pgrep -fl "llama-server -m" || echo "  无 llama-server 进程"

echo "=== 端口 ==="
for p in $PORTS; do
    if lsof -nP -iTCP:$p -sTCP:LISTEN >/dev/null 2>&1; then
        echo "  $p LISTEN"
    else
        echo "  $p 空闲"
    fi
done

if [ -f "$LOG" ]; then
    echo "=== 日志末尾（$LOG）==="
    tail -5 "$LOG"
fi