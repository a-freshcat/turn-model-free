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


if __name__ == "__main__":
    unittest.main()
