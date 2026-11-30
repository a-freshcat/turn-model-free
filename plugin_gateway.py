"""DSH 插件自带的 OpenAI 兼容网关（channel-pack 的 openai-gateway）。

为什么要用它而不是自己实现 12 家的推理协议
------------------------------------------
`dsh-our-free-model` 的 channel-pack 除了登录，还内置了一个 OpenAI 兼容网关：
它已经实现了 13 家渠道的请求构造、模型目录、限流与重试。网关若自己再实现一遍，
等于把同一份协议维护两遍，并且从此要跟着厂商改两次。

所以这里只做**发现 + 代理**：
  - 密钥来自 `<dsh_home>/openai-gateway/api-key`（插件自己生成，43 字符 base64url）；
  - 地址默认 `127.0.0.1:8326`，可用 `DSH_OPENAI_GATEWAY_PORT` 覆盖；
  - 探不到就明确说「插件网关没在运行」，不假装成功。

这样 12 家渠道的账号、凭据、模型与对话全部由插件负责，网关只提供 Antigravity
的原生实现和统一入口。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
import anyio

from upstream_client import UNAPPROVED

DEFAULT_PORT = 8326
DEFAULT_HOST = "127.0.0.1"
# 插件生成的密钥是 43 字符 base64url。显式 ASCII 字符集，避免把 Unicode
# 的 `isalnum()` 结果当成合法密钥。
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


class PluginGatewayError(RuntimeError):
    """插件网关不可用。"""


@dataclass(frozen=True)
class PluginRejection:
    code: str
    message: str
    status: int | None
    protection_reason: str
    detail: str = ""

    def payload(self) -> dict:
        message = self.message + (f"（上游：{self.detail}）" if self.detail else "")
        kind = {"upstream_transient": "server_error", "upstream_quota_exhausted": "insufficient_quota"}
        error = {"code": self.code, "message": message, "type": kind.get(self.code, "permission_error")}
        if self.status is not None:
            error["status"] = self.status
        if self.detail:
            error["upstream_detail"] = self.detail
        return {"error": error}

    async def observe(self, guard) -> None:
        logging.getLogger("gateway.plugin").warning(
            "Plugin rejection: code=%s upstream_status=%s detail=%s",
            self.code, 403 if self.code == "upstream_transient" else self.status, self.detail or "-")
        await guard.observe_failure(self.protection_reason)


def plugin_rejection(provider: str, raw: bytes, http_status: int = 200) -> PluginRejection | None:
    """Recognize vendor failures without quoting provider text or inspecting model output."""
    if provider not in ("buddy", "codearts"):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        value = None
    error = value.get("error") if isinstance(value, dict) else None
    if not isinstance(error, dict):
        error = value if isinstance(value, dict) and "choices" not in value else {}
    message = error.get("message", error.get("msg"))
    message = message if isinstance(message, str) else ""
    reported_status = error.get("status")
    status = http_status if 400 <= http_status <= 599 else None
    if status is None and type(reported_status) is int and 400 <= reported_status <= 599:
        status = reported_status
    if provider == "buddy" and (error.get("code") in (11128, "11128") or UNAPPROVED.search(message)):
        return PluginRejection("upstream_channel_rejected", "Buddy 上游拒绝此调用渠道。", status, "channel_11128")
    if provider == "codearts" and (status == 403 or (status is None and
            re.fullmatch(r"codearts: model request failed with HTTP 403(?: \(.*\))?\s*", message))):
        detail = _upstream_detail(message)
        if _looks_transient(message):
            return PluginRejection("upstream_transient", "CodeArts 上游暂时拥塞，请稍后重试。",
                                   503, "http_5xx_transient", detail)
        if _QUOTA_HINT.search(message):
            return PluginRejection("upstream_quota_exhausted", "CodeArts 上游报告额度不足。",
                                   403, "codearts_http_403", detail)
        return PluginRejection("upstream_forbidden", "CodeArts 上游拒绝访问。",
                               403, "codearts_http_403", detail)
    return None


_CODEARTS_ERROR_CODE = re.compile(r"(?:^|[;(]\s*)(?:error_code|errorCode|code)=(TM\.00000001|APIGW\.0301|ModelArts\.4401)(?=\s*[;)]|$)")
_PERMISSION_HINT = re.compile(r"APIGW\.0301|\b(?:forbidden|unauthori[sz]ed|permission|IAM)\b|not authorized|access denied|token expired|无权|未授权|权限不足|鉴权失败|认证失败", re.I)
_QUOTA_HINT = re.compile(r"ModelArts\.4401|\bquota\b|额度不足|额度已用完|配额耗尽", re.I)
_TRANSIENT_HINT = re.compile(r"reason=busy\b|网络繁忙|服务暂时不可用|暂时拥塞|temporarily unavailable|server (?:is )?busy|service unavailable|try again later|overloaded", re.I)


def _upstream_detail(message: str) -> str:
    """Expose only recognized vendor error codes. Free-form values stay upstream."""
    match = _CODEARTS_ERROR_CODE.search(message[:4096])
    return match[1] if match else ""


def _looks_transient(message: str) -> bool:
    evidence = message[:4096]
    return (not _PERMISSION_HINT.search(evidence) and not _QUOTA_HINT.search(evidence)
            and bool(_TRANSIENT_HINT.search(evidence)))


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
        self._models: list[str] | None = None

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
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=4),
                                         trust_env=False) as client:
                response = await client.get(self.base_url + "/v1/models", headers=headers)
        except httpx.HTTPError as exc:
            # 8326 没起时先请桥拉起备用网关，再试一次 —— 否则程序冷启动后
            # 第一次读模型清单必然失败，用户得先手动触发一次对话。
            if await self._ensure_bridge_gateway():
                try:
                    async with httpx.AsyncClient(
                            timeout=httpx.Timeout(self.timeout, connect=4),
                            trust_env=False) as retry_client:
                        response = await retry_client.get(
                            self.base_url + "/v1/models", headers=self.headers())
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
        headers = {**self.headers(), "Content-Type": "application/json",
                   "Accept": "text/event-stream" if stream else "application/json"}
        client = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout + 240, connect=5),
                                   trust_env=False)
        try:
            request = client.build_request("POST", self.base_url + "/v1/chat/completions",
                                           headers=headers, json=body)
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            # DSH 桌面端的 8326 没起时，由桥接子进程在备用端口拉起同源网关再试一次。
            if await self._ensure_bridge_gateway():
                headers = {**self.headers(), "Content-Type": "application/json",
                           "Accept": "text/event-stream" if stream else "application/json"}
                try:
                    request = client.build_request("POST", self.base_url + "/v1/chat/completions",
                                                   headers=headers, json=body)
                    response = await client.send(request, stream=True)
                except httpx.HTTPError as retry_exc:
                    # 关闭连接必须屏蔽取消：请求已被取消时裸 await aclose() 会在
                    # 第一个 checkpoint 抛出 Cancelled，client 与 socket 就漏了。
                    with anyio.CancelScope(shield=True):
                        await client.aclose()
                    raise PluginGatewayError(
                        f"转发到插件网关失败（{type(retry_exc).__name__}）。"
                        + self._connect_help()) from None
            else:
                with anyio.CancelScope(shield=True):
                    await client.aclose()
                raise PluginGatewayError(
                    f"转发到插件网关失败（{type(exc).__name__}）。"
                    + self._connect_help()) from None
        except BaseException:
            with anyio.CancelScope(shield=True):
                await client.aclose()
            raise
        return _OwnedResponse(response, client)


class _OwnedResponse:
    """带关闭回调的响应包装：读取方结束时一并释放底层 client。"""

    def __init__(self, response: httpx.Response, client: httpx.AsyncClient):
        self._response = response
        self._client = client

    def __getattr__(self, name):
        return getattr(self._response, name)

    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            try:
                await self._response.aclose()
            finally:
                await self._client.aclose()
