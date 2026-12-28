"""统一 LLM 客户端适配层：支持 OpenAI Chat / OpenAI Responses / Anthropic Messages

功能：
- normalize_base_url: 智能补全缺失的 /v1，自动剥离误填端点后缀，支持末尾 # 禁用补全
- normalize_custom_headers: 规范化自定义请求头（dict / JSON / Key: Value 文本）
- stream_llm_chat: 统一流式接口，输出标准事件 (thinking / text / tool_calls / usage)
- complete_llm_chat: 统一非流式接口，返回 {content, tool_calls, usage}
"""

from __future__ import annotations

import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from openai import AsyncOpenAI


SUPPORTED_API_TYPES = ("openai-chat", "openai-responses", "anthropic")

_VERSION_SEGMENT_RE = re.compile(r"/v\d+(?:alpha|beta)?(?:/|$)", re.IGNORECASE)
_STRIP_ENDPOINTS = (
    "/chat/completions",
    "/responses",
    "/messages",
    "/embeddings",
    "/audio/transcriptions",
    "/models",
)


def normalize_api_type(api_type: Optional[str]) -> str:
    val = (api_type or "openai-chat").strip().lower()
    if val in ("openai", "chat", "chat-completions", "openai-chat", "openai_chat"):
        return "openai-chat"
    if val in ("responses", "openai-responses", "openai_responses"):
        return "openai-responses"
    if val in ("anthropic", "claude", "anthropic-messages"):
        return "anthropic"
    return "openai-chat"


def normalize_base_url(base_url: str, api_type: str = "openai-chat") -> str:
    """智能补全与归一化 Base URL。

    规则：
    1. 末尾带 `#` 表示用户显式锁定原始地址，仅去掉 `#` 和尾部 `/` 不补 `/v1`。
    2. 剥离误填的具体端点路径（如 `/chat/completions`、`/responses`、`/messages`）。
    3. 若路径中不包含版本号段（如 `/v1`、`/v2`、`/v1beta`），自动补全 `/v1`。
    """
    raw = (base_url or "").strip()
    if not raw:
        return ""

    # 逃生舱：末尾加 # 禁止自动补全 /v1
    if raw.endswith("#"):
        return raw[:-1].rstrip("/")

    # 自动补齐 scheme（若用户漏写）
    if "://" not in raw:
        raw = "https://" + raw

    parts = urlsplit(raw)
    path = parts.path.rstrip("/")

    for ep in _STRIP_ENDPOINTS:
        if path.lower().endswith(ep):
            path = path[: -len(ep)].rstrip("/")
            break

    if not _VERSION_SEGMENT_RE.search(path + "/"):
        path = f"{path}/v1" if path else "/v1"

    return urlunsplit((parts.scheme, parts.netloc, path, "", "")).rstrip("/")


def normalize_custom_headers(raw_headers: Any) -> Dict[str, str]:
    """把 dict、JSON 字符串或按行分隔的 Key: Value 文本规范化为 {str: str}。"""
    if not raw_headers:
        return {}
    if isinstance(raw_headers, dict):
        result: Dict[str, str] = {}
        for k, v in raw_headers.items():
            ks = str(k or "").strip()
            vs = str(v if v is not None else "").strip()
            if ks and vs:
                result[ks] = vs
        return result
    if isinstance(raw_headers, str):
        text = raw_headers.strip()
        if not text:
            return {}
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return normalize_custom_headers(parsed)
            except json.JSONDecodeError:
                pass
        result = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            ks, vs = k.strip(), v.strip()
            if ks and vs:
                result[ks] = vs
        return result
    return {}


def _extract_openai_usage(usage_obj: Any) -> Optional[Dict[str, int]]:
    if not usage_obj:
        return None
    if isinstance(usage_obj, dict):
        prompt = int(usage_obj.get("prompt_tokens") or usage_obj.get("input_tokens") or 0)
        completion = int(usage_obj.get("completion_tokens") or usage_obj.get("output_tokens") or 0)
        total = int(usage_obj.get("total_tokens") or (prompt + completion))
        details = usage_obj.get("prompt_tokens_details") or usage_obj.get("input_tokens_details") or {}
        cached = int(
            (details.get("cached_tokens") if isinstance(details, dict) else 0)
            or usage_obj.get("cache_read_input_tokens")
            or 0
        )
    else:
        prompt = int(getattr(usage_obj, "prompt_tokens", None) or getattr(usage_obj, "input_tokens", None) or 0)
        completion = int(getattr(usage_obj, "completion_tokens", None) or getattr(usage_obj, "output_tokens", None) or 0)
        total = int(getattr(usage_obj, "total_tokens", None) or (prompt + completion))
        details = getattr(usage_obj, "prompt_tokens_details", None) or getattr(usage_obj, "input_tokens_details", None)
        cached = int(
            (getattr(details, "cached_tokens", None) if details is not None else 0)
            or getattr(usage_obj, "cache_read_input_tokens", None)
            or 0
        )
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total or (prompt + completion),
        "cached_tokens": cached,
    }


