# responses-proxy.py —— 让 Codex 用上本地 llama-server

一份「协议翻译器」的完整说明：要解决什么问题、协议怎么映射、每一段代码为什么那么写、踩过哪些坑、以及**如果哪天要从零重写一份，该怎么做**。

---

## 1. 为什么需要这东西

三方各自的约束，单独看都没问题，凑在一起就打架：

| 角色 | 能力 | 约束 |
| --- | --- | --- |
| Codex CLI | 只会调 **Responses API**（`POST /v1/responses`） | `wire_api` 在 0.155.1 **只接受 `responses` 一个值** |
| llama.cpp `llama-server` | 只实现 **Chat Completions API**（`/v1/chat/completions`、`/v1/messages`） | 没有 `/v1/responses` |
| 我 | 想用本地模型跑 Codex | —— |

Codex 侧有多硬？试着让它改用 chat/completions，直接报：

```
Error loading config.toml: unknown variant `chat_completions`, expected `responses`
in `model_providers.llamacpp.wire_api`
```

也就是说**不是"推荐用 responses"，而是枚举里根本没有别的选项**。所以中间必须有一层把 Responses 翻译成 Chat Completions 的代理。这就是本文件存在的唯一理由。

```
┌─────────┐  Responses API   ┌──────────────────┐  Chat Completions  ┌───────────────┐
│  codex  │ ───────────────► │ responses-proxy  │ ─────────────────► │ llama-server  │
│  CLI    │ ◄─────────────── │  :24551          │ ◄───────────────── │ :24548        │
└─────────┘   SSE events     └──────────────────┘   SSE chunks       └───────────────┘
```

选 `http.server` 而不是 FastAPI/Flask：单机、单客户端、每轮一个请求，标准库够用，而且**不引入依赖**（唯一的外部依赖是 `requests`，通常本来就有）。这个代理的复杂度全在协议细节上，不在并发上，所以没必要上框架。

---

## 2. 协议映射总览

### 2.1 请求方向：Responses → Chat

| Responses 请求字段 | 映射到 Chat | 说明 |
| --- | --- | --- |
| `instructions` | 第一条 `system` 消息 | 系统提示 |
| `input`（字符串或 item 数组） | `messages` | 见下表 |
| `tools` | `tools` | 只透传 `type == "function"` 的 |
| `tool_choice` | `tool_choice` | 默认 `auto` |
| `max_output_tokens` | `max_tokens` | 名字不一样 |
| `temperature`/`top_p`/`stop`/`seed` | 同名 | 直接透传 |
| `stream` | `stream` | 一致；流式时额外加 `stream_options.include_usage` |
| `previous_response_id` | 无对应概念 | 用内存表 `STORE` 回放上一轮的 output items |

`input` 里的 item 类型映射：

| Responses item | Chat message |
| --- | --- |
| `{type:"message", role, content:[{type:"input_text",text}...]}` | `{role, content: <拼接后的纯文本>}` |
| `{type:"function_call", call_id, name, arguments}` | `{role:"assistant", content:null, tool_calls:[...]}` |
| `{type:"function_call_output", call_id, output}` | `{role:"tool", tool_call_id, content}` |

注意 `function_call` / `function_call_output` 必须按**成对**回放，否则后端会因为 `tool_call_id` 对不上而报错。这是多轮工具调用的关键。

### 2.2 响应方向：Chat SSE → Responses SSE

后端流式返回的是**扁平的 chunk**，只有 `delta.content` / `delta.reasoning_content` / `delta.tool_calls`；Codex 要的是**有生命周期语义的事件序列**。映射关系：

