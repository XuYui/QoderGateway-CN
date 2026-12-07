import copy
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from . import encoding
from .auth import SessionContext, bearer_headers
from .env import httpx_client_kwargs
from .models import EFFORT_LEVELS, ModelCatalog, ModelInfo, normalize_effort
from .usage import record_usage


class RequestRejected(ValueError):
    """请求里有网关无法如实处理的参数或内容。"""


class UnsupportedEffort(RequestRejected):
    """客户端请求的思考强度不在该模型支持的档位里。"""


class UpstreamRateLimited(RuntimeError):
    """上游返回 429，携带建议的退避秒数。"""

    def __init__(self, message: str, retry_after: int = 30) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after_seconds(value: Any, default: int = 30) -> int:
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return seconds if seconds > 0 else default


def normalize_stop(req: dict[str, Any]) -> list[str]:
    raw = req.get("stop")
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str) and item]
    return []


def requested_max_tokens(req: dict[str, Any]) -> int | None:
    for key in ("max_completion_tokens", "max_tokens"):
        value = req.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def cut_at_stop(text: str, stops: list[str]) -> tuple[str, bool]:
    """按 stop 序列截断，返回 (截断后的文本, 是否命中)。"""
    if not stops or not text:
        return text, False
    index = min((text.find(stop) for stop in stops if stop and stop in text), default=-1)
    if index < 0:
        return text, False
    return text[:index], True


def fit_to_budget(text: str, remaining: int) -> str:
    """按比例截出一段，使其估算 token 不超过 remaining。"""
    if remaining <= 0:
        return ""
    cost = estimate_tokens(text)
    if cost <= remaining:
        return text
    return text[: max(1, int(len(text) * remaining / cost))]


class StopTrimmer:
    """流式按 stop 截断：保留尾部缓冲，避免 stop 序列跨帧漏判。"""

    def __init__(self, stops: list[str]) -> None:
        self.stops = stops
        self.hold = max((len(stop) for stop in stops), default=0) - 1
        self.buffer = ""
        self.hit = False

    def feed(self, text: str) -> str:
        if not self.stops:
            return text
        if self.hit:
            return ""
        self.buffer += text
        cut, hit = cut_at_stop(self.buffer, self.stops)
        if hit:
            self.hit = True
            self.buffer = ""
            return cut
        if self.hold <= 0:
            emit, self.buffer = self.buffer, ""
            return emit
        if len(self.buffer) > self.hold:
            emit, self.buffer = self.buffer[: -self.hold], self.buffer[-self.hold:]
            return emit
        return ""

    def flush(self) -> str:
        emit, self.buffer = self.buffer, ""
        return "" if self.hit else emit


def resolve_effort(req: dict[str, Any], model_info: ModelInfo | None) -> str | None:
    raw = req.get("reasoning_effort")
    if raw is None and isinstance(req.get("reasoning"), dict):
        raw = req["reasoning"].get("effort")
    if raw is None:
        return None
    effort = normalize_effort(raw)
    if effort is None:
        raise UnsupportedEffort(
            f"invalid reasoning_effort {raw!r}; expected one of {list(EFFORT_LEVELS)}"
        )
    if model_info is None or not model_info.efforts or effort in model_info.efforts:
        return effort
    raise UnsupportedEffort(
        f"model {model_info.id} does not support reasoning_effort {effort!r}; "
        f"supported: {list(model_info.efforts)}"
    )


QODER_CHAT_URL = "https://gateway.qoder.com.cn/algo/api/v2/service/pro/sse/agent_chat_generation?FetchKeys=llm_model_result&AgentId=agent_common&Encode=1"
QODER_CHAT_URL_NEW = QODER_CHAT_URL


def now_ms() -> int:
    return int(time.time() * 1000)


