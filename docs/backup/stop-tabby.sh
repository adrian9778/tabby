#!/bin/bash
# 停止 Tabby 服务（launchd 托管 + 相关进程），并确认端口已释放。
#
# 用法:
#   ./stop-tabby.sh            # 停止服务
#   ./stop-tabby.sh --force    # 强制停止，忽略错误
set -euo pipefail

FORCE=false
if [ "${1:-}" = "--force" ]; then
    FORCE=true
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LAUNCH_LABEL="com.tabbyml.tabby"
GUI_ID="gui/$(id -u)"
PLIST="$HOME/Library/LaunchAgents/$LAUNCH_LABEL.plist"

echo "[stop] 正在停止 $LAUNCH_LABEL ..."

# 1. 停止 launchd job（先 bootout 再 unload，兼容不同 macOS 版本）
if launchctl print "$GUI_ID/$LAUNCH_LABEL" >/dev/null 2>&1; then
    launchctl bootout "$GUI_ID/$LAUNCH_LABEL" 2>/dev/null || true
fi
if [ -f "$PLIST" ]; then
    launchctl unload -w "$PLIST" 2>/dev/null || true
fi

# 2. 杀 tabby 主进程
pkill -f "tabby serve" 2>/dev/null || true

# 3. 杀 llama-server 子进程（tabby 退出后会变成孤儿，需单独清理）
pkill -f "llama-server -m" 2>/dev/null || true

# 4. 等待所有相关进程退出（最多 10s）
for i in $(seq 1 10); do
    if ! pgrep -f "tabby serve" >/dev/null 2>&1 && ! pgrep -f "llama-server -m" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

# 5. 仍有残留则强制杀
if pgrep -f "tabby serve" >/dev/null 2>&1 || pgrep -f "llama-server -m" >/dev/null 2>&1; then
    if $FORCE; then
        pkill -9 -f "tabby serve" 2>/dev/null || true
        pkill -9 -f "llama-server -m" 2>/dev/null || true
    else
        echo "[stop] 警告：仍有进程残留，未强制终止。加 --force 重试。" >&2
        exit 1
    fi
fi

# 6. 确认端口释放
sleep 1
PORTS="9080 30888 30889 30890"
BUSY=""
for p in $PORTS; do
    if lsof -nP -iTCP:$p -sTCP:LISTEN >/dev/null 2>&1; then
        BUSY="$BUSY $p"
    fi
done

if [ -n "$BUSY" ]; then
    echo "[stop] 警告：端口$BUSY 仍被占用" >&2
    exit 1
fi

echo "[stop] Tabby 已完全停止，端口 $PORTS 全部释放。"