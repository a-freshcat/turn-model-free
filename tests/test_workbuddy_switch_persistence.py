"""Offline regressions for plugin provider/model switches, model.list, and provider.status."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import httpx

from account_manager import AccountManager
from config import Settings
from main import app
from plugin_gateway import PluginGateway
from upstream_client import UpstreamClient
from web_api import WebManager


class _FakeBridge:
    def __init__(self, *, accounts=None, models=None, statuses=None):
        self.accounts = accounts or {}
        self.models = models or {}
        self.statuses = statuses or {}
        self.calls: list[tuple[str, dict]] = []

    async def call(self, method: str, payload: dict | None = None, *, attempts: int = 5):
        data = dict(payload or {})
        self.calls.append((method, data))
        if method == "account.list":
            return {"accounts": list(self.accounts.get(data.get("provider"), []))}
        if method == "model.list":
            return {"models": list(self.models.get(data.get("provider"), []))}
        if method == "provider.status":
            providers = data.get("providers") or []
            return {"statuses": {p: self.statuses[p] for p in providers if p in self.statuses}}
        if method in {
            "provider.setEnabled", "model.setDisabled", "model.setDisabledMany",
            "model.setAllDisabled", "account.update",
        }:
            return {"ok": True}
        raise AssertionError(f"unexpected bridge call: {method}")

    async def aclose(self):
        pass


class _FakePlugin:
    def __init__(self, models: list[str]):
        self._models = list(models)
        self._catalog_at = time.monotonic()

    async def probe(self):
        return list(self._models)

    @staticmethod
    def provider_of(model: str) -> str:
        return PluginGateway.provider_of(model)


class WorkBuddySwitchRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "accounts.json"
        self.path.write_text('{"accounts":[]}', encoding="utf-8")
        self.pool = AccountManager(Settings(accounts=[]))
        self.upstream = UpstreamClient(lambda a: httpx.MockTransport(lambda r: httpx.Response(200)))
        self.web = WebManager(self.pool, self.path, self.upstream)
        app.state.pool, app.state.upstream, app.state.web = self.pool, self.upstream, self.web
        app.state.api_key = b"switch-test-key"
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway")
        await self.client.post("/ui/session", json={"key": "switch-test-key"},
                               headers={"Origin": "http://gateway"})

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.web.bridge.aclose()
        await self.upstream.aclose()
        self.temp.cleanup()

    async def rpc(self, method: str, payload: dict):
        return await self.client.post(
            "/ui/rpc",
            json={"method": method, "payload": payload},
            headers={"Origin": "http://gateway"},
        )

    async def test_plugin_switches_forward_to_bridge_and_invalidate_catalog_cache(self):
        bridge = _FakeBridge(accounts={"workbuddy": [{"id": "wb-1", "nickname": "u@example.com", "enabled": True}]})
        self.web.bridge = bridge
        self.web.plugin = _FakePlugin(["workbuddy/deepseek-v4.1-flash"])

        r1 = await self.rpc("provider.setEnabled", {"provider": "workbuddy", "enabled": True})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(self.web.plugin._catalog_at, float("-inf"))

        self.web.plugin._catalog_at = time.monotonic()
        r2 = await self.rpc("model.setDisabled", {
            "provider": "workbuddy", "modelId": "workbuddy/qwen4-max", "disabled": False,
        })
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(self.web.plugin._catalog_at, float("-inf"))

        self.web.plugin._catalog_at = time.monotonic()
        r3 = await self.rpc("model.setDisabledMany", {
            "provider": "workbuddy",
            "modelIds": ["workbuddy/qwen4-max", "workbuddy/hy3"],
            "disabled": True,
        })
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(self.web.plugin._catalog_at, float("-inf"))

        self.web.plugin._catalog_at = time.monotonic()
        r4 = await self.rpc("model.setAllDisabled", {"provider": "workbuddy", "disabled": False})
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(self.web.plugin._catalog_at, float("-inf"))

        forwarded = [(m, p) for m, p in bridge.calls if m != "account.list"]
        self.assertEqual(forwarded, [
            ("provider.setEnabled", {"provider": "workbuddy", "enabled": True}),
            ("model.setDisabled", {"provider": "workbuddy", "modelId": "qwen4-max", "disabled": False}),
            ("model.setDisabledMany", {"provider": "workbuddy", "modelIds": ["qwen4-max", "hy3"], "disabled": True}),
            ("model.setAllDisabled", {"provider": "workbuddy", "disabled": False}),
        ])

    async def test_model_list_retains_disabled_plugin_models_when_some_are_enabled(self):
        bridge = _FakeBridge(models={
            "workbuddy": [
                {"id": "deepseek-v4.1-flash", "name": "DeepSeek Flash", "disabled": False},
                {"id": "glm-5.4", "name": "GLM 5.4", "disabled": True},
            ],
        })
        self.web.bridge = bridge
        self.web.plugin = _FakePlugin(["workbuddy/deepseek-v4.1-flash"])

        resp = await self.rpc("model.list", {"provider": "workbuddy"})
        self.assertEqual(resp.status_code, 200)
        models = {m["id"]: m for m in resp.json()["value"]["models"]}
        self.assertIn("workbuddy/deepseek-v4.1-flash", models)
        self.assertIn("workbuddy/glm-5.4", models)
        self.assertFalse(models["workbuddy/deepseek-v4.1-flash"]["disabled"])
        self.assertTrue(models["workbuddy/glm-5.4"]["disabled"])

    async def test_provider_status_preserves_cooldown_account_counts_while_merging_model_state(self):
        future_ms = int(time.time() * 1000) + 3_600_000
        bridge = _FakeBridge(
            accounts={
                "workbuddy": [
                    {"id": "wb-1", "nickname": "a", "enabled": True, "modelRateLimits": {"deepseek-v4.1-flash": future_ms}},
                    {"id": "wb-2", "nickname": "b", "enabled": True, "modelRateLimits": {"deepseek-v4.1-flash": future_ms}},
                    {"id": "wb-3", "nickname": "c", "enabled": True},
                ],
            },
            statuses={
                "workbuddy": {
                    "accounts": {"total": 3, "enabled": 3},
                    "models": {"total": 23, "disabled": 21},
                    "closed": False,
                },
            },
        )
        self.web.bridge = bridge
        self.web.plugin = _FakePlugin(["workbuddy/deepseek-v4.1-flash"])

        resp = await self.rpc("provider.status", {})
        self.assertEqual(resp.status_code, 200)
        wb = resp.json()["value"]["statuses"]["workbuddy"]
        # 2 of 3 accounts are cooling down, so only 1 is active/enabled for dispatch.
        self.assertEqual(wb["accounts"], {"total": 3, "enabled": 1})
        self.assertEqual(wb["models"], {"total": 23, "disabled": 21})
        self.assertFalse(wb["closed"])

    async def test_local_imported_account_switches_do_not_call_plugin_bridge(self):
        self.path.write_text(json.dumps({"accounts": [{
            "id": "local-buddy", "channel": "buddy", "nickname": "Local",
            "endpoint": "http://127.0.0.1:9999/v1/chat/completions",
            "models": {"chat": "upstream-chat"}, "token": "local-test-only",
        }]}), encoding="utf-8")
        self.pool = AccountManager(Settings.model_validate(json.loads(self.path.read_text(encoding="utf-8"))))
        self.web = WebManager(self.pool, self.path, self.upstream)
        bridge = _FakeBridge()
        self.web.bridge = bridge
        app.state.pool, app.state.web = self.pool, self.web
        await self.client.post("/ui/session", json={"key": "switch-test-key"},
                               headers={"Origin": "http://gateway"})

        r1 = await self.rpc("model.setDisabled", {"provider": "buddy", "modelId": "chat", "disabled": True})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(self.pool.models, [])

        r2 = await self.rpc("model.setAllDisabled", {"provider": "buddy", "disabled": False})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(self.pool.models, ["chat"])
        self.assertEqual(bridge.calls, [])


if __name__ == "__main__":
    unittest.main()