def blank_response_meta() -> dict[str, Any]:
    return {
        "id": "",
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "completion_tokens_details": {"reasoning_tokens": 0},
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def template_base() -> dict[str, Any]:
    return {
        "request_id": str(uuid.uuid4()),
        "request_set_id": str(uuid.uuid4()),
        "chat_record_id": str(uuid.uuid4()),
        "stream": True,
        "chat_task": "FREE_INPUT",
        "chat_context": {
            "chatPrompt": "",
            "extra": {"context": [], "modelConfig": {"is_reasoning": False, "key": "lite"}, "originalContent": {"type": "text", "text": "hi"}},
            "features": [],
            "imageUrls": None,
            "text": {"type": "text", "text": "hi"},
        },
        "image_urls": None,
        "is_reply": True,
        "is_retry": False,
        "session_id": str(uuid.uuid4()),
        "code_language": "",
        "source": 1,
        "version": "3",
        "chat_prompt": "",
        "parameters": {"max_tokens": 32768},
        "aliyun_user_type": "personal_standard",
        "session_type": "qodercli",
        "agent_id": "agent_common",
        "task_id": "common",
        "model_config": {
            "key": "lite",
            "display_name": "Lite",
            "model": "",
            "format": "openai",
            "is_vl": False,
            "is_reasoning": False,
            "api_key": "",
            "url": "",
            "source": "system",
            "max_input_tokens": 180000,
        },
        "messages": [
            {
                "role": "system",
                "content": "You are Qoder, an interactive CLI tool that helps users with software engineering tasks.",
                "response_meta": blank_response_meta(),
                "reasoning_content_signature": "",
            }
        ],
        "tools": [],
        "business": {"product": "cli", "version": "0.1.43", "type": "agent", "id": str(uuid.uuid4()), "name": "hi", "begin_at": now_ms(), "stage": "start"},
    }


def normalize_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [normalize_content_part(item) for item in content]
        return "\n\n".join(part for part in parts if part.strip())
    return normalize_content_part(content)


IMAGE_PART_TYPES = {"image_url", "input_image"}


def _image_part_url(part: dict[str, Any]) -> str | None:
    value = part.get("image_url")
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict) and isinstance(value.get("url"), str):
        return value["url"] or None
    if isinstance(part.get("url"), str):
        return part["url"] or None
    return None


def message_parts(message: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """把一条消息拆成 (纯文本, 图片 part 列表)，图片保持原样交给上游。"""
    content = message.get("content")
    if content is None:
        content = message.get("contents")
    texts: list[str] = []
    images: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            texts.append(value)
            return
        if isinstance(value, dict):
            if value.get("type") in IMAGE_PART_TYPES:
                url = _image_part_url(value)
                if url:
                    images.append({"type": "image_url", "image_url": {"url": url}})
                return
            if isinstance(value.get("text"), str):
                texts.append(value["text"])
                return
            if isinstance(value.get("content"), (dict, list)):
                walk(value["content"])
                return
            return
        if isinstance(value, list):
            for item in value:
                walk(item)

    walk(content)
    return "\n\n".join(text for text in texts if text.strip()), images


def normalize_content_part(item: Any) -> str:
    if item is None:
        return ""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        if isinstance(item.get("text"), str):
            return item["text"]
        if item.get("type") in IMAGE_PART_TYPES:
            return ""
        if isinstance(item.get("content"), (dict, list)):
            return normalize_content(item["content"])
        return json.dumps(item, ensure_ascii=False)
    return json.dumps(item, ensure_ascii=False)


def normalize_message_text(message: dict[str, Any]) -> str:
    text = normalize_content(message.get("content"))
    return text if text.strip() else normalize_content(message.get("contents"))


def extract_latest_user_prompt(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages or []):
        if message.get("role") == "user":
            text = normalize_message_text(message)
            if text.strip():
                return text
    return ""


def build_user_message(text: str, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    parts.extend(images or [])
    # 上游在带图片时要求 content 也是 part 数组，纯文本时保持空字符串
    return {
        "role": "user",
        "content": parts if images else "",
        "contents": parts,
        "response_meta": blank_response_meta(),
        "reasoning_content_signature": "",
    }


def build_structured_message(role: str, text: str) -> dict[str, Any]:
    return {"role": role, "content": text or "", "response_meta": blank_response_meta(), "reasoning_content_signature": ""}


def normalize_tool_arguments(arguments: Any) -> str:
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))


def normalize_tool_calls(raw_tool_calls: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_tool_calls, list):
        return None
    normalized = []
    for raw in raw_tool_calls:
        function = raw.get("function", {}) if isinstance(raw, dict) else {}
        name = function.get("name", "")
        arguments = normalize_tool_arguments(function.get("arguments"))
        if not name and not arguments:
            continue
        normalized.append({"id": raw.get("id", ""), "type": raw.get("type", "function"), "function": {"name": name, "arguments": arguments}})
    return normalized or None


