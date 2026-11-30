"""启动时校验号池；凭据留在部署环境，不进入日志和客户端响应。"""

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator

ROOT = Path(__file__).resolve().parent
Status = Literal["active", "cooldown", "disabled"]


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    # `trae` 与 `loomy` 已下线（界面上不再提供入口），但仍留在这个 Literal 里：
    # 老用户的 accounts.json 里可能还存着这两个渠道的历史账号记录，删掉枚举值
    # 会让整个号池校验失败、网关起不来。保留 = 旧文件照常能读，只是不再新增。
    #
    # `gemini_api` 是**本机**渠道（`driver="gemini"`）：凭据是 Google Generative
    # Language API 的 API Key，本进程直接出站。它不是插件里的 `gemini`
    # （那个 id 指的是浏览器 Cookie 逆向的 Antigravity/Gemini 网页端，由
    # pack_bridge 把 `antigravity` 映射成 `gemini` 后使用）。两个概念必须分开：
    # 混用会让本机密钥账号被当成插件账号去登网页。
    channel: Literal["codearts", "buddy", "workbuddy", "lobsterai", "qoder", "qodercn",
                     "trae", "cline", "loomy", "raccoon", "minimax", "zcode", "antigravity",
                     "gemini_api"] = "buddy"
    nickname: str = Field(default="", max_length=64)
    driver: Literal["openai", "demo", "antigravity", "gemini"] = "openai"
    credential_id: str | None = Field(default=None, pattern=r"^ag-[a-f0-9]{24}$")
    endpoint: str | None = None
    models: dict[str, str] = Field(default_factory=dict)
    disabled_models: list[str] = Field(default_factory=list)
    token: SecretStr | None = None
    token_env: str | None = None
    cookie: SecretStr | None = None
    cookie_env: str | None = None
    # 使用已获准渠道提供的标识；开关独立，避免改写其他渠道的消息。
    user_agent: str | None = None
    device_headers: dict[str, str] = Field(default_factory=dict, repr=False)
    tencent_prompt_level: Literal[0, 1, 2, 3] = 0
    status: Status = "active"
    fail_count: int = Field(default=0, ge=0)
    max_concurrency: int = Field(default=1, ge=1, le=32)
    # 每个账号固定一条出站代理，空表示直连。**一个账号只能有一个出口**：
    # 同一凭据在多个 IP 间漂移是最典型的多开特征，比共用出口更可疑。
    # 未配置时回落到全局 GATEWAY_UPSTREAM_PROXY。
    proxy: str | None = None
    # 请求间随机抖动（毫秒）。人工操作的间隔从不整齐，固定间隔是自动化指纹。
    #
    # 默认 300ms 而不是 0：这项能力以前存在但默认关闭，等于没有 —— 没人会为了
    # 「降低被判定为自动化的概率」专门去翻配置。300ms 的均值对交互式对话无感
    # （页面本来就有网络往返），却足以让请求间隔不再是一条直线。
    # 显式写 0 仍然可以关掉（比如要做延迟基准测试）。
    jitter_ms: int = Field(default=300, ge=0, le=5000)
    # 每账号两次**真正发出上游请求**之间的最小间隔（毫秒）。
    #
    # 为什么需要它而 jitter_ms 不够：jitter 是 [0, span) 的随机延迟，均值 150ms，
    # 对「60 秒内 5 次」这种数量级的限流窗口毫无作用 —— 它打散的是毫秒级指纹，
    # 不是秒级速率。2026-11-12 的实测拿到了明确阈值：撞 429 时
    # `rate_window.last_60s=5`、`median_gap_s=7.31`，而配额桶几乎没动
    # （13.6% → 13.5%），说明拒绝的是**请求密度**而非配额。
    #
    # 默认 0 = 不启用，保持既有行为。设成 8000 表示同一账号最快 8 秒一次，
    # 把「60 秒 5 次」压到 60 秒 7 次的上限之内还有余量。
    min_interval_ms: int = Field(default=0, ge=0, le=600000)

    @field_validator("channel", mode="before")
    @classmethod
    def migrate_google_channel(cls, value):
        """v1.2.0 把本机 OAuth 账号写成 `channel: "gemini"`，现在归一到 `antigravity`。

        这里**不能**把 `gemini` 猜成 `gemini_api`：`channel` 声明在 `driver` 之前，
        `mode="before"` 校验时 `driver` 还没解析（`info.data` 里没有），猜就必然
        猜错。新渠道用独立名字 `gemini_api`（见 `driver="gemini"` 的分支），
        旧文件原样继续读成 Antigravity。
        """
        return "antigravity" if value == "gemini" else value

    @model_validator(mode="after")
    def validate_account(self):
        if self.driver != "antigravity" and not self.models:
            raise ValueError("model mappings must be nonempty")
        if any(not key.strip() or not value.strip() for key, value in self.models.items()):
            raise ValueError("model mappings must be nonempty")
        if set(self.disabled_models) - self.models.keys():
            raise ValueError("disabled models must be configured aliases")
        for name in ("token", "cookie"):
            literal = getattr(self, name)
            reference = getattr(self, name + "_env")
            if literal is not None and reference is not None:
                raise ValueError(f"configure either {name} or {name}_env")
            if reference is not None and self.status != "disabled":
                value = os.environ.get(reference)
                if not value:
                    raise ValueError(f"missing credential referenced by {name}_env")
                setattr(self, name, SecretStr(value))
            secret = getattr(self, name)
            if secret is not None:
                self._check_header(secret.get_secret_value())

        if self.driver == "antigravity":
            if (self.channel != "antigravity" or not self.credential_id or self.endpoint is not None
                    or any(getattr(self, name) is not None for name in ("token", "cookie", "token_env", "cookie_env"))):
                raise ValueError("Antigravity requires a local OAuth credential reference")
        elif self.driver == "gemini":
            # 官方 API Key 是**长期**凭据，没有刷新令牌、没有 project 探测。
            # 因此这条路径的失效只有一种：密钥被撤销（401/403 + API_KEY_INVALID）。
            if (self.channel != "gemini_api" or self.credential_id is not None
                    or self.cookie is not None or self.cookie_env is not None):
                raise ValueError("Gemini API Key accounts need channel gemini_api and no cookies")
            if not self.token and not self.token_env:
                raise ValueError("Gemini API Key accounts need a token or token_env")
            # endpoint 只允许本机/自建代理；空表示走官方 generativelanguage 端点。
            if self.endpoint is not None:
                url = urlsplit(self.endpoint)
                local_http = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                if (not (url.scheme == "https" or local_http) or not url.hostname
                        or url.username is not None or url.password is not None or url.fragment
                        or any(ord(c) <= 32 or ord(c) == 127 for c in self.endpoint)):
                    raise ValueError("endpoint must be a full HTTPS base URL")
        elif self.driver == "demo":
            if self.endpoint is not None or self.token is not None or self.cookie is not None:
                raise ValueError("demo accounts do not accept endpoints or credentials")
        else:
            url = urlsplit(self.endpoint or "")
            local_http = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            if (
                not (url.scheme == "https" or local_http) or not url.hostname
                or url.username is not None or url.password is not None or url.fragment
                or not url.path.startswith("/") or url.path == "/"
                or not 0 < (url.port if url.port is not None else 443) <= 65535
                or any(ord(c) <= 32 or ord(c) == 127 for c in (self.endpoint or ""))
            ):
                raise ValueError("endpoint must be a full HTTPS URL or loopback HTTP URL")

        reserved = {
            "authorization", "cookie", "host", "content-length", "content-type",
            "accept", "accept-encoding", "transfer-encoding", "connection", "user-agent",
            "proxy-authorization", "upgrade",
        }
        seen = set()
        for key, value in self.device_headers.items():
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                raise ValueError("invalid device header name")
            lower = key.lower()
            if lower in reserved or lower in seen:
                raise ValueError("reserved or duplicate device header name")
            seen.add(lower)
            self._check_header(value)
        if self.user_agent is not None:
            self._check_header(self.user_agent)
        if self.proxy is not None:
            self.proxy = self._check_proxy(self.proxy)
        return self

    @staticmethod
    def _check_proxy(raw: str) -> str | None:
        """只接受带端口的 http/https/socks5 代理；空串归一成 None（= 直连）。

        `socks5h` 一并归一成 `socks5`：httpx 只认后者，留着会让客户端在
        构造时才抛 ImportError，那时已经离配置错误很远了。
        """
        text = raw.strip()
        if not text:
            return None
        with_scheme = text if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text) else "http://" + text
        url = urlsplit(with_scheme.replace("socks5h://", "socks5://", 1))
        if url.scheme not in {"http", "https", "socks5"}:
            raise ValueError("proxy must be http, https or socks5")
        if not url.hostname or url.port is None:
            raise ValueError("proxy needs host and port (e.g. http://127.0.0.1:7890)")
        if not 0 < url.port <= 65535:
            raise ValueError("proxy port out of range")
        if url.fragment or url.path not in {"", "/"}:
            raise ValueError("proxy must not carry a path")
        # 用**解析后**的 scheme 重建，而不是回原始字符串：`socks5h://` 必须归一成
        # `socks5://`（httpx 只认后者）。早先这里 return with_scheme，归一化等于没做。
        authority = url.netloc.rpartition("@")
        auth, hostport = (authority[0] + "@", authority[2]) if authority[1] else ("", url.netloc)
        return f"{url.scheme}://{auth}{hostport}"

    @staticmethod
    def _check_header(value: str) -> None:
        if not value or any(not 32 <= ord(c) <= 126 for c in value) or value != value.strip():
            raise ValueError("header values must be nonempty printable ASCII without outer whitespace")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)

    accounts: list[Account] = Field(default_factory=list)
    cooldown_seconds: float = Field(default=600, gt=0, le=86400)
    network_cooldown_seconds: float = Field(default=20, gt=0, le=300)
    network_cooldown_max_seconds: float = Field(default=120, gt=0, le=3600)
    max_retries: int = Field(default=3, ge=0, le=3)
    pool_wait_seconds: float = Field(default=1, ge=0, le=30)
    first_output_timeout_seconds: float = Field(default=120, gt=0, le=300)
    stream_timeout_seconds: float = Field(default=300, gt=0, le=3600)

    @model_validator(mode="after")
    def check_pool(self):
        if self.network_cooldown_max_seconds < self.network_cooldown_seconds:
            raise ValueError('network cooldown maximum must be at least its initial duration')
        if len({a.id for a in self.accounts}) != len(self.accounts):
            raise ValueError("account ids must be unique")
        drivers = {a.driver for a in self.accounts}
        if "demo" in drivers and len(drivers) > 1:
            raise ValueError("demo and real accounts must be in separate pools")
        return self


def load_settings() -> Settings:
    path = Path(os.environ.get("GATEWAY_ACCOUNTS", str(ROOT / "accounts.json")))
    try:
        return Settings.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        # 不输出 Pydantic 的原始 input 或可能由 URL 解析异常带出的文本。
        problems = ", ".join(
            ".".join(str(part) if isinstance(part, int) or part in {
                "accounts", "id", "driver", "endpoint", "models", "token", "token_env",
                "cookie", "cookie_env", "user_agent", "device_headers", "status", "fail_count",
                "max_concurrency", "tencent_prompt_level", "cooldown_seconds", "max_retries",
                "proxy", "jitter_ms", "min_interval_ms",
                "pool_wait_seconds", "first_output_timeout_seconds", "stream_timeout_seconds",
                "network_cooldown_seconds", "network_cooldown_max_seconds",
            } else "<field>" for part in err["loc"]) or "<root>"
            for err in exc.errors(include_input=False, include_context=False, include_url=False)
        )
        raise RuntimeError(f"Invalid accounts configuration ({problems})") from None
    except (OSError, UnicodeError):
        raise RuntimeError("Cannot read accounts file; check GATEWAY_ACCOUNTS") from None
