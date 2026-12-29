"""随包分发的渠道运行时（channel-pack）内置 OpenAI 兼容网关的本地适配。

为什么复用渠道运行时的推理网关
------------------------------
随包分发的 channel-pack 除登录、账号与积分管理外，还内置了一个 OpenAI 兼容网关：
它已经实现了各渠道的请求构造、模型目录、限流、重试与账号优先路由。
所以 Python 网关这里只做**发现 + 代理 + 本机路由策略注入**：
  - 密钥来自 `<dsh_home>/openai-gateway/api-key`（插件自己生成，43 字符 base64url）；
  - 地址默认 `127.0.0.1:8326`，可用 `DSH_OPENAI_GATEWAY_PORT` 覆盖；
  - 探不到就明确说「渠道网关没在运行」，不假装成功。

渠道账号、凭据、模型与对话由随包分发的渠道运行时负责，网关统一提供 Antigravity
与 Gemini API Key 的原生实现以及对外统一入口。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import httpx
import anyio

DEFAULT_PORT = 8326
DEFAULT_HOST = "127.0.0.1"
# 插件生成的密钥是 43 字符 base64url。显式 ASCII 字符集，避免把 Unicode
# 的 `isalnum()` 结果当成合法密钥。
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


class PluginGatewayError(RuntimeError):
    """插件网关不可用。"""


def dsh_home() -> Path:
    """与 pack.js 的 resolveChannelPackHome 保持一致的解析顺序。"""
    for name in ("DSH_CHANNEL_PACK_STATE_DIR", "DSH_HOME"):
        value = os.environ.get(name)
        if value and value.strip():
            return Path(value.strip())
    return Path.home() / ".dsh"


class PluginGateway:
    """插件 OpenAI 网关的发现与代理。

    实例是惰性的：第一次真正需要时才读密钥并探测端口，避免只用 Antigravity 的
    用户被无谓的连接拖慢启动。
    """

    def __init__(self, *, home: Path | None = None, host: str | None = None,
                 port: int | None = None, key: str | None = None,
                 timeout: float = 30.0, bridge=None):
        self.home = home or dsh_home()
        self.host = host or DEFAULT_HOST
        raw_port = os.environ.get("DSH_OPENAI_GATEWAY_PORT")
        self.port = port or (int(raw_port) if raw_port and raw_port.strip().isdigit() else DEFAULT_PORT)
        self._key = key or os.environ.get("DSH_OPENAI_GATEWAY_API_KEY") or None
        self.timeout = timeout
        self._bridge = bridge
        self.routing = {}
        self._bridge_active = False
        self._models: list[str] | None = None
        self._client: httpx.AsyncClient | None = None

    def _is_loopback(self) -> bool:
        return self.host in {"127.0.0.1", "localhost", "::1"}

    def _get_client(self) -> httpx.AsyncClient:
        """复用持久回环连接池，避免 Windows 上每次新建 AsyncClient 加载系统证书库（~280ms）。"""
        if self._client is None or getattr(self._client, "is_closed", False):
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout + 240, connect=5),
                trust_env=False,
                verify=not self._is_loopback(),
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None and not getattr(client, "is_closed", False):
            with anyio.CancelScope(shield=True):
                await client.aclose()

    async def _ensure_bridge_gateway(self) -> bool:
        """DSH 桌面端的 8326 没起时，请桥在**备用端口**（18326）拉起同源网关。

        为什么需要这条路：账号、令牌、积分都由插件持有，但真正的对话要经过插件
        自己的 OpenAI 网关（默认 8326，归 DSH 桌面端所有）。DSH 没开时那个端口
        是空的，于是对话只能回 `ConnectError` —— 而号池看起来完全正常，用户会
        以为号池坏了。桥能装载同一份 pack.js 并在 18326 上提供同样的能力。

        桥不实现这个方法（老版本）时返回 False，调用方退回原文案，不会更糟。
        """
        if self._bridge is None:
            return False
        try:
            info = await self._bridge.call("gateway.ensure", {})
        except Exception:  # noqa: BLE001 - 可选增强，失败就退回原来的报错
            return False
        if not isinstance(info, dict) or not info.get("running"):
            return False
        address = info.get("address")
        if not isinstance(address, dict) or not address.get("port"):
            return False
        self.host = str(address.get("host") or self.host)
        self.port = int(address["port"])
        self._bridge_active = True
        api_key = info.get("apiKey")
        if isinstance(api_key, str) and api_key.strip():
            self._key = api_key.strip()
        return True

    def _connect_help(self) -> str:
        """连不上时给一句能直接照做的话，而不是只丢一个异常类名。"""
        if self.port == DEFAULT_PORT:
            return ("DSH 桌面端的插件网关没有运行（127.0.0.1:8326 无监听）。"
                    "请打开 DSH 桌面端并确认「白嫖模型接入」的网关已启用；"
                    "只用 Antigravity 时可在号池里停用插件渠道。")
        return (f"插件网关 {self.host}:{self.port} 连不上。"
                "备用网关可能启动失败，请重启本程序后再试。")

    # ---- 发现 ----

    @property
    def key_file(self) -> Path:
        return self.home / "openai-gateway" / "api-key"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def read_key(self) -> str:
        if self._key is not None:
            return self._key
        try:
            value = self.key_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise PluginGatewayError(
                "DSH 插件的网关密钥不存在。请先在 DSH 里启用「白嫖模型接入」的"
                "本机 OpenAI 网关，或设置 DSH_OPENAI_GATEWAY_API_KEY。") from None
        # 插件生成的是 43 字符 base64url。用显式 ASCII 字符集判断：Python 的
        # `str.isalnum()` 对中文也返回 True，用它会把「这不是密钥」当成合法值。
        if not value or not _KEY_PATTERN.fullmatch(value):
            raise PluginGatewayError(f"DSH 插件网关密钥格式异常：{self.key_file}")
        self._key = value
        return value

    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.read_key()}

    async def probe(self) -> list[str]:
        """探测可用性并缓存模型清单；不可用时抛 PluginGatewayError。"""
        try:
            headers = self.headers()
        except PluginGatewayError:
            raise
        client = self._get_client()
        probe_timeout = httpx.Timeout(self.timeout, connect=4)
        try:
            response = await client.get(
                self.base_url + "/v1/models", headers=headers, timeout=probe_timeout,
            )
        except httpx.HTTPError as exc:
            # 8326 没起时先请桥拉起备用网关，再试一次 —— 否则程序冷启动后
            # 第一次读模型清单必然失败，用户得先手动触发一次对话。
            if await self._ensure_bridge_gateway():
                try:
                    response = await self._get_client().get(
                        self.base_url + "/v1/models", headers=self.headers(),
                        timeout=probe_timeout,
                    )
                except httpx.HTTPError as retry_exc:
                    raise PluginGatewayError(
                        f"连不上插件网关 {self.base_url}（{type(retry_exc).__name__}）。"
                        + self._connect_help()) from None
            else:
                raise PluginGatewayError(
                    f"连不上插件网关 {self.base_url}（{type(exc).__name__}）。"
                    + self._connect_help()) from None
        if response.status_code == 401:
            raise PluginGatewayError("DSH 插件网关拒绝了密钥，请在 DSH 设置页重新复制")
        if response.status_code != 200:
            raise PluginGatewayError(f"DSH 插件网关返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise PluginGatewayError("DSH 插件网关返回了非 JSON 响应") from None
        rows = payload.get("data") if isinstance(payload, dict) else None
        models = [row["id"] for row in rows or []
                  if isinstance(row, dict) and isinstance(row.get("id"), str)]
        self._models = models
        return models

    def cached_models(self) -> list[str]:
        return list(self._models or [])

    @staticmethod
    def provider_of(model: str) -> str:
        """`codearts/GLM-5.2` → `codearts`；没有前缀时返回空串。"""
        head, sep, _ = model.partition("/")
        return head if sep else ""

    # ---- 代理 ----

    async def chat(self, body: dict, *, stream: bool) -> httpx.Response:
        """把对话请求转发给插件网关。

        返回**未读取的 httpx 响应**：调用方自己决定是流式转发还是整体读取，
        这样流式语义（尤其是 SSE 的逐帧转发）不被这里吞掉。
        """
        policy = self.routing.get(self.provider_of(body.get("model", "")))
        if policy and not self._bridge_active and not await self._ensure_bridge_gateway():
            raise PluginGatewayError("无法启动支持账号优先设置的本机插件网关，请检查号池连接。")
        client = self._get_client()
        for attempt in range(2):
            headers = {**self.headers(), "Content-Type": "application/json",
                       "Accept": "text/event-stream" if stream else "application/json"}
            if policy:
                # Only the managed local gateway consumes this header.
                headers["X-TMF-Routing"] = json.dumps(policy, ensure_ascii=True)
            request = client.build_request("POST", self.base_url + "/v1/chat/completions",
                                           headers=headers, json=body)
            try:
                response = await client.send(request, stream=True)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # 只在尚未建立连接时切换一次，避免重复发送已提交的对话。
                if attempt == 0 and await self._ensure_bridge_gateway():
                    continue
                raise PluginGatewayError(
                    f"转发到插件网关失败（{type(exc).__name__}）。"
                    + self._connect_help()) from None
            except httpx.HTTPError as exc:
                raise PluginGatewayError(
                    f"插件网关 {request.url.host}:{request.url.port} 通信中断"
                    f"（{type(exc).__name__}，请求体 {len(request.content)} 字节）。"
                    "请重试，若长会话反复失败，请压缩上下文或减少图片附件。") from None
            # 注意：单请求被取消（CancelledError）时绝不能调用 self.aclose()！
            # self._client 是所有并发会话共享的持久连接池，httpx/httpcore 会在
            # send() 取消时自行释放该请求对应的单条连接；关闭整个 client 会连带
            # 杀掉其他正在流式传输的并发会话。
        return _OwnedResponse(response)


class _OwnedResponse:
    """响应包装：仅关闭本次流式响应，复用底层持久连接池。"""

    def __init__(self, response: httpx.Response, client: httpx.AsyncClient | None = None):
        self._response = response
        self._client = client

    def __getattr__(self, name):
        return getattr(self._response, name)

    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            try:
                await self._response.aclose()
            finally:
                if self._client is not None:
                    await self._client.aclose()
