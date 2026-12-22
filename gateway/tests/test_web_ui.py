"""Exercise the original UI bridge against the real pool, including persistence."""

import json
import os
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from account_manager import AccountManager
from config import Settings
from demo_upstream import transport_for
from main import app
from protection import DispatchProtection
from upstream_client import UpstreamClient
from web_api import WebManager
from test_gateway import completion


class WebUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "accounts.json"
        self.raw = {"accounts": [{
            "id": "primary", "channel": "buddy", "nickname": "Local account",
            "endpoint": "http://127.0.0.1:9999/v1/chat/completions",
            "models": {"chat": "upstream-chat"}, "token": "upstream-test-only",
        }]}
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")
        self.pool = AccountManager(Settings.model_validate(self.raw))
        self.upstream = UpstreamClient(lambda account: httpx.MockTransport(
            lambda request: httpx.Response(200, json=completion())))
        self.web = WebManager(self.pool, self.path, self.upstream)
        app.state.pool, app.state.upstream, app.state.web = self.pool, self.upstream, self.web
        app.state.api_key = b"ui-test-key"
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.upstream.aclose()
        self.temp.cleanup()

    async def login(self):
        response = await self.client.post("/ui/session", json={"key": "ui-test-key"},
                                          headers={"Origin": "http://gateway"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=strict", response.headers["set-cookie"])

    async def rpc(self, method, payload):
        return await self.client.post("/ui/rpc", json={"method": method, "payload": payload},
                                       headers={"Origin": "http://gateway"})

    async def test_manual_update_check_enables_install_for_new_stable_release(self):
        route = "/ui/update-check"
        self.assertEqual((await self.client.post(route)).status_code, 401)
        await self.login()
        origin = {"Origin": "http://gateway"}
        self.assertFalse((await self.client.post(route, headers={"Origin": "http://other"})).is_success)

        def release(request):
            self.assertEqual(str(request.url), "https://api.github.com/repos/a-freshcat/turn-model-free/releases/latest")
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(200, json={"tag_name": "v1.10.0", "assets": [
                {"name": "turn-model-free-desktop-v1.10.0.zip", "size": 1024, "digest": "sha256:" + "a" * 64},
            ]})

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(release))
        with patch("web_api.installed_version", return_value=(1, 9, 0)), \
                patch("web_api.desktop_update.session", object()), \
                patch("web_api.httpx.AsyncClient", return_value=upstream):
            response = await self.client.post(route, headers=origin)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["update_available"])
        self.assertTrue(response.json()["can_install"])

    async def test_desktop_update_verifies_archive_before_closing_the_window(self):
        import hashlib
        import io
        import zipfile
        from unittest.mock import Mock

        await self.login()
        fixture = io.BytesIO()
        with zipfile.ZipFile(fixture, "w") as archive:
            prefix = "turn-model-free-desktop-v1.10.0/"
            archive.writestr(prefix + "package.json", '{"name":"turn-model-free","version":"1.10.0"}')
            for name in ("launch_desktop.py", "main.py", "web/console.html"):
                archive.writestr(prefix + "gateway/" + name, "fixture")
        body = fixture.getvalue()
        asset = {"name": prefix[:-1] + ".zip", "size": len(body), "digest": "sha256:" + "0" * 64}

        def release(request):
            self.assertNotIn("authorization", request.headers)
            if request.url.host == "api.github.com":
                return httpx.Response(200, json={"tag_name": "v1.10.0", "assets": [asset]})
            if request.url.host == "github.com":
                return httpx.Response(302, headers={"Location": "https://release-assets.githubusercontent.com/fixture"})
            self.assertEqual(request.url.host, "release-assets.githubusercontent.com")
            return httpx.Response(200, content=body)

        session = Mock(updating=False)
        self.web.protection = DispatchProtection(Path(self.temp.name) / "protection.json")
        with patch("web_api.installed_version", return_value=(1, 9, 0)), \
                patch("web_api.__file__", str(Path(self.temp.name) / "web_api.py")), \
                patch("web_api.desktop_update.session", session):
            for digest, status in (("0" * 64, 502), (hashlib.sha256(body).hexdigest(), 200)):
                asset["digest"] = "sha256:" + digest
                upstream = httpx.AsyncClient(transport=httpx.MockTransport(release))
                with patch("web_api.httpx.AsyncClient", return_value=upstream):
                    response = await self.client.post("/ui/update-apply", json={"version": "1.10.0"},
                                                      headers={"Origin": "http://gateway"})
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(session.handoff.call_count, int(status == 200))
                self.assertEqual(session.window.destroy.call_count, int(status == 200))

    async def test_root_is_own_console_and_assets_are_local(self):
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("turn-model-free", response.text)
        self.assertIn("/assets/console.mjs", response.text)
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        asset = await self.client.get("/assets/brand/antigravity.png")
        self.assertEqual(asset.status_code, 200)
        self.assertTrue(asset.headers["content-type"].startswith("image/"))
        module = await self.client.get("/assets/console.mjs")
        self.assertTrue(module.headers["content-type"].startswith("text/javascript"))
        self.assertEqual((await self.client.get("/assets/../accounts.json")).status_code, 404)

    async def test_antigravity_add_starts_google_authorization(self):
        await self.login()
        # 渠道标签以控制台自己的注册表为准：Antigravity 是独立渠道，不是 Gemini。
        module = (await self.client.get("/assets/console.mjs")).text
        self.assertIn("antigravity:", module)
        self.assertIn("Antigravity", module)
        response = await self.rpc("account.create", {"provider": "antigravity"})
        self.assertEqual(response.status_code, 200, response.json())
        link = urlsplit(response.json()["value"]["loginUrl"])
        self.assertEqual(link.hostname, "accounts.google.com")
        query = parse_qs(link.query)
        self.assertEqual(query["response_type"], ["code"])
        self.assertTrue(query["state"][0])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        status = (await self.rpc("provider.status", {})).json()["value"]["statuses"]
        self.assertEqual(status["antigravity"]["accounts"]["total"], 0)

    async def test_cookie_auth_csrf_and_secret_redaction(self):
        self.assertEqual((await self.client.get("/ui/state")).status_code, 401)
        self.assertEqual((await self.client.post("/ui/session", json={"key": "ui-test-key"},
                                                headers={"Origin": "https://other.test"})).status_code, 403)
        await self.login()
        # 跨源 POST 现在明确回 403（不是 401）：401 会让用户看到「请先连接本机
        # 网关」，而他刚连上；真正该说的是「这个请求不是本机页面发的」。
        for origin in ("https://other.test", None):
            response = await self.client.post("/ui/rpc",
                json={"method": "account.delete", "payload": {"accountId": "primary"}},
                headers={} if origin is None else {"Origin": origin})
            self.assertEqual(response.status_code, 403 if origin else 401)
        response = await self.rpc("account.list", {"provider": "buddy"})
        accounts = response.json()["value"]["accounts"]
        # 插件里的账号会排在本机账号前面（见 test_plugin_accounts.py），
        # 所以这里按 id 查找，不假设顺序。
        self.assertIn("primary", [row["id"] for row in accounts])
        self.assertNotIn("upstream-test-only", response.text)
        self.assertNotIn("endpoint", response.text)
        self.assertNotIn("token", response.text.lower())
        self.assertEqual((await self.client.get("/v1/models")).status_code, 401)

    async def test_bootstrap_is_single_use(self):
        with patch.dict(os.environ, {"GATEWAY_UI_BOOTSTRAP": "nonce-test-only"}):
            self.web = WebManager(self.pool, self.path, self.upstream)
            app.state.web = self.web
        headers = {"Origin": "http://gateway"}
        response = await self.client.post("/ui/session", json={"bootstrap": "nonce-test-only"}, headers=headers)
        self.assertEqual(response.status_code, 200)
        response = await self.client.post("/ui/session", json={"bootstrap": "nonce-test-only"}, headers=headers)
        self.assertEqual(response.status_code, 401)

    async def test_ui_session_slides_after_background_idle_and_evicts_oldest_at_cap(self):
        import web_api

        self.assertGreaterEqual(web_api.TTL, 30 * 24 * 3600)
        clock = [1000.0]
        with patch("web_api.time.monotonic", side_effect=lambda: clock[0]):
            await self.login()
            self.assertEqual(len(self.web.sessions), 1)
            session_id, initial_expiry = next(iter(self.web.sessions.items()))
            self.assertEqual(initial_expiry, 1000.0 + web_api.TTL)

            # 挂后台 12 小时（远超原 8 小时硬过期）回到前台，会话必须依然有效并顺带滑动续期。
            clock[0] += 12 * 3600
            response = await self.client.get("/ui/state")
            self.assertEqual(response.status_code, 200)
            self.assertGreater(self.web.sessions[session_id], initial_expiry)
            set_cookie = response.headers.get("set-cookie", "")
            self.assertIn(f"{web_api.COOKIE}={session_id}", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=strict", set_cookie)

            # 刚续期后的下一次轮询不重复下发 Set-Cookie。
            clock[0] += 15.0
            response = await self.client.get("/ui/state")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("set-cookie", response.headers)

            # 达到会话上限时淘汰最早过期的一条，不返回 429 锁死重连。
            for i in range(web_api.MAX_SESSIONS):
                clock[0] += 1.0
                self.web.sessions[f"extra-{i}"] = clock[0] + i + 10
            login_res = await self.client.post(
                "/ui/session", json={"key": "ui-test-key"}, headers={"Origin": "http://gateway"},
            )
            self.assertEqual(login_res.status_code, 200)
            self.assertLessEqual(len(self.web.sessions), web_api.MAX_SESSIONS)
            self.assertNotIn("extra-0", self.web.sessions)

    async def test_account_toggle_and_model_switch_change_live_pool_and_disk(self):
        await self.login()
        response = await self.rpc("account.update", {"accountId": "primary", "patch": {"enabled": False}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pool.states[0].status, "disabled")
        self.assertEqual(json.loads(self.path.read_text())["accounts"][0]["status"], "disabled")
        await self.rpc("account.update", {"accountId": "primary", "patch": {"enabled": True}})
        response = await self.rpc("model.setDisabled", {"provider": "buddy", "modelId": "chat", "disabled": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pool.models, [])
        response = await self.rpc("model.setAllDisabled", {"provider": "buddy", "disabled": False})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pool.models, ["chat"])
        self.assertEqual(self.pool.states[0].status, "active")
        self.assertEqual(json.loads(self.path.read_text())["accounts"][0]["token"], "upstream-test-only")

    async def test_import_poll_delete_and_duplicate_submission(self):
        await self.login()
        # 12 家的 account.create 现在走厂商登录（见 test_bridge_login.py）；
        # 导入仍然可达，但走显式入口。
        response = await self.rpc("account.importWindow", {"provider": "qoder"})
        pending = response.json()["value"]
        self.assertTrue(pending["loginUrl"].startswith("http://gateway/connect?request="))
        account = {"id": "secondary", "endpoint": "https://provider.example/v1/chat/completions",
                   "models": {"chat2": "other-model"}, "token": "second-test-only"}
        response = await self.client.post("/ui/import",
            json={"request_id": pending["accountId"], "account": account},
            headers={"Origin": "http://gateway"})
        self.assertEqual(response.status_code, 200)
        response = await self.rpc("login.poll", {"accountId": pending["accountId"]})
        self.assertTrue(response.json()["value"]["success"])
        self.assertEqual(self.pool.states[1].account.channel, "qoder")
        response = await self.client.post("/ui/import",
            json={"request_id": pending["accountId"], "account": {**account, "id": "third"}},
            headers={"Origin": "http://gateway"})
        self.assertEqual(response.status_code, 409)
        response = await self.rpc("account.delete", {"accountId": "secondary"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.pool.states), 1)
        response = await self.rpc("account.delete", {"accountId": "primary"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pool.states, [])
        self.assertEqual(Settings.model_validate_json(self.path.read_text()).accounts, [])

    async def test_delete_in_flight_is_rejected_without_mutating_file(self):
        await self.login()
        before = self.path.read_bytes()
        async with AsyncExitStack() as lifetime:
            await self.pool.acquire("chat", set(), lifetime)
            response = await self.rpc("account.delete", {"accountId": "primary"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.pool.states[0].in_flight, 0)

    async def test_failed_disk_commit_does_not_change_live_state(self):
        await self.login()
        with patch.object(self.web, "_write", side_effect=OSError):
            response = await self.rpc("account.update", {"accountId": "primary", "patch": {"enabled": False}})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.pool.states[0].status, "active")

    async def test_account_test_and_ui_chat_use_upstream(self):
        await self.login()
        response = await self.rpc("account.test", {"accountId": "primary"})
        self.assertTrue(response.json()["value"]["ok"])
        response = await self.client.post("/ui/chat",
            json={"model": "chat", "messages": [{"role": "user", "content": "hello"}]},
            headers={"Origin": "http://gateway"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["object"], "chat.completion")
        self.assertEqual(self.pool.states[0].in_flight, 0)

    async def test_invalid_import_does_not_expose_submitted_secret(self):
        await self.login()
        pending = (await self.rpc("account.importWindow", {"provider": "buddy"})).json()["value"]["accountId"]
        response = await self.client.post("/ui/import", json={
            "request_id": pending, "account": {"id": "bad", "endpoint": "not-a-url",
                                              "models": {"chat": "x"}, "token": "secret-must-not-echo"}},
            headers={"Origin": "http://gateway"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("secret-must-not-echo", response.text)
        self.assertEqual(len(self.pool.states), 1)


class ReleaseVersionParseTests(unittest.TestCase):
    """版本号解析必须容忍预发布/构建后缀。

    回归：本机开发版 `VERSION` 常写成 `1.5.8-dev1`，而 `release_version` 早先用
    `fullmatch` 只认纯三段，`-dev` 后缀解析成 None，面板就把已装好的网关显示成
    「未知」。现在只取前三段数字，忽略 `-dev` `-rc` `+build` 等后缀。
    """

    def test_plain_and_prefixed_versions(self):
        from web_api import release_version

        for value, expected in [
            ("1.5.8", (1, 5, 8)),
            ("v1.5.8", (1, 5, 8)),
            (" 1.5.8\n", (1, 5, 8)),
            ("1.5.8-dev1", (1, 5, 8)),
            ("1.5.8-rc.2", (1, 5, 8)),
            ("1.5.8-beta", (1, 5, 8)),
            ("1.5.8+build.7", (1, 5, 8)),
            ("v2.0.0-alpha.1+meta", (2, 0, 0)),
        ]:
            self.assertEqual(release_version(value), expected, value)

    def test_invalid_versions_are_none(self):
        from web_api import release_version

        for value in ["", "1.5", "1.5.8.9", "dev", "v1.x.8", None, 1.58, "1.5.8-"]:
            self.assertIsNone(release_version(value), value)


if __name__ == "__main__":
    unittest.main()
