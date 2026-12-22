"""Python 启动链路守卫：语法预检、就绪探测、错误分类与有界失败重试。

解决四类启动链路问题：
1. 启动前或测试期通过 py_compile 校验全仓 Python 语法合法；
2. 账号配置校验失败归类为永久失败（CONFIG_ERROR），立即终止，绝不自动重试；
3. ready_ms 为空（超时或子进程/线程提前退出）时绝不触发二次格式化异常，
   先输出网关 stderr、退出码与原始启动异常，再安全关闭子进程与线程；
4. 明确区分测试轮次结束、成功就绪、真正启动失败、配置永久失败、临时网络/端口失败，
   按失败原因限制重试次数与频率，杜绝后台无限拉起 Python/Node/命令行进程。
"""

from __future__ import annotations

import logging
import py_compile
import subprocess
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

from config import ConfigError

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG_ERROR = 2

_DEFAULT_SKIP_DIRS = {
    ".venv", ".vendor", ".release", ".git", ".pytest_cache",
    "node_modules", "__pycache__", "dist", "build",
}

_CONFIG_ERROR_MARKERS = (
    "invalid accounts configuration",
    "cannot read accounts file",
    "accounts file is missing",
    "set gateway_api_key",
)

_TRANSIENT_ERROR_MARKERS = (
    "10048",
    "address already in use",
    "eaddrinuse",
    "端口",
    "已被占用",
    "connecterror",
    "connection refused",
    "connection reset",
    "econnreset",
    "etimedout",
    "temporarily unavailable",
    "network",
)


class StartupStatus(str, Enum):
    """启动/探测轮次的显式终态分类。"""

    ROUND_COMPLETE = "round_complete"
    READY = "ready"
    STARTUP_FAILED = "startup_failed"
    CONFIG_ERROR = "config_error"
    TRANSIENT_ERROR = "transient_error"


@dataclass(frozen=True)
class StartupResult:
    """单次网关启动探测的完整结果，保证 ready_ms 为空时永不触发二次异常。"""

    status: StartupStatus
    ready_ms: float | None = None
    exit_code: int | None = None
    stderr: str = ""
    error: str = ""
    reason_key: str = ""

    @property
    def is_ready(self) -> bool:
        return self.status == StartupStatus.READY and self.ready_ms is not None

    @property
    def is_permanent_config_error(self) -> bool:
        return self.status == StartupStatus.CONFIG_ERROR

    def format_ready_ms(self) -> str:
        if self.ready_ms is None:
            return "N/A"
        return f"{self.ready_ms:.1f} ms"

    def format_diagnostics(self) -> str:
        """失败时按固定顺序输出：先 stderr，再退出码，再原始启动异常，绝不格式化空的 ready_ms。"""
        if self.status == StartupStatus.READY:
            return f"[startup] status={self.status.value} ready={self.format_ready_ms()}"
        lines: list[str] = []
        stderr_text = (self.stderr or "").strip()
        if stderr_text:
            lines.append("Gateway stderr:")
            lines.append(stderr_text)
        lines.append(f"Process exit code: {self.exit_code if self.exit_code is not None else 'N/A'}")
        error_text = (self.error or "").strip() or f"Gateway failed to become ready (status={self.status.value})"
        lines.append(f"Startup error: {error_text}")
        lines.append(f"Final status: {self.status.value}")
        return "\n".join(lines)


def classify_startup_failure(
    *,
    exit_code: int | None = None,
    stderr: str = "",
    error: BaseException | str | None = None,
) -> StartupStatus:
    """将启动失败归类为配置永久错误、临时网络/端口失败或真正启动失败。"""
    if isinstance(error, ConfigError) or exit_code == EXIT_CONFIG_ERROR:
        return StartupStatus.CONFIG_ERROR
    combined = "\n".join(
        part for part in (
            str(error) if error is not None else "",
            stderr or "",
        ) if part
    ).lower()
    if any(marker in combined for marker in _CONFIG_ERROR_MARKERS):
        return StartupStatus.CONFIG_ERROR
    if any(marker in combined for marker in _TRANSIENT_ERROR_MARKERS):
        return StartupStatus.TRANSIENT_ERROR
    return StartupStatus.STARTUP_FAILED


