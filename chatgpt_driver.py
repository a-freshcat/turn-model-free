"""ChatGPT Codex Responses wire adapter.

The public gateway remains OpenAI Chat Completions compatible.  This module
translates the request to ``/backend-api/codex/responses`` and translates the
Codex SSE event stream back to Chat Completions SSE.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any
from uuid import uuid4

import httpx
import anyio

from account_manager import InvalidRequest, UpstreamFailure
from chatgpt_auth import ChatGPTFailure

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


def _request_body(messages: list[dict], options: dict, model: str) -> dict:
    instructions = "\n\n".join(_text(m.get("content")) for m in messages
                               if m.get("role") in {"system", "developer"}).strip()
    input_items = []
    for message in messages:
        role = message.get("role")
        if role in {"system", "developer"}:
            continue
        if role == "tool":
            input_items.append({"type": "function_call_output",
                                "call_id": message.get("tool_call_id", "unknown"),
                                "output": _text(message.get("content"))})
            continue
        if role == "assistant":
            text = _content(message.get("content"))
            if text:
                input_items.append({"role": "assistant", "content": text})
            for call in message.get("tool_calls", []) or []:
                if isinstance(call, dict):
                    fn = call.get("function") or {}
                    input_items.append({"type": "function_call",
                                        "call_id": call.get("id", "call_unknown"),
                                        "name": fn.get("name", "function"),
                                        "arguments": fn.get("arguments", "{}")})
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
                converted.append({"type": "function", "name": fn.get("name", "function"),
                                  "description": fn.get("description", ""),
                                  "parameters": fn.get("parameters", {})})
            elif isinstance(tool.get("name"), str):
                converted.append(tool)
        if converted:
            body["tools"] = converted
    if isinstance(options.get("tool_choice"), (str, dict)):
        body["tool_choice"] = options["tool_choice"]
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
                       "ping_interval": 25, "close_timeout": 10}
    if auth.resolve_proxy(account.proxy):
        connect_options["proxy"] = auth.resolve_proxy(account.proxy)
    try:
        websocket = await websockets.connect(ws_url, **connect_options)
    except TypeError:
        connect_options.pop("additional_headers", None)
        connect_options["extra_headers"] = ws_headers
        connect_options.pop("proxy", None)
        websocket = await websockets.connect(ws_url, **connect_options)
    await websocket.send(json.dumps(request, separators=(",", ":"), ensure_ascii=False))
    lifetime.push_async_callback(websocket.close)
    meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}

    async def chunks():
        completed = False
        usage = None
        tool_calls: dict[str, int] = {}
        next_tool = 0
        had_tools = False
        try:
            async for raw in websocket:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                value = _json(raw)
                if value is None:
                    continue
                event = str(value.get("type", ""))
                if event in {"error", "response.failed"} or value.get("error"):
                    raise UpstreamFailure("chatgpt_ws_error")
                if event.endswith("output_text.delta"):
                    text = _delta(value)
                    if text:
                        yield {**meta, "object": "chat.completion.chunk", "choices": [
                            {"index": 0, "delta": {"content": text}, "finish_reason": None}]}
                elif event == "response.output_item.added":
                    item = value.get("item") if isinstance(value.get("item"), dict) else value
                    if item.get("type") == "function_call":
                        call_id = str(item.get("call_id") or item.get("id") or "call_unknown")
                        tool_calls[call_id] = next_tool
                        next_tool += 1
                        had_tools = True
                        yield {**meta, "object": "chat.completion.chunk", "choices": [{
                            "index": 0, "delta": {"tool_calls": [{
                                "index": tool_calls[call_id], "id": call_id, "type": "function",
                                "function": {"name": str(item.get("name") or "function"), "arguments": ""},
                            }]}, "finish_reason": None}]}
                elif event == "response.function_call_arguments.delta":
                    call_id = str(value.get("call_id") or value.get("item_id") or "call_unknown")
                    if call_id not in tool_calls:
                        tool_calls[call_id] = next_tool
                        next_tool += 1
                    delta = value.get("delta") if isinstance(value.get("delta"), str) else ""
                    if delta:
                        had_tools = True
                        yield {**meta, "object": "chat.completion.chunk", "choices": [{
                            "index": 0, "delta": {"tool_calls": [{
                                "index": tool_calls[call_id], "function": {"arguments": delta},
                            }]}, "finish_reason": None}]}
                elif event == "response.completed":
                    completed = True
                    response_value = value.get("response") if isinstance(value.get("response"), dict) else value
                    usage = response_value.get("usage") if isinstance(response_value, dict) else None
                    break
            if not completed:
                raise UpstreamFailure("chatgpt_ws_incomplete")
            yield {**meta, "object": "chat.completion.chunk", "choices": [{
                "index": 0, "delta": {}, "finish_reason": "tool_calls" if had_tools else "stop"}]}
            if (options.get("stream_options") or {}).get("include_usage") and isinstance(usage, dict):
                yield {**meta, "object": "chat.completion.chunk", "choices": [], "usage": usage}
            yield None
        except Exception as exc:
            if isinstance(exc, UpstreamFailure):
                raise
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
    text_parts = []
    async for chunk in iterator:
        if chunk is None:
            break
        for choice in chunk.get("choices", []):
            text_parts.append(choice.get("delta", {}).get("content", ""))
    return {**meta, "object": "chat.completion", "choices": [{
        "index": 0, "message": {"role": "assistant", "content": "".join(text_parts) or None},
        "finish_reason": "stop"}]}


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
            request = client.build_request("POST", auth.base_url + CODEX_RESPONSES,
                                           headers=headers, json=body,
                                           timeout=httpx.Timeout(None, connect=8, pool=2, write=20))
            response = await client.send(request, stream=True)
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
                request = client.build_request("POST", auth.base_url + CODEX_RESPONSES,
                                               headers=headers, json=body,
                                               timeout=httpx.Timeout(None, connect=8, pool=2, write=20))
                response = await client.send(request, stream=True)
        lifetime.push_async_callback(response.aclose)
        retry_after = _retry_after(response.headers.get("retry-after"))
        if not response.is_success:
            await _body(response, 64 * 1024, prefix=True)
            raise _event_failure(response.status_code, retry_after)
        if "text/event-stream" not in response.headers.get("content-type", "").lower():
            raw = await _body(response, 1024 * 1024)
            value = _json(raw.decode("utf-8", "replace")) or {}
            if value.get("error"):
                raise UpstreamFailure("chatgpt_error_body")
            text = _response_text(value)
            return {"id": "chatcmpl-" + uuid4().hex, "object": "chat.completion",
                    "created": int(time.time()), "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                 "finish_reason": "stop"}]}

        meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}
        async def chunks():
            emitted = False
            completed = False
            usage = None
            tool_calls: dict[str, int] = {}
            next_tool = 0
            had_tools = False
            try:
                async for event, data in _events(response):
                    if data.strip() == "[DONE]":
                        completed = True
                        break
                    value = _json(data)
                    if value is None:
                        continue
                    event = event or str(value.get("type", ""))
                    if event in {"error", "response.failed"} or value.get("error"):
                        raise UpstreamFailure("chatgpt_stream_error")
                    if event.endswith("output_text.delta"):
                        text = _delta(value)
                        if text:
                            emitted = True
                            yield {**meta, "object": "chat.completion.chunk", "choices": [
                                {"index": 0, "delta": {"content": text}, "finish_reason": None}]}
                    elif event == "response.output_item.added":
                        item = value.get("item") if isinstance(value.get("item"), dict) else value
                        if item.get("type") == "function_call":
                            call_id = str(item.get("call_id") or item.get("id") or "call_unknown")
                            tool_calls[call_id] = next_tool
                            next_tool += 1
                            had_tools = True
                            yield {**meta, "object": "chat.completion.chunk", "choices": [{
                                "index": 0, "delta": {"tool_calls": [{
                                    "index": tool_calls[call_id], "id": call_id, "type": "function",
                                    "function": {"name": str(item.get("name") or "function"), "arguments": ""},
                                }]}, "finish_reason": None}]}
                    elif event == "response.function_call_arguments.delta":
                        call_id = str(value.get("call_id") or value.get("item_id") or "call_unknown")
                        if call_id not in tool_calls:
                            tool_calls[call_id] = next_tool
                            next_tool += 1
                        delta = value.get("delta") if isinstance(value.get("delta"), str) else ""
                        if delta:
                            had_tools = True
                            yield {**meta, "object": "chat.completion.chunk", "choices": [{
                                "index": 0, "delta": {"tool_calls": [{
                                    "index": tool_calls[call_id], "function": {"arguments": delta},
                                }]}, "finish_reason": None}]}
                    elif event == "response.completed":
                        completed = True
                        response_value = value.get("response") if isinstance(value.get("response"), dict) else value
                        usage = response_value.get("usage") if isinstance(response_value, dict) else None
                if not completed:
                    raise UpstreamFailure("chatgpt_incomplete_stream")
                yield {**meta, "object": "chat.completion.chunk", "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "tool_calls" if had_tools else "stop"}]}
                if (options.get("stream_options") or {}).get("include_usage") and isinstance(usage, dict):
                    yield {**meta, "object": "chat.completion.chunk", "choices": [], "usage": usage}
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
        text_parts = []
        tool_parts: dict[int, dict] = {}
        async for chunk in iterator:
            if chunk is None:
                break
            for choice in chunk.get("choices", []):
                delta = choice.get("delta", {})
                text_parts.append(delta.get("content", ""))
                for call in delta.get("tool_calls", []) or []:
                    index = call.get("index", 0)
                    current = tool_parts.setdefault(index, {"id": call.get("id"), "type": "function",
                                                             "function": {"name": "", "arguments": ""}})
                    if call.get("id"):
                        current["id"] = call["id"]
                    fn = call.get("function") or {}
                    if fn.get("name"):
                        current["function"]["name"] = fn["name"]
                    current["function"]["arguments"] += fn.get("arguments", "")
        message = {"role": "assistant", "content": "".join(text_parts) or None}
        if tool_parts:
            message["tool_calls"] = list(tool_parts.values())
        return {**meta, "object": "chat.completion", "choices": [{
            "index": 0, "message": message,
            "finish_reason": "tool_calls" if tool_parts else "stop"}]}
    except (httpx.HTTPError, RuntimeError):
        raise UpstreamFailure("chatgpt_transport") from None