def _convert_messages_to_responses_input(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
    """将 OpenAI Chat messages 转换为 OpenAI Responses API 的 (instructions, input)。"""
    instructions_parts: List[str] = []
    input_items: List[Dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                instructions_parts.append(content.strip())
            elif isinstance(content, list):
                txt = "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
                if txt.strip():
                    instructions_parts.append(txt.strip())
            continue

        if role == "tool":
            input_items.append({
                "type": "function_call_output",
                "call_id": msg.get("tool_call_id") or "",
                "output": content if isinstance(content, str) else json.dumps(content or "", ensure_ascii=False),
            })
            continue

        if role == "assistant":
            if isinstance(content, str) and content.strip():
                input_items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content}],
                })
            for tc in msg.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                input_items.append({
                    "type": "function_call",
                    "call_id": tc.get("id") or "",
                    "name": fn.get("name") or "",
                    "arguments": fn.get("arguments") or "{}",
                })
            continue

        # user
        if isinstance(content, list):
            parts = []
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    parts.append({"type": "input_text", "text": p.get("text", "")})
                elif p.get("type") == "image_url":
                    url = (p.get("image_url") or {}).get("url") or ""
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
            if parts:
                input_items.append({"type": "message", "role": "user", "content": parts})
        else:
            input_items.append({
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": str(content or "")}],
            })

    return "\n\n".join(instructions_parts), input_items


def _convert_tools_to_responses(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    if not tools:
        return None
    converted = []
    for t in tools:
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        converted.append({
            "type": "function",
            "name": fn["name"],
            "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return converted or None


def _convert_messages_to_anthropic(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
    """将 OpenAI Chat messages 转换为 Anthropic Messages API 的 (system, messages)。"""
    system_parts: List[str] = []
    anth_msgs: List[Dict[str, Any]] = []

    def _append_msg(role: str, blocks: List[Dict[str, Any]]):
        if not blocks:
            return
        if anth_msgs and anth_msgs[-1]["role"] == role:
            anth_msgs[-1]["content"].extend(blocks)
        else:
            anth_msgs.append({"role": role, "content": list(blocks)})

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
            continue

        if role == "tool":
            _append_msg("user", [{
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id") or "",
                "content": content if isinstance(content, str) else json.dumps(content or "", ensure_ascii=False),
            }])
            continue

        if role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if isinstance(content, str) and content.strip():
                blocks.append({"type": "text", "text": content})
            for tc in msg.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    parsed_args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id") or "",
                    "name": fn.get("name") or "",
                    "input": parsed_args if isinstance(parsed_args, dict) else {},
                })
            _append_msg("assistant", blocks)
            continue

        # user
        blocks = []
        if isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    blocks.append({"type": "text", "text": p.get("text", "")})
                elif p.get("type") == "image_url":
                    url = (p.get("image_url") or {}).get("url") or ""
                    if url.startswith("data:") and ";base64," in url:
                        header, b64 = url.split(";base64,", 1)
                        mime = header[5:] or "image/png"
                        blocks.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": b64},
                        })
                    elif url:
                        blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        else:
            blocks.append({"type": "text", "text": str(content or "")})
        _append_msg("user", blocks)

    return "\n\n".join(system_parts), anth_msgs


