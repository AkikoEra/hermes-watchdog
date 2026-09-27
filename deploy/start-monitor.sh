#!/bin/bash
# 临时/调试用启动方式：不开 systemd，直接后台跑看门狗。
# 正式部署请用 deploy/qwen38-monitor.service（见 README「部署」）。
set -eu

LOG_DIR="${LOG_DIR:-$HOME/logs}"
SCRIPT="${SCRIPT:-$HOME/scripts/llama-monitor.sh}"

mkdir -p "$LOG_DIR"

pkill -f "llama-monitor" 2>/dev/null || true
sleep 1

nohup "$SCRIPT" > "$LOG_DIR/monitor-out.log" 2>&1 &
echo "启动完成，PID: $!（输出: $LOG_DIR/monitor-out.log）"
