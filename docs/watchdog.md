# llama-monitor.sh —— 本地 LLM 全家桶看门狗

（脚本文件名是 `llama-monitor.sh`，systemd unit 名是 `qwen38-monitor`；两个名字都不太准，因为最初只看 `llama-server`，后来扩到 gateway 和桌面端。为不动已在用的部署，都保持没改。）

纯看门狗：定时探活，挂了就交给 systemd 重启。

跑在 Arch Linux + AMD GPU（ROCm/HIP 跑 llama.cpp kvmem 分支）的个人工作站上，负责看住三样东西：

| 目标 | 探活方式 | 恢复动作 |
| --- | --- | --- |
| `llama-server` | `GET http://127.0.0.1:24548/v1/models` | `systemctl --user restart llama-server` |
| `hermes-gateway` | `GET http://127.0.0.1:8642/health` | `systemctl --user restart hermes-gateway` |
| `hermes-desktop` | 进程特征匹配（Electron 打包产物 / 启动器），无端口可探 | 经 `systemd-run --user` 拉起 `hermes desktop --skip-build`（带 600s 冷却） |

> 脚本文件名 `llama-monitor.sh` 是历史遗留——它最初只看 `llama-server`，后来扩到 gateway 和桌面端。为不动已在用的 systemd unit，文件名保持没改。

## 设计取向

- **纯看门狗，不自建进程管理**：脚本只做「探活 + 触发重启」，进程生命周期完全交给 systemd（各 unit 都是 `Restart=always`）。这样不存在两套 supervisor 抢同一个进程的问题。
- **串行巡检、60 秒一轮**：本地单卡机器，巡检本身要打 `/v1/models` 和 `/slots`，串行足够且更省事。
- **恢复动作要幂等且可观测**：每次触发都写日志，失败也写，方便回溯「到底是它自己恢复的，还是被看门狗拉起来的」。
- **防误判**：桌面端拉起带冷却（避免探活抖动导致反复弹窗）；llama-server 的空闲重启每个空闲周期只触发一次（见下）。

## 运行机制

主循环（`llama-monitor.sh` 末尾）：

```
启动时立即跑一轮 → 之后每 60s 跑一轮
每轮依次：check_llama → check_gateway → check_desktop
```

### llama-server：探活 + 空闲重启

探活失败 → `systemctl --user restart llama-server`。

探活成功时额外做**空闲重启**判断，目的是回收长时间运行后膨胀的显存/内存：

1. 从 `/slots` 读 `is_processing` 和 `id_task`
2. `is_processing == 1`，或 `id_task` 发生变化 → 记录「最近活跃时间」
3. 连续 `IDLE_RESTART_AFTER`（默认 600s）无活动才继续往下走
4. **仅当 RSS ≥ `IDLE_RSS_MIN_GB`（默认 8GB）才真的重启** —— 内存没膨胀就不折腾
5. 同一轮空闲周期只重启一次：重启后把活跃时间戳刷新，必须等来新活动才会再次触发（防重启循环）

### hermes-desktop：进程特征探活

桌面端是 Electron GUI，没有健康检查端口，只能按进程特征判断：

```bash
pgrep -f "hermes-agent/apps/desktop" || pgrep -f "hermes desktop"
```

判定为「不在」时，先看冷却计时文件；冷却期内只记日志不动作。

## 配置项

都在 `llama-monitor.sh` 顶部，按需改：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `DESKTOP_COOLDOWN` | `600` | 桌面端两次拉起尝试的最小间隔（秒） |
| `IDLE_RESTART_AFTER` | `600` | llama-server 连续无计算多久算空闲（秒） |
| `IDLE_RSS_MIN_GB` | `8` | 空闲重启的 RSS 门槛；设 `0` 表示不检查、总是重启 |
| `LOG_DIR` | `$HOME/logs` | 日志与状态文件目录 |
| `LLAMA_PID_FILE` | `$HOME/.hermes/qwen38.pid` | 记录 llama-server 的 MainPID，方便外部脚本取用 |

端口（`24548` / `8642`）目前写死在函数里，换端口需要改 `check_llama` / `check_gateway`。

## 部署

### 1. 放脚本

```bash
install -m 0755 llama-monitor.sh ~/scripts/llama-monitor.sh
```

脚本里假设了几个路径，按实际环境调整：

- `~/.local/bin/hermes`（Hermes CLI）
- `~/.hermes/hermes-agent/venv/bin`（Hermes 的 venv，会加进 `PATH`）
- `HERMES_HOME` 默认 `~/.hermes`

### 2. systemd user unit

`deploy/qwen38-monitor.service`：

```ini
[Unit]
Description=LLM Monitor for qwen38
After=default.target

[Service]
Type=simple
ExecStart=%h/scripts/llama-monitor.sh
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
mkdir -p ~/.config/systemd/user
cp deploy/qwen38-monitor.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qwen38-monitor
```

`Restart=always` 让看门狗自己也被 systemd 看着——它崩了会被拉起来，看门狗不需要自我守护。

### 3. 让它在没有登录会话时也能跑

```bash
loginctl enable-linger "$USER"
```

`linger` 开启后，`systemd --user` 会在开机时启动（不等图形登录），被它管理的 unit 也会自动拉起。

> 注意：这也意味着**看门狗一开机就跑起来了，而那时图形会话还没就绪**——这正是下面「已知坑 1」的根源。

## 日志与状态文件

都在 `$LOG_DIR`（默认 `~/logs`）：

| 文件 | 用途 |
| --- | --- |
| `llama-monitor.log` | 主日志：每轮触发的动作、跳过原因 |
| `hermes-desktop.state` | 桌面端上次拉起时间戳（冷却用） |
| `llama-last-active` | 最近一次观测到「有计算」的时间戳 |
| `llama-last-task` | 最近一次看到的 `id_task` |
| `llama-idle-restart` | 最近一次空闲重启的时间戳 |
| `hermes-desktop.log` | 拉起桌面端命令本身的输出（应用内部日志在 `~/.hermes/logs/desktop.log`） |