def parse_tool_calls_text(text: str | None) -> list[dict[str, Any]] | None:
    if not text:
        return None
    trimmed = text.strip()
    if not trimmed.startswith("Tool calls:"):
        return None
    payload = trimmed[len("Tool calls:") :].strip()
    if payload.startswith("```") and payload.endswith("```"):
        newline = payload.find("\n")
        if newline >= 0:
            payload = payload[newline + 1 : -3].strip()
    if not payload.startswith("["):
        return None
    try:
        return normalize_tool_calls(json.loads(payload))
    except json.JSONDecodeError:
        return None


def render_tool_result(message: dict[str, Any], text: str) -> str:
    label = "Tool result"
    if message.get("name"):
        label += f" ({message['name']})"
    if message.get("tool_call_id"):
        label += f" [{message['tool_call_id']}]"
    return f"{label}:\n{text}" if text.strip() else label


def convert_incoming_message(message: dict[str, Any], tools_enabled: bool) -> dict[str, Any] | None:
    role = message.get("role", "user")
    if role == "developer":
        role = "system"
    text, images = message_parts(message)
    if not tools_enabled and message.get("tool_calls"):
        calls = json.dumps(message["tool_calls"], ensure_ascii=False)
        text = f"{text}\n\nTool calls:\n{calls}" if text.strip() else f"Tool calls:\n{calls}"
    if role == "tool":
        if tools_enabled:
            out = build_structured_message("tool", text)
            if message.get("name"):
                out["name"] = message["name"]
            if message.get("tool_call_id"):
                out["tool_call_id"] = message["tool_call_id"]
            return out
        role = "user"
        text = render_tool_result(message, text)
    if not text.strip() and not images and not (tools_enabled and role == "assistant" and message.get("tool_calls")):
        return None
    if role == "user":
        return build_user_message(text, images)
    out = build_structured_message(role, text)
    if tools_enabled and role == "assistant":
        tool_calls = normalize_tool_calls(message.get("tool_calls")) or parse_tool_calls_text(text)
        if tool_calls:
            out["tool_calls"] = tool_calls
            if parse_tool_calls_text(text):
                out["content"] = ""
    return out


def build_qoder_messages(template_messages: list[dict[str, Any]], incoming: list[dict[str, Any]], prompt: str, tools_enabled: bool) -> list[dict[str, Any]]:
    rebuilt = []
    if not any(message.get("role") in {"system", "developer"} for message in incoming or []):
        rebuilt.extend(copy.deepcopy(message) for message in template_messages if message.get("role") == "system")
    for message in incoming or []:
        converted = convert_incoming_message(message, tools_enabled)
        if converted:
            rebuilt.append(converted)
    if not rebuilt and prompt.strip():
        rebuilt.append(build_user_message(prompt))
    return rebuilt


