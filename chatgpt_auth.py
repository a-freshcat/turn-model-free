"""ChatGPT/Codex OAuth account management.

Tokens are kept in the same encrypted credential directory used by Antigravity.
The public account configuration only stores a ``cg-...`` credential reference.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import math
import os
import re
import secrets
import socket
import time
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import anyio
import httpx

from chatgpt_native import load_native
from credential_store import CredentialStore

LOG = logging.getLogger("chatgpt_auth")

AUTH_URL = "https://auth.openai.com/oauth/authorize"
TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_BASE = "https://chatgpt.com/backend-api"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEFAULT_MODELS = ("gpt-5.4", "gpt-5.3-codex")
_LOCAL_PROXY_PORTS = (
    (7890, "http"),   # mihomo / clash
    (7897, "http"),   # clash-verge
    (10809, "http"),  # v2ray HTTP
    (1080, "socks5"), # SOCKS5 common
    (10808, "socks5"),# v2ray SOCKS5
)
_AUTO_PROXY_CACHE: tuple[float, str | None] = (0.0, None)


def _normalize_proxy_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text):
        text = "http://" + text
    if text.lower().startswith("socks5h://"):
        text = "socks5://" + text[len("socks5h://"):]
    return text


def _detect_system_or_local_proxy() -> str | None:
    """参考 icebear0828/codex-proxy：读取系统代理，未配置时探测常见本机代理端口（30s 缓存）。"""
    global _AUTO_PROXY_CACHE
    now = time.monotonic()
    cached_at, cached_url = _AUTO_PROXY_CACHE
    if now - cached_at < 30.0:
        return cached_url

    detected: str | None = None
    try:
        proxies = urllib.request.getproxies()
        for key in ("https", "http", "all"):
            candidate = _normalize_proxy_url(proxies.get(key))
            if candidate:
                detected = candidate
                break
    except Exception:  # noqa: BLE001
        pass

    if detected is None:
        for port, proto in _LOCAL_PROXY_PORTS:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.15)
            try:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    detected = f"{proto}://127.0.0.1:{port}"
                    break
            except OSError:
                pass
            finally:
                sock.close()

    _AUTO_PROXY_CACHE = (now, detected)
    return detected


def _safe_error_summary(status: int, raw: bytes | str) -> str:
    """从上游错误体提取不含凭据的简短错误码，方便用户与日志直接排障。"""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "").strip()
            msg = str(err.get("message") or "").strip()
            bits = [b for b in (code, msg) if b]
            if bits:
                return f"HTTP {status} ({': '.join(bits)[:140]})"
        elif isinstance(err, str) and err.strip():
            desc = str(parsed.get("error_description") or "").strip()
            return f"HTTP {status} ({err.strip()}{': ' + desc if desc else ''})"[:160]
    return f"HTTP {status}"


class ChatGPTFailure(Exception):
    def __init__(self, message: str, *, reauth: bool = False,
                 reason: str = "chatgpt_auth", retry_after: float = 0):
        super().__init__(message)
        self.reauth = reauth
        self.reason = reason
        self.retry_after = retry_after


def _jwt_payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        data = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
        value = json.loads(data)
    except (IndexError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _claim(token: str, name: str) -> dict:
    value = _jwt_payload(token).get(name)
    return value if isinstance(value, dict) else {}


def account_id_from_token(token: str) -> str | None:
    value = _claim(token, "https://api.openai.com/auth").get("chatgpt_account_id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def profile_from_token(token: str) -> dict:
    return _claim(token, "https://api.openai.com/profile")


class ChatGPTAuth:
    def __init__(self, root: Path):
        self.store = CredentialStore(root)
        self.client_id = os.environ.get("CHATGPT_CLIENT_ID", CLIENT_ID)
        self.auth_url = os.environ.get("CHATGPT_OAUTH_AUTH_URL", AUTH_URL)
        self.token_url = os.environ.get("CHATGPT_OAUTH_TOKEN_URL", TOKEN_URL)
        self.base_url = os.environ.get("CHATGPT_CODEX_BASE_URL", CODEX_BASE).rstrip("/")
        self.user_agent = os.environ.get("CHATGPT_USER_AGENT", "Codex Desktop/1.0")
        self.chromium_version = os.environ.get("CHATGPT_CHROMIUM_VERSION", "136")
        self.platform = os.environ.get("CHATGPT_PLATFORM", "Windows")
        self.clients: dict[str | None, httpx.AsyncClient] = {}
        self.pending: dict[str, dict] = {}
        self.states: dict[str, str] = {}
        self.completed_states: dict[str, float] = {}
        self.refresh_locks: dict[str, anyio.Lock] = {}
        self.lock = anyio.Lock()
        self._relay_server = None
        self._save_account = None
        self.native = load_native()
        self.cookies: dict[str, str] = {}

    def cookie_header(self, account_id: str) -> str | None:
        return self.cookies.get(account_id)

    def capture_cookies(self, account_id: str, headers: dict[str, str] | None):
        if not headers:
            return
        raw = headers.get("set-cookie") or headers.get("Set-Cookie")
        if not raw:
            return
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return
        current = {}
        old = self.cookies.get(account_id, "")
        if old:
            for piece in old.split(";"):
                if "=" in piece:
                    key, value = piece.strip().split("=", 1)
                    current[key] = value
        current.update({key: morsel.value for key, morsel in jar.items()})
        self.cookies[account_id] = "; ".join(f"{key}={value}" for key, value in current.items())

    @property
    def native_transport(self) -> str:
        return str(getattr(self.native, "transport", "httpx")) if self.native else "httpx"

    async def _native_post(self, url: str, headers: dict[str, str], body: str,
                           proxy: str | None = None, timeout: int = 30):
        if self.native is None:
            return None
        return await anyio.to_thread.run_sync(
            self.native.post, url, headers, body, proxy, timeout)

    async def _native_get(self, url: str, headers: dict[str, str],
                          proxy: str | None = None, timeout: int = 30):
        if self.native is None:
            return None
        return await anyio.to_thread.run_sync(
            self.native.get, url, headers, proxy, timeout)

    @staticmethod
    def resolve_proxy(proxy: str | None) -> str | None:
        """代理优先级：账号显式代理 -> GATEWAY_UPSTREAM_PROXY -> 环境变量代理 -> 系统/本机代理。"""
        explicit = _normalize_proxy_url(proxy)
        if explicit:
            return explicit
        for env_name in ("GATEWAY_UPSTREAM_PROXY", "HTTPS_PROXY", "https_proxy",
                         "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            candidate = _normalize_proxy_url(os.environ.get(env_name))
            if candidate:
                return candidate
        return _detect_system_or_local_proxy()

    def http(self, proxy: str | None = None) -> httpx.AsyncClient:
        resolved = self.resolve_proxy(proxy)
        client = self.clients.get(resolved)
        if client is None:
            client = self.clients[resolved] = httpx.AsyncClient(
                timeout=httpx.Timeout(30, connect=8), trust_env=False,
                follow_redirects=False, proxy=resolved,
            )
        return client

    async def aclose(self):
        if self._relay_server is not None:
            self._relay_server.close()
            await self._relay_server.wait_closed()
            self._relay_server = None
        for client in self.clients.values():
            await client.aclose()
        self.clients.clear()

    def _headers(self, token: str, account_id: str | None = None) -> dict[str, str]:
        account_id = account_id or account_id_from_token(token)
        headers = {
            "Authorization": "Bearer " + token,
            "originator": "Codex Desktop",
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        return headers

    async def begin(self, base: str, save_account=None) -> dict:
        """Create a PKCE login URL and start the Codex localhost callback relay."""
        self._save_account = save_account or self._save_account
        configured = os.environ.get("CHATGPT_OAUTH_CALLBACK_PORT", "1455")
        try:
            callback_port = int(configured)
        except ValueError:
            callback_port = 1455
        if not 1 <= callback_port <= 65535:
            callback_port = 1455
        gateway = urlsplit(base)
        gateway_port = gateway.port or (443 if gateway.scheme == "https" else 80)
        if callback_port == gateway_port:
            redirect = f"http://localhost:{callback_port}/oauth-callback"
        else:
            redirect = f"http://localhost:{callback_port}/auth/callback"
            await self._ensure_relay(callback_port)

        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(32)
        request_id = secrets.token_urlsafe(24)
        now = time.monotonic()
        async with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
            self.states = {k: v for k, v in self.states.items() if v in self.pending}
            if len(self.pending) >= 32:
                raise ChatGPTFailure("待授权窗口过多，请稍后再试")
            self.pending[request_id] = {
                "expires": now + 600, "state": state, "verifier": verifier,
                "redirect": redirect, "status": "pending",
            }
            self.states[state] = request_id
        query = {
            "response_type": "code", "client_id": self.client_id,
            "redirect_uri": redirect, "scope": "openid profile email offline_access",
            "code_challenge": challenge, "code_challenge_method": "S256",
            "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true",
            "state": state, "originator": "codex_cli_rs",
        }
        query_string = "&".join(f"{quote(key)}={quote(str(value), safe='')}"
                                for key, value in query.items())
        return {"accountId": request_id, "loginUrl": self.auth_url + "?" + query_string}

    async def _ensure_relay(self, port: int):
        if self._relay_server is not None:
            return

        async def handle(reader, writer):
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                first = raw.splitlines()[0].decode("ascii", "replace").split(" ", 2)
                target = first[1] if len(first) == 3 else "/"
                parsed_target = urlsplit(target)
                if parsed_target.path != "/auth/callback":
                    writer.close()
                    return
                query = parse_qs(parsed_target.query, max_num_fields=12)
                params = {key: values[0] for key, values in query.items()
                          if len(values) == 1 and key in {"state", "code", "error"}}
                try:
                    await self.complete(params)
                    status, title, detail = b"200 OK", "ChatGPT login successful", "Account saved. You can close this window."
                except Exception as exc:  # noqa: BLE001 - 将真实失败原因写进日志与回调页
                    LOG.warning("ChatGPT OAuth callback failed: %s", exc)
                    status = b"400 Bad Request"
                    title = "ChatGPT login failed"
                    detail = str(exc) or "Unknown error"
                body = (
                    f"<html><body><h2>{html.escape(title)}</h2>"
                    f"<p>{html.escape(detail)}</p></body></html>"
                ).encode("utf-8")
                writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: text/html; charset=utf-8\r\n"
                             b"Cache-Control: no-store\r\nContent-Length: " + str(len(body)).encode() +
                             b"\r\nConnection: close\r\n\r\n" + body)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        try:
            self._relay_server = await asyncio.start_server(handle, "localhost", port)
        except OSError as exc:
            raise ChatGPTFailure("无法监听 ChatGPT OAuth 回调端口，请关闭占用 1455 端口的程序后重试") from exc

    async def poll(self, request_id: str) -> dict:
        row = self.pending.get(request_id)
        if row is None or row["expires"] <= time.monotonic():
            return {"done": True, "success": False, "error": "授权窗口已过期，请重新添加账号"}
        return {"done": row["status"] in {"authorized", "error"},
                "success": row["status"] == "authorized", "login": row.get("login", ""),
                "error": row.get("error", "")}

    async def _exchange(self, code: str, verifier: str, redirect: str, proxy: str | None = None) -> dict:
        data = {
            "grant_type": "authorization_code", "client_id": self.client_id,
            "code": code, "redirect_uri": redirect, "code_verifier": verifier,
        }
        resolved_proxy = self.resolve_proxy(proxy)
        headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
        encoded = urlencode(data)

        # 参考 codex-proxy：优先走解析出的系统/配置代理（避免国内直连 403 地区拦截），
        # 若代理本身连接异常，再安全回退直连一次。
        proxy_chain: list[str | None] = [resolved_proxy]
        if resolved_proxy is not None:
            proxy_chain.append(None)

        last_exc: Exception | None = None
        for idx, current_proxy in enumerate(proxy_chain):
            try:
                native = await self._native_post(self.token_url, headers, encoded, current_proxy, 30)
                if native is not None:
                    status, _, raw = native
                    if status >= 400:
                        summary = _safe_error_summary(status, raw)
                        # 403 常见于 Cloudflare 挑战或未走代理导致的地区不支持，若还有候选出口则继续尝试。
                        if status == 403 and idx < len(proxy_chain) - 1:
                            LOG.warning("ChatGPT OAuth token exchange %s via proxy step %d, trying fallback", summary, idx)
                            continue
                        raise ChatGPTFailure(
                            f"ChatGPT OAuth 换取令牌失败（{summary}），请检查代理后重新登录",
                            reason="chatgpt_oauth_exchange",
                        )
                    try:
                        value = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        raise ChatGPTFailure("ChatGPT OAuth 返回了无效令牌") from None
                else:
                    response = await self.http(current_proxy).post(
                        self.token_url, data=data, headers={"Accept": "application/json"},
                    )
                    if response.status_code >= 400:
                        summary = _safe_error_summary(response.status_code, response.content)
                        if response.status_code == 403 and idx < len(proxy_chain) - 1:
                            LOG.warning("ChatGPT OAuth token exchange %s via proxy step %d, trying fallback", summary, idx)
                            continue
                        raise ChatGPTFailure(
                            f"ChatGPT OAuth 换取令牌失败（{summary}），请检查代理后重新登录",
                            reason="chatgpt_oauth_exchange",
                        )
                    try:
                        value = response.json()
                    except ValueError:
                        raise ChatGPTFailure("ChatGPT OAuth 返回了无效令牌") from None
                if not isinstance(value, dict) or not isinstance(value.get("access_token"), str):
                    raise ChatGPTFailure("ChatGPT OAuth 未返回 access_token")
                return value
            except ChatGPTFailure:
                raise
            except (httpx.HTTPError, RuntimeError, OSError) as exc:
                last_exc = exc
                LOG.warning("ChatGPT OAuth token exchange transport error (step=%d, proxy=%s): %s",
                            idx, current_proxy or "direct", exc)
                if idx < len(proxy_chain) - 1:
                    continue
        raise ChatGPTFailure(
            f"ChatGPT OAuth 连接失败（{type(last_exc).__name__ if last_exc else 'network'}），请检查代理设置后重试",
            reason="chatgpt_oauth_exchange",
        ) from None

    @staticmethod
    def _token_data(value: dict, previous=None) -> dict:
        token = value.get("access_token")
        refresh = value.get("refresh_token") or (previous or {}).get("refresh_token")
        id_token = value.get("id_token") or (previous or {}).get("id_token")
        if not isinstance(token, str) or not token:
            raise ChatGPTFailure("ChatGPT OAuth 未返回 access_token")

        # OpenAI/Codex OAuth 的 access_token 有效期常见为 10 天（864000 秒），
        # 不能沿用 Google 1 天（86400 秒）的上限；同时支持从 JWT exp 兜底推导。
        now = time.time()
        expires_at: float | None = None
        raw_expires = value.get("expires_in")
        if isinstance(raw_expires, str) and raw_expires.strip():
            try:
                raw_expires = float(raw_expires.strip())
            except ValueError:
                raw_expires = None
        if type(raw_expires) in (int, float) and math.isfinite(raw_expires) and 0 < raw_expires <= 366 * 86400:
            expires_at = now + float(raw_expires)
        else:
            jwt_exp = _jwt_payload(token).get("exp")
            if type(jwt_exp) in (int, float) and math.isfinite(jwt_exp) and jwt_exp > now:
                expires_at = float(jwt_exp)
            elif raw_expires is None:
                expires_at = now + 3600.0
        if expires_at is None:
            raise ChatGPTFailure(f"ChatGPT 返回的令牌有效期无效（expires_in={value.get('expires_in')!r}）")

        result = {**(previous or {}), "access_token": token, "expires_at": expires_at}
        if isinstance(refresh, str) and refresh:
            result["refresh_token"] = refresh
        if isinstance(id_token, str) and id_token:
            result["id_token"] = id_token
        return result

    async def _discover_account_id(self, access_token: str, proxy: str | None = None) -> tuple[str | None, str | None]:
        """当 access_token/id_token 均省略 chatgpt_account_id 时，参考 codex-proxy 向身份接口查询。"""
        resolved_proxy = self.resolve_proxy(proxy)
        headers = self._headers(access_token, None)
        headers["Accept"] = "application/json"
        for path in ("/accounts/check/v4-2023-04-27?timezone_offset_min=0", "/wham/usage"):
            try:
                native = await self._native_get(self.base_url + path, headers, resolved_proxy, 15)
                if native is not None:
                    status, _, raw = native
                    if not 200 <= status < 300:
                        continue
                    data = json.loads(raw.decode("utf-8", "replace"))
                else:
                    resp = await self.http(resolved_proxy).get(self.base_url + path, headers=headers)
                    if not 200 <= resp.status_code < 300:
                        continue
                    data = resp.json()
            except (httpx.HTTPError, RuntimeError, OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            # /wham/usage 可能直接带 account_id / email
            direct_id = data.get("account_id")
            if isinstance(direct_id, str) and direct_id.strip():
                email = data.get("email") if isinstance(data.get("email"), str) else None
                return direct_id.strip(), email
            # /accounts/check/v4-2023-04-27 结构：{"accounts": {"default": {"account": {"account_id": ...}}}}
            accounts = data.get("accounts")
            if isinstance(accounts, dict):
                ordered = []
                if "default" in accounts:
                    ordered.append(accounts["default"])
                ordered.extend(v for k, v in accounts.items() if k != "default")
                for wrapper in ordered:
                    if not isinstance(wrapper, dict):
                        continue
                    acct = wrapper.get("account") if isinstance(wrapper.get("account"), dict) else {}
                    cid = acct.get("account_id")
                    if isinstance(cid, str) and cid.strip():
                        return cid.strip(), None
        return None, None

    async def complete(self, params: dict, save_account=None):
        state = params.get("state", "")
        now = time.monotonic()
        async with self.lock:
            self.completed_states = {k: ts for k, ts in self.completed_states.items() if now - ts < 300}
            if state and state in self.completed_states:
                # 参考 codex-proxy：同一 state 的重复回调直接按幂等成功处理。
                return ""
            request_id = self.states.pop(state, None)
            row = self.pending.get(request_id)
            if row is None or row["expires"] <= now or row["status"] != "pending":
                raise ChatGPTFailure("ChatGPT 授权状态无效、已使用或已过期，请重新添加账号")
            row["status"] = "processing"
        try:
            if params.get("error"):
                raise ChatGPTFailure("ChatGPT 授权未完成或已取消")
            code = params.get("code")
            if not code:
                raise ChatGPTFailure("ChatGPT 回调中缺少授权码")
            credential = self._token_data(await self._exchange(code, row["verifier"], row["redirect"]))
            id_token = credential.get("id_token") or ""
            account_id = (
                account_id_from_token(credential["access_token"])
                or (account_id_from_token(id_token) if id_token else None)
            )
            profile = profile_from_token(credential["access_token"]) or (
                profile_from_token(id_token) if id_token else {}
            )
            discovered_email = None
            if not account_id:
                account_id, discovered_email = await self._discover_account_id(credential["access_token"])
            if not account_id:
                raise ChatGPTFailure("ChatGPT 令牌缺少 chatgpt_account_id，且无法从上游识别账号 ID")
            email = str(profile.get("email") or discovered_email or account_id)[:320]
            credential.update({
                "account_id": account_id,
                "email": email,
                "status": "authorized",
            })
            credential_id = "cg-" + hashlib.sha256(account_id.encode()).hexdigest()[:24]
            await self.discover(credential)
            await anyio.to_thread.run_sync(self.store.save, credential_id, credential)
            callback = save_account or self._save_account
            if callback is None:
                raise ChatGPTFailure("ChatGPT 账号保存回调不可用")
            await callback(credential_id, credential)
            async with self.lock:
                if state:
                    self.completed_states[state] = time.monotonic()
            row.update(status="authorized", login=credential["email"])
            return ""
        except (ChatGPTFailure, OSError, ValueError, RuntimeError) as exc:
            message = str(exc) if isinstance(exc, ChatGPTFailure) else f"本机 ChatGPT 凭据保存失败（{type(exc).__name__}）"
            LOG.warning("ChatGPT OAuth complete failed: %s", exc)
            row.update(status="error", error=message)
            raise ChatGPTFailure(message) from None
        finally:
            row.pop("verifier", None)
            row.pop("state", None)

    async def credential(self, credential_id: str, *, force=False, proxy=None) -> dict:
        lock = self.refresh_locks.setdefault(credential_id, anyio.Lock())
        async with lock:
            try:
                value = await anyio.to_thread.run_sync(self.store.load, credential_id)
            except (OSError, ValueError, KeyError):
                raise ChatGPTFailure("本机 ChatGPT 凭据不可读取，请重新登录", reauth=True) from None
            if not force and value.get("expires_at", 0) > time.time() + 90:
                return value
            if not isinstance(value.get("refresh_token"), str) or not value["refresh_token"]:
                raise ChatGPTFailure("ChatGPT 令牌已过期，请重新登录", reauth=True,
                                     reason="chatgpt_http_401")
            try:
                refresh_data = {
                    "grant_type": "refresh_token", "client_id": self.client_id,
                    "refresh_token": value["refresh_token"],
                    "scope": "openid profile email offline_access",
                }
                native = await self._native_post(
                    self.token_url,
                    {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
                    urlencode(refresh_data), self.resolve_proxy(proxy), 30)
                if native is not None:
                    status, _, raw = native
                    if status >= 400:
                        raise ChatGPTFailure("ChatGPT 授权已失效，请重新登录", reauth=True,
                                             reason="chatgpt_http_401")
                    updated = self._token_data(json.loads(raw.decode("utf-8", "replace")), previous=value)
                else:
                    response = await self.http(proxy).post(self.token_url, data=refresh_data,
                                                           headers={"Accept": "application/json"})
                    if response.status_code >= 400:
                        raise ChatGPTFailure("ChatGPT 授权已失效，请重新登录", reauth=True,
                                             reason="chatgpt_http_401")
                    updated = self._token_data(response.json(), previous=value)
            except ChatGPTFailure as exc:
                if exc.reauth:
                    value.update(status="reauth", auth_error=str(exc))
                    await anyio.to_thread.run_sync(self.store.save, credential_id, value)
                raise
            except (httpx.HTTPError, RuntimeError, OSError, ValueError, KeyError):
                raise ChatGPTFailure("ChatGPT 令牌刷新失败，请重新登录", reauth=True) from None
            await anyio.to_thread.run_sync(self.store.save, credential_id, updated)
            return updated

    async def discover(self, credential: dict, proxy=None) -> dict:
        token = credential.get("access_token")
        if not isinstance(token, str) or not token:
            raise ChatGPTFailure("ChatGPT 凭据缺少 access_token", reauth=True)
        headers = self._headers(token, credential.get("account_id"))
        headers["Accept"] = "application/json"
        client_version = os.environ.get("CHATGPT_CLIENT_VERSION", "1.0.0").strip() or "1.0.0"
        discovered: dict[str, dict] = {}
        fallback_hidden: dict[str, dict] = {}
        for path in (f"/codex/models?client_version={quote(client_version, safe='.')}", "/models"):
            try:
                native = await self._native_get(self.base_url + path, headers, self.resolve_proxy(proxy), 15)
                if native is not None:
                    status, _, raw = native
                    if status >= 400:
                        continue
                    value = json.loads(raw.decode("utf-8", "replace"))
                else:
                    response = await self.http(proxy).get(self.base_url + path, headers=headers)
                    if response.status_code >= 400:
                        continue
                    value = response.json()
            except (httpx.HTTPError, RuntimeError, OSError, ValueError):
                continue
            candidates = []
            if isinstance(value, dict):
                candidates = value.get("models") or value.get("data") or value.get("chat_models") or []
                if isinstance(candidates, dict):
                    candidates = candidates.get("models") or []
            if isinstance(candidates, list):
                for item in candidates:
                    if isinstance(item, str):
                        slug = item.strip()
                        if slug:
                            discovered.setdefault(slug, {"name": slug})
                        continue
                    if not isinstance(item, dict):
                        continue
                    raw_slug = item.get("slug") or item.get("id")
                    if not isinstance(raw_slug, str) or not raw_slug.strip():
                        continue
                    slug = raw_slug.strip()
                    display = str(item.get("display_name") or item.get("title") or slug).strip() or slug
                    visibility = str(item.get("visibility") or "").strip().lower()
                    if visibility == "hide":
                        if slug not in {"codex-auto-review", "gpt-reserve"}:
                            fallback_hidden.setdefault(slug, {"name": display})
                        continue
                    discovered.setdefault(slug, {"name": display})
            if discovered:
                break
        if not discovered:
            discovered = fallback_hidden or {name: {"name": name} for name in DEFAULT_MODELS}
        # 限制上限防异常响应膨胀，同时保持上游返回顺序（主力新模型靠前）。
        trimmed = dict(list(discovered.items())[:256])
        credential["catalog"] = trimmed
        credential["catalog_at"] = time.time()
        return credential

    async def refresh_catalog(self, credential_id: str, proxy=None) -> dict:
        value = await self.credential(credential_id, proxy=proxy)
        async with self.refresh_locks.setdefault(credential_id, anyio.Lock()):
            value = await anyio.to_thread.run_sync(self.store.load, credential_id)
            await self.discover(value, proxy=proxy)
            await anyio.to_thread.run_sync(self.store.save, credential_id, value)
        return value

    async def usage(self, credential_id: str, proxy=None) -> dict:
        credential = await self.credential(credential_id, proxy=proxy)
        usage_paths = ("/wham/usage", "/codex/usage")
        last_status = 502
        for attempt in range(2):
            headers = self._headers(credential["access_token"], credential.get("account_id"))
            need_refresh = False
            for path in usage_paths:
                try:
                    native = await self._native_get(self.base_url + path, headers,
                                                    self.resolve_proxy(proxy), 15)
                    if native is not None:
                        status, _, raw = native
                        response = None
                    else:
                        response = await self.http(proxy).get(self.base_url + path, headers=headers)
                        status, raw = response.status_code, None
                except (httpx.HTTPError, RuntimeError, OSError):
                    continue
                last_status = status
                if status == 401 and attempt == 0:
                    need_refresh = True
                    break
                if status in (404, 405):
                    continue
                if status >= 400:
                    reason = "chatgpt_http_" + str(status)
                    raise ChatGPTFailure("ChatGPT 配额查询失败，请稍后重试", reauth=status == 401,
                                         reason=reason)
                try:
                    value = json.loads(raw.decode("utf-8", "replace")) if raw is not None else response.json()
                except ValueError:
                    raise ChatGPTFailure("ChatGPT 配额返回了无效响应") from None
                return value if isinstance(value, dict) else {}
            if need_refresh:
                credential = await self.credential(credential_id, force=True, proxy=proxy)
                continue
            break
        raise ChatGPTFailure("ChatGPT 配额查询失败，请稍后重试", reauth=last_status == 401,
                             reason="chatgpt_http_" + str(last_status))