def normalize_reason_key(
    status: StartupStatus,
    *,
    exit_code: int | None = None,
    error: str = "",
    stderr: str = "",
) -> str:
    """提取用于同类失败限流/计数的稳定签名。"""
    text = (error or "").strip()
    if not text and stderr:
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        text = lines[-1] if lines else ""
    text = " ".join(text.split())[:120].lower()
    return f"{status.value}:code={exit_code}:{text}"


def compile_python_tree(
    root: Path,
    *,
    skip_dirs: Iterable[str] = _DEFAULT_SKIP_DIRS,
) -> tuple[int, list[tuple[Path, str]]]:
    """用 py_compile 校验目录下所有活跃 Python 源码文件是否可编译。"""
    skip = set(skip_dirs)
    compiled = 0
    errors: list[tuple[Path, str]] = []
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if any(part in skip or part.startswith(".gateway-update-") for part in rel_parts):
            continue
        compiled += 1
        try:
            py_compile.compile(str(path), doraise=True)
        except (py_compile.PyCompileError, SyntaxError, OSError) as exc:
            errors.append((path, str(exc)))
    return compiled, errors


def _drain_stream(stream, max_bytes: int = 8192) -> str:
    if stream is None:
        return ""
    try:
        if getattr(stream, "closed", False):
            return ""
        data = stream.read()
    except (OSError, ValueError):
        return ""
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    else:
        text = str(data or "")
    return text[-max_bytes:].strip()


def safe_shutdown_process(process: subprocess.Popen | None, *, timeout: float = 5.0) -> tuple[int | None, str]:
    """安全终止子进程并回收退出码与剩余 stderr。"""
    if process is None:
        return None, ""
    stderr_text = ""
    try:
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                _, err = process.communicate(timeout=timeout)
                if err:
                    stderr_text = (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))[-8192:].strip()
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    _, err = process.communicate(timeout=max(1.0, min(timeout, 3.0)))
                    if err:
                        stderr_text = (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))[-8192:].strip()
                except (subprocess.TimeoutExpired, OSError, ValueError):
                    pass
        else:
            stderr_text = _drain_stream(getattr(process, "stderr", None))
    finally:
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    return process.poll(), stderr_text


def safe_shutdown_thread(server_thread: threading.Thread | None, *, timeout: float = 5.0) -> None:
    """安全通知服务线程退出并等待 join，防止守护线程被主进程直接截断。"""
    if server_thread is None:
        return
    stop = getattr(server_thread, "stop", None)
    if callable(stop):
        try:
            stop()
        except Exception:  # noqa: BLE001 - 清理路径不可再抛二次异常
            pass
    if server_thread.is_alive():
        server_thread.join(timeout=timeout)