def build_qoder_body(req: dict[str, Any], sess: SessionContext, catalog: ModelCatalog | None = None) -> tuple[dict[str, Any], str, str, bool]:
    """Build the Qoder CN agent-chat request body from an OpenAI request."""
    requested_model = str(req.get("model") or "").strip()
    model_info = catalog.resolve(requested_model) if catalog else None
    if not requested_model and catalog:
        model_info = catalog.default()
    response_model = requested_model or (model_info.id if model_info else "lite")
    routing_key = model_info.key if model_info else (requested_model or "lite")
    messages = req.get("messages") if isinstance(req.get("messages"), list) else []
    tools_enabled = bool(req.get("tools"))
    prompt = extract_latest_user_prompt(messages)
    rid = str(uuid.uuid4())
    body = template_base()
    body["request_id"] = rid
    body["request_set_id"] = str(uuid.uuid4())
    body["chat_record_id"] = rid
    body["session_id"] = str(uuid.uuid4())
    body["aliyun_user_type"] = sess.identity.user_type
    body["business"]["id"] = str(uuid.uuid4())
    body["business"]["begin_at"] = now_ms()
    body["business"]["name"] = prompt[:30] if prompt else "hi"
    body["chat_context"]["text"]["text"] = prompt
    body["chat_context"]["extra"]["originalContent"]["text"] = prompt
    body["model_config"]["key"] = routing_key
    body["model_config"]["display_name"] = model_info.display_name if model_info else response_model
    body["model_config"]["source"] = model_info.source if model_info else "system"
    body["model_config"]["is_vl"] = model_info.is_vl if model_info else False
    body["model_config"]["is_reasoning"] = model_info.is_reasoning if model_info else True
    body["model_config"]["max_input_tokens"] = model_info.max_input_tokens if model_info else 180000
    body["chat_context"]["extra"]["modelConfig"]["key"] = routing_key
    body["chat_context"]["extra"]["modelConfig"]["is_reasoning"] = model_info.is_reasoning if model_info else True
    effort = resolve_effort(req, model_info)
    if effort is not None:
        body["parameters"]["reasoning_effort"] = effort
        body["model_config"]["is_reasoning"] = effort != "none"
        body["chat_context"]["extra"]["modelConfig"]["is_reasoning"] = effort != "none"
    # 上游只认这几个采样参数；max_tokens / stop 上游会忽略，由网关侧自行执行
    for name in ("temperature", "top_p", "top_k"):
        value = req.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            body["parameters"][name] = value
    budget = requested_max_tokens(req)
    if budget is not None:
        body["parameters"]["max_tokens"] = budget
    body["messages"] = build_qoder_messages(body["messages"], messages, prompt, tools_enabled)
    if tools_enabled:
        body["tools"] = copy.deepcopy(req["tools"])
    if "tool_choice" in req:
        body["tool_choice"] = copy.deepcopy(req["tool_choice"])
    if "parallel_tool_calls" in req:
        body["parallel_tool_calls"] = req["parallel_tool_calls"]
    return body, response_model, routing_key, tools_enabled


# 上游可能用的思考过程字段名，按优先级
REASONING_KEYS = ("reasoning_content", "reasoning", "thinking", "thinking_content", "cot")
USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


@dataclass
class BridgeDelta:
    role: str = ""
    content: str = ""
    reasoning: str = ""
    tool_calls: list[dict[str, Any]] | None = None
    usage: dict[str, Any] | None = None
    finish_reason: str = ""

    @property
    def is_empty(self) -> bool:
        return not any((self.role, self.content, self.reasoning, self.tool_calls, self.usage))


def _as_reasoning(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("content", "text", "reasoning_content"):
            if isinstance(value.get(key), str):
                return value[key]
    return ""


def _delta_reasoning(delta: dict[str, Any]) -> str:
    for key in REASONING_KEYS:
        text = _as_reasoning(delta.get(key))
        if text:
            return text
    return ""


def _normalize_usage(raw: dict[str, Any]) -> dict[str, Any] | None:
    usage = {k: raw[k] for k in USAGE_KEYS if isinstance(raw.get(k), int)}
    if not usage:
        return None
    usage.setdefault("completion_tokens", 0)
    usage.setdefault("prompt_tokens", 0)
    usage.setdefault("total_tokens", usage["prompt_tokens"] + usage["completion_tokens"])
    for extra in ("completion_tokens_details", "prompt_tokens_details"):
        if isinstance(raw.get(extra), dict):
            usage[extra] = raw[extra]
    return usage


def find_usage(obj: Any, depth: int = 0) -> dict[str, Any] | None:
    """在上游任意形状的帧里递归找 usage（兼容 raw_usage / response_meta / body 字符串）。"""
    if depth > 8 or obj is None:
        return None
    if isinstance(obj, str):
        text = obj.strip()
        if len(text) > 1 and text[0] in "{[":
            try:
                return find_usage(json.loads(text), depth + 1)
            except json.JSONDecodeError:
                return None
        return None
    if isinstance(obj, list):
        found = None
        for item in obj:
            found = find_usage(item, depth + 1) or found
        return found
    if not isinstance(obj, dict):
        return None
    usage = _normalize_usage(obj)
    # 全 0 的 usage 是模板回显，忽略
    if usage and (usage["prompt_tokens"] or usage["completion_tokens"]):
        return usage
    for value in obj.values():
        found = find_usage(value, depth + 1)
        if found:
            return found
    return None


def _deep_reasoning(obj: Any, depth: int = 0) -> str:
    """兜底：老协议可能把思考放在 choices 之外的字段里。只在浅层找字符串。"""
    if depth > 3 or obj is None:
        return ""
    if isinstance(obj, dict):
        for key in REASONING_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, dict):
                text = _as_reasoning(value)
                if text.strip():
                    return text
        for value in obj.values():
            text = _deep_reasoning(value, depth + 1)
            if text:
                return text
    elif isinstance(obj, list):
        for item in obj:
            text = _deep_reasoning(item, depth + 1)
            if text:
                return text
    return ""


