#!/usr/bin/env python3
"""
Responses API -> Chat Completions 兼容代理
让强制走 /v1/responses 的 Codex 能连上只实现 /v1/chat/completions 的
llama-kvmem-server。

监听 24551, 后端 24548(/v1/chat/completions)。
用法: python3 responses-proxy.py
"""
import json
import time
import uuid
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests

BACKEND = "http://127.0.0.1:24548/v1"
LISTEN = ("127.0.0.1", 24551)

# 多轮上下文存储: previous_response_id -> 上一轮 output items
STORE = {}
STORE_LOCK = threading.Lock()


def rid(prefix="resp"):
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def build_messages_and_tools(body):
    """把 Responses 请求的 input/instructions/tools 转成 Chat messages + tools。

    所有 system / developer 文本合并成**唯一一条**开头的 system 消息：
    qwen38 的 chat template 在 system 不在首位时直接 raise_exception 报 400，
    而 codex 会在 input 里塞 role=developer 的 skills 指令（甚至夹在中间）。
    """
    messages = []
    sys_parts = []
    instructions = body.get("instructions")
    if instructions:
        sys_parts.append(instructions)

    tools = None
    raw_tools = body.get("tools")
    if raw_tools:
        tools = []
        for t in raw_tools:
            if t.get("type") == "function":
                f = t.get("function", t)
                tools.append({
                    "type": "function",
                    "function": {
                        "name": f.get("name"),
                        "description": f.get("description", ""),
                        "parameters": f.get("parameters", {}),
                    },
                })

    inp = body.get("input", "")
    if isinstance(inp, str):
        inp = [{"role": "user", "content": inp}]

    prev = body.get("previous_response_id")

    def item_to_messages(item):
        itype = item.get("type")
        if itype in (None, "message"):
            role = item.get("role", "user")
            content = item.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    p.get("text") or p.get("input_text") or ""
                    for p in content
                    if isinstance(p, dict)
                )
            else:
                text = str(content or "")
            if role in ("system", "developer"):
                if text.strip():
                    sys_parts.append(text)
                return
            messages.append({"role": role, "content": text})
        elif itype == "function_call":
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": item.get("call_id", rid("call")),
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    },
                }],
            })
        elif itype == "function_call_output":
            messages.append({
                "role": "tool",
                "tool_call_id": item.get("call_id", ""),
                "content": item.get("output", ""),
            })

    if prev:
        with STORE_LOCK:
            prev_items = STORE.get(prev, {}).get("items", [])
        for it in prev_items:
            item_to_messages(it)

    for item in inp:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
        elif isinstance(item, dict):
            item_to_messages(item)

    if sys_parts:
        messages.insert(0, {"role": "system", "content": "\n\n".join(sys_parts)})
    return messages, tools


def chat_payload(body, messages, tools):
    payload = {
        "model": body.get("model", "qwen38"),
        "messages": messages,
        "stream": body.get("stream", False),
    }
    if payload["stream"]:
        # 让后端在最后一个 chunk 带上 usage，用于填充 response.completed.usage
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = body.get("tool_choice", "auto")
    mp = body.get("max_output_tokens")
    if mp is not None:
        payload["max_tokens"] = mp
    for k in ("temperature", "top_p", "stop", "seed"):
        if k in body:
            payload[k] = body[k]
    return payload


def sse(event_type, data):
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def usage_obj(usage):
    """把 chat/completions 的 usage 映射成 Responses 的 usage 结构。

    codex 的 response.completed 解析要求 usage 是个对象（不能是 null），
    否则整个 completed 事件反序列化失败、这一轮就没有任何输出。
    """
    u = usage or {}
    pt = int(u.get("prompt_tokens") or 0)
    ct = int(u.get("completion_tokens") or 0)
    return {
        "input_tokens": pt,
        # codex 的 ResponseCompletedInputTokensDetails 要 2 个字段：
        # 只给 cached_tokens 会让反序列化失败，整条 completed 事件被丢弃。
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": ct,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": int(u.get("total_tokens") or (pt + ct)),
    }


