"""Offline protocol checks for the ChatGPT Codex channel."""

import asyncio
import json
import os
import shutil
import sys
import types
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
import tempfile

import httpx

from chatgpt_auth import ChatGPTAuth
from chatgpt_driver import _request_body, _send_chatgpt_websocket
from config import Account
from web_api import CHANNELS, LOCAL_CHANNELS, channel_capabilities


class ChatGPTChannelTests(unittest.TestCase):
    def test_chatgpt_account_is_visible_in_console_and_has_brand_icon(self):
        console = Path(__file__).parents[1].joinpath("web", "console.mjs").read_text(encoding="utf-8")
        self.assertIn("chatgpt:     { label: 'ChatGPT', icon: 'chatgpt.png'", console)
        self.assertIn("const accountProviders = Object.keys(statuses).filter", console)
        self.assertIn("id !== 'antigravity'", console)
        icon = Path(__file__).parents[1].joinpath("web", "brand", "chatgpt.png")
        self.assertTrue(icon.is_file())
        self.assertEqual(icon.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_channel_is_local_oauth(self):
        self.assertIn("chatgpt", CHANNELS)
        self.assertIn("chatgpt", LOCAL_CHANNELS)
        self.assertEqual(channel_capabilities("chatgpt")["plugin"], False)
        self.assertEqual(channel_capabilities("chatgpt")["login"], "oauth")

    def test_account_requires_credential_reference(self):
        account = Account.model_validate({
            "id": "cg-account-1", "channel": "chatgpt", "driver": "chatgpt",
            "credential_id": "cg-" + "a" * 24,
            "models": {"chatgpt/gpt-5.4": "gpt-5.4"},
        })
        self.assertEqual(account.driver, "chatgpt")
        with self.assertRaises(ValueError):
            Account.model_validate({
                "id": "bad", "channel": "chatgpt", "driver": "chatgpt",
                "credential_id": "cg-" + "b" * 24,
                "endpoint": "https://example.invalid/v1/chat/completions",
                "models": {"chatgpt/gpt-5.4": "gpt-5.4"},
            })

    def test_request_body_keeps_codex_requirements(self):
        body = _request_body([
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello"},
        ], {"reasoning_effort": "high"}, "gpt-5.4")
        self.assertEqual(body["instructions"], "Be concise.")
        self.assertEqual(body["input"][0], {"role": "user", "content": "Hello"})
        self.assertTrue(body["stream"])
        self.assertFalse(body["store"])
        self.assertEqual(body["reasoning"]["effort"], "high")

    def test_native_rustls_transport_is_available(self):
        from chatgpt_native import load_native
        native = load_native()
        if native is None:
            self.skipTest("codex_tls.pyd has not been built")
        self.assertEqual(native.transport, "rustls-reqwest")
        self.assertEqual(native.rustls_version, "0.23.36")

    def test_websocket_response_create_is_translated_to_sse(self):
        async def run():
            class FakeWebSocket:
                def __init__(self):
                    self.sent = []
                    self.frames = [
                        json.dumps({"type": "response.output_text.delta", "delta": "hello"}),
                        json.dumps({"type": "response.completed", "response": {}}),
                    ]

                async def send(self, value):
                    self.sent.append(value)

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if self.frames:
                        return self.frames.pop(0)
                    raise StopAsyncIteration

                async def close(self):
                    return None

            websocket = FakeWebSocket()
            module = types.ModuleType("websockets")

            async def connect(*args, **kwargs):
                return websocket

            module.connect = connect
            old = sys.modules.get("websockets")
            sys.modules["websockets"] = module
            try:
                class Auth:
                    base_url = "https://chatgpt.com/backend-api"

                    def resolve_proxy(self, _proxy):
                        return None

                    def cookie_header(self, _account):
                        return None

                class Client:
                    cookies = {}

                class AccountInfo:
                    proxy = None
                    id = "chatgpt-test"

                from contextlib import AsyncExitStack
                async with AsyncExitStack() as lifetime:
                    result = await _send_chatgpt_websocket(
                        Auth(), Client(), AccountInfo(),
                        {"model": "gpt-5.4", "instructions": "x", "input": [],
                         "stream": True, "store": False},
                        {}, True, "gpt-5.4", {}, lifetime)
                    frames = []
                    async for frame in result.frames():
                        frames.append(frame)
                self.assertIn(b"hello", b"".join(frames))
                self.assertEqual(json.loads(websocket.sent[0])["type"], "response.create")
            finally:
                if old is None:
                    sys.modules.pop("websockets", None)
                else:
                    sys.modules["websockets"] = old

        asyncio.run(run())

    def test_pkce_url_uses_codex_client_and_state(self):
        async def run():
            directory = tempfile.mkdtemp(prefix="chatgpt-auth-test-")
            old = os.environ.get("CHATGPT_OAUTH_CALLBACK_PORT")
            os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = "8199"
            try:
                auth = ChatGPTAuth(Path(directory))
                value = await auth.begin("http://127.0.0.1:8199", lambda *_: None)
                parsed = httpx.URL(value["loginUrl"])
                query = dict(parsed.params)
                self.assertEqual(query["client_id"], auth.client_id)
                self.assertEqual(query["code_challenge_method"], "S256")
                self.assertIn(query["state"], auth.states)
                await auth.aclose()
            finally:
                if old is None:
                    os.environ.pop("CHATGPT_OAUTH_CALLBACK_PORT", None)
                else:
                    os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = old
                shutil.rmtree(directory, ignore_errors=True)
        asyncio.run(run())

    def test_resolve_proxy_prefers_account_then_env_then_system_proxy(self):
        import chatgpt_auth
        from unittest.mock import patch

        chatgpt_auth._AUTO_PROXY_CACHE = (0.0, None)
        with patch.dict(os.environ, {}, clear=True):
            with patch("chatgpt_auth.urllib.request.getproxies", return_value={"https": "127.0.0.1:7890"}):
                self.assertEqual(ChatGPTAuth.resolve_proxy(None), "http://127.0.0.1:7890")
                self.assertEqual(ChatGPTAuth.resolve_proxy("127.0.0.1:9999"), "http://127.0.0.1:9999")
                self.assertEqual(ChatGPTAuth.resolve_proxy("socks5h://127.0.0.1:1080"), "socks5://127.0.0.1:1080")
        chatgpt_auth._AUTO_PROXY_CACHE = (0.0, None)
        with patch.dict(os.environ, {"GATEWAY_UPSTREAM_PROXY": "http://127.0.0.1:8888"}, clear=True):
            self.assertEqual(ChatGPTAuth.resolve_proxy(None), "http://127.0.0.1:8888")

    def test_oauth_exchange_uses_resolved_proxy_and_id_token_fallback_and_idempotent_callback(self):
        import base64
        from unittest.mock import patch

        def make_jwt(payload: dict) -> str:
            head = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
            body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
            return f"{head}.{body}.sig"

        async def run():
            directory = tempfile.mkdtemp(prefix="chatgpt-complete-test-")
            old_port = os.environ.get("CHATGPT_OAUTH_CALLBACK_PORT")
            os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = "8199"
            try:
                auth = ChatGPTAuth(Path(directory))
                seen_proxies = []
                saved_accounts = []

                access_tok = make_jwt({"sub": "user-1", "exp": 4102444800})
                id_tok = make_jwt({
                    "https://api.openai.com/auth": {"chatgpt_account_id": "acct-from-id-token-001"},
                    "https://api.openai.com/profile": {"email": "codex@example.com"},
                })

                class FakeNative:
                    transport = "rustls-reqwest"

                    def post(self, url, headers, body, proxy, timeout):
                        seen_proxies.append(proxy)
                        payload = json.dumps({
                            "access_token": access_tok,
                            "refresh_token": "rt-test-001",
                            "id_token": id_tok,
                            # OpenAI/Codex OAuth 真实返回 10 天有效期（864000 秒）
                            "expires_in": 864000,
                        }).encode()
                        return (200, {}, payload)

                    def get(self, url, headers, proxy, timeout):
                        seen_proxies.append(proxy)
                        return (200, {}, json.dumps({"models": [{"id": "gpt-5.4"}]}).encode())

                auth.native = FakeNative()

                async def save_account(cid, cred):
                    saved_accounts.append((cid, cred))

                with patch.object(ChatGPTAuth, "resolve_proxy", staticmethod(lambda _p=None: "http://127.0.0.1:7890")):
                    started = await auth.begin("http://127.0.0.1:8199", save_account)
                    state = dict(httpx.URL(started["loginUrl"]).params)["state"]
                    await auth.complete({"state": state, "code": "code-123"})
                    # 同一 state 重复回调应幂等成功
                    await auth.complete({"state": state, "code": "code-123"})

                self.assertEqual(len(saved_accounts), 1)
                self.assertEqual(saved_accounts[0][1]["account_id"], "acct-from-id-token-001")
                self.assertEqual(saved_accounts[0][1]["email"], "codex@example.com")
                self.assertTrue(all(p == "http://127.0.0.1:7890" for p in seen_proxies), seen_proxies)
                polled = await auth.poll(started["accountId"])
                self.assertEqual(polled["done"], True)
                self.assertEqual(polled["success"], True)
                # 清理写入凭据存储的测试记录
                auth.store.delete(saved_accounts[0][0])
                await auth.aclose()
            finally:
                if old_port is None:
                    os.environ.pop("CHATGPT_OAUTH_CALLBACK_PORT", None)
                else:
                    os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = old_port
                shutil.rmtree(directory, ignore_errors=True)

        asyncio.run(run())

    def test_oauth_exchange_surfaces_403_reason_and_handles_native_runtime_error(self):
        from unittest.mock import patch
        from chatgpt_auth import ChatGPTFailure

        async def run():
            directory = tempfile.mkdtemp(prefix="chatgpt-err-test-")
            old_port = os.environ.get("CHATGPT_OAUTH_CALLBACK_PORT")
            os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = "8199"
            try:
                auth = ChatGPTAuth(Path(directory))

                class Fake403Native:
                    transport = "rustls-reqwest"

                    def post(self, url, headers, body, proxy, timeout):
                        body_bytes = json.dumps({
                            "error": {
                                "code": "unsupported_country_region_territory",
                                "message": "Country, region, or territory not supported",
                            }
                        }).encode()
                        return (403, {}, body_bytes)

                auth.native = Fake403Native()
                with patch.object(ChatGPTAuth, "resolve_proxy", staticmethod(lambda _p=None: None)):
                    started = await auth.begin("http://127.0.0.1:8199", lambda *_: None)
                    state = dict(httpx.URL(started["loginUrl"]).params)["state"]
                    with self.assertRaises(ChatGPTFailure) as caught:
                        await auth.complete({"state": state, "code": "code-403"})
                self.assertIn("403", str(caught.exception))
                self.assertIn("unsupported_country_region_territory", str(caught.exception))
                polled = await auth.poll(started["accountId"])
                self.assertTrue(polled["done"])
                self.assertFalse(polled["success"])
                self.assertIn("unsupported_country_region_territory", polled["error"])

                # Rust codex_tls 抛出 RuntimeError 时也必须被安全转为 ChatGPTFailure 并写入 poll 错误
                class FakeCrashNative:
                    transport = "rustls-reqwest"

                    def post(self, url, headers, body, proxy, timeout):
                        raise RuntimeError("proxy connect failed")

                auth.native = FakeCrashNative()
                with patch.object(ChatGPTAuth, "resolve_proxy", staticmethod(lambda _p=None: "http://127.0.0.1:7890")):
                    started2 = await auth.begin("http://127.0.0.1:8199", lambda *_: None)
                    state2 = dict(httpx.URL(started2["loginUrl"]).params)["state"]
                    with self.assertRaises(ChatGPTFailure):
                        await auth.complete({"state": state2, "code": "code-err"})
                polled2 = await auth.poll(started2["accountId"])
                self.assertTrue(polled2["done"])
                self.assertFalse(polled2["success"])
                self.assertIn("连接失败", polled2["error"])
                await auth.aclose()
            finally:
                if old_port is None:
                    os.environ.pop("CHATGPT_OAUTH_CALLBACK_PORT", None)
                else:
                    os.environ["CHATGPT_OAUTH_CALLBACK_PORT"] = old_port
                shutil.rmtree(directory, ignore_errors=True)

        asyncio.run(run())

    def test_discover_parses_codex_slug_and_filters_hidden_and_usage_parses_nested_windows(self):
        from account_manager import AccountManager
        from config import Settings
        from upstream_client import UpstreamClient
        from web_api import WebManager

        async def run():
            directory = tempfile.mkdtemp(prefix="chatgpt-models-usage-")
            try:
                acc_path = Path(directory) / "accounts.json"
                cid = "cg-" + "9" * 24
                acc_path.write_text(json.dumps({
                    "accounts": [{
                        "id": cid, "channel": "chatgpt", "driver": "chatgpt",
                        "credential_id": cid, "nickname": "u@example.com",
                        "models": {"chatgpt/gpt-5.4": "gpt-5.4"},
                    }]
                }), encoding="utf-8")
                pool = AccountManager(Settings.model_validate_json(acc_path.read_text(encoding="utf-8")))
                up = UpstreamClient(lambda a: httpx.MockTransport(lambda r: httpx.Response(200)))
                web = WebManager(pool, acc_path, up)

                seen_urls = []

                class FakeNative:
                    transport = "rustls-reqwest"

                    def get(self, url, headers, proxy, timeout):
                        seen_urls.append(url)
                        if "/codex/models" in url:
                            return (200, {}, json.dumps({
                                "models": [
                                    {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "visibility": "list"},
                                    {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "visibility": "list"},
                                    {"slug": "codex-auto-review", "display_name": "Codex Auto Review", "visibility": "hide"},
                                ]
                            }).encode())
                        return (200, {}, json.dumps({
                            "plan_type": "self_serve_business_prolite",
                            "rate_limit": {
                                "allowed": True,
                                "limit_reached": False,
                                "primary_window": {
                                    "used_percent": 16,
                                    "limit_window_seconds": 604800,
                                    "reset_after_seconds": 570000,
                                    "reset_at": 1798352473,
                                },
                                "secondary_window": {
                                    "used_percent": 25,
                                    "limit_window_seconds": 18000,
                                    "reset_after_seconds": 9000,
                                    "reset_at": 1797800000,
                                },
                            },
                        }).encode())

                web.chatgpt.native = FakeNative()
                cred = {"access_token": "tok", "account_id": "acct-1", "expires_at": 4102444800}
                await web.chatgpt.discover(cred)
                self.assertEqual(list(cred["catalog"].keys()), ["gpt-6.3-astra", "gpt-6.2-sol"])
                self.assertTrue(any("client_version=1.0.0" in u for u in seen_urls))

                web.chatgpt.store.save(cid, cred)
                bal = await web.rpc("credits.balances", {"provider": "chatgpt"}, "http://127.0.0.1:8199")
                pkgs = bal["accounts"][0]["balance"]["packages"]
                self.assertEqual(len(pkgs), 2)
                self.assertEqual(pkgs[0]["label"], "周额度")
                self.assertEqual(pkgs[0]["remaining"], 84.0)
                self.assertEqual(pkgs[0]["resetAt"], 1798352473)
                self.assertEqual(pkgs[1]["label"], "5小时额度")
                self.assertEqual(pkgs[1]["remaining"], 75.0)
                web.chatgpt.store.delete(cid)
                await web.chatgpt.aclose()
                await web.bridge.aclose()
                await up.aclose()
            finally:
                shutil.rmtree(directory, ignore_errors=True)

        asyncio.run(run())

    def test_http_sse_without_content_type_header_and_ws_fallback_and_transient_policy(self):
        from chatgpt_driver import send_chatgpt
        from failure_policy import is_transient_failure

        self.assertTrue(is_transient_failure("chatgpt_transport"))
        self.assertTrue(is_transient_failure("chatgpt_ws_transport"))
        self.assertTrue(is_transient_failure("chatgpt_http_502"))
        self.assertFalse(is_transient_failure("chatgpt_http_401"))

        async def run():
            sse_bytes = (
                b'event: response.created\ndata: {"type":"response.created"}\n\n'
                b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hello 6.3"}\n\n'
                b'event: response.completed\ndata: {"type":"response.completed","response":{}}\n\n'
            )

            class FakeNative:
                transport = "rustls-reqwest"

                def post(self, url, headers, body, proxy, timeout):
                    # 模拟真实 Cloudflare 响应：HTTP 200 且缺失 content-type 头
                    return (200, {"server": "cloudflare"}, sse_bytes)

            class FakeStore:
                def save(self, *a): pass

            class FakeAuth:
                base_url = "https://chatgpt.com/backend-api"
                user_agent = "Codex Desktop/1.0"
                chromium_version = "136"
                platform = "Windows"
                native = FakeNative()
                store = FakeStore()

                def resolve_proxy(self, _p): return "http://127.0.0.1:7890"
                def cookie_header(self, _id): return None
                def capture_cookies(self, *a): pass
                async def credential(self, cid, force=False, proxy=None):
                    return {"access_token": "tok", "account_id": "acct-1", "installation_id": "inst-1"}

            acct = Account.model_validate({
                "id": "cg-test-1", "channel": "chatgpt", "driver": "chatgpt",
                "credential_id": "cg-" + "a" * 24,
                "models": {"chatgpt/gpt-6.3-astra": "gpt-6.3-astra"},
            })

            # 1. 模拟 websockets 握手抛 OSError，必须优雅回退到 HTTP SSE 且 stream=True 返回 PreparedStream
            failing_ws = types.ModuleType("websockets")
            async def boom_connect(*a, **kw):
                raise OSError("ws handshake reset")
            failing_ws.connect = boom_connect
            old_ws = sys.modules.get("websockets")
            sys.modules["websockets"] = failing_ws
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    async with AsyncExitStack() as stack:
                        stream_res = await send_chatgpt(
                            FakeAuth(), client, acct,
                            [{"role": "user", "content": "hi"}], True,
                            model="chatgpt/gpt-6.3-astra", options={}, lifetime=stack,
                        )
                        chunks = b"".join([f async for f in stream_res.frames()])
                        self.assertIn(b"hello 6.3", chunks)

                    async with AsyncExitStack() as stack:
                        nonstream_res = await send_chatgpt(
                            FakeAuth(), client, acct,
                            [{"role": "user", "content": "hi"}], False,
                            model="chatgpt/gpt-6.3-astra", options={}, lifetime=stack,
                        )
                        self.assertEqual(nonstream_res["choices"][0]["message"]["content"], "hello 6.3")
            finally:
                if old_ws is None:
                    sys.modules.pop("websockets", None)
                else:
                    sys.modules["websockets"] = old_ws

        asyncio.run(run())

    def test_tool_call_item_id_maps_deltas_to_same_slot_over_ws_and_http_and_nonstream(self):
        from account_manager import InvalidRequest
        from chatgpt_driver import _ResponsesStreamTranslator, send_chatgpt

        # 真实 Codex 事件：output_index=0 是 reasoning，output_index=1/2 是两个并行工具调用；
        # response.output_item.added 带 item.id="fc_..." 与 item.call_id="call_..."，
        # 后续 response.function_call_arguments.delta 只带 item_id="fc_..." 与 output_index（不含 call_id）。
        codex_events = [
            {"type": "response.created"},
            {"type": "response.reasoning_summary_part.added", "output_index": 0, "summary_index": 0},
            {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "Checking URL"},
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_item_aaa",
                    "call_id": "call_real_aaa",
                    "name": "web_fetch",
                    "arguments": "",
                    "status": "in_progress",
                },
            },
            {"type": "response.function_call_arguments.delta", "item_id": "fc_item_aaa", "output_index": 1, "delta": "{\"url\":\""},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_item_aaa", "output_index": 1, "delta": "https://daico.cc/\"}"},
            {"type": "response.function_call_arguments.done", "item_id": "fc_item_aaa", "output_index": 1, "arguments": "{\"url\":\"https://daico.cc/\"}"},
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "function_call",
                    "id": "fc_item_aaa",
                    "call_id": "call_real_aaa",
                    "name": "web_fetch",
                    "arguments": "{\"url\":\"https://daico.cc/\"}",
                },
            },
            # 第二个并行工具调用：模拟仅在 done 给参数（无 delta）的场景
            {
                "type": "response.output_item.added",
                "output_index": 2,
                "item": {
                    "type": "function_call",
                    "id": "fc_item_bbb",
                    "call_id": "call_real_bbb",
                    "name": "get_time",
                    "arguments": "",
                },
            },
            {"type": "response.function_call_arguments.done", "item_id": "fc_item_bbb", "output_index": 2, "arguments": "{}"},
            {
                "type": "response.completed",
                "response": {
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 25,
                        "total_tokens": 125,
                        "input_tokens_details": {"cached_tokens": 40},
                        "output_tokens_details": {"reasoning_tokens": 5},
                    }
                },
            },
        ]

        def reassemble_sse(raw_bytes: bytes):
            tools = {}
            reasoning = []
            finish = None
            usage = None
            for line in raw_bytes.decode("utf-8").splitlines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    continue
                chunk = json.loads(payload)
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices", []):
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                    delta = ch.get("delta") or {}
                    if delta.get("reasoning_content"):
                        reasoning.append(delta["reasoning_content"])
                    for tc in delta.get("tool_calls", []) or []:
                        idx = tc["index"]
                        slot = tools.setdefault(idx, {"id": "", "type": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if tc.get("type"):
                            slot["type"] = tc["type"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = fn["name"]
                        slot["arguments"] += fn.get("arguments", "")
            return tools, "".join(reasoning), finish, usage

        async def run():
            class FakeWS:
                def __init__(self, events):
                    self.frames = [json.dumps(e) for e in events]
                async def send(self, _v): return None
                def __aiter__(self): return self
                async def __anext__(self):
                    if self.frames:
                        return self.frames.pop(0)
                    raise StopAsyncIteration
                async def close(self): return None

            class FakeStore:
                def save(self, *a): pass

            sse_payload = "".join(
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in codex_events
            ).encode("utf-8")

            class FakeNative:
                transport = "rustls-reqwest"
                def post(self, *a): return (200, {}, sse_payload)

            class FakeAuth:
                base_url = "https://chatgpt.com/backend-api"
                user_agent = "Codex Desktop/1.0"
                chromium_version = "136"
                platform = "Windows"
                native = FakeNative()
                store = FakeStore()
                def resolve_proxy(self, _p): return None
                def cookie_header(self, _id): return None
                def capture_cookies(self, *a): pass
                async def credential(self, cid, force=False, proxy=None):
                    return {"access_token": "tok", "account_id": "acct-1", "installation_id": "inst-1"}

            acct = Account.model_validate({
                "id": "cg-tool-1", "channel": "chatgpt", "driver": "chatgpt",
                "credential_id": "cg-" + "b" * 24,
                "models": {"chatgpt/gpt-6.3-astra": "gpt-6.3-astra"},
            })

            ws_mod = types.ModuleType("websockets")
            async def fake_connect(*a, **kw):
                return FakeWS(codex_events)
            ws_mod.connect = fake_connect
            old_ws = sys.modules.get("websockets")
            sys.modules["websockets"] = ws_mod
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    # 1. WebSocket stream=True
                    async with AsyncExitStack() as stack:
                        res = await send_chatgpt(
                            FakeAuth(), client, acct,
                            [{"role": "user", "content": "fetch"}], True,
                            model="chatgpt/gpt-6.3-astra",
                            options={"stream_options": {"include_usage": True}},
                            lifetime=stack,
                        )
                        raw = b"".join([f async for f in res.frames()])
                    tools, reasoning, finish, usage = reassemble_sse(raw)
                    self.assertEqual(sorted(tools.keys()), [0, 1])
                    self.assertEqual(tools[0], {
                        "id": "call_real_aaa", "type": "function",
                        "name": "web_fetch", "arguments": "{\"url\":\"https://daico.cc/\"}",
                    })
                    self.assertEqual(tools[1], {
                        "id": "call_real_bbb", "type": "function",
                        "name": "get_time", "arguments": "{}",
                    })
                    self.assertEqual(reasoning, "Checking URL")
                    self.assertEqual(finish, "tool_calls")
                    self.assertEqual(usage["prompt_tokens"], 100)
                    self.assertEqual(usage["completion_tokens"], 25)
                    self.assertEqual(usage["prompt_tokens_details"]["cached_tokens"], 40)

                    # 2. WebSocket stream=False 同样必须保留 tool_calls 与 usage
                    async with AsyncExitStack() as stack:
                        ws_nonstream = await _send_chatgpt_websocket(
                            FakeAuth(), client, acct,
                            {"model": "gpt-6.3-astra", "instructions": "x", "input": [], "stream": True, "store": False},
                            {}, False, "chatgpt/gpt-6.3-astra", {}, stack,
                        )
                    self.assertEqual(ws_nonstream["choices"][0]["finish_reason"], "tool_calls")
                    ws_calls = ws_nonstream["choices"][0]["message"]["tool_calls"]
                    self.assertEqual(len(ws_calls), 2)
                    self.assertEqual(ws_calls[0]["id"], "call_real_aaa")
                    self.assertEqual(ws_calls[0]["function"]["name"], "web_fetch")
                    self.assertEqual(ws_calls[0]["function"]["arguments"], "{\"url\":\"https://daico.cc/\"}")
                    self.assertEqual(ws_calls[1]["id"], "call_real_bbb")
                    self.assertEqual(ws_calls[1]["function"]["arguments"], "{}")
                    self.assertEqual(ws_nonstream["usage"]["total_tokens"], 125)

                    # 3. HTTP SSE 回退（WS 失败）stream=True 同样必须精确合并到同一 tool_call index
                    async def fail_connect(*a, **kw):
                        raise OSError("force http fallback")
                    ws_mod.connect = fail_connect
                    async with AsyncExitStack() as stack:
                        http_res = await send_chatgpt(
                            FakeAuth(), client, acct,
                            [{"role": "user", "content": "fetch"}], True,
                            model="chatgpt/gpt-6.3-astra",
                            options={"stream_options": {"include_usage": True}},
                            lifetime=stack,
                        )
                        raw_http = b"".join([f async for f in http_res.frames()])
                    tools_h, reasoning_h, finish_h, usage_h = reassemble_sse(raw_http)
                    self.assertEqual(tools_h, tools)
                    self.assertEqual(reasoning_h, "Checking URL")
                    self.assertEqual(finish_h, "tool_calls")
                    self.assertEqual(usage_h["prompt_tokens"], 100)
            finally:
                if old_ws is None:
                    sys.modules.pop("websockets", None)
                else:
                    sys.modules["websockets"] = old_ws

        asyncio.run(run())

        # 4. 请求体兼容：assistant list 转 output_text，嵌套 tool_choice 扁平化，空 parameters/arguments 兜底
        body = _request_body([
            {"role": "user", "content": "check"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "calling"}],
                "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "ping", "arguments": ""}}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": {"ok": True}},
        ], {
            "tools": [{"type": "function", "function": {"name": "ping", "description": "ping"}}],
            "tool_choice": {"type": "function", "function": {"name": "ping"}},
            "parallel_tool_calls": True,
        }, "gpt-6.3-astra")
        self.assertEqual(body["input"][1], {"role": "assistant", "content": [{"type": "output_text", "text": "calling"}]})
        self.assertEqual(body["input"][2]["arguments"], "{}")
        self.assertEqual(body["input"][3], {"type": "function_call_output", "call_id": "call_1", "output": "{\"ok\":true}"})
        self.assertEqual(body["tools"][0]["parameters"], {"type": "object", "properties": {}})
        self.assertEqual(body["tool_choice"], {"type": "function", "name": "ping"})
        self.assertTrue(body["parallel_tool_calls"])

        # 5. 流式 invalid_request_error 必须转为 InvalidRequest，避免误伤账号冷却
        tr = _ResponsesStreamTranslator({"id": "x", "created": 1, "model": "m"}, {}, "chatgpt_ws_error")
        with self.assertRaises(InvalidRequest):
            tr.feed("error", {"type": "error", "status": 400, "error": {"type": "invalid_request_error", "code": "bad"}})


if __name__ == "__main__":
    unittest.main()