## 已知坑（都是踩过的）

### 1. 拉起图形程序必须经 `systemd-run`，不能直接 `setsid`

看门狗是 systemd user service，**它的环境是开机那一刻的快照**——那时图形会话还没把 `DISPLAY` / `WAYLAND_DISPLAY` / `XAUTHORITY` 通过 `dbus-update-activation-environment` 注册进 user manager。在 Wayland 会话下直接 `setsid hermes desktop` 拉起来的 Chromium 会立刻退出：

```
ERROR:ui/ozone/platform/x11/ozone_platform_x11.cc:256] Missing X server or $DISPLAY
ERROR:ui/aura/env.cc:257] The platform failed to initialize.  Exiting.
```

而 `systemd-run --user` 生成的新 unit 拿的是 user manager **当前**环境，图形登录后已含 `DISPLAY`，所以能正常起来：

```bash
systemd-run --user --unit=hermes-desktop --collect \
    --setenv=HERMES_HOME="$HOME/.hermes" \
    "$HOME/.local/bin/hermes" desktop --skip-build
```

排查提示：这种情况**启动器自己的日志里没有新记录**，得看桌面应用的 `~/.hermes/logs/desktop-chromium.log`。

### 2. curl 打本地端口要加 `--noproxy '*'`

如果 shell 里 `http_proxy` / `ALL_PROXY` 指向本机代理（如 Clash `127.0.0.1:7897`），curl 会把 `127.0.0.1` 的请求也丢给代理，代理常以 HTTP/1.0 + keep-alive 回包导致 curl **挂到超时**，很容易被误判成服务端故障。探活一律带 `--noproxy '*'`。

### 3. 别用 `pkill -f '<完整路径模式>'`

`pkill -f` 匹配的是整条命令行，而你自己那条 `pkill -f 'linux-unpacked/Hermes'` 命令的 cmdline 里就含这个字符串——**它会把自己（连同当前 shell）一起杀掉**。用字符类写法规避：

```bash
pkill -f 'linux-unpacked/[H]ermes'
```

### 4. 探活抖动 vs 冷却

桌面端探活用的是进程特征匹配，Hermes 启动/退出过程中有几个短暂的状态窗口，冷却就是为了挡住这段时间的误判。冷却值调小会让「应用真的挂了」恢复得更快，但可能带来重复弹窗。

## 依赖

- `bash`
- `curl`
- `python3`（解析 `/slots` 的 JSON）
- systemd（user 实例 + linger）
- 被监控的三个东西各自的运行环境（llama-server / hermes）

## 如果要重写：复刻清单

核心思路只有两条，先记住它们，代码是自然结果：

1. **探活 + 转交**：脚本本身不 spawn、不 kill 进程，只判断"活着吗"，恢复动作全部走 `systemctl --user restart <unit>`。这样不存在两套 supervisor 抢同一个进程。
2. **每个目标都要有自己的"抖动防护"**：llama-server 用「每空闲周期只重启一次」，桌面端用「冷却计时」。

按顺序复刻：

- [ ] 主循环骨架：启动立刻跑一轮，之后 `while true; do sleep 60; ...; done`
- [ ] 日志函数（追加到固定文件，带时间戳）—— 没有日志的看门狗等于没有
- [ ] **目标 1：llama-server**
  - [ ] 探活：`curl -s -m 2 --noproxy '*' .../v1/models`（`--noproxy` 的原因见「已知坑 2」）
  - [ ] 失败 → `systemctl --user restart llama-server`
  - [ ] 额外做空闲重启：读 `/slots` 的 `is_processing` + `id_task` 判断"最近活跃时间" → 连续超时才考虑 → 再加 RSS 门槛 → **每周期只触发一次**（防重启循环的关键，靠比较两个时间戳实现）
- [ ] **目标 2：hermes-gateway**
  - [ ] 探活：`curl -s -m 2 --noproxy '*' http://127.0.0.1:8642/health`
  - [ ] 失败 → `systemctl --user restart hermes-gateway`
- [ ] **目标 3：hermes-desktop**
  - [ ] 探活：`pgrep -f` 匹配进程特征（GUI 没有端口可探）
  - [ ] 冷却：把上次拉起时间写文件，冷却期内只记日志
  - [ ] 拉起：**必须经 `systemd-run --user`**，直接 `setsid` 会因为缺 DISPLAY 静默失败（完整原因见「已知坑 1」）
- [ ] systemd unit：`Restart=always` + `RestartSec=10`（让 systemd 也看着看门狗自己）
- [ ] `loginctl enable-linger`，否则没登录会话时它不跑（但也会引入「开机即跑、图形会话未就绪」的时序问题）

容易写错的点：

| 容易写错 | 正确做法 | 原因 |
| --- | --- | --- |
| 用 `setsid`/`nohup` 直接拉起图形程序 | `systemd-run --user` | 服务环境里没有 DISPLAY |
| 空闲判断只看时间 | 时间 **且** RSS 门槛 | 内存没膨胀时重启是纯损失 |
| 重启后不刷新活跃时间戳 | 重启后刷新 | 否则每分钟都会重启一次 |
| `pkill -f '完整路径'` | `pkill -f '路径中加 [X] 字符类'` 或按 PID kill | pattern 会匹配到自己 |
| curl 本地端口不加 `--noproxy` | 一律加 | 会被本机代理劫持（见「已知坑 2」） |
| 探活只看一次结果 | 带冷却/防抖 | 启动/退出过程中的瞬时状态会误判 |