```
后端 chunk 序列                          代理发出的事件序列
─────────────────────────────────────────────────────────────────────
（连接建立）                        →  response.created
                                      response.in_progress

delta.reasoning_content:"We"       →  response.output_item.added        ← 只发一次，建「活跃 item」
                                      response.reasoning_summary_part.added
delta.reasoning_content:" need"    →  response.reasoning_summary_text.delta
   …（N 个 chunk）…                   …（N 个 delta）…
（首个 content 到达 / 流结束）      →  response.reasoning_summary_text.done
                                      response.reasoning_summary_part.done
                                      response.output_item.done

delta.content:"pong"               →  response.output_item.added        ← 只发一次
                                      response.content_part.added
delta.content:"!"                  →  response.output_text.delta
   …                                 …
（流结束）                          →  response.output_text.done
                                      response.content_part.done
                                      response.output_item.done

delta.tool_calls[…]                →  （累积，不立即发）
（流结束，累积完）                  →  response.output_item.added (function_call)
                                      response.function_call_arguments.delta
                                      response.function_call_arguments.done
                                      response.output_item.done

（最后）                            →  response.completed
```

**顺序不能乱，字段不能缺** —— 下面第 4、5 节解释为什么。

---

## 3. 代码逐段解释

### 3.1 顶部常量与状态

```python
BACKEND = "http://127.0.0.1:24548/v1"     # llama-server
LISTEN  = ("127.0.0.1", 24551)            # 只监听回环，不对外

STORE = {}              # previous_response_id -> {"items": [...]}
STORE_LOCK = threading.Lock()
```

`STORE` 支撑多轮上下文：Codex 在 `store=true` 时会带 `previous_response_id`，只发**增量** input（新的一轮用户消息）。代理必须把这之前所有 output items 回放成 messages，否则模型只看到一个孤零零的新问题、完全失忆。

**局限**：纯内存，代理重启即丢。丢了不会报错，只会「上下文莫名少了一截」。生产里由 systemd 保持长跑（`Restart=on-failure`），平时够用；真需要持久化得换成 sqlite。

`ThreadingHTTPServer` 每个连接一个线程，所以 `STORE` 必须加锁。实际使用是严格串行的（Codex 一次一轮），锁是防御性的。

### 3.2 `build_messages_and_tools()` —— 最容易出事的一段

除了做上面那张表里的映射，它额外干了一件**非直觉的事：把所有 system / developer 文本合并成唯一一条开头的 system 消息**。

```python
if role in ("system", "developer"):
    if text.strip():
        sys_parts.append(text)   # 收集，不直接 append 进 messages
    return
...
if sys_parts:
    messages.insert(0, {"role": "system", "content": "\n\n".join(sys_parts)})
```

**为什么**：qwen38 用的 chat template 里有这么一段校验（`chat_template_qwen38.jinja:106-109`）：

```jinja
{%- if message.role == "system" %}
    {%- if not loop.first %}
        {{- raise_exception('System message must be at the beginning.') }}
    {%- endif %}
```

而 Codex 会在 `input` 里塞 `role=developer` 的 skills 指令（有时还夹在中间）。这些消息一旦按原样透传，模板直接抛异常，后端返回 **400**：

```
{"error":"chat template: ... Error: Jinja Exception: System message must be at the beginning."}
```

**抉择点**：改模板还是改代理？答案是**改代理**。模板属于模型资产（跟着模型走、可能被上游更新覆盖），而且它对"system 必须在首位"的要求本身是合理的；需要迁就 Codex 的怪异输入的是代理这一层。所以合并逻辑放在这里，模型侧一行不动。

### 3.3 `chat_payload()` —— 拼后端请求

两个值得注意的地方：

```python
if payload["stream"]:
    payload["stream_options"] = {"include_usage": True}
```

llama.cpp 默认不会在流式响应里给 `usage`。而 Responses 的 `response.completed` **必须**带 usage 对象（第 4 节），所以得主动要求后端在最后一个 chunk 附带。实测这个参数有效。

```python
mp = body.get("max_output_tokens")
if mp is not None:
    payload["max_tokens"] = mp
```

只映射这一个长度字段，且用 `is not None` 判断（`0` 也算有效值）。其余没有对应关系的 Responses 字段（`store`、`reasoning`、`text`、`parallel_tool_calls`…）直接丢弃——降级不做比做错好。

### 3.4 三个"字段必须齐全"的构造器

这三个函数看着啰嗦，但每一行都是被 Codex 的解析器逼出来的（见第 4 节）。**如果哪天要精简，先看第 4 节再动手。**

