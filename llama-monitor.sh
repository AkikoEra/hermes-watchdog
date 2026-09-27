#!/bin/bash
# 监控脚本 (纯看门狗): 探活失败交由 systemd 重启; 覆盖 llama-server / hermes-gateway / hermes-desktop
# - llama-server : 端口 24548 /v1/models
# - hermes-gateway: 端口 8642 /health
# - hermes-desktop: Electron GUI, 无端口, 按进程特征检测, 掉了用 `hermes desktop --skip-build` 拉起
export PATH="$HOME/.local/bin:$HOME/.hermes/hermes-agent/venv/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"

LOG_DIR="$HOME/logs"
MONITOR_LOG="$LOG_DIR/llama-monitor.log"
LLAMA_PID_FILE="$HOME/.hermes/qwen38.pid"
DESKTOP_STATE="$LOG_DIR/hermes-desktop.state"   # 记录上次拉起时间戳, 用于冷却
DESKTOP_COOLDOWN=600                            # 桌面端最多每 10 分钟尝试拉起一次, 防误判刷窗

# ---- 空闲重启 (llama-server 长时间无计算则重启, 用于回收内存膨胀) ----
LLAMA_ACTIVE_STATE="$LOG_DIR/llama-last-active"         # 最近一次"有计算"的时间戳
LLAMA_TASK_STATE="$LOG_DIR/llama-last-task"             # 最近一次看到的 id_task
LLAMA_IDLE_RESTART_STATE="$LOG_DIR/llama-idle-restart"  # 最近一次空闲重启的时间戳
IDLE_RESTART_AFTER=600                                  # 连续无计算多久触发 (秒, 600 = 10 分钟)
IDLE_RSS_MIN_GB=8                                       # 仅当 RSS 膨胀到此值以上才重启; 设为 0 则不检查、总是重启

mkdir -p "$LOG_DIR"

log_msg() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$MONITOR_LOG"
}

sync_llama_pid() {
    MAINPID=$(systemctl --user show -p MainPID --value llama-server 2>/dev/null)
    [ -n "$MAINPID" ] && [ "$MAINPID" != "0" ] && echo "$MAINPID" > "$LLAMA_PID_FILE"
}

# ---- 空闲检测: 从 /slots 取 is_processing 与 id_task ----
# 输出: "<is_processing 0|1> <max_id_task>"，失败输出 "ERR -1"
llama_activity() {
    curl -s -m 2 --noproxy '*' http://127.0.0.1:24548/slots 2>/dev/null | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    proc = any(s.get('is_processing') for s in d)
    task = max((s.get('id_task', -1) for s in d), default=-1)
    print('1' if proc else '0', task)
except Exception:
    print('ERR -1')
"
}

llama_rss_gb() {
    local pid; pid=$(systemctl --user show -p MainPID --value llama-server 2>/dev/null)
    [ -z "$pid" ] || [ "$pid" = "0" ] && { echo 0; return; }
    local kb; kb=$(awk '/VmRSS/{print $2}' /proc/"$pid"/status 2>/dev/null)
    [ -z "$kb" ] && { echo 0; return; }
    echo $((kb / 1048576))
}