def extract_delta(data_line: str) -> BridgeDelta:
    """解析一行 SSE。兼容顶层 OpenAI chunk 与老版 {"body": "<json>"} 包装。"""
    try:
        obj = json.loads(data_line)
    except (TypeError, json.JSONDecodeError):
        return BridgeDelta()
    if not isinstance(obj, dict):
        return BridgeDelta()

    role = ""
    content = ""
    reasoning = ""
    finish_reason = ""
    tool_calls: list[dict[str, Any]] | None = None

    candidates: list[dict[str, Any]] = []
    if isinstance(obj.get("choices"), list):
        candidates.append(obj)
    if isinstance(obj.get("body"), str) and obj["body"].strip().startswith("{"):
        try:
            inner = json.loads(obj["body"])
            if isinstance(inner, dict):
                candidates.append(inner)
        except json.JSONDecodeError:
            pass

    for payload in candidates:
        for choice in payload.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                finish_reason = choice["finish_reason"]
            raw_delta = choice.get("delta")
            if not isinstance(raw_delta, dict):
                continue
            if raw_delta.get("role"):
                role = raw_delta["role"]
            if isinstance(raw_delta.get("content"), str):
                content += raw_delta["content"]
            reasoning += _delta_reasoning(raw_delta)
            if isinstance(raw_delta.get("tool_calls"), list) and raw_delta["tool_calls"]:
                tool_calls = raw_delta["tool_calls"]

    return BridgeDelta(role, content, reasoning or _deep_reasoning(obj), tool_calls, find_usage(obj), finish_reason)


