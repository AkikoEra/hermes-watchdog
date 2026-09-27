# hermes-watchdog

本地大模型工作站的**自建运维组件**合集。台面上的东西（llama.cpp、Hermes、Codex）都是现成的，这里放的是为了让它们在这台机器上**稳定协作**而自己写的那两层胶水：

| 组件 | 文件 | 作用 | 详细文档 |
| --- | --- | --- | --- |
| **协议代理** | `responses-proxy.py` | 把 Codex 只会说的 Responses API 翻译成 llama-server 能听懂的 Chat Completions API | [docs/responses-proxy.md](docs/responses-proxy.md) |
| **看门狗** | `llama-monitor.sh` | 定时探活 llama-server / hermes-gateway / hermes-desktop，挂了交给 systemd 重启 | [docs/watchdog.md](docs/watchdog.md) |

> 仓库名 `hermes-watchdog` 只反映了第二个组件，已经不太准了。留着没改名是为了不折腾已有的本地路径和远端链接。

## 全局拓扑

```
                        ┌──────────────────────────────────────────┐
                        │            llama-server :24548           │
                        │   Qwen3.8-27B IQ3_XXS / ROCm / 单 slot    │
                        │   （唯一的模型本体，只讲 chat/completions）│
                        └──────────────────────────────────────────┘
                              ▲              ▲                 ▲
          chat/completions    │              │  chat/completions│
                              │              │                 │
        ┌─────────────────────┴───┐   ┌──────┴──────────┐  ┌───┴─────────────┐
        │  responses-proxy :24551 │   │  Hermes / dsh   │  │ 其它直连客户端   │
        │  （Responses→Chat 翻译） │   │  （原生兼容）    │  │                 │
        └────────────▲────────────┘   └──────▲──────────┘  └─────────────────┘
                     │ Responses API         │
              ┌──────┴──────┐        ┌───────┴──────────────────────┐
              │  Codex CLI  │        │ hermes-gateway :8642         │
              │  （本机主力）│        │ （公网消息平台入口 /health）  │
              └─────────────┘        └──────────────────────────────┘

        ┌───────────────────────────────────────────────────────────────┐
        │ qwen38-monitor（看门狗）                                       │
        │  每 60s 探活上面三个：llama-server / hermes-gateway / desktop    │
        │  探活失败 → 交给 systemd 重启（它自己不 spawn 不 kill）           │
        └───────────────────────────────────────────────────────────────┘
```

端口约定（本文档范围内）：

| 端口 | 服务 | 归属 |
| --- | --- | --- |
| 24548 | llama-server（模型本体） | 本机既有部署 |
| 24551 | responses-proxy（协议翻译） | **本仓库** |
| 8642 | hermes-gateway | 本机既有部署 |
| 24550 | hermes shield proxy（机器人请求脱敏） | 本机既有部署，不在本仓库 |

## 快速部署

两份组件都是「一个脚本 + 一个 systemd user unit」，部署方式一致：

```bash
# 0) 前提：先有 llama-server（24548）和 hermes，且有 linger
loginctl enable-linger "$USER"

# 1) 协议代理（Codex 用本地模型的前提）
install -m 0755 responses-proxy.py ~/scripts/
cp deploy/responses-proxy.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now responses-proxy

# 2) 看门狗
install -m 0755 llama-monitor.sh ~/scripts/
cp deploy/qwen38-monitor.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qwen38-monitor

# 3) 验收
ss -ltnp | grep -E '24548|24551'                     # 两个端口都在
codex exec --skip-git-repo-check "只回复 pong"        # Codex 走通
systemctl --user status responses-proxy qwen38-monitor
```

`deploy/` 里的 unit 用 `%h`（systemd 的 home 展开符），脚本里用 `$HOME`，所以不绑死用户名；但**脚本内部对 `~/.local/bin/hermes`、`~/.hermes/hermes-agent/venv` 这些路径有假设**，换机器要按各自文档里的「部署」一节调整。

## 环境前提

- Arch Linux（但脚本本身不依赖发行版）
- AMD GPU + ROCm/HIP 跑 llama.cpp（本项目用的是 kvmem 分支，`llama-server` 对外就是标准 OpenAI 兼容接口）
- systemd user 实例（所有服务都跑在 `systemctl --user` 下，不碰系统级）
- `curl`、`python3`；代理额外需要 Python 的 `requests`

## 为什么是这两样东西

这套环境里真正需要自己写的只有两处胶水，作者当初的判断是：

1. **协议不通的地方才写代理**。Codex 强制 Responses、llama.cpp 只有 Chat Completions，这个缝只能自己缝。缝的时候尽量少做转换、把上游错误完整暴露给下游——细节见 [docs/responses-proxy.md](docs/responses-proxy.md) 的第 5 节（那一节基本是踩坑记录）。
2. **进程管理交给 systemd**。看门狗只负责"判断 + 触发重启"，不自己当 supervisor。这样任何组件都可以单独 `systemctl --user restart`，不会出现两套逻辑抢同一个进程。

两份文档都是按"**将来要从零重写一份**"的标准写的：包含架构、思路、协议细节、每一段代码为什么那么写、踩过的坑（现象 → 原因 → 修法）、以及分级复刻清单和测试 playbook。改动前建议先读对应文档的「已知坑」一节。