```python
def usage_obj(usage):
    return {
        "input_tokens": pt,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": ct,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": ...,
    }
```
- `input_tokens_details` 必须**同时**有 `cached_tokens` 和 `cache_write_tokens` 两个键。
- 后端给的 `prompt_tokens`/`completion_tokens` 对应 `input_tokens`/`output_tokens`，名字要换。

```python
def msg_item(item_id, text, status="completed"):
    return {
        "id": item_id, "type": "message", "status": status,
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
```
- `id` / `status` / `role` / `content` 都要有；`content` 里每个 part 要有 `annotations`（哪怕空数组）。

```python
def response_obj(resp_id, model, status, output, usage=None):
    return {
        "id": ..., "object": "response", "created_at": ..., "model": ...,
        "status": status, "output": output,
        "tool_choice": "auto", "tools": [], "parallel_tool_calls": False,
        "usage": usage_obj(usage) if status == "completed" else None,
    }
```
- `usage` 对 `completed` 必须是对象，对 `in_progress` 可以是 `null`。

### 3.5 `handle_responses()` —— 主干

分成非流式和流式两条。**Codex 只用流式**，非流式分支是为了让 `curl` 调试方便（见第 7 节），顺手也服务其它客户端。

非流式分支的要点是：`Content-Length` 必须发（否则 HTTP/1.0 靠关闭连接定界，客户端要等到 EOF），`usage` 从后端响应直接取。

流式分支的骨架：

```python
self.send_response(200)
self.send_header("Content-Type", "text/event-stream; charset=utf-8")
self.send_header("Cache-Control", "no-cache")
# 注意：这里**故意不发** Connection: keep-alive（原因见 5.4）
self.end_headers()

w.write(sse("response.created", ...))        # 先把生命周期头部发出去
w.write(sse("response.in_progress", ...))
w.flush()

with requests.post(f"{BACKEND}/chat/completions", json=payload, stream=True) as r:
    if r.status_code != 200:                 # 必须查！原因见 5.1
        ...发 response.failed + 打日志，return
    for raw_line in r.iter_lines(decode_unicode=False):   # 自己按 UTF-8 解，见 5.3
        ...
        delta = obj["choices"][0]["delta"]
        if delta.get("reasoning_content"): ...   # 思考
        if delta.get("content"): ...             # 正文
        for tc in delta.get("tool_calls") or []: ...   # 累积工具调用

finish_reasoning()          # 幂等收尾（思考段可能没等到正文就结束了）
# 收尾正文 → 组装 output → 收尾工具调用 → 发 response.completed
```

几个实现细节：

- **`seq`/`n()`**：`sequence_number` 单调递增。用一个单元素 list 而不是 `nonlocal` 整数，是因为 `finish_reasoning()` 这个闭包也要自增它。
- **`finish_reasoning()` 幂等**：用 `reasoning_done` 标记。它可能在两个地方被调用——首个 `content` 到达时（正常情况）和流结束收尾时（模型只想不答或直接调工具）。重复调用不能重复发事件。
- **`output_index` 动态计算**：reasoning 占 0、message 占 1（如果前面有 reasoning），function_call 接着往后排。不能全部硬编码 0，否则 Codex 侧 item 归属会乱。`text_index = 1 if reasoning_open else 0`。
- **最终 `output` 数组的顺序**必须和事件里的 `output_index` 一致：reasoning → message → tool calls。这个数组既进 `response.completed`，也进 `STORE` 供下一轮回放。
- **工具调用只在流结束时成批发**：后端把它们切成多个 chunk（`index` 区分），需要按 index 累积 `id`/`name`/`args` 再一次性发完整事件。中途发半截 arguments 对 Codex 没意义。

### 3.6 `Handler` —— 路由

```
GET  /v1/models, /models   → 透传后端的模型列表
GET  /health, /            → {"status":"ok"}
POST /v1/responses         → handle_responses()
其它                        → 404
```

