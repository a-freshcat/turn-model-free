"""ChatGPT Codex Responses wire adapter.

The public gateway remains OpenAI Chat Completions compatible.  This module
translates the request to ``/backend-api/codex/responses`` and translates the
Codex SSE event stream back to Chat Completions SSE.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
import time
from typing import Any
from uuid import uuid4

import httpx
import anyio

from account_manager import InvalidRequest, UpstreamFailure
from chatgpt_auth import ChatGPTFailure

LOG = logging.getLogger("chatgpt_driver")
CODEX_RESPONSES = "/codex/responses"
MAX_EVENT = 1024 * 1024


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(str(part.get("text", "")) for part in content
                     if isinstance(part, dict) and isinstance(part.get("text"), str))


def _content(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str) or content is None:
        return content or ""
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            parts.append({"type": "input_text", "text": part["text"]})
        image = part.get("image_url")
        if image is not None:
            url = image if isinstance(image, str) else image.get("url") if isinstance(image, dict) else None
            if isinstance(url, str) and url:
                parts.append({"type": "input_image", "image_url": url})
    return parts or ""


def _assistant_content(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str) and part["text"]:
            parts.append({"type": "output_text", "text": part["text"]})
    return parts or ""


def _tool_arguments_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw if raw.strip() else "{}"
    if isinstance(raw, dict):
        return json.dumps(raw, separators=(",", ":"), ensure_ascii=False)
    return "{}"


def _request_body(messages: list[dict], options: dict, model: str) -> dict:
    instructions = "\n\n".join(_text(m.get("content")) for m in messages
                               if m.get("role") in {"system", "developer"}).strip()
    input_items = []
    for message in messages:
        role = message.get("role")
        if role in {"system", "developer"}:
            continue
        if role == "tool":
            raw_content = message.get("content")
            if isinstance(raw_content, (dict, int, float, bool)):
                output_text = json.dumps(raw_content, separators=(",", ":"), ensure_ascii=False)
            else:
                output_text = _text(raw_content)
            input_items.append({"type": "function_call_output",
                                "call_id": str(message.get("tool_call_id") or message.get("call_id") or "call_unknown"),
                                "output": output_text})
            continue
        if role == "assistant":
            text = _assistant_content(message.get("content"))
            if text:
                input_items.append({"role": "assistant", "content": text})
            for call in message.get("tool_calls", []) or []:
                if isinstance(call, dict):
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    input_items.append({"type": "function_call",
                                        "call_id": str(call.get("id") or "call_unknown"),
                                        "name": str(fn.get("name") or call.get("name") or "function"),
                                        "arguments": _tool_arguments_text(fn.get("arguments"))})
            continue
        input_items.append({"role": "user", "content": _content(message.get("content"))})
    if not input_items:
        input_items.append({"role": "user", "content": ""})
    body = {"model": model, "instructions": instructions or "You are a helpful assistant.",
            "input": input_items, "stream": True, "store": False}
    effort = options.get("reasoning_effort")
    if isinstance(effort, str) and effort:
        body["reasoning"] = {"effort": effort, "summary": "auto"}
    tools = options.get("tools")
    if isinstance(tools, list):
        converted = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                fn = tool["function"]
                params = fn.get("parameters")
                if not isinstance(params, dict) or not params:
                    params = {"type": "object", "properties": {}}
                converted.append({"type": "function", "name": fn.get("name", "function"),
                                  "description": fn.get("description", ""),
                                  "parameters": params})
            elif isinstance(tool.get("name"), str):
                converted.append(tool)
        if converted:
            body["tools"] = converted
    tool_choice = options.get("tool_choice")
    if isinstance(tool_choice, str):
        body["tool_choice"] = tool_choice
    elif isinstance(tool_choice, dict):
        if (tool_choice.get("type") == "function"
                and isinstance(tool_choice.get("function"), dict)
                and isinstance(tool_choice["function"].get("name"), str)):
            body["tool_choice"] = {"type": "function", "name": tool_choice["function"]["name"]}
        else:
            body["tool_choice"] = tool_choice
    if isinstance(options.get("parallel_tool_calls"), bool):
        body["parallel_tool_calls"] = options["parallel_tool_calls"]
    response_format = options.get("response_format")
    if isinstance(response_format, dict):
        kind = response_format.get("type")
        if kind == "json_object":
            body["text"] = {"format": {"type": "json_object"}}
        elif kind == "json_schema" and isinstance(response_format.get("json_schema"), dict):
            schema = response_format["json_schema"]
            body["text"] = {"format": {"type": "json_schema",
                                          "name": schema.get("name", "response"),
                                          "schema": schema.get("schema", {})}}
    return body


def _normalize_usage(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    prompt = raw.get("prompt_tokens")
    if prompt is None:
        prompt = raw.get("input_tokens")
    completion = raw.get("completion_tokens")
    if completion is None:
        completion = raw.get("output_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    total = raw.get("total_tokens")
    usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total if isinstance(total, int) else prompt + completion,
    }
    in_details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details")
    if isinstance(in_details, dict) and isinstance(in_details.get("cached_tokens"), int):
        usage["prompt_tokens_details"] = {"cached_tokens": in_details["cached_tokens"]}
    out_details = raw.get("completion_tokens_details") or raw.get("output_tokens_details")
    if isinstance(out_details, dict) and isinstance(out_details.get("reasoning_tokens"), int):
        usage["completion_tokens_details"] = {"reasoning_tokens": out_details["reasoning_tokens"]}
    return usage


def _stream_error(event: str, value: dict, default_reason: str) -> Exception:
    err = value.get("error")
    if not isinstance(err, dict):
        resp = value.get("response")
        err = resp.get("error") if isinstance(resp, dict) and isinstance(resp.get("error"), dict) else {}
    code = str(err.get("code") or "")
    etype = str(err.get("type") or "")
    status = value.get("status") if isinstance(value.get("status"), int) else err.get("status")
    LOG.warning("ChatGPT stream error (event=%s, status=%s, type=%s, code=%s)",
                event, status, etype, code)
    if status == 400 or etype == "invalid_request_error":
        return InvalidRequest("ChatGPT Codex 请求参数无效，账号未因此进入冷却。")
    if status == 429 or code in {"rate_limit_exceeded", "usage_limit_reached"}:
        return UpstreamFailure("chatgpt_http_429")
    if status == 401 or etype == "authentication_error":
        return UpstreamFailure("chatgpt_http_401", reauth=True)
    return UpstreamFailure(default_reason)


@dataclass
class _ToolSlot:
    index: int
    call_id: str
    item_id: str | None = None
    output_index: int | None = None
    name: str = ""
    emitted_header: bool = False
    emitted_args: bool = False


class _ResponsesStreamTranslator:
    """Translate Codex Responses API events into OpenAI Chat Completions chunks.

    Codex emits ``item.id`` (e.g. ``fc_...``) + ``item.call_id`` (e.g. ``call_...``)
    in ``response.output_item.added``, then sends only ``item_id`` + ``output_index``
    in ``response.function_call_arguments.delta``.  Indexing each tool slot by all
    three keys prevents argument deltas from splitting into a second nameless tool
    call with an empty ``id``.
    """

    def __init__(self, meta: dict[str, Any], options: dict[str, Any], error_reason: str):
        self.meta = meta
        self.options = options
        self.error_reason = error_reason
        self.completed = False
        self.usage: dict[str, Any] | None = None
        self.finish_reason: str | None = None
        self.had_tools = False
        self.had_text = False
        self.had_reasoning = False
        self.next_tool = 0
        self.by_item_id: dict[str, _ToolSlot] = {}
        self.by_call_id: dict[str, _ToolSlot] = {}
        self.by_output_index: dict[int, _ToolSlot] = {}

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {**self.meta, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    def _register_slot(self, slot: _ToolSlot) -> None:
        if slot.item_id:
            self.by_item_id[slot.item_id] = slot
        if slot.call_id:
            self.by_call_id[slot.call_id] = slot
        if slot.output_index is not None:
            self.by_output_index[slot.output_index] = slot

    def _find_slot(self, *, item_id: str | None = None, call_id: str | None = None,
                   output_index: int | None = None) -> _ToolSlot | None:
        if item_id and item_id in self.by_item_id:
            return self.by_item_id[item_id]
        if call_id and call_id in self.by_call_id:
            return self.by_call_id[call_id]
        if output_index is not None and output_index in self.by_output_index:
            return self.by_output_index[output_index]
        return None

    def _ensure_slot(self, *, item_id: str | None = None, call_id: str | None = None,
                     output_index: int | None = None, name: str = "") -> _ToolSlot:
        slot = self._find_slot(item_id=item_id, call_id=call_id, output_index=output_index)
        if slot is None:
            resolved_call_id = call_id or item_id or ("call_" + uuid4().hex[:24])
            slot = _ToolSlot(
                index=self.next_tool,
                call_id=resolved_call_id,
                item_id=item_id,
                output_index=output_index,
                name=name,
            )
            self.next_tool += 1
        else:
            if item_id and not slot.item_id:
                slot.item_id = item_id
            if call_id and (not slot.call_id or slot.call_id == slot.item_id):
                slot.call_id = call_id
            if output_index is not None and slot.output_index is None:
                slot.output_index = output_index
            if name and not slot.name:
                slot.name = name
        self._register_slot(slot)
        return slot

    def _emit_tool_header(self, slot: _ToolSlot, initial_args: str = "") -> dict[str, Any]:
        slot.emitted_header = True
        if initial_args:
            slot.emitted_args = True
        self.had_tools = True
        return self._chunk({"tool_calls": [{
            "index": slot.index,
            "id": slot.call_id,
            "type": "function",
            "function": {"name": slot.name or "function", "arguments": initial_args},
        }]})

    def _emit_tool_args(self, slot: _ToolSlot, args_delta: str) -> dict[str, Any]:
        slot.emitted_args = True
        self.had_tools = True
        if not slot.emitted_header:
            return self._emit_tool_header(slot, args_delta)
        return self._chunk({"tool_calls": [{
            "index": slot.index,
            "function": {"arguments": args_delta},
        }]})

    @staticmethod
    def _clean_str(value: Any) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _clean_int(value: Any) -> int | None:
        return value if type(value) is int and value >= 0 else None

    def feed(self, event: str, value: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if event in {"error", "response.failed"} or value.get("error"):
            raise _stream_error(event, value, self.error_reason)

        if event.endswith("output_text.delta"):
            text = _delta(value)
            if text:
                self.had_text = True
                out.append(self._chunk({"content": text}))
            return out

        if event == "response.reasoning_summary_part.added":
            summary_index = self._clean_int(value.get("summary_index"))
            if summary_index is not None and summary_index > 0 and self.had_reasoning:
                out.append(self._chunk({"reasoning_content": "\n\n"}))
            return out

        if event in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            text = _delta(value)
            if text:
                self.had_reasoning = True
                out.append(self._chunk({"reasoning_content": text}))
            return out

        if event == "response.output_item.added":
            item = value.get("item") if isinstance(value.get("item"), dict) else value
            if item.get("type") == "function_call":
                slot = self._ensure_slot(
                    item_id=self._clean_str(item.get("id")),
                    call_id=self._clean_str(item.get("call_id")),
                    output_index=self._clean_int(value.get("output_index")),
                    name=str(item.get("name") or ""),
                )
                if not slot.emitted_header:
                    initial_args = item.get("arguments") if isinstance(item.get("arguments"), str) else ""
                    out.append(self._emit_tool_header(slot, initial_args))
            return out

        if event == "response.function_call_arguments.delta":
            delta = value.get("delta") if isinstance(value.get("delta"), str) else ""
            if delta:
                slot = self._ensure_slot(
                    item_id=self._clean_str(value.get("item_id")),
                    call_id=self._clean_str(value.get("call_id")),
                    output_index=self._clean_int(value.get("output_index")),
                    name=str(value.get("name") or ""),
                )
                out.append(self._emit_tool_args(slot, delta))
            return out

        if event == "response.function_call_arguments.done":
            slot = self._find_slot(
                item_id=self._clean_str(value.get("item_id")),
                call_id=self._clean_str(value.get("call_id")),
                output_index=self._clean_int(value.get("output_index")),
            )
            if slot is not None and not slot.emitted_args:
                final_args = value.get("arguments") if isinstance(value.get("arguments"), str) else ""
                if final_args:
                    out.append(self._emit_tool_args(slot, final_args))
            return out

        if event == "response.output_item.done":
            item = value.get("item") if isinstance(value.get("item"), dict) else value
            if item.get("type") == "function_call":
                slot = self._ensure_slot(
                    item_id=self._clean_str(item.get("id")),
                    call_id=self._clean_str(item.get("call_id")),
                    output_index=self._clean_int(value.get("output_index")),
                    name=str(item.get("name") or ""),
                )
                final_args = item.get("arguments") if isinstance(item.get("arguments"), str) else ""
                if not slot.emitted_header:
                    out.append(self._emit_tool_header(slot, final_args or "{}"))
                elif not slot.emitted_args:
                    out.append(self._emit_tool_args(slot, final_args or "{}"))
            return out

        if event in {"response.completed", "response.incomplete"}:
            self.completed = True
            response_value = value.get("response") if isinstance(value.get("response"), dict) else value
            if isinstance(response_value, dict):
                self.usage = _normalize_usage(response_value.get("usage"))
                # Defensive fallback if completed response contains items that never streamed.
                output_items = response_value.get("output")
                if isinstance(output_items, list):
                    for idx, item in enumerate(output_items):
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            existing = self._find_slot(
                                item_id=self._clean_str(item.get("id")),
                                call_id=self._clean_str(item.get("call_id")),
                                output_index=idx,
                            )
                            if existing is None:
                                slot = self._ensure_slot(
                                    item_id=self._clean_str(item.get("id")),
                                    call_id=self._clean_str(item.get("call_id")),
                                    output_index=idx,
                                    name=str(item.get("name") or ""),
                                )
                                final_args = item.get("arguments") if isinstance(item.get("arguments"), str) else ""
                                out.append(self._emit_tool_header(slot, final_args or "{}"))
                if not self.had_text and not self.had_tools:
                    fallback_text = _response_text(response_value)
                    if fallback_text:
                        self.had_text = True
                        out.append(self._chunk({"content": fallback_text}))
                incomplete_details = response_value.get("incomplete_details")
                if (event == "response.incomplete"
                        and isinstance(incomplete_details, dict)
                        and incomplete_details.get("reason") == "max_output_tokens"):
                    self.finish_reason = "length"
            return out

        return out

    def finalize(self) -> list[dict[str, Any]]:
        reason = "tool_calls" if self.had_tools else (self.finish_reason or "stop")
        chunks = [self._chunk({}, finish_reason=reason)]
        if (self.options.get("stream_options") or {}).get("include_usage") and self.usage is not None:
            chunks.append({**self.meta, "object": "chat.completion.chunk",
                           "choices": [], "usage": self.usage})
        return chunks


async def _collect_completion(meta: dict[str, Any], iterator, usage_getter=None) -> dict[str, Any]:
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_parts: dict[int, dict[str, Any]] = {}
    finish_reason = "stop"
    usage = None
    async for chunk in iterator:
        if chunk is None:
            break
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices", []):
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                text_parts.append(content)
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
            for call in delta.get("tool_calls", []) or []:
                index = call.get("index", 0)
                current = tool_parts.setdefault(index, {
                    "id": call.get("id") or "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if call.get("id"):
                    current["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    current["function"]["name"] = fn["name"]
                if isinstance(fn.get("arguments"), str):
                    current["function"]["arguments"] += fn["arguments"]
    if usage is None and usage_getter is not None:
        usage = usage_getter()
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_parts:
        ordered_calls = [tool_parts[i] for i in sorted(tool_parts)]
        message["tool_calls"] = ordered_calls
        finish_reason = "tool_calls"
    result: dict[str, Any] = {
        **meta,
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage is not None:
        result["usage"] = usage
    return result


def _event_failure(status: int, retry_after: float) -> UpstreamFailure:
    if status == 401:
        return UpstreamFailure("chatgpt_http_401", retry_after=retry_after, reauth=True)
    if status == 403:
        return UpstreamFailure("chatgpt_http_403", retry_after=retry_after)
    if status == 429:
        return UpstreamFailure("chatgpt_http_429", retry_after=retry_after)
    if status == 400:
        return InvalidRequest("ChatGPT Codex 请求参数无效，账号未因此进入冷却。")
    return UpstreamFailure("chatgpt_http_" + str(status), retry_after=retry_after)


def _cookie_header(client) -> str | None:
    try:
        pairs = list(client.cookies.items())
    except Exception:
        return None
    return "; ".join(f"{key}={value}" for key, value in pairs) or None


async def _send_chatgpt_websocket(auth, client, account, body, headers, stream, model,
                                  options, lifetime):
    """Use the Codex WebSocket Responses transport when conversation state requires it."""
    try:
        import websockets
    except ImportError:
        raise UpstreamFailure("chatgpt_ws_unavailable") from None
    from upstream_client import PreparedStream, encode_event

    ws_url = auth.base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    ws_url += CODEX_RESPONSES
    ws_headers = dict(headers)
    cookie = _cookie_header(client)
    cookie = cookie or getattr(auth, "cookie_header", lambda _id: None)(account.id)
    if cookie:
        ws_headers["Cookie"] = cookie
    request = dict(body)
    request["type"] = "response.create"
    request["stream"] = True
    request.pop("client_metadata", None)
    request["client_metadata"] = body.get("client_metadata", {})
    connect_options = {"additional_headers": ws_headers, "open_timeout": 20,
                       "ping_interval": 25, "close_timeout": 10,
                       "max_size": 16 * 1024 * 1024}
    resolved_proxy = auth.resolve_proxy(account.proxy)
    if resolved_proxy:
        connect_options["proxy"] = resolved_proxy
    try:
        websocket = await websockets.connect(ws_url, **connect_options)
    except TypeError:
        connect_options.pop("additional_headers", None)
        connect_options["extra_headers"] = ws_headers
        connect_options.pop("proxy", None)
        try:
            websocket = await websockets.connect(ws_url, **connect_options)
        except Exception as exc:
            LOG.warning("ChatGPT WebSocket connect failed (compat): %s: %s", type(exc).__name__, exc)
            raise UpstreamFailure("chatgpt_ws_transport") from None
    except Exception as exc:
        LOG.warning("ChatGPT WebSocket connect failed: %s: %s", type(exc).__name__, exc)
        raise UpstreamFailure("chatgpt_ws_transport") from None
    try:
        await websocket.send(json.dumps(request, separators=(",", ":"), ensure_ascii=False))
    except Exception as exc:
        LOG.warning("ChatGPT WebSocket send failed: %s: %s", type(exc).__name__, exc)
        try:
            await websocket.close()
        except Exception:
            pass
        raise UpstreamFailure("chatgpt_ws_transport") from None
    lifetime.push_async_callback(websocket.close)
    meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}
    translator = _ResponsesStreamTranslator(meta, options, "chatgpt_ws_error")

    async def chunks():
        try:
            async for raw in websocket:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                value = _json(raw)
                if value is None:
                    continue
                event = str(value.get("type", ""))
                for emitted_chunk in translator.feed(event, value):
                    yield emitted_chunk
                if translator.completed:
                    break
            if not translator.completed:
                raise UpstreamFailure("chatgpt_ws_incomplete")
            for final_chunk in translator.finalize():
                yield final_chunk
            yield None
        except (UpstreamFailure, InvalidRequest):
            raise
        except Exception as exc:
            LOG.warning("ChatGPT WebSocket stream error: %s: %s", type(exc).__name__, exc)
            raise UpstreamFailure("chatgpt_ws_transport") from None

    iterator = chunks()
    lifetime.push_async_callback(iterator.aclose)
    prefix = [encode_event({**meta, "object": "chat.completion.chunk", "choices": [
        {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})]
    if stream:
        async for chunk in iterator:
            if chunk is None:
                raise UpstreamFailure("chatgpt_ws_no_output")
            prefix.append(encode_event(chunk))
            if any(c.get("finish_reason") or any(key != "role" and value
                   for key, value in c.get("delta", {}).items())
                   for c in chunk.get("choices", [])):
                return PreparedStream(prefix, iterator)
        raise UpstreamFailure("chatgpt_ws_no_output")
    return await _collect_completion(meta, iterator, lambda: translator.usage)


async def _events(response):
    pending: list[bytes] = []
    event = ""
    async for line in response.aiter_lines():
        if len(line) > MAX_EVENT:
            raise UpstreamFailure("chatgpt_sse_line_too_large")
        if not line:
            if pending:
                yield event, b"\n".join(pending).decode("utf-8", "replace")
            pending, event = [], ""
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            pending.append(line[5:].lstrip().encode("utf-8"))


def _json(data: str) -> dict | None:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _delta(value: dict) -> str:
    for key in ("delta", "text", "output_text"):
        if isinstance(value.get(key), str):
            return value[key]
    return ""


def _response_text(value: dict) -> str:
    if isinstance(value.get("output_text"), str):
        return value["output_text"]
    output = value.get("output")
    if not isinstance(output, list):
        return ""
    parts = []
    for item in output:
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                parts.append(content["text"])
    return "".join(parts)


class _BufferedResponse:
    """Async response facade over a full native rustls response body."""
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status_code = status
        self.headers = httpx.Headers(headers)
        self._body = body
        self.is_success = 200 <= status < 300

    async def aiter_bytes(self):
        yield self._body

    async def aiter_lines(self):
        for line in self._body.decode("utf-8", "replace").splitlines():
            yield line

    async def aread(self):
        return self._body

    async def aclose(self):
        return None


async def send_chatgpt(auth, client, account, messages, stream, *, model, options, lifetime):
    from upstream_client import PreparedStream, _body, _retry_after, encode_event

    proxy = auth.resolve_proxy(account.proxy)
    try:
        credential = await auth.credential(account.credential_id, proxy=proxy)
    except ChatGPTFailure as exc:
        raise UpstreamFailure(exc.reason, reauth=exc.reauth, retry_after=exc.retry_after) from None
    token = credential["access_token"]
    account_id = credential.get("account_id")
    installation = credential.get("installation_id")
    if not isinstance(installation, str) or not installation:
        installation = str(uuid4())
        credential["installation_id"] = installation
        await anyio.to_thread.run_sync(auth.store.save, account.credential_id, credential)
    native_model = account.models[model]
    body = _request_body(messages, options, native_model)
    if isinstance(options.get("previous_response_id"), str) and options["previous_response_id"]:
        body["previous_response_id"] = options["previous_response_id"]
    conversation = options.get("prompt_cache_key") or options.get("session_id")
    conversation_id = None
    if isinstance(conversation, str) and conversation:
        digest = hashlib.sha256((account.credential_id + "\0" + conversation).encode()).hexdigest()[:32]
        conversation_id = "cp_" + digest
        body["prompt_cache_key"] = conversation_id
    headers = {
        **account.device_headers,
        "Authorization": "Bearer " + token,
        "ChatGPT-Account-Id": str(account_id or ""),
        "originator": "Codex Desktop",
        "User-Agent": account.user_agent or auth.user_agent,
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "sec-ch-ua": f'"Chromium";v="{auth.chromium_version}", "Not:A-Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": f'"{auth.platform}"',
        "Accept": "text/event-stream",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
        "OpenAI-Beta": "responses_websockets=2026-02-06",
        "x-openai-internal-codex-residency": "us",
        "x-codex-installation-id": installation,
        "x-client-request-id": str(uuid4()),
    }
    body["client_metadata"] = {"x-codex-installation-id": installation}
    if conversation_id:
        body["client_metadata"]["x-codex-window-id"] = conversation_id + ":0"
    if conversation_id:
        headers["x-client-request-id"] = conversation_id
        headers["session_id"] = conversation_id
    if not headers["ChatGPT-Account-Id"]:
        headers.pop("ChatGPT-Account-Id")
    if stream or isinstance(options.get("previous_response_id"), str) or os.environ.get("CHATGPT_USE_WEBSOCKET") == "1":
        try:
            return await _send_chatgpt_websocket(auth, client, account, body, headers, stream,
                                                model, options, lifetime)
        except UpstreamFailure:
            if isinstance(options.get("previous_response_id"), str) and options["previous_response_id"]:
                raise
    try:
        response = None
        if getattr(auth, "native", None) is not None and os.environ.get("CHATGPT_NATIVE_HTTP", "1") == "1":
            native_headers = dict(headers)
            cookie = _cookie_header(client) or getattr(auth, "cookie_header", lambda _id: None)(account.id)
            if cookie:
                native_headers["Cookie"] = cookie
            native_result = await anyio.to_thread.run_sync(
                auth.native.post, auth.base_url + CODEX_RESPONSES, native_headers,
                json.dumps(body, separators=(",", ":"), ensure_ascii=False),
                auth.resolve_proxy(account.proxy), 300)
            getattr(auth, "capture_cookies", lambda *_: None)(account.id, native_result[1])
            response = _BufferedResponse(native_result[0], native_result[1], native_result[2])
        else:
            http_client = auth.http(account.proxy) if proxy else client
            request = http_client.build_request("POST", auth.base_url + CODEX_RESPONSES,
                                                headers=headers, json=body,
                                                timeout=httpx.Timeout(None, connect=8, pool=2, write=20))
            response = await http_client.send(request, stream=True)
        if response.status_code == 401:
            await response.aclose()
            try:
                credential = await auth.credential(account.credential_id, force=True, proxy=proxy)
            except ChatGPTFailure as exc:
                raise UpstreamFailure(exc.reason, reauth=exc.reauth, retry_after=exc.retry_after) from None
            headers["Authorization"] = "Bearer " + credential["access_token"]
            if getattr(auth, "native", None) is not None and os.environ.get("CHATGPT_NATIVE_HTTP", "1") == "1":
                native_headers = dict(headers)
                cookie = _cookie_header(client) or getattr(auth, "cookie_header", lambda _id: None)(account.id)
                if cookie:
                    native_headers["Cookie"] = cookie
                native_result = await anyio.to_thread.run_sync(
                    auth.native.post, auth.base_url + CODEX_RESPONSES, native_headers,
                    json.dumps(body, separators=(",", ":"), ensure_ascii=False),
                    auth.resolve_proxy(account.proxy), 300)
                getattr(auth, "capture_cookies", lambda *_: None)(account.id, native_result[1])
                response = _BufferedResponse(native_result[0], native_result[1], native_result[2])
            else:
                http_client = auth.http(account.proxy) if proxy else client
                request = http_client.build_request("POST", auth.base_url + CODEX_RESPONSES,
                                                    headers=headers, json=body,
                                                    timeout=httpx.Timeout(None, connect=8, pool=2, write=20))
                response = await http_client.send(request, stream=True)
        lifetime.push_async_callback(response.aclose)
        retry_after = _retry_after(response.headers.get("retry-after"))
        if not response.is_success:
            err_body = await _body(response, 64 * 1024, prefix=True)
            LOG.warning("ChatGPT HTTP %s (model=%s): %s",
                        response.status_code, native_model,
                        err_body.decode("utf-8", "replace")[:240])
            raise _event_failure(response.status_code, retry_after)
        content_type = response.headers.get("content-type", "").lower()
        # OpenAI /backend-api/codex/responses 经 Cloudflare 返回 200 SSE 时经常省略 content-type 头，
        # 不能只看 content-type 字符串，必须同时按载荷前缀识别 SSE，否则会把流式回复误当空 JSON。
        is_sse = (
            "text/event-stream" in content_type
            or (isinstance(response, _BufferedResponse)
                and response._body.lstrip().startswith((b"event:", b"data:")))
            or not content_type
        )
        if not is_sse:
            raw = await _body(response, 1024 * 1024)
            value = _json(raw.decode("utf-8", "replace")) or {}
            if value.get("error"):
                raise UpstreamFailure("chatgpt_error_body")
            text = _response_text(value)
            if stream:
                meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}
                prefix = [
                    encode_event({**meta, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}),
                    encode_event({**meta, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": {"content": text}, "finish_reason": None}]}),
                    encode_event({**meta, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "stop"}]}),
                ]
                async def _done():
                    yield None
                return PreparedStream(prefix, _done())
            return {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                 "finish_reason": "stop"}]}

        meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}
        translator = _ResponsesStreamTranslator(meta, options, "chatgpt_stream_error")

        async def chunks():
            try:
                async for event, data in _events(response):
                    if data.strip() == "[DONE]":
                        translator.completed = True
                        break
                    value = _json(data)
                    if value is None:
                        continue
                    event = event or str(value.get("type", ""))
                    for emitted_chunk in translator.feed(event, value):
                        yield emitted_chunk
                    if translator.completed:
                        break
                if not translator.completed:
                    raise UpstreamFailure("chatgpt_incomplete_stream")
                for final_chunk in translator.finalize():
                    yield final_chunk
                yield None
            except httpx.HTTPError:
                raise UpstreamFailure("chatgpt_stream_transport") from None

        iterator = chunks()
        lifetime.push_async_callback(iterator.aclose)
        if stream:
            prefix = []
            first = {**meta, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
            prefix.append(encode_event(first))
            async for chunk in iterator:
                if chunk is None:
                    raise UpstreamFailure("chatgpt_no_output")
                prefix.append(encode_event(chunk))
                if any(c.get("finish_reason") or any(key != "role" and value
                       for key, value in c.get("delta", {}).items())
                       for c in chunk.get("choices", [])):
                    return PreparedStream(prefix, iterator)
            raise UpstreamFailure("chatgpt_no_output")
        return await _collect_completion(meta, iterator, lambda: translator.usage)
    except (httpx.HTTPError, RuntimeError, OSError) as exc:
        LOG.warning("ChatGPT transport error (model=%s): %s: %s", native_model, type(exc).__name__, exc)
        raise UpstreamFailure("chatgpt_transport") from None