def _convert_tools_to_anthropic(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    if not tools:
        return None
    converted = []
    for t in tools:
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        converted.append({
            "name": fn["name"],
            "description": fn.get("description") or "",
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return converted or None


async def _iter_sse_json(response: httpx.Response) -> AsyncGenerator[tuple[str, Dict[str, Any]], None]:
    """解析标准 SSE 事件流，产出 (event_name, json_data)。"""
    event_name = ""
    data_lines: List[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data_lines:
                raw = "\n".join(data_lines).strip()
                if raw and raw != "[DONE]":
                    try:
                        yield event_name, json.loads(raw)
                    except json.JSONDecodeError:
                        pass
            event_name = ""
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        raw = "\n".join(data_lines).strip()
        if raw and raw != "[DONE]":
            try:
                yield event_name, json.loads(raw)
            except json.JSONDecodeError:
                pass


async def stream_llm_chat(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    api_type: str = "openai-chat",
    custom_headers: Optional[Dict[str, str]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    temperature: float = 0.7,
    max_tokens: int = 8192,
    timeout: float = 120.0,
) -> AsyncGenerator[Dict[str, Any], None]:
    """统一流式 LLM 调用入口，兼容 OpenAI Chat / OpenAI Responses / Anthropic Messages。"""
    protocol = normalize_api_type(api_type)
    norm_url = normalize_base_url(base_url, protocol)
    extra_headers = normalize_custom_headers(custom_headers)

    if protocol == "openai-chat":
        client = AsyncOpenAI(
            base_url=norm_url,
            api_key=api_key or "empty",
            default_headers=extra_headers or None,
            timeout=timeout,
        )
        req_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools if tools else None,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tool_choice and tools:
            req_kwargs["tool_choice"] = tool_choice

        try:
            response = await client.chat.completions.create(**req_kwargs)
        except Exception:
            # 部分 OpenAI 兼容网关不支持 stream_options，自动去掉重试一次
            req_kwargs.pop("stream_options", None)
            response = await client.chat.completions.create(**req_kwargs)

        tool_calls_by_index: Dict[int, Dict[str, Any]] = {}
        last_usage: Optional[Dict[str, int]] = None

        async for chunk in response:
            usage = _extract_openai_usage(getattr(chunk, "usage", None))
            if usage:
                last_usage = usage
            delta = chunk.choices[0].delta if chunk.choices else None
            if not delta:
                continue

            reasoning_text = getattr(delta, "reasoning_content", None) or getattr(delta, "thinking", None)
            if reasoning_text:
                yield {"type": "thinking", "content": reasoning_text}

            if delta.content:
                yield {"type": "text", "content": delta.content}

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx = tc.index if tc.index is not None else 0
                    slot = tool_calls_by_index.setdefault(
                        idx, {"id": "", "function": {"name": "", "arguments": ""}}
                    )
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function:
                        if tc.function.name:
                            slot["function"]["name"] = tc.function.name
                        if tc.function.arguments:
                            slot["function"]["arguments"] += tc.function.arguments

        tool_calls_list = [
            tool_calls_by_index[k]
            for k in sorted(tool_calls_by_index)
            if tool_calls_by_index[k]["function"]["name"].strip()
        ]
        if tool_calls_list:
            yield {"type": "tool_calls", "tool_calls": tool_calls_list}
        if last_usage:
            yield {"type": "usage", **last_usage}
        return

    if protocol == "openai-responses":
        instructions, input_items = _convert_messages_to_responses_input(messages)
        payload: Dict[str, Any] = {
            "model": model,
            "input": input_items,
            "temperature": temperature,
            "max_output_tokens": max_tokens,
            "stream": True,
        }
        if instructions:
            payload["instructions"] = instructions
        resp_tools = _convert_tools_to_responses(tools)
        if resp_tools:
            payload["tools"] = resp_tools
            if tool_choice:
                payload["tool_choice"] = tool_choice

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **extra_headers,
        }
        endpoint = f"{norm_url}/responses"
        fc_by_item: Dict[str, Dict[str, Any]] = {}
        fc_order: List[str] = []
        last_usage = None

        async with httpx.AsyncClient(timeout=timeout) as http_client:
            async with http_client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="ignore")
                    raise RuntimeError(f"OpenAI Responses HTTP {resp.status_code}: {body[:500]}")

                async for ev_name, data in _iter_sse_json(resp):
                    etype = data.get("type") or ev_name
                    if etype == "response.output_text.delta":
                        delta_txt = data.get("delta") or ""
                        if delta_txt:
                            yield {"type": "text", "content": delta_txt}
                    elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                        delta_txt = data.get("delta") or ""
                        if delta_txt:
                            yield {"type": "thinking", "content": delta_txt}
                    elif etype == "response.output_item.added":
                        item = data.get("item") or {}
                        if item.get("type") == "function_call":
                            item_id = item.get("id") or item.get("call_id") or f"fc_{len(fc_order)}"
                            if item_id not in fc_by_item:
                                fc_order.append(item_id)
                            fc_by_item[item_id] = {
                                "id": item.get("call_id") or item_id,
                                "function": {
                                    "name": item.get("name") or "",
                                    "arguments": item.get("arguments") or "",
                                },
                            }
                    elif etype == "response.function_call_arguments.delta":
                        item_id = data.get("item_id") or ""
                        if item_id in fc_by_item:
                            fc_by_item[item_id]["function"]["arguments"] += data.get("delta") or ""
                    elif etype == "response.output_item.done":
                        item = data.get("item") or {}
                        if item.get("type") == "function_call":
                            item_id = item.get("id") or item.get("call_id") or ""
                            if item_id in fc_by_item:
                                if item.get("arguments"):
                                    fc_by_item[item_id]["function"]["arguments"] = item["arguments"]
                                if item.get("name"):
                                    fc_by_item[item_id]["function"]["name"] = item["name"]
                                if item.get("call_id"):
                                    fc_by_item[item_id]["id"] = item["call_id"]
                    elif etype == "response.completed":
                        resp_obj = data.get("response") or {}
                        usage = _extract_openai_usage(resp_obj.get("usage"))
                        if usage:
                            last_usage = usage
                    elif etype == "error":
                        err = data.get("error") or data
                        raise RuntimeError(f"OpenAI Responses Error: {err}")

        tool_calls_list = [
            fc_by_item[k]
            for k in fc_order
            if fc_by_item[k]["function"]["name"].strip()
        ]
        if tool_calls_list:
            yield {"type": "tool_calls", "tool_calls": tool_calls_list}
        if last_usage:
            yield {"type": "usage", **last_usage}
        return

    # protocol == "anthropic"
    system_text, anth_msgs = _convert_messages_to_anthropic(messages)
    payload = {
        "model": model,
        "messages": anth_msgs,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
    }
    if system_text:
        payload["system"] = system_text
    anth_tools = _convert_tools_to_anthropic(tools)
    if anth_tools:
        payload["tools"] = anth_tools
        if tool_choice == "required":
            payload["tool_choice"] = {"type": "any"}

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
        **extra_headers,
    }
    endpoint = f"{norm_url}/messages"
    tool_blocks: Dict[int, Dict[str, Any]] = {}
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    async with httpx.AsyncClient(timeout=timeout) as http_client:
        async with http_client.stream("POST", endpoint, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="ignore")
                raise RuntimeError(f"Anthropic HTTP {resp.status_code}: {body[:500]}")

            async for ev_name, data in _iter_sse_json(resp):
                etype = data.get("type") or ev_name
                if etype == "message_start":
                    u = (data.get("message") or {}).get("usage") or {}
                    prompt_tokens = int(u.get("input_tokens") or 0)
                    cached_tokens = int(u.get("cache_read_input_tokens") or 0)
                elif etype == "content_block_start":
                    idx = int(data.get("index") or 0)
                    block = data.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        tool_blocks[idx] = {
                            "id": block.get("id") or "",
                            "function": {
                                "name": block.get("name") or "",
                                "arguments": "",
                            },
                        }
                elif etype == "content_block_delta":
                    idx = int(data.get("index") or 0)
                    delta = data.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        txt = delta.get("text") or ""
                        if txt:
                            yield {"type": "text", "content": txt}
                    elif dtype == "thinking_delta":
                        txt = delta.get("thinking") or ""
                        if txt:
                            yield {"type": "thinking", "content": txt}
                    elif dtype == "input_json_delta":
                        if idx in tool_blocks:
                            tool_blocks[idx]["function"]["arguments"] += delta.get("partial_json") or ""
                elif etype == "message_delta":
                    u = data.get("usage") or {}
                    if u.get("output_tokens") is not None:
                        completion_tokens = int(u.get("output_tokens") or 0)
                elif etype == "error":
                    raise RuntimeError(f"Anthropic Error: {data.get('error') or data}")

    tool_calls_list = [
        tool_blocks[k]
        for k in sorted(tool_blocks)
        if tool_blocks[k]["function"]["name"].strip()
    ]
    if tool_calls_list:
        yield {"type": "tool_calls", "tool_calls": tool_calls_list}
    if prompt_tokens or completion_tokens:
        yield {
            "type": "usage",
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cached_tokens": cached_tokens,
        }


async def complete_llm_chat(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    api_type: str = "openai-chat",
    custom_headers: Optional[Dict[str, str]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    timeout: float = 90.0,
) -> Dict[str, Any]:
    """统一非流式调用（内部复用流式聚合或直接返回结构化结果）。"""
    content_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    usage: Optional[Dict[str, int]] = None

    async for ev in stream_llm_chat(
        base_url=base_url,
        api_key=api_key,
        model=model,
        messages=messages,
        api_type=api_type,
        custom_headers=custom_headers,
        tools=tools,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
    ):
        etype = ev.get("type")
        if etype == "text":
            content_parts.append(ev.get("content") or "")
        elif etype == "tool_calls":
            tool_calls = ev.get("tool_calls") or []
        elif etype == "usage":
            usage = {
                "prompt_tokens": ev.get("prompt_tokens", 0),
                "completion_tokens": ev.get("completion_tokens", 0),
                "total_tokens": ev.get("total_tokens", 0),
                "cached_tokens": ev.get("cached_tokens", 0),
            }

    return {
        "content": "".join(content_parts),
        "tool_calls": tool_calls,
        "usage": usage,
    }