`do_GET` 里 `/v1/models` 也加了 `Content-Length` 和 `charset=utf-8`（同样是被客户端行为教育过的）。`log_message` 被覆写为空——默认会往 stderr 打每条请求，噪声太大；需要请求级日志自己加。

---

## 4. 与 Codex 的契约：为什么字段一个都不能少

这一节是整份文档最该记住的部分。

Codex 用的是 **Rust + serde 严格反序列化**。它的 SSE 解析大致是：拿到 `data:` 的 JSON → 按 `type` 字段匹配 → 把整个 payload 反序列化成对应的结构体。**反序列化失败不会报错、不会提示，就是这条事件被丢掉**（`let Ok(ev) = ... else { continue }` 那种写法）。

于是症状会非常反直觉：**代理明明发了正确的内容，Codex 却什么都没收到。**

我是从 codex 的二进制里把结构体字段挖出来对照的（`strings` 出来的 serde 元数据里有形如 `struct X with N elements` 和字段名连成的字符串）：

```
struct ResponseCompleted with 4 elements
struct ResponseCompletedUsage with 6 elements
    input_tokens input_tokens_details output_tokens output_tokens_details
    total_tokens codex_rollout_budget_units
struct ResponseCompletedInputTokensDetails with 2 elements   → cached_tokens, cache_write_tokens
struct ResponseCompletedOutputTokensDetails with 1 element   → reasoning_tokens
struct ResponseItem::Message with 5 elements
struct variant ContentItem::OutputText with 1 element        → text
```

> 说明：字段**清单**是从二进制里读出来的硬证据；某个字段"是否必需"是从实际症状反推的（拿掉就坏 / 补上就好）。要完全确定得对着 codex 的 Rust 源码看，但那不是自建代理需要的前提。

### 症状 → 原因 对照表

| 观察到的症状 | 真实原因 | 修法 |
| --- | --- | --- |
| `tokens used 0`，模型没输出，也不报错 | `response.completed` 反序列化失败被丢弃（`usage` 字段不合法 / 顶层缺 `id`） | usage 补齐 6 个字段；`id`/`usage`/`usage_metadata` 放到**事件顶层** |
| `ReasoningSummaryDelta without active item`（每个 delta 一条 ERROR） | 只发了 `reasoning_summary_part.added`，没有先建"活跃 item" | 先发 `response.output_item.added`（item.type = `reasoning`），收尾再发 `output_item.done` |
| `stream disconnected before completion: idle timeout waiting for SSE` | 思考阶段代理一个事件都没发，Codex 的流空闲计时器超时 | 转发 `reasoning_content` 为 `reasoning_summary_*` 事件（顺带把思考过程显示出来） |
| 中文全成 `ä½ å¥½` 这种拉丁乱码 | `iter_lines(decode_unicode=True)` 按 ISO-8859-1 解了 UTF-8 字节 | `decode_unicode=False` + 自己 `.decode("utf-8")` |
| `tokens used 0` 且是**接了后端 400 之后**出现 | 后端返回的是普通 JSON 错误体、不是 SSE，代理当空流处理，发了空的 completed | 检查 `r.status_code != 200` → 发 `response.failed` + 打日志 |
| curl 测 SSE 永远收不到结束 | HTTP/1.0 + 无 Content-Length + 发了 `Connection: keep-alive`，连接不关 | 不发 keep-alive，靠关连接表示流结束 |

### 关于 `response.completed` 的顶层字段（最坑的一个）

直觉上 usage 应该待在 `response.usage` 里（嵌套）。但 Codex 的 `ResponseCompleted` 结构体是**在事件顶层**读 `id` / `usage` / `usage_metadata` 的。只放嵌套层的结果就是：内容都在，`response.completed` 却被整条丢弃 → turn 结束、零输出、token 归零。

所以最后发出的形状是"两层都放"（多给的字段 serde 会忽略，是安全的）：

```json
{
  "type": "response.completed",
  "sequence_number": 9,
  "id": "resp_...",                                   ← 顶层，Codex 读这个
  "usage": {"input_tokens": ..., ...},                ← 顶层
  "usage_metadata": {"turn_id": "resp_...", "create_time": ...},
  "response": { "id": ..., "usage": {...}, "output": [...] }   ← 标准形态，给人/其它客户端看
}
```

