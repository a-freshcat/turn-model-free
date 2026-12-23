"""Node 登录桥的 Python 侧：常驻子进程 + 行分隔 JSON-RPC。

设计取舍
--------
**为什么不重写。** 12 家渠道的登录逻辑是 `dsh-our-free-model` 的 `channel-pack`
里约两千行实测可用的代码（厂商端点、PKCE、DPoP、二维码页、轮询节奏都在里面）。
用 Python 抄一遍，等于把同一份协议实现维护两遍，并且从此要跟着厂商改两次。
这里只做转发。

**为什么是常驻进程而不是每次调用起一个。** 登录是两阶段的：`account.create`
返回 URL 并把待办状态放在进程内存里，`login.poll` 再回来问结果。每阶段起一个
新进程会让第二阶段看不到第一阶段的状态。

**为什么串行。** `pack.js` 的 pool 与 pending 表不是并发安全的。桥接进程内部
按到达顺序执行，Python 侧也用一把锁保证请求不乱序。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _discover_local_dsh_modules() -> str:
    """Find a usable DSH runtime even when the desktop plugin itself is absent.

    The bundled channel-pack can run with the Cordis runtime shipped inside the
    local DSH ``dsh-game`` package.  Earlier discovery only accepted the full
    ``dsh-our-free-model`` install, so this machine silently selected the
    dependency-free bridge and returned no models or credits.
    """
    candidates = []
    explicit = os.environ.get("DSH_NODE_MODULES", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    # Keep discovery portable.  The Node-side resolver also checks the DSH
    # uninstall registry, which is important for Electron installs outside the
    # usual Program Files locations.  These generic candidates cover the fast
    # path without embedding a particular user's drive or install directory.
    install_roots = []
    for variable in ("DSH_INSTALL_DIR", "DSH_ROOT", "DSH_APP_ROOT"):
        value = os.environ.get(variable, "").strip()
        if value:
            install_roots.append(Path(value))
    for variable in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(variable, "").strip()
        if value:
            base = Path(value)
            for name in ("DeepSeek Harness", "deepseek-harness", "dsh", "DSH"):
                install_roots.append(base / "Programs" / name)
                install_roots.append(base / name)
    for root in install_roots:
        candidates.extend((
            root / "resources" / "app" / "dsh" / "node_modules",
            root / "resources" / "app" / "node_modules",
            root / "node_modules",
        ))
    home = Path.home() / ".dsh" / "profiles" / "desktop" / "node_modules"
    candidates.extend((
        home / "dsh-game" / "node_modules",
        home,
    ))
    for candidate in candidates:
        if all((candidate / "@deepseek-ai" / package / "package.json").is_file()
               for package in ("cordis", "dsh-credentials-local", "dsh-attachment-local")):
            return str(candidate)
    return ""


def _valid_dsh_modules(value: str | None) -> bool:
    if not value:
        return False
    root = Path(value)
    return all((root / "@deepseek-ai" / package / "package.json").is_file()
               for package in ("cordis", "dsh-credentials-local", "dsh-attachment-local"))


def _hidden_child_kwargs() -> dict:
    """让 node 子进程**不要**弹出自己的控制台窗口。

    这是「exe 已经藏起来了、后台还挂着一个黑框」的真正原因：Python 侧用
    `create_subprocess_exec` 起 node 时没传 `creationflags`，Windows 给 node 新开
    一个控制台（各带一个 conhost.exe）。`pythonw.exe` 本身没有控制台，所以那个
    黑框完全是这一层凭空造出来的 —— 启动器再干净也挡不住它。

    CREATE_NO_WINDOW 让子进程沿用「无控制台」的环境；node 的流仍走管道，
    不受影响。非 Windows 平台上这个参数不存在，直接返回空。
    """
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


class BridgeError(RuntimeError):
    """桥接进程不可用，或 pack.js 返回了错误。"""


class _SyncPipe:
    """Async facade over a blocking pipe for Windows named-pipe ACL failures."""
    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        return self._stream.write(data)

    async def drain(self):
        self._stream.flush()
        await asyncio.sleep(0)

    async def readline(self):
        return await asyncio.to_thread(self._stream.readline)

    async def read(self, size=-1):
        return await asyncio.to_thread(self._stream.read, size)

    def is_closing(self):
        return self._stream.closed

    def close(self):
        self._stream.close()


class _SyncProcess:
    def __init__(self, process):
        self._process = process
        self.stdin = _SyncPipe(process.stdin) if process.stdin else None
        self.stdout = _SyncPipe(process.stdout) if process.stdout else None
        self.stderr = _SyncPipe(process.stderr) if process.stderr else None

    @property
    def returncode(self):
        return self._process.poll()

    async def wait(self):
        return await asyncio.to_thread(self._process.wait)

    def kill(self):
        self._process.kill()


# 可以重试的失败：传输层被重置/超时，而不是厂商明确拒绝。
_RETRYABLE = (
    "fetch failed", "ECONNRESET", "ETIMEDOUT", "ECONNREFUSED", "UND_ERR",
    "socket hang up", "network", "EAI_AGAIN", "ENOTFOUND",
    "UNEXPECTED_EOF", "aborted", "timeout",
    "超时", "意外退出",
)


# 永久性配置/环境错误：重试只会白白反复拉起子进程，必须立即停止。
_PERMANENT_BRIDGE_ERRORS = (
    "登录桥脚本缺失",
    "persistent credential store is unavailable",
    "宿主依赖",
    "cannot find module",
    "err_module_not_found",
    "invalid accounts configuration",
    "未知渠道",
)


def _is_permanent_bridge_error(message: str) -> bool:
    text = message.lower()
    return any(token in text for token in _PERMANENT_BRIDGE_ERRORS)


def _retryable(message: str) -> bool:
    if _is_permanent_bridge_error(message):
        return False
    text = message.lower()
    return any(token.lower() in text for token in _RETRYABLE)


class PackBridge:
    """把 `channel-pack` 的 RPC 暴露给网关，接口与 pack.js 的 handleMethod 一致。"""

    # 默认从用户目录读已安装的插件；可用 DSH_PACK_HOME 覆盖。
    _INSTALLED_PACK_HOME = Path.home() / ".dsh" / "profiles" / "desktop" / "node_modules" / "dsh-our-free-model"
    # The optional real-plugin tests should skip when the Cordis runtime is
    # absent, even if a stale pack.js file remains from an earlier install.
    DEFAULT_PACK_HOME = (_INSTALLED_PACK_HOME
                         if (_INSTALLED_PACK_HOME / "vendor" / "channel-pack" / "pack.js").is_file()
                         and (_INSTALLED_PACK_HOME.parent / "@deepseek-ai" / "cordis").exists()
                         else _INSTALLED_PACK_HOME / ".missing-runtime")

    def __init__(self, *, node: str | None = None, script: Path | None = None,
                 pack_home: str | None = None, dsh_modules: str | None = None,
                 request_timeout: float = 130.0, start_timeout: float = 45.0,
                 proxy: str | None = None,
                 max_start_failures: int = 3,
                 start_failure_cooldown: float = 15.0):
        self.node = node or shutil.which("node") or "node"
        # An explicitly supplied module root is also used by isolated tests.
        # Do not add a second resolver subprocess when that root is invalid or
        # intentionally dependency-free.
        self._discover_electron = (
            node is None and sys.platform == "win32"
            and dsh_modules is None
            and not os.environ.get("DSH_NODE_MODULES", "").strip()
        )
        self._electron: str | None = None
        self.script = script or ROOT / "scripts" / "pack_bridge.mjs"
        self.loader = ROOT / "scripts" / "pack_register.mjs"
        bundled = ROOT / "vendor" / "channel-pack" / "pack.js"
        default_pack_home = ROOT if bundled.is_file() else self.DEFAULT_PACK_HOME
        self.pack_home = pack_home or os.environ.get("DSH_PACK_HOME") or str(default_pack_home)
        requested_modules = dsh_modules or os.environ.get("DSH_NODE_MODULES")
        self.dsh_modules = (requested_modules if _valid_dsh_modules(requested_modules)
                            else _discover_local_dsh_modules())
        # 部分厂商（MiniMax、Cline）从当前网络直连会握手超时。pack.js 自己会读
        # HTTPS_PROXY/HTTP_PROXY，也会回落到 Windows 系统代理；这里把账号级代理
        # 显式传进去，避免「浏览器能打开、网关打不开」。
        self.proxy = proxy or os.environ.get("GATEWAY_UPSTREAM_PROXY") or None
        cordis = Path(self.dsh_modules) / "@deepseek-ai" / "cordis" if self.dsh_modules else None
        # The bundled pack must use the real bridge whenever it is present.
        # The dependency-light fallback is reserved for explicit test setups
        # that do not ship a pack at all.
        if script is None and not bundled.is_file() and (cordis is None or not cordis.exists()):
            self.script = ROOT / "scripts" / "pack_bridge_fallback.mjs"
        self.request_timeout = request_timeout
        self.start_timeout = start_timeout
        self.max_start_failures = max(1, max_start_failures)
        self.start_failure_cooldown = max(0.0, start_failure_cooldown)
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._seq = 0
        self._ready: dict | None = None
        self._stderr = ""
        self._start_fail_count = 0
        self._start_fail_reason = ""
        self._start_cooldown_until = 0.0
        self._start_permanent_error: str | None = None
        self._gateway_process: asyncio.subprocess.Process | None = None
        self._gateway_stderr = ""
        self._gateway_stderr_task: asyncio.Task | None = None

    def _record_start_failure(self, message: str, *, permanent: bool = False) -> None:
        if permanent or _is_permanent_bridge_error(message):
            self._start_permanent_error = message
            self._start_fail_count = self.max_start_failures
            self._start_fail_reason = message[:160]
            return
        key = " ".join(message.split())[:160]
        if key == self._start_fail_reason:
            self._start_fail_count += 1
        else:
            self._start_fail_reason = key
            self._start_fail_count = 1
        if self._start_fail_count >= self.max_start_failures:
            self._start_cooldown_until = time.monotonic() + self.start_failure_cooldown

    def _reset_start_failures(self) -> None:
        self._start_fail_count = 0
        self._start_fail_reason = ""
        self._start_cooldown_until = 0.0
        self._start_permanent_error = None

    # ---- 生命周期 ----

    async def start(self) -> dict:
        """启动并等待 `ready`。已就绪时直接返回缓存。"""
        async with self._lock:
            return await self._start_locked()

    async def _resolve_runtime_executable(self, env: dict[str, str]) -> str:
        """DSH 依赖打包在 app.asar 内时，统一发现并以 ELECTRON_RUN_AS_NODE=1 启动。

        pack_bridge.mjs 与 pack_gateway.mjs 必须共用同一条运行时探测：原先只有桥进程
        启用了 Electron，备用网关（18326）仍硬编码系统 node，导致 DSH 更新为 app.asar
        布局后备用网关找不到宿主依赖或 native sharp。
        """
        if self._discover_electron and not env.get("DSH_NODE_MODULES") and self._electron is None:
            resolver = (self.loader.parent / "dsh_modules.mjs").resolve().as_uri()
            try:
                discovery = await asyncio.create_subprocess_exec(
                    self.node, "--input-type=module", "-e",
                    f"import {{findDshElectron}} from {json.dumps(resolver)}; "
                    "process.stdout.write(findDshElectron())",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    env=env, **_hidden_child_kwargs(),
                )
                stdout, _ = await discovery.communicate()
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 5:
                    raise
                discovery = subprocess.Popen(
                    [self.node, "--input-type=module", "-e",
                     f"import {{findDshElectron}} from {json.dumps(resolver)}; "
                     "process.stdout.write(findDshElectron())"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, **_hidden_child_kwargs())
                stdout, _ = await asyncio.to_thread(discovery.communicate)
            self._electron = os.fsdecode(stdout) if discovery.returncode == 0 else ""
        if self._electron:
            env["ELECTRON_RUN_AS_NODE"] = "1"
            return self._electron
        return self.node

    async def _start_locked(self) -> dict:
        if self._ready is not None and self._process is not None and self._process.returncode is None:
            return self._ready
        if self._start_permanent_error is not None:
            raise BridgeError(self._start_permanent_error)
        now = time.monotonic()
        if self._start_fail_count >= self.max_start_failures and now < self._start_cooldown_until:
            remaining = max(1, int(self._start_cooldown_until - now))
            raise BridgeError(
                f"登录桥连续启动失败已达上限（{self._start_fail_count}/{self.max_start_failures}），"
                f"暂停重启 {remaining}s：{self._start_fail_reason}"
            )
        if now >= self._start_cooldown_until and self._start_fail_count >= self.max_start_failures:
            # 冷却期满后允许重新尝试一次，而非彻底锁死。
            self._start_fail_count = self.max_start_failures - 1
        await self._stop_locked()
        if not Path(self.script).is_file():
            msg = "登录桥脚本缺失，请重新安装网关"
            self._record_start_failure(msg, permanent=True)
            raise BridgeError(msg)
        env = dict(os.environ)
        env["DSH_PACK_HOME"] = self.pack_home
        if self.dsh_modules:
            env["DSH_NODE_MODULES"] = self.dsh_modules
        else:
            # An invalid inherited value must not short-circuit the Node-side
            # registry/static discovery.
            env.pop("DSH_NODE_MODULES", None)
        env.setdefault("PACK_BRIDGE_TIMEOUT_MS", str(int(self.request_timeout * 1000)))
        if self.proxy:
            # pack.js 读小写优先，两套都写避免大小写差异导致漏读。
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                env[name] = self.proxy
            # 回环必须绕过代理：loomy / raccoon 的登录页是插件自己起在
            # 127.0.0.1 的本地服务，走代理会连不上。
            bypass = "127.0.0.1,localhost,::1"
            existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
            merged = ",".join(p for p in (bypass, existing) if p)
            env["NO_PROXY"] = env["no_proxy"] = merged
        # `--import` 走 ESM 解析，Windows 绝对路径必须转成 file:// URL；
        # 直接给 `C:\...` 会被当成协议名 'c:' 而报 ERR_UNSUPPORTED_ESM_URL_SCHEME。
        loader_url = Path(self.loader).resolve().as_uri()
        try:
            executable = await self._resolve_runtime_executable(env)
            try:
                process = await asyncio.create_subprocess_exec(
                    executable, "--import", loader_url, str(self.script),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, env=env, cwd=str(ROOT),
                    **_hidden_child_kwargs(),
                )
            except PermissionError as exc:
                # Managed Windows images can deny asyncio's overlapped named
                # pipe creation while ordinary anonymous pipes remain usable.
                # Keep the same protocol through a blocking Popen adapter.
                if getattr(exc, "winerror", None) != 5:
                    raise
                process = _SyncProcess(subprocess.Popen(
                    [executable, "--import", loader_url, str(self.script)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=env, cwd=str(ROOT), **_hidden_child_kwargs(),
                ))
        except (OSError, ValueError) as exc:
            msg = f"无法启动登录桥：{exc}"
            self._record_start_failure(msg, permanent=isinstance(exc, FileNotFoundError))
            raise BridgeError(msg) from None
        self._process = process
        self._stderr = ""
        try:
            line = await asyncio.wait_for(process.stdout.readline(), self.start_timeout)
        except TimeoutError:
            detail = await self._collect_stderr(timeout=0.3)
            exit_code = process.returncode
            await self._stop_locked()
            parts = ["登录桥启动超时"]
            if exit_code is not None:
                parts.append(f"exit={exit_code}")
            if detail:
                parts.append(detail)
            msg = "：".join(parts)
            self._record_start_failure(msg)
            raise BridgeError(msg) from None
        if not line:
            detail = await self._collect_stderr()
            exit_code = process.returncode
            await self._stop_locked()
            suffix = f"（exit={exit_code}）" if exit_code is not None else ""
            msg = f"登录桥未能启动{suffix}" + (f"：{detail}" if detail else "")
            self._record_start_failure(msg)
            raise BridgeError(msg)
        try:
            hello = json.loads(line)
        except ValueError:
            detail = await self._collect_stderr(timeout=0.3)
            await self._stop_locked()
            msg = "登录桥返回了无法解析的握手信息" + (f"：{detail}" if detail else "")
            self._record_start_failure(msg)
            raise BridgeError(msg) from None
        if hello.get("ready") is not True:
            await self._stop_locked()
            msg = str(hello.get("error") or "登录桥未就绪")
            self._record_start_failure(msg)
            raise BridgeError(msg)
        self._reset_start_failures()
        self._ready = hello
        return hello

    async def _collect_stderr(self, *, timeout: float = 2.0) -> str:
        if self._process is None or self._process.stderr is None:
            return self._stderr
        try:
            data = await asyncio.wait_for(self._process.stderr.read(4096), timeout)
        except (TimeoutError, OSError):
            return self._stderr
        if data:
            self._stderr = data.decode("utf-8", "replace").strip()[:800]
        return self._stderr

    async def _stop_locked(self) -> None:
        process, self._process, self._ready = self._process, None, None
        if process is None or process.returncode is not None:
            return
        try:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            await asyncio.wait_for(process.wait(), 3)
        except (TimeoutError, OSError):
            try:
                process.kill()
                await asyncio.wait_for(process.wait(), 3)
            except (TimeoutError, OSError, ProcessLookupError):
                pass
        for stream in (process.stdout, process.stderr):
            if stream is not None and hasattr(stream, "close"):
                try:
                    stream.close()
                except OSError:
                    pass

    async def _gateway_port_open(self, port: int) -> bool:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=0.4)
        except (OSError, TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    async def _drain_gateway_stderr(self, stream) -> None:
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    return
                self._gateway_stderr = (self._gateway_stderr + chunk.decode("utf-8", "replace"))[-8192:]
        except (OSError, asyncio.CancelledError):
            return

    def _gateway_api_key(self) -> str | None:
        value = os.environ.get("DSH_OPENAI_GATEWAY_API_KEY", "").strip()
        if value:
            return value
        home = (os.environ.get("DSH_CHANNEL_PACK_STATE_DIR", "").strip()
                or os.environ.get("DSH_HOME", "").strip()
                or str(Path.home() / ".dsh"))
        try:
            value = (Path(home) / "openai-gateway" / "api-key").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        return value or None

    async def _ensure_gateway_locked(self, payload: dict) -> dict:
        requested = payload.get("port", 18326) if isinstance(payload, dict) else 18326
        try:
            port = int(requested)
        except (TypeError, ValueError):
            port = 18326
        if not 1024 < port < 65536:
            port = 18326
        if await self._gateway_port_open(port):
            return {"running": True, "address": {"host": "127.0.0.1", "port": port},
                    "apiKey": self._gateway_api_key(), "spawned": False}
        if self._gateway_process is not None and self._gateway_process.returncode is None:
            process = self._gateway_process
        else:
            script = "scripts/pack_gateway.mjs"
            loader = (ROOT / "scripts" / "pack_register.mjs").resolve().as_uri()
            env = dict(os.environ)
            env.update({
                "DSH_PACK_HOME": self.pack_home,
                "DSH_OPENAI_GATEWAY_ENABLED": "1",
                "DSH_OPENAI_GATEWAY_PORT": str(port),
                "TMF_BRIDGE_PARENT_PID": str(os.getpid()),
            })
            if self.dsh_modules:
                env["DSH_NODE_MODULES"] = self.dsh_modules
            else:
                env.pop("DSH_NODE_MODULES", None)
            executable = await self._resolve_runtime_executable(env)
            # Keep stderr attached so a failed gateway reports its real cause.
            # Some managed Windows images reject asyncio's overlapped pipe
            # creation.  Fall back to ordinary anonymous pipes in that case.
            try:
                process = await asyncio.create_subprocess_exec(
                    executable, "--import", loader, script,
                    cwd=str(ROOT), env=env, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE, **_hidden_child_kwargs())
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 5:
                    raise
                process = _SyncProcess(subprocess.Popen(
                    [executable, "--import", loader, script],
                    cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, **_hidden_child_kwargs()))
            self._gateway_process = process
            self._gateway_stderr = ""
            if process.stderr is not None:
                self._gateway_stderr_task = asyncio.create_task(
                    self._drain_gateway_stderr(process.stderr))
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if await self._gateway_port_open(port):
                return {"running": True, "address": {"host": "127.0.0.1", "port": port},
                        "apiKey": self._gateway_api_key(), "spawned": True}
            if process.returncode is not None:
                if self._gateway_stderr_task is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(self._gateway_stderr_task), 0.2)
                    except (TimeoutError, asyncio.CancelledError):
                        pass
                detail = self._gateway_stderr.strip()
                raise BridgeError(f"备用插件网关退出（exit={process.returncode}）"
                                  + (f"：{detail[-800:]}" if detail else ""))
            await asyncio.sleep(0.15)
        detail = self._gateway_stderr.strip()
        raise BridgeError("备用插件网关启动超时" + (f"：{detail[-800:]}" if detail else ""))

    async def aclose(self) -> None:
        async with self._lock:
            await self._stop_locked()
            process, self._gateway_process = self._gateway_process, None
            if self._gateway_stderr_task is not None:
                self._gateway_stderr_task.cancel()
                try:
                    await self._gateway_stderr_task
                except (asyncio.CancelledError, OSError):
                    pass
                self._gateway_stderr_task = None
            if process is not None and process.returncode is None:
                try:
                    terminate = getattr(process, "terminate", None)
                    if terminate is not None:
                        terminate()
                    else:
                        process.kill()
                    await asyncio.wait_for(process.wait(), 3)
                except (TimeoutError, OSError):
                    try:
                        process.kill()
                    except (OSError, ProcessLookupError):
                        pass

    # ---- 调用 ----

    @property
    def ready(self) -> dict | None:
        return self._ready

    async def call(self, method: str, payload: dict | None = None, *, attempts: int = 5) -> object:
        """调用桥接进程。`account.create` 走厂商网络，会被瞬时重置打断，故默认重试。

        重试只在**传输层**失败时发生。厂商返回的业务错误（例如 scope 不被允许）
        立即上抛——重试一个确定性拒绝只会拖慢报错。

        次数按实测取：MiniMax 的 oauth2/device/code 在这条网络上约 1/3 会
        SSL EOF 或读超时（2.8s 到 22s 不等）。3 次仍有约 4% 的全败概率，
        5 次降到 0.4%，代价是失败时要多等几秒。
        """
        async with self._lock:
            last: BridgeError | None = None
            same_reason_count = 0
            last_reason = ""
            total_attempts = max(1, attempts)
            for attempt in range(total_attempts):
                try:
                    return await self._call_locked(method, payload or {})
                except BridgeError as exc:
                    last = exc
                    msg = str(exc)
                    if not _retryable(msg) or attempt == total_attempts - 1:
                        raise
                    reason_key = " ".join(msg.split())[:120]
                    same_reason_count = same_reason_count + 1 if reason_key == last_reason else 1
                    last_reason = reason_key
                    # 桥自身连续启动失败触发熔断时，立刻停止同轮无谓重试。
                    if self._start_fail_count >= self.max_start_failures:
                        raise
                    await asyncio.sleep(min(5.0, 0.5 * (same_reason_count)))
            raise last or BridgeError("登录失败")

    async def _call_locked(self, method: str, payload: dict) -> object:
        # Node is sandboxed from spawning its own child processes on this
        # Windows host. Start the optional local OpenAI gateway from Python,
        # which already owns the bridge subprocess and has the required ACL.
        if method == "gateway.ensure":
            return await self._ensure_gateway_locked(payload)
        process = self._process
        if process is None or process.returncode is not None:
            await self._start_locked()
            process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise BridgeError("登录桥不可用")
        self._seq += 1
        request_id = str(self._seq)
        line = json.dumps({"id": request_id, "method": method, "payload": payload},
                          ensure_ascii=False) + "\n"
        try:
            process.stdin.write(line.encode("utf-8"))
            await process.stdin.drain()
        except (OSError, RuntimeError):
            await self._stop_locked()
            raise BridgeError("登录桥进程已退出，请重试") from None
        try:
            raw = await asyncio.wait_for(process.stdout.readline(), self.request_timeout)
        except TimeoutError:
            await self._stop_locked()
            raise BridgeError("登录桥响应超时") from None
        if not raw:
            detail = await self._collect_stderr()
            await self._stop_locked()
            raise BridgeError("登录桥进程意外退出" + (f"：{detail}" if detail else ""))
        try:
            reply = json.loads(raw)
        except ValueError:
            raise BridgeError("登录桥返回了无法解析的响应") from None
        # 桥接进程可能夹带非请求响应（例如重启后的 ready 行），按 id 对齐跳过。
        if reply.get("id") != request_id:
            if reply.get("id") is None and "error" in reply:
                raise BridgeError(str(reply["error"].get("message") or "登录桥报错"))
            raise BridgeError("登录桥响应错位，请重试")
        if reply.get("ok") is not True:
            raise BridgeError(str((reply.get("error") or {}).get("message") or "登录失败"))
        return reply.get("value")


async def _selftest() -> int:  # pragma: no cover - 手工冒烟入口
    bridge = PackBridge()
    try:
        hello = await bridge.start()
        print("ready:", json.dumps(hello, ensure_ascii=False)[:200])
        for provider in sys.argv[1:] or ["buddy"]:
            value = await bridge.call("account.create", {"provider": provider})
            print(provider, "->", json.dumps(value, ensure_ascii=False)[:200])
    finally:
        await bridge.aclose()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_selftest()))