def estimate_tokens(text: str) -> int:
    """粗略估算 token：中文按 1 字 1 token，其它按 4 字符 1 token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return max(cjk + (rest + 3) // 4, 1)


def estimate_usage(req: dict[str, Any], completion_text: str, reasoning_text: str = "") -> dict[str, Any]:
    """上游没给 usage 时的兜底估算。"""
    messages = req.get("messages") if isinstance(req.get("messages"), list) else []
    prompt_text = ""
    for message in messages:
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                prompt_text += content
            elif isinstance(content, list):
                prompt_text += "".join(
                    part.get("text", "") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
    prompt_tokens = estimate_tokens(prompt_text)
    completion_tokens = estimate_tokens(completion_text) + estimate_tokens(reasoning_text)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "estimated": True,
    }


def make_chunk(chunk_id: str, created: int, model: str, delta: dict[str, Any] | None = None, finish_reason: str | None = None) -> dict[str, Any]:
    return {"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}]}


class ToolCallAccumulator:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def append(self, delta_calls: list[dict[str, Any]]) -> None:
        for delta in delta_calls:
            index = delta.get("index") if isinstance(delta.get("index"), int) else len(self.calls)
            while len(self.calls) <= index:
                self.calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            existing = self.calls[index]
            if isinstance(delta.get("id"), str):
                existing["id"] = delta["id"]
            if isinstance(delta.get("type"), str):
                existing["type"] = delta["type"]
            function = delta.get("function") or {}
            if isinstance(function.get("name"), str):
                existing["function"]["name"] = function["name"]
            if isinstance(function.get("arguments"), str):
                existing["function"]["arguments"] += function["arguments"]

    def snapshot(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.calls)


def _raise_if_error_frame(line: str) -> None:
    """上游把鉴权/限额错误包在 HTTP 200 的 SSE 帧里，不拦下会被当成空帧丢掉。"""
    if not line.startswith("data:"):
        return
    try:
        obj = json.loads(line[5:].strip())
    except json.JSONDecodeError:
        return
    if not isinstance(obj, dict):
        return
    status = obj.get("statusCodeValue")
    if isinstance(status, int) and status >= 400:
        message = f"HTTP {status} {obj.get('body', '')}"
        if status == 429:
            raise UpstreamRateLimited(message, _retry_after_seconds(obj.get("retryAfter")))
        raise RuntimeError(message)


async def qoder_stream_lines(sess: SessionContext, body: dict[str, Any], model: str) -> AsyncIterator[str]:
    """POST the Qoder CN COSY-signed agent-chat request and yield SSE lines."""
    body_text = encoding.encode(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    headers = bearer_headers(
        sess,
        QODER_CHAT_URL_NEW,
        body_text,
        "text/event-stream",
        {"x-model-key": model, "x-model-source": body["model_config"].get("source", "system")},
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=15), **httpx_client_kwargs()) as client:
        async with client.stream("POST", QODER_CHAT_URL_NEW, content=body_text, headers=headers) as response:
            if response.status_code != 200:
                text = await response.aread()
                message = f"HTTP {response.status_code} {text.decode(errors='replace')}"
                if response.status_code == 429:
                    raise UpstreamRateLimited(message, _retry_after_seconds(response.headers.get("retry-after")))
                raise RuntimeError(message)
            async for line in response.aiter_lines():
                if line:
                    _raise_if_error_frame(line)
                    yield line


async def stream_openai_response(req: dict[str, Any], sess: SessionContext, catalog: ModelCatalog | None = None) -> AsyncIterator[str]:
    body, model, routing_key, tools_enabled = build_qoder_body(req, sess, catalog)
    chunk_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    tool_calls = ToolCallAccumulator()
    emitted = False
    pending = ""
    streaming_text = False
    pending_role = "assistant"
    usage: dict[str, Any] | None = None
    completion_parts: list[str] = []
    reasoning_parts: list[str] = []
    upstream_finish = ""
    budget = requested_max_tokens(req)
    used_tokens = 0
    budget_hit = False
    trimmer = StopTrimmer(normalize_stop(req))

    def event(payload: dict[str, Any]) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"

    def spend(text: str) -> str:
        """扣减正文预算，返回还能发出的部分。"""
        nonlocal used_tokens, budget_hit
        if budget is None:
            return text
        if budget_hit:
            return ""
        piece = fit_to_budget(text, budget - used_tokens)
        used_tokens += estimate_tokens(piece)
        if used_tokens >= budget:
            budget_hit = True
        return piece

    def emit_text(text: str) -> str:
        if budget_hit or trimmer.hit:
            return ""
        return spend(trimmer.feed(text))

    async for line in qoder_stream_lines(sess, body, routing_key):
        if not line.startswith("data:"):
            continue
        delta = extract_delta(line[5:].strip())
        if delta.is_empty and not delta.finish_reason:
            continue
        if delta.finish_reason:
            upstream_finish = delta.finish_reason
        if delta.role:
            pending_role = delta.role
        if delta.usage:
            usage = delta.usage
        if delta.reasoning:
            reasoning_parts.append(delta.reasoning)
            out_delta = {"reasoning_content": delta.reasoning}
            if not emitted:
                out_delta["role"] = pending_role
            emitted = True
            yield event(make_chunk(chunk_id, created, model, out_delta))
        if delta.tool_calls:
            pending = "" if tools_enabled and pending.lstrip().startswith("Tool calls:") else pending
            indexed = []
            for index, call in enumerate(delta.tool_calls):
                item = copy.deepcopy(call)
                item.setdefault("index", index)
                indexed.append(item)
            tool_calls.append(indexed)
            out_delta = {"tool_calls": indexed}
            if not emitted:
                out_delta["role"] = pending_role
            emitted = True
            yield event(make_chunk(chunk_id, created, model, out_delta))
            continue
        if not delta.content:
            continue
        if not tools_enabled or streaming_text:
            piece = emit_text(delta.content)
            if not piece:
                continue
            completion_parts.append(piece)
            out_delta = {"content": piece}
            if not emitted:
                out_delta["role"] = pending_role
            emitted = True
            streaming_text = True
            yield event(make_chunk(chunk_id, created, model, out_delta))
            continue
        pending += delta.content
        candidate = pending.lstrip()
        if "Tool calls:".startswith(candidate) or candidate.startswith("Tool calls:"):
            continue
        streaming_text = True
        piece = emit_text(pending)
        pending = ""
        if not piece:
            continue
        completion_parts.append(piece)
        out_delta = {"content": piece}
        if not emitted:
            out_delta["role"] = pending_role
        emitted = True
        yield event(make_chunk(chunk_id, created, model, out_delta))

    parsed_calls = parse_tool_calls_text(pending) if tools_enabled else None
    if parsed_calls:
        indexed = []
        for index, call in enumerate(parsed_calls):
            item = copy.deepcopy(call)
            item.setdefault("index", index)
            indexed.append(item)
        tool_calls.append(indexed)
        yield event(make_chunk(chunk_id, created, model, {"tool_calls": indexed, "role": pending_role} if not emitted else {"tool_calls": indexed}))
    elif pending:
        piece = emit_text(pending)
        if piece:
            completion_parts.append(piece)
            yield event(make_chunk(chunk_id, created, model, {"content": piece, "role": pending_role} if not emitted else {"content": piece}))

    tail = trimmer.flush()
    if tail and not budget_hit and not trimmer.hit:
        piece = spend(tail)
        if piece:
            completion_parts.append(piece)
            yield event(make_chunk(chunk_id, created, model, {"content": piece, "role": pending_role} if not emitted else {"content": piece}))

    if tool_calls.calls:
        finish_reason = "tool_calls"
    elif budget_hit:
        finish_reason = "length"
    elif trimmer.hit:
        finish_reason = "stop"
    else:
        finish_reason = upstream_finish or "stop"
    yield event(make_chunk(chunk_id, created, model, {}, finish_reason))

    final_usage = usage or estimate_usage(req, "".join(completion_parts), "".join(reasoning_parts))
    record_usage(model, getattr(getattr(sess, "identity", None), "uid", None), final_usage)
    stream_options = req.get("stream_options") if isinstance(req.get("stream_options"), dict) else {}
    if final_usage and (stream_options.get("include_usage") or os.getenv("QODER_ALWAYS_USAGE") == "1"):
        yield event({
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": final_usage,
        })
    yield "data: [DONE]\n\n"


async def complete_openai_response(req: dict[str, Any], sess: SessionContext, catalog: ModelCatalog | None = None) -> dict[str, Any]:
    body, model, routing_key, tools_enabled = build_qoder_body(req, sess, catalog)
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    full = []
    tool_calls = ToolCallAccumulator()
    reasoning_parts: list[str] = []
    usage: dict[str, Any] | None = None
    upstream_finish = ""
    async for line in qoder_stream_lines(sess, body, routing_key):
        if not line.startswith("data:"):
            continue
        delta = extract_delta(line[5:].strip())
        if delta.finish_reason:
            upstream_finish = delta.finish_reason
        if delta.usage:
            usage = delta.usage
        if delta.reasoning:
            reasoning_parts.append(delta.reasoning)
        if delta.content:
            full.append(delta.content)
        if delta.tool_calls:
            tool_calls.append(delta.tool_calls)
    content = "".join(full)
    reasoning_text = "".join(reasoning_parts)
    fallback_tool_calls = None if tool_calls.calls or not tools_enabled else parse_tool_calls_text(content)

    stops = normalize_stop(req)
    budget = requested_max_tokens(req)
    budget_hit = False
    if budget is not None:
        # 只约束正文：思考过程单独走 reasoning_content，若计入预算，
        # 推理型上游很容易把预算吃光、返回空答案。
        content = fit_to_budget(content, budget)
        if estimate_tokens(content) >= budget:
            budget_hit = True
    stop_hit = False
    if not budget_hit:
        content, stop_hit = cut_at_stop(content, stops)

    message: dict[str, Any] = {"role": "assistant"}
    if fallback_tool_calls:
        message["content"] = None
        message["tool_calls"] = fallback_tool_calls
    elif not content and tool_calls.calls:
        message["content"] = None
    else:
        message["content"] = content
    if tool_calls.calls:
        message["tool_calls"] = tool_calls.snapshot()
    if reasoning_text:
        message["reasoning_content"] = reasoning_text

    if tool_calls.calls or fallback_tool_calls:
        finish_reason = "tool_calls"
    elif budget_hit:
        finish_reason = "length"
    elif stop_hit:
        finish_reason = "stop"
    else:
        finish_reason = upstream_finish or "stop"

    final_usage = usage or estimate_usage(req, content, reasoning_text)
    record_usage(model, getattr(getattr(sess, "identity", None), "uid", None), final_usage)
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": final_usage,
    }