---

## 5. 踩过的坑（现象 / 原因 / 修法）

### 5.1 后端错误被静默吞掉 —— 最阴的一个

**现象**：Codex 说 `tokens used 0`、没有任何回复、**也不报错**。查后端日志发现那条请求**根本没到 llama-server**。

**原因**：`requests.post(..., stream=True)` 对非 2xx **不抛异常**，返回的对象照样能 `iter_lines()`。后端返回的 400 是普通 JSON（`{"error": "..."}`），不是 SSE，于是 `line.startswith("data:")` 全不匹配、循环空转、一个 delta 都没产生。代码随后一路走到"收尾"，发出一个 `output` 为空、`usage=0` 的 `response.completed`——对 Codex 来说这就是一次"成功的空回复"。

**修法**：

```python
if r.status_code != 200:
    print(f"[responses-proxy] backend HTTP {r.status_code}: {r.text[:2000]}", flush=True)
    w.write(sse("response.failed", {...}))
    return
```

**教训**：这个坑让一个真实的 400（模板报错）伪装成了"模型不说话"，排查方向完全跑偏。**任何代理都必须把上游的失败翻译成下游能理解的事件**，否则错误信息在最关键的一层消失。

### 5.2 模板的 system 首位检查（详见 3.2）

不重复了，要点是：**错误在 400 里写着，先修好 5.1 才能看见它。**

### 5.3 `decode_unicode=True` 的 Latin-1 陷阱

**现象**：Codex 里所有中文都是 `planãè¯» STATE.md çå½åè¿åº¦` 这种乱码，ASCII 完全正常。