def wait_for_gateway_ready(
    base_url: str,
    *,
    check_health: Callable[[str], bool],
    timeout: float = 10.0,
    poll_interval: float = 0.1,
    process: subprocess.Popen | None = None,
    server_thread: threading.Thread | None = None,
    get_stderr: Callable[[], str] | None = None,
    get_error: Callable[[], BaseException | str | None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> StartupResult:
    """等待网关健康就绪；失败或超时时绝不格式化空的 ready_ms，先收集诊断再安全回收资源。"""
    started_at = clock_fn()
    deadline = started_at + max(0.0, timeout)

    while True:
        if process is not None and process.poll() is not None:
            exit_code, drained = safe_shutdown_process(process)
            stderr = (get_stderr() if get_stderr else "") or drained
            raw_err = get_error() if get_error else None
            err_msg = str(raw_err) if raw_err is not None else f"Gateway process exited prematurely with code {exit_code}"
            status = classify_startup_failure(exit_code=exit_code, stderr=stderr, error=raw_err or err_msg)
            return StartupResult(
                status=status,
                ready_ms=None,
                exit_code=exit_code,
                stderr=stderr,
                error=err_msg,
                reason_key=normalize_reason_key(status, exit_code=exit_code, error=err_msg, stderr=stderr),
            )

        if server_thread is not None and not server_thread.is_alive():
            raw_err = (get_error() if get_error else None) or getattr(server_thread, "error", None)
            exit_code = getattr(server_thread, "exit_code", None)
            if exit_code is None:
                exit_code = EXIT_CONFIG_ERROR if isinstance(raw_err, ConfigError) else EXIT_ERROR
            stderr = (get_stderr() if get_stderr else "") or getattr(server_thread, "stderr_text", "")
            safe_shutdown_thread(server_thread)
            err_msg = str(raw_err) if raw_err is not None else "Gateway server thread exited before becoming ready"
            status = classify_startup_failure(exit_code=exit_code, stderr=stderr, error=raw_err or err_msg)
            return StartupResult(
                status=status,
                ready_ms=None,
                exit_code=exit_code,
                stderr=stderr,
                error=err_msg,
                reason_key=normalize_reason_key(status, exit_code=exit_code, error=err_msg, stderr=stderr),
            )

        try:
            if check_health(base_url):
                ready_ms = (clock_fn() - started_at) * 1000.0
                return StartupResult(
                    status=StartupStatus.READY,
                    ready_ms=ready_ms,
                    exit_code=None,
                    stderr="",
                    error="",
                    reason_key="",
                )
        except Exception as exc:  # noqa: BLE001 - 健康探测异常不覆盖主流程
            last_probe_error: BaseException | None = exc
        else:
            last_probe_error = None

        remaining = deadline - clock_fn()
        if remaining <= 0:
            break
        sleep_fn(min(poll_interval, remaining))

    # 超时：先收集现场（stderr、退出码、原始异常），再安全关闭子进程与线程。
    pre_stderr = get_stderr() if get_stderr else ""
    raw_err = (get_error() if get_error else None) or getattr(server_thread, "error", None)
    exit_code: int | None = None
    proc_stderr = ""
    if process is not None:
        exit_code, proc_stderr = safe_shutdown_process(process)
    if server_thread is not None:
        safe_shutdown_thread(server_thread)
        if exit_code is None:
            exit_code = getattr(server_thread, "exit_code", None)
        if not pre_stderr:
            pre_stderr = getattr(server_thread, "stderr_text", "")
        if raw_err is None:
            raw_err = getattr(server_thread, "error", None)

    stderr = pre_stderr or proc_stderr
    if raw_err is not None:
        err_msg = str(raw_err)
    elif last_probe_error is not None:
        err_msg = f"Gateway did not become ready within {timeout:.1f}s ({type(last_probe_error).__name__}: {last_probe_error})"
    else:
        err_msg = f"Gateway did not become ready within {timeout:.1f}s"

    status = classify_startup_failure(exit_code=exit_code, stderr=stderr, error=raw_err or err_msg)
    return StartupResult(
        status=status,
        ready_ms=None,
        exit_code=exit_code,
        stderr=stderr,
        error=err_msg,
        reason_key=normalize_reason_key(status, exit_code=exit_code, error=err_msg, stderr=stderr),
    )


@dataclass(frozen=True)
class RoundRecord:
    round_index: int
    status: StartupStatus
    ready_ms: float | None
    exit_code: int | None
    reason_key: str
    error: str
    stderr: str


@dataclass
class RetryRunReport:
    final_status: StartupStatus
    rounds: list[RoundRecord] = field(default_factory=list)
    stopped_reason: str = ""

    @property
    def attempts(self) -> int:
        return len(self.rounds)

    @property
    def last_result(self) -> RoundRecord | None:
        return self.rounds[-1] if self.rounds else None


class BoundedRetryRunner:
    """有界、分状态、限频率的启动/探测重试器。

    - CONFIG_ERROR：永久失败，0 重试，立即终止；
    - READY / ROUND_COMPLETE：成功/轮次结束，立即终止；
    - STARTUP_FAILED / TRANSIENT_ERROR：按同一失败原因限次 + 总次数封顶 + 退避限频。
    """

    def __init__(
        self,
        *,
        max_attempts_per_reason: int = 3,
        max_total_attempts: int = 5,
        base_delay: float = 0.5,
        max_delay: float = 5.0,
        min_interval: float = 0.2,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ):
        self.max_attempts_per_reason = max(1, max_attempts_per_reason)
        self.max_total_attempts = max(1, max_total_attempts)
        self.base_delay = max(0.0, base_delay)
        self.max_delay = max(self.base_delay, max_delay)
        self.min_interval = max(0.0, min_interval)
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.logger = logger or logging.getLogger("gateway.startup")

    def run(self, attempt_fn: Callable[[int], StartupResult]) -> RetryRunReport:
        rounds: list[RoundRecord] = []
        reason_counts: dict[str, int] = {}
        last_attempt_at: float | None = None

        for round_index in range(1, self.max_total_attempts + 1):
            if last_attempt_at is not None and self.min_interval > 0:
                elapsed = self.clock_fn() - last_attempt_at
                if elapsed < self.min_interval:
                    self.sleep_fn(self.min_interval - elapsed)
            last_attempt_at = self.clock_fn()

            result = attempt_fn(round_index)
            reason_key = result.reason_key or normalize_reason_key(
                result.status,
                exit_code=result.exit_code,
                error=result.error,
                stderr=result.stderr,
            )
            record = RoundRecord(
                round_index=round_index,
                status=result.status,
                ready_ms=result.ready_ms,
                exit_code=result.exit_code,
                reason_key=reason_key,
                error=result.error,
                stderr=result.stderr,
            )
            rounds.append(record)
            self.logger.info(
                "round=%d status=%s ready=%s exit_code=%s reason=%s",
                round_index,
                result.status.value,
                result.format_ready_ms(),
                result.exit_code,
                reason_key,
            )

            if result.status in (StartupStatus.READY, StartupStatus.ROUND_COMPLETE):
                return RetryRunReport(
                    final_status=result.status,
                    rounds=rounds,
                    stopped_reason=result.status.value,
                )

            if result.status == StartupStatus.CONFIG_ERROR:
                self.logger.error(
                    "Aborting startup retries due to permanent config error:\n%s",
                    result.format_diagnostics(),
                )
                return RetryRunReport(
                    final_status=StartupStatus.CONFIG_ERROR,
                    rounds=rounds,
                    stopped_reason="permanent_config_error",
                )

            reason_counts[reason_key] = reason_counts.get(reason_key, 0) + 1
            same_reason_count = reason_counts[reason_key]
            if same_reason_count >= self.max_attempts_per_reason:
                self.logger.error(
                    "Retry cap reached (%d/%d) for same failure reason %s:\n%s",
                    same_reason_count,
                    self.max_attempts_per_reason,
                    reason_key,
                    result.format_diagnostics(),
                )
                return RetryRunReport(
                    final_status=result.status,
                    rounds=rounds,
                    stopped_reason=f"reason_retry_limit_reached:{same_reason_count}",
                )

            if round_index >= self.max_total_attempts:
                self.logger.error(
                    "Total startup retry cap reached (%d/%d):\n%s",
                    round_index,
                    self.max_total_attempts,
                    result.format_diagnostics(),
                )
                return RetryRunReport(
                    final_status=result.status,
                    rounds=rounds,
                    stopped_reason=f"total_retry_limit_reached:{round_index}",
                )

            delay = min(self.max_delay, self.base_delay * (2 ** (same_reason_count - 1)))
            if delay > 0:
                self.sleep_fn(delay)

        final = rounds[-1].status if rounds else StartupStatus.STARTUP_FAILED
        return RetryRunReport(final_status=final, rounds=rounds, stopped_reason="exhausted")