# 空闲超过阈值则重启。防循环: 每个空闲周期只重启一次 (需先有新活动才会再次触发)
idle_restart_check() {
    local act; act=$(llama_activity)
    set -- $act
    local processing=$1 task=$2
    [ "$processing" = "ERR" ] && return 0

    local now; now=$(date +%s)

    # 正在计算 -> 记录活跃
    if [ "$processing" = "1" ]; then
        echo "$now" > "$LLAMA_ACTIVE_STATE"; return 0
    fi

    # 任务 id 变化也算有活动
    local lasttask; lasttask=$(cat "$LLAMA_TASK_STATE" 2>/dev/null || echo -1)
    if [ "$task" != "-1" ] && [ "$task" != "$lasttask" ]; then
        echo "$task" > "$LLAMA_TASK_STATE"
        echo "$now" > "$LLAMA_ACTIVE_STATE"
        return 0
    fi

    local lastactive; lastactive=$(cat "$LLAMA_ACTIVE_STATE" 2>/dev/null || echo "$now")
    local idle=$((now - lastactive))
    [ "$idle" -lt "$IDLE_RESTART_AFTER" ] && return 0

    # 本轮空闲是否已经处理过
    local lastrs; lastrs=$(cat "$LLAMA_IDLE_RESTART_STATE" 2>/dev/null || echo 0)
    [ "$lastrs" -gt "$lastactive" ] && return 0

    # 内存没膨胀就不折腾，10 分钟后再看
    if [ "$IDLE_RSS_MIN_GB" -gt 0 ]; then
        local rssgb; rssgb=$(llama_rss_gb)
        if [ "$rssgb" -lt "$IDLE_RSS_MIN_GB" ]; then
            log_msg "空闲 ${idle}s，但 RSS 仅 ${rssgb}GB (< ${IDLE_RSS_MIN_GB}GB)，内存未膨胀，不重启"
            echo "$now" > "$LLAMA_ACTIVE_STATE"
            return 0
        fi
    fi

    log_msg "已连续 ${idle}s 无计算，RSS $(llama_rss_gb)GB，空闲重启 llama-server 以回收内存..."
    systemctl --user restart llama-server
    sleep 2
    echo "$now" > "$LLAMA_IDLE_RESTART_STATE"
    echo "$now" > "$LLAMA_ACTIVE_STATE"
    sync_llama_pid
    log_msg "空闲重启完成，MainPID: $(cat "$LLAMA_PID_FILE" 2>/dev/null)"
}

# ---- llama-server ----
check_llama() {
    if curl -s -m 2 http://127.0.0.1:24548/v1/models > /dev/null 2>&1; then
        sync_llama_pid
        idle_restart_check
        return 0
    fi
    log_msg "llama-server 端口无响应，通过 systemd 重启..."
    systemctl --user restart llama-server
    sleep 2
    sync_llama_pid
    log_msg "llama-server 已由 systemd 重启，MainPID: $(cat "$LLAMA_PID_FILE" 2>/dev/null)"
}

# ---- hermes-gateway (端口 8642 /health) ----
check_gateway() {
    if curl -s -m 2 http://127.0.0.1:8642/health > /dev/null 2>&1; then
        return 0
    fi
    log_msg "hermes-gateway /health 无响应，通过 systemd 重启..."
    systemctl --user restart hermes-gateway
    log_msg "hermes-gateway 已重启"
}

# ---- hermes-desktop (Electron GUI) ----
desktop_alive() {
    # 命中任一即视为存活: 已打包 app 进程, 或 hermes desktop 启动器
    pgrep -f "hermes-agent/apps/desktop" > /dev/null 2>&1 || pgrep -f "hermes desktop" > /dev/null 2>&1
}

check_desktop() {
    if desktop_alive; then
        return 0
    fi
    log_msg "Hermes 桌面进程未检测到"

    LAST=$(cat "$DESKTOP_STATE" 2>/dev/null || echo 0)
    NOW=$(date +%s)
    if [ $((NOW - LAST)) -lt "$DESKTOP_COOLDOWN" ]; then
        log_msg "桌面端冷却期内 (上次拉起 $((NOW - LAST))s 前)，跳过，避免重复弹窗"
        return 1
    fi

    log_msg "尝试拉起 Hermes 桌面端 (hermes desktop --skip-build，经 systemd-run 继承图形会话环境)"
    # 必须经 systemd-run：本看门狗是 user service，环境是开机那一刻的快照，那时图形会话
    # 还没把 DISPLAY=:0 / WAYLAND_DISPLAY / XAUTHORITY 注册进 user manager，直接
    # setsid 拉起会在 Chromium 里报 "Missing X server or $DISPLAY" 然后立刻退出。
    # systemd-run --user 生成的新 unit 拿的是 user manager **当前**环境，图形登录后已含 DISPLAY。
    systemd-run --user --unit=hermes-desktop --collect \
        --setenv=HERMES_HOME="$HOME/.hermes" \
        "$HOME/.local/bin/hermes" desktop --skip-build \
        > "$LOG_DIR/hermes-desktop.log" 2>&1
    echo "$NOW" > "$DESKTOP_STATE"
    log_msg "已执行拉起命令 (日志: $LOG_DIR/hermes-desktop.log)"
}

log_msg "监控进程启动 (目标: llama-server / hermes-gateway / hermes-desktop)"

check_llama
check_gateway
check_desktop

# 循环监控
while true; do
    sleep 60
    check_llama
    check_gateway
    check_desktop
done