**原因**：`requests` 的 `iter_lines(decode_unicode=True)` 用 `r.encoding` 解码。llama-server 的 SSE 响应头是 `Content-Type: text/event-stream`（**不带 charset**），按 RFC 2616，`requests` 对这种 text/* 回退到 **ISO-8859-1**。于是 UTF-8 的中文被逐字节当成 Latin-1 解成 mojibake，再被 `json.dumps(..., ensure_ascii=False).encode("utf-8")` 固化下来。

`你好` = `E4 BD A0 E5 A5 BD` → Latin-1 → `ä½ å¥½`，一模一样。

**修法**：

```python
for raw_line in r.iter_lines(decode_unicode=False):
    line = raw_line.decode("utf-8", errors="replace")
```

顺便把代理自己的响应头补上 `charset=utf-8`（对自己诚实，也帮其它客户端）。

**为什么之前没发现**：测试用例全是 `pong` 这种纯 ASCII。**改完这类代理，一定要用中文实测一次。**

### 5.4 SSE 流不结束

**现象**：`curl -N` 拿到完整事件后一直挂着，报 `Operation timed out`；Codex 也会一直等。

**原因**：`BaseHTTPRequestHandler` 默认 `protocol_version = "HTTP/1.0"`，响应又没有 `Content-Length`，只能靠**关闭连接**表示结束。但代码里写了 `Connection: keep-alive`，`send_header` 内部会据此把 `close_connection` 置为 `False`，handler 返回后连接不关 → 客户端永远等不到 EOF。

**修法**：在流式分支**不要**发 `Connection: keep-alive`（非流式分支则相反，要发 `Content-Length`）。

（这个坑当时一度被误判成"代理有 bug"，其实是测试用的 curl 被 `http_proxy` 劫持到 Clash，Clash 以 HTTP/1.0+keep-alive 回包造成的。两件事叠在一起，见 5.5。）

### 5.5 测试环境的坑：`http_proxy` 会劫持本地端口

本机 `.zshrc` 里导出了 `http_proxy=https_proxy=ALL_PROXY=http://127.0.0.1:7897`（Clash）。用 curl 测 `127.0.0.1` 时，**请求也会被丢给 Clash**，Clash 转发后的回包形态变了（HTTP/1.0 + keep-alive），于是 curl 挂住，看起来像服务端故障。

```bash
curl: (28) Operation timed out after 15002 milliseconds with 103 bytes received
* Established connection to 127.0.0.1 (127.0.0.1 port 7897)   ← 连的是 Clash，不是 24551
```

**修法**：所有本地端口测试一律加 `--noproxy '*'`。

有意思的是：**Codex 自己不受影响**——reqwest 虽然也会把请求发给 Clash，但 Clash 转发 localhost 是能通的。所以这个坑只坑手测的人。

### 5.6 思考内容必须转发（否则 idle timeout）

**现象**：长思考的任务上 Codex 报 `stream disconnected before completion: idle timeout waiting for SSE`。

**原因**：后端把思考放在 `delta.reasoning_content`，代理早期完全忽略它。于是模型思考的**整段时间**（这台机器 decode 只有 20–50 t/s，思考预算 4096 token，可能几十秒到几分钟）代理一个字节都没往 Codex 发，Codex 的流空闲计时器就炸了。

**修法**：把 `reasoning_content` 转发成 Responses 的 reasoning 事件序列（见 2.2 和 4 里的 `ReasoningSummaryDelta` 坑）。

**顺带收益**：Codex 配了 `hide_agent_reasoning=false` + `show_raw_agent_reasoning=true`，转发之后思考过程真的显示出来了——之前配置是对的，只是根本没数据。

**更普适的教训**：凡是"上游长时间不说话"的场景，代理要么转发心跳/进度，要么客户端要调大空闲超时。这台机器上超长 prefill 阶段同样没有任何 token 可发，所以 codex 侧还额外配了 `stream_idle_timeout_ms = 900000` 兜底。

---

## 6. 部署

`deploy/responses-proxy.service`（systemd user unit）：

```ini
[Unit]
After=llama-server.service
Wants=llama-server.service          # 不是 Requires：后端挂了代理也要活着

[Service]
Type=simple
ExecStart=%h/.hermes/hermes-agent/venv/bin/python %h/scripts/responses-proxy.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```bash
cp responses-proxy.py ~/scripts/
cp deploy/responses-proxy.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now responses-proxy
loginctl enable-linger "$USER"      # 开机无需登录也拉起
```

**一定要 `enable`**：之前是拿 `systemd-run --user` 起的 transient unit，重启机器就没了，表现成"昨天还好好的，今天 codex 连不上"。

Codex 侧对应配置（`~/.codex/config.toml`）：

```toml
[model_providers.llamacpp]
base_url = "http://127.0.0.1:24551/v1"   # 指向代理，不是 24548
wire_api = "responses"
stream_idle_timeout_ms = 900000          # 兜住超长 prefill 的静默期
```

---

## 7. 测试 playbook

改完代理按这个顺序验，**别跳步**：

```bash
# 0) 端口活着
ss -ltnp | grep 24551

# 1) 模型列表（走代理，验证路由 + 上游连通）
curl -sS --noproxy '*' http://127.0.0.1:24551/v1/models

# 2) 非流式（验证请求映射，先不碰 SSE 复杂度）
curl -sS --noproxy '*' -X POST http://127.0.0.1:24551/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen38","input":"只回复 pong","stream":false}'

# 3) 流式，只看事件名（验证事件序列齐全、且流会结束）
curl -sS --noproxy '*' -N -X POST http://127.0.0.1:24551/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen38","input":"只回复 pong","stream":true}' | grep '^event:' | sort | uniq -c

# 4) 中文（专门验 5.3 那个坑）
curl -sS --noproxy '*' -N -X POST http://127.0.0.1:24551/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen38","input":"只输出这四个字：你好世界","stream":true}' | grep '"delta"'

# 5) 端到端（真正的主验收）
codex exec --skip-git-repo-check "只回复 pong"
#    带工具调用也要试：
codex exec --skip-git-repo-check "用 shell 列出当前目录下的 .md 文件"

# 6) 出问题先看代理日志（后端错误、流错误都会打这里）
journalctl --user -u responses-proxy -f
#    深入看 Codex 侧：RUST_LOG=debug codex exec ... ，关注 codex.sse_event 的 event.kind
```

排查顺序上，最有用的一条经验是：**先确认请求到没到 llama-server**（`journalctl --user -u llama-server`）。没到 → 代理或上游请求的问题；到了 → 看后端返回了什么。

---

## 8. 如果要重写：分级复刻清单

从零重做时，不要一次写完。按下面顺序逐级验证，每一级都能单独跑通再往上加：

**Level 0 —— 最小可用（只要纯文本回复）**
- [ ] HTTP server 监听 24551，路由 `POST /v1/responses`
- [ ] 提取 `input` 文本 + `instructions` → chat `messages`
- [ ] 转发到 `/v1/chat/completions`，**检查 status_code**
- [ ] 流式读后端 SSE（自己按 UTF-8 解码！）
- [ ] 发 `response.created` / `response.in_progress` / `response.output_text.delta`（带 `logprobs:[]`）/ `response.completed`
- [ ] `response.completed` 顶层带 `id` + `usage` + `usage_metadata`，usage 含 6 字段
- [ ] message item 带 `id`/`status`，content part 带 `annotations`
- [ ] 不发 `Connection: keep-alive`
- ✅ 此时 `codex exec "只回复 pong"` 应该能出字

**Level 1 —— 工具调用**
- [ ] 请求侧映射 `tools` 和 `function_call`/`function_call_output` 的成对回放
- [ ] 响应侧按 `index` 累积 `tool_calls`，结束后发 `output_item.added` / `function_call_arguments.delta` / `.done` / `output_item.done`
- ✅ 验：让 Codex 跑一条 shell 命令

**Level 2 —— 思考内容**
- [ ] 转发 `reasoning_content`：`output_item.added`(reasoning) → `reasoning_summary_part.added` → N×`reasoning_summary_text.delta` → `_text.done` → `_part.done` → `output_item.done`
- [ ] 首个正文到达 / 流结束时**幂等**收尾
- [ ] `output_index` 动态：reasoning=0、message=1、tool call 顺延
- ✅ 验：不会报 `ReasoningSummaryDelta without active item`，也能看到思考过程

**Level 3 —— 多轮上下文**
- [ ] `previous_response_id` → 内存 `STORE` 回放上一轮 items
- [ ] 每轮结束写 `STORE[resp_id] = {"items": output}`
- ✅ 验：连续两轮对话，第二轮模型记得第一轮说了什么

**Level 4 —— 健壮性**
- [ ] 上游非 200 → `response.failed` + 日志
- [ ] 上游连接异常 → `response.failed`
- [ ] system/developer 合并到唯一首条 system
- [ ] `stream_options.include_usage` 拿真实 token 数
- [ ] 非流式分支（方便调试）

### 一句话记住的核心约束

> **代理的难点不在协议转换（那部分很直白），而在"下游是严格反序列化的、失败还静默"** —— 所以：事件序列要完整、每个结构体字段要齐、上游错误必须显式翻译下去、流必须能正常结束。

---

## 9. 已知局限 / 可做的改进

- **`STORE` 是内存的**：代理重启后 `previous_response_id` 全部失效，多轮上下文会静默退化（不报错，只是"失忆"）。要修就落 sqlite。
- **`reasoning_summary_text` 承载的是原始思考全文**，不是真摘要。Codex 语义上把它当 summary，实际给人看没差，但别指望它短。
- **未处理多模态输入**：`input_image` / `input_audio` 直接丢弃。
- **未处理 `response.incomplete`**：上下文超限时标准行为是发 `response.incomplete`（带 `incomplete_details.reason`），这里直接走 completed。Codex 侧可能会显示得不准。
- **`sequence_number` 是自增计数**，不保证和标准实现一致；目前 Codex 不校验它。
- **没有请求级日志**（`log_message` 被关掉了）。要审计流量得自己加。
- **token 计数是后端原样透传**，没有按 Responses 语义重新切分（比如 reasoning token 与 output token 的区分是硬编码 0）。