def msg_item(item_id, text, status="completed"):
    """Responses 的 message item。

    id / status / role / content 都是 codex 反序列化的必需字段；content part 的
    annotations 同理。缺任何一项，这个 item 所在的事件会被 codex 静默丢弃。
    """
    return {
        "id": item_id,
        "type": "message",
        "status": status,
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def response_obj(resp_id, model, status, output, usage=None):
    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "model": model,
        "status": status,
        "output": output,
        "tool_choice": "auto",
        "tools": [],
        "parallel_tool_calls": False,
        "usage": usage_obj(usage) if status == "completed" else None,
    }


def handle_responses(self, body):
    model = body.get("model", "qwen38")
    stream = body.get("stream", False)
    messages, tools = build_messages_and_tools(body)
    payload = chat_payload(body, messages, tools)
    resp_id = rid("resp")
    seq = [0]

    def n():
        seq[0] += 1
        return seq[0]

    if not stream:
        try:
            r = requests.post(f"{BACKEND}/chat/completions", json=payload,
                              timeout=900, stream=False)
            data = r.json()
        except Exception as e:
            self.send_response(502); self.end_headers()
            self.wfile.write(f"backend error: {e}".encode()); return
        msg = (data.get("choices") or [{}])[0].get("message", {})
        text = msg.get("content") or ""
        tcs = msg.get("tool_calls") or []
        output = []
        if text:
            output.append(msg_item(rid("msg"), text))
        for tc in tcs:
            output.append({"id": rid("fc"), "type": "function_call", "status": "completed",
                           "call_id": tc.get("id", rid("call")),
                           "name": tc["function"]["name"],
                           "arguments": tc["function"]["arguments"]})
        with STORE_LOCK:
            STORE[resp_id] = {"items": output}
        body_bytes = json.dumps(
            response_obj(resp_id, model, "completed", output, data.get("usage")),
            ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        self.end_headers()
        self.wfile.write(body_bytes)
        return

    # ---------- streaming ----------
    # 不要写 Connection: keep-alive。本 handler 用 HTTP/1.0，SSE 又没有
    # Content-Length 定界，只能靠关闭连接表示流结束；写了 keep-alive 客户端就
    # 永远等不到 EOF（curl 挂到超时，codex 一直等）。
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
    self.send_header("Cache-Control", "no-cache")
    self.end_headers()
    w = self.wfile
    w.write(sse("response.created", {
        "type": "response.created", "sequence_number": n(),
        "response": response_obj(resp_id, model, "in_progress", []),
    }))
    w.write(sse("response.in_progress", {
        "type": "response.in_progress", "sequence_number": n(),
        "response": response_obj(resp_id, model, "in_progress", []),
    }))
    w.flush()

    text_acc = ""
    text_item_id = None
    text_open = False
    text_index = 0
    reasoning_acc = ""
    reasoning_item_id = None
    reasoning_open = False
    reasoning_done = False
    tool_acc = {}
    output = []
    backend_usage = {}

    def finish_reasoning():
        """思考段结束时补 reasoning_summary_* 收尾事件（幂等）。

        思考内容也必须一路转发：模型想 4096 token 时这期间后端只有
        reasoning_content，代理若不发事件，codex 的流空闲计时器会报
        `stream disconnected before completion: idle timeout waiting for SSE`。
        """
        nonlocal reasoning_done
        if not reasoning_open or reasoning_done:
            return
        reasoning_done = True
        w.write(sse("response.reasoning_summary_text.done", {
            "type": "response.reasoning_summary_text.done",
            "sequence_number": n(), "item_id": reasoning_item_id,
            "output_index": 0, "summary_index": 0, "text": reasoning_acc,
        }))
        w.write(sse("response.reasoning_summary_part.done", {
            "type": "response.reasoning_summary_part.done",
            "sequence_number": n(), "item_id": reasoning_item_id,
            "output_index": 0, "summary_index": 0,
            "part": {"type": "summary_text", "text": reasoning_acc},
        }))
        w.write(sse("response.output_item.done", {
            "type": "response.output_item.done",
            "sequence_number": n(), "output_index": 0,
            "item_id": reasoning_item_id,
            "item": {"id": reasoning_item_id, "type": "reasoning",
                     "summary": [{"type": "summary_text", "text": reasoning_acc}]},
        }))
        w.flush()

    try:
        with requests.post(f"{BACKEND}/chat/completions", json=payload,
                           timeout=900, stream=True) as r:
            # 后端拒绝时返回的是普通 JSON 错误体、不是 SSE。不检查状态码就会把它当
            # 空流处理掉，静默发出一个「没有 output、usage=0」的 completed，
            # codex 那边表现就是 turn 完成但没有任何回复。
            if r.status_code != 200:
                print(f"[responses-proxy] backend HTTP {r.status_code}: "
                      f"{r.text[:2000]}", flush=True)
                w.write(sse("response.failed", {
                    "type": "response.failed", "sequence_number": n(),
                    "response": response_obj(resp_id, model, "failed", []),
                }))
                w.flush()
                return
            # 不要用 decode_unicode=True：它按 r.encoding 解码，而 llama-server 的
            # SSE 响应头是 `text/event-stream`（不带 charset），requests 按 RFC 2616
            # 回退到 ISO-8859-1，中文会被解成 Latin-1 乱码再被我们编回 UTF-8 固化下来
            # （"你好" → "ä½ å¥½"）。这里拿 bytes 自己按 UTF-8 解。
            for raw_line in r.iter_lines(decode_unicode=False):
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="replace")
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    continue
                try:
                    obj = json.loads(chunk)
                except Exception:
                    continue
                if obj.get("usage"):
                    backend_usage["value"] = obj["usage"]
                delta = ((obj.get("choices") or [{}])[0].get("delta")) or {}
                if delta.get("reasoning_content"):
                    if not reasoning_open:
                        reasoning_open = True
                        reasoning_item_id = rid("rs")
                        # 必须先发 output_item.added（item type = reasoning）建出「活跃 item」，
                        # 否则 codex 对每个 delta 都报 ReasoningSummaryDelta without active item。
                        w.write(sse("response.output_item.added", {
                            "type": "response.output_item.added",
                            "sequence_number": n(), "output_index": 0,
                            "item_id": reasoning_item_id,
                            "item": {"id": reasoning_item_id, "type": "reasoning",
                                     "summary": []},
                        }))
                        w.write(sse("response.reasoning_summary_part.added", {
                            "type": "response.reasoning_summary_part.added",
                            "sequence_number": n(), "item_id": reasoning_item_id,
                            "output_index": 0, "summary_index": 0,
                            "part": {"type": "summary_text", "text": ""},
                        }))
                    reasoning_acc += delta["reasoning_content"]
                    w.write(sse("response.reasoning_summary_text.delta", {
                        "type": "response.reasoning_summary_text.delta",
                        "sequence_number": n(), "item_id": reasoning_item_id,
                        "output_index": 0, "summary_index": 0,
                        "delta": delta["reasoning_content"],
                    }))
                    w.flush()
                if delta.get("content"):
                    if not text_open:
                        text_open = True
                        finish_reasoning()
                        text_index = 1 if reasoning_open else 0
                        text_item_id = rid("msg")
                        w.write(sse("response.output_item.added", {
                            "type": "response.output_item.added",
                            "sequence_number": n(), "output_index": text_index,
                            "item_id": text_item_id,
                            "item": msg_item(text_item_id, "", "in_progress"),
                        }))
                        w.write(sse("response.content_part.added", {
                            "type": "response.content_part.added",
                            "sequence_number": n(), "item_id": text_item_id,
                            "output_index": text_index, "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        }))
                    text_acc += delta["content"]
                    w.write(sse("response.output_text.delta", {
                        "type": "response.output_text.delta",
                        "sequence_number": n(), "item_id": text_item_id,
                        "output_index": text_index, "content_index": 0,
                        "delta": delta["content"], "logprobs": [],
                    }))
                    w.flush()
                for tc in (delta.get("tool_calls") or []):
                    idx = tc.get("index", 0)
                    d = tool_acc.setdefault(idx, {"id": None, "name": "", "args": ""})
                    if tc.get("id"):
                        d["id"] = tc["id"]
                    if tc.get("function", {}).get("name"):
                        d["name"] += tc["function"]["name"]
                    if tc.get("function", {}).get("arguments"):
                        d["args"] += tc["function"]["arguments"]
    except Exception as e:
        print(f"[responses-proxy] stream error: {e}", flush=True)
        w.write(sse("response.failed", {
            "type": "response.failed", "sequence_number": n(),
            "response": response_obj(resp_id, model, "failed", []),
        }))
        w.flush()
        return

    # 思考段收尾（若后面既无正文也无工具，也在这里补）
    finish_reasoning()

    # 文本收尾
    if text_open:
        out_item = msg_item(text_item_id, text_acc)
        w.write(sse("response.output_text.done", {
            "type": "response.output_text.done", "sequence_number": n(),
            "item_id": text_item_id, "output_index": text_index, "content_index": 0,
            "text": text_acc, "logprobs": [],
        }))
        w.write(sse("response.content_part.done", {
            "type": "response.content_part.done", "sequence_number": n(),
            "item_id": text_item_id, "output_index": text_index, "content_index": 0,
            "part": {"type": "output_text", "text": text_acc, "annotations": []},
        }))
        w.write(sse("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": n(),
            "output_index": text_index, "item_id": text_item_id, "item": out_item,
        }))

    # 组装最终 output，顺序与事件里的 output_index 一致：reasoning → message → tool calls
    if reasoning_open:
        output.append({"id": reasoning_item_id, "type": "reasoning",
                       "summary": [{"type": "summary_text", "text": reasoning_acc}]})
    if text_open:
        output.append(msg_item(text_item_id, text_acc))

    # 工具调用收尾
    for d in tool_acc.values():
        item_id = rid("fc")
        call_id = d["id"] or rid("call")
        oi = len(output)
        w.write(sse("response.output_item.added", {
            "type": "response.output_item.added", "sequence_number": n(),
            "output_index": oi, "item_id": item_id,
            "item": {"id": item_id, "type": "function_call", "status": "in_progress",
                     "call_id": call_id, "name": d["name"], "arguments": ""},
        }))
        w.write(sse("response.function_call_arguments.delta", {
            "type": "response.function_call_arguments.delta",
            "sequence_number": n(), "item_id": item_id,
            "output_index": oi, "delta": d["args"],
        }))
        w.write(sse("response.function_call_arguments.done", {
            "type": "response.function_call_arguments.done",
            "sequence_number": n(), "item_id": item_id,
            "output_index": oi, "name": d["name"],
            "arguments": d["args"],
        }))
        fc_item = {"id": item_id, "type": "function_call", "status": "completed",
                   "call_id": call_id, "name": d["name"], "arguments": d["args"]}
        w.write(sse("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": n(),
            "output_index": oi, "item_id": item_id, "item": fc_item,
        }))
        output.append(fc_item)

    w.write(sse("response.completed", {
        "type": "response.completed", "sequence_number": n(),
        # codex 的 ResponseCompleted 直接在事件顶层读 id / usage / usage_metadata，
        # 不去 response 里取；缺了这些它会静默丢弃整条 completed，
        # 表现就是「turn 完成但没有任何输出、token 归零」。
        "id": resp_id,
        "usage": usage_obj(backend_usage.get("value")),
        "usage_metadata": {"turn_id": resp_id, "create_time": int(time.time())},
        "response": response_obj(resp_id, model, "completed", output,
                                 backend_usage.get("value")),
    }))
    w.flush()

    with STORE_LOCK:
        STORE[resp_id] = {"items": output}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        p = urlparse(self.path)
        if p.path.rstrip("/") in ("/v1/models", "/models"):
            try:
                r = requests.get(f"{BACKEND}/models", timeout=10)
                self.send_response(r.status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(r.content)))
                self.end_headers()
                self.wfile.write(r.content)
            except Exception as e:
                self.send_response(502); self.end_headers()
                self.wfile.write(str(e).encode())
            return
        if p.path.rstrip("/") in ("/health", "/"):
            self.send_response(200); self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        p = urlparse(self.path)
        if p.path.rstrip("/") != "/v1/responses":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"only /v1/responses supported")
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        try:
            handle_responses(self, body)
        except Exception as e:
            try:
                self.send_response(500); self.end_headers()
                self.wfile.write(f"proxy error: {e}".encode())
            except Exception:
                pass

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"responses-proxy listening on http://{LISTEN[0]}:{LISTEN[1]} -> {BACKEND}",
          flush=True)
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()
