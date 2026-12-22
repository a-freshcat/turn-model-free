"""Python 启动链路 4 项修复与 P0/P1 性能优化回归测试。

覆盖范围：
1. 全仓活跃 Python 文件无非法语法（含 `from ... import ... if ... else ...`）且全部通过 py_compile；
2. accounts.json 配置错误输出清晰字段路径与真实原因（含根级错误），绝不泄露敏感凭据，
   且配置无效时启动脚本立即以 EXIT_CONFIG_ERROR 终止；
3. ready_ms 为空（超时或进程/线程提前退出）时先输出 stderr、退出码与原始异常，
   安全清理子进程与线程，绝不触发 NoneType.__format__ 二次异常；
4. 有界失败重试：明确区分 5 种状态，配置错误 0 重试，同类失败限次限频并在达上限后退出，
   PackBridge 熔断防止后台无限拉起子进程；
5. P0/P1 性能优化回归：PluginGateway 持久回环连接池、CredentialStore mtime 缓存、
   tencent_guard 快速路径、main.py 轻量 JSON 校验、Node/Launcher 内存上限与注册表短路。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge_client import BridgeError, PackBridge
from config import ConfigError, load_settings
from credential_store import CredentialStore
from main import _validate_json_values
from plugin_gateway import PluginGateway
from startup_guard import (
    BoundedRetryRunner,
    EXIT_CONFIG_ERROR,
    StartupResult,
    StartupStatus,
    classify_startup_failure,
    compile_python_tree,
    wait_for_gateway_ready,
)
from tencent_guard import scrub_messages


class SyntaxAndCompileTests(unittest.TestCase):
    def test_no_illegal_conditional_import_in_active_python_files(self):
        pattern = re.compile(r"^\s*from\s+\S+\s+import\s+.+\s+if\s+.+\s+else\s+", re.M)
        skip = {".venv", ".vendor", ".release", ".git", ".pytest_cache", "node_modules", "__pycache__"}
        offenders: list[str] = []
        for path in ROOT.rglob("*.py"):
            rel = path.relative_to(ROOT)
            if any(part in skip or part.startswith(".gateway-update-") for part in rel.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if pattern.search(text):
                offenders.append(str(rel))
        self.assertEqual(offenders, [], f"发现非法条件导入语法：{offenders}")

    def test_all_active_python_files_pass_py_compile(self):
        compiled, errors = compile_python_tree(ROOT)
        self.assertGreater(compiled, 20)
        self.assertEqual(errors, [], f"py_compile 存在编译失败：{errors}")


class AccountConfigErrorTests(unittest.TestCase):
    def _load_from_text(self, raw_text: str):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(raw_text, encoding="utf-8")
            with patch.dict(os.environ, {"GATEWAY_ACCOUNTS": str(path)}):
                return load_settings()

    def test_root_pool_mixing_error_shows_actual_reason(self):
        raw = json.dumps({
            "accounts": [
                {"id": "demo1", "driver": "demo", "models": {"chat": "demo"}},
                {
                    "id": "real1", "driver": "openai",
                    "endpoint": "https://example.test/v1/chat/completions",
                    "models": {"chat": "real"}, "token": "valid-token-value",
                },
            ]
        })
        with self.assertRaises(ConfigError) as caught:
            self._load_from_text(raw)
        message = str(caught.exception)
        self.assertIn("Invalid accounts configuration", message)
        self.assertIn("<root>: demo and real accounts must be in separate pools", message)

    def test_endpoint_error_shows_field_path_and_reason(self):
        raw = json.dumps({
            "accounts": [{
                "id": "a0", "driver": "openai",
                "endpoint": "http://external.example/v1/chat/completions",
                "models": {"chat": "internal"},
            }]
        })
        with self.assertRaises(ConfigError) as caught:
            self._load_from_text(raw)
        message = str(caught.exception)
        self.assertIn("accounts.0.endpoint:", message)
        self.assertIn("endpoint must be a full HTTPS URL", message)

    def test_sensitive_values_never_leak_in_config_errors(self):
        secret_token = "sk-topsecret-token-value-99887766"
        secret_cookie = "SESSION=super-secret-cookie-value-112233"
        secret_pass = "UltraSecretPass99"

        # 1. token 含控制字符/首尾空格
        with self.assertRaises(ConfigError) as c1:
            self._load_from_text(json.dumps({
                "accounts": [{
                    "id": "a0", "driver": "openai",
                    "endpoint": "https://example.test/v1/chat/completions",
                    "models": {"chat": "m"},
                    "token": f" {secret_token} ",
                }]
            }))
        self.assertNotIn(secret_token, str(c1.exception))

        # 2. endpoint 内嵌密码
        with self.assertRaises(ConfigError) as c2:
            self._load_from_text(json.dumps({
                "accounts": [{
                    "id": "a0", "driver": "openai",
                    "endpoint": f"https://admin:{secret_pass}@example.test/v1/chat/completions",
                    "models": {"chat": "m"},
                }]
            }))
        self.assertNotIn(secret_pass, str(c2.exception))
        self.assertIn("accounts.0.endpoint:", str(c2.exception))

        # 3. 非法 JSON 语法（文件里带 cookie 与 token）
        broken_json = f'{{"accounts": [{{"token": "{secret_token}", "cookie": "{secret_cookie}"'
        with self.assertRaises(ConfigError) as c3:
            self._load_from_text(broken_json)
        msg3 = str(c3.exception)
        self.assertIn("<root>: invalid JSON syntax", msg3)
        self.assertNotIn(secret_token, msg3)
        self.assertNotIn(secret_cookie, msg3)

    def test_launch_web_aborts_immediately_with_config_error_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "accounts.json"
            bad.write_text(json.dumps({
                "accounts": [
                    {"id": "d1", "driver": "demo", "models": {"chat": "d"}},
                    {
                        "id": "r1", "driver": "openai",
                        "endpoint": "https://example.test/v1/chat/completions",
                        "models": {"chat": "r"},
                    },
                ]
            }), encoding="utf-8")
            env = dict(os.environ)
            env["GATEWAY_ACCOUNTS"] = str(bad)
            env["GATEWAY_API_KEY"] = "test-config-abort-key"
            env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{ROOT / '.vendor'}"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "launch_web.py"), "--real", "--no-browser", "--port", "18991"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, cwd=str(ROOT), timeout=15,
            )
            self.assertEqual(proc.returncode, EXIT_CONFIG_ERROR)
            self.assertIn("<root>: demo and real accounts must be in separate pools", proc.stderr)
            self.assertNotIn("Mode:", proc.stdout)


class StartupReadyAndShutdownTests(unittest.TestCase):
    def test_ready_timeout_outputs_stderr_exit_code_and_never_formats_none(self):
        script = (
            "import sys, time\n"
            "sys.stderr.write('simulated gateway boot hang stderr\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            result = wait_for_gateway_ready(
                "http://127.0.0.1:18992",
                check_health=lambda _: False,
                timeout=0.35,
                poll_interval=0.05,
                process=proc,
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)

        self.assertEqual(result.status, StartupStatus.STARTUP_FAILED)
        self.assertIsNone(result.ready_ms)
        self.assertEqual(result.format_ready_ms(), "N/A")
        self.assertIsNotNone(proc.poll(), "超时后子进程必须被安全关闭")
        diagnostics = result.format_diagnostics()
        self.assertIn("simulated gateway boot hang stderr", diagnostics)
        self.assertIn("Process exit code:", diagnostics)
        self.assertIn("Startup error:", diagnostics)
        # stderr 必须在退出码和错误摘要之前输出
        self.assertLess(diagnostics.index("Gateway stderr:"), diagnostics.index("Process exit code:"))

    def test_process_nonzero_exit_reports_stderr_and_classifies_config_error(self):
        script = (
            "import sys\n"
            "sys.stderr.write('Invalid accounts configuration (<root>: demo and real accounts must be in separate pools)\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(2)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        started = time.perf_counter()
        result = wait_for_gateway_ready(
            "http://127.0.0.1:18993",
            check_health=lambda _: False,
            timeout=10.0,
            poll_interval=0.05,
            process=proc,
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 3.0, "子进程提前退出必须立即返回，不能傻等 10 秒超时")
        self.assertEqual(result.status, StartupStatus.CONFIG_ERROR)
        self.assertEqual(result.exit_code, EXIT_CONFIG_ERROR)
        self.assertIsNone(result.ready_ms)
        self.assertIn("demo and real accounts must be in separate pools", result.format_diagnostics())

    def test_server_thread_early_failure_and_timeout_safely_joined(self):
        class _FakeFailingThread(threading.Thread):
            def __init__(self):
                super().__init__(daemon=True)
                self.error = ConfigError("Invalid accounts configuration (<root>: bad pool)")
                self.exit_code = EXIT_CONFIG_ERROR
                self.stderr_text = "ERROR: bad pool in accounts.json"
                self.stopped = False

            def run(self):
                return

            def stop(self):
                self.stopped = True

        t1 = _FakeFailingThread()
        t1.start()
        t1.join(timeout=2)
        res1 = wait_for_gateway_ready("http://127.0.0.1:18994", check_health=lambda _: False,
                                      timeout=5.0, poll_interval=0.05, server_thread=t1)
        self.assertEqual(res1.status, StartupStatus.CONFIG_ERROR)
        self.assertIsNone(res1.ready_ms)
        self.assertTrue(t1.stopped)
        self.assertIn("ERROR: bad pool in accounts.json", res1.format_diagnostics())

        # 超时线程必须被 stop() + join()
        stop_event = threading.Event()

        class _FakeHangingThread(threading.Thread):
            def __init__(self):
                super().__init__(daemon=True)
                self.error = None
                self.exit_code = None
                self.stderr_text = "hanging server stderr"

            def run(self):
                stop_event.wait(timeout=5.0)

            def stop(self):
                stop_event.set()

        t2 = _FakeHangingThread()
        t2.start()
        res2 = wait_for_gateway_ready("http://127.0.0.1:18995", check_health=lambda _: False,
                                      timeout=0.15, poll_interval=0.03, server_thread=t2)
        self.assertEqual(res2.status, StartupStatus.STARTUP_FAILED)
        self.assertIsNone(res2.ready_ms)
        self.assertFalse(t2.is_alive(), "超时后服务线程必须被安全关闭并 join")

    def test_ready_success_formats_ready_ms(self):
        calls = {"n": 0}

        def health(_url: str) -> bool:
            calls["n"] += 1
            return calls["n"] >= 2

        res = wait_for_gateway_ready(
            "http://127.0.0.1:18996",
            check_health=health,
            timeout=2.0,
            poll_interval=0.01,
        )
        self.assertEqual(res.status, StartupStatus.READY)
        self.assertIsNotNone(res.ready_ms)
        self.assertTrue(res.format_ready_ms().endswith(" ms"))


class BoundedRetryTests(unittest.TestCase):
    def test_classify_all_failure_kinds(self):
        self.assertEqual(
            classify_startup_failure(exit_code=EXIT_CONFIG_ERROR, stderr="anything"),
            StartupStatus.CONFIG_ERROR,
        )
        self.assertEqual(
            classify_startup_failure(exit_code=1, stderr="端口 8199 已被占用 (10048)"),
            StartupStatus.TRANSIENT_ERROR,
        )
        self.assertEqual(
            classify_startup_failure(exit_code=1, stderr="unexpected crash"),
            StartupStatus.STARTUP_FAILED,
        )

    def test_config_error_never_retries(self):
        sleeps: list[float] = []
        calls = 0

        def attempt(_idx: int) -> StartupResult:
            nonlocal calls
            calls += 1
            return StartupResult(
                status=StartupStatus.CONFIG_ERROR,
                ready_ms=None,
                exit_code=EXIT_CONFIG_ERROR,
                stderr="Invalid accounts configuration (<root>: demo and real accounts must be in separate pools)",
                error="Invalid accounts configuration",
            )

        runner = BoundedRetryRunner(
            max_attempts_per_reason=3,
            max_total_attempts=5,
            base_delay=0.5,
            sleep_fn=sleeps.append,
            logger=logging.getLogger("test.startup.config"),
        )
        report = runner.run(attempt)
        self.assertEqual(calls, 1, "配置永久错误绝不能重试")
        self.assertEqual(sleeps, [])
        self.assertEqual(report.final_status, StartupStatus.CONFIG_ERROR)
        self.assertEqual(report.stopped_reason, "permanent_config_error")
        self.assertEqual(report.attempts, 1)

    def test_same_reason_failure_hits_retry_cap_with_backoff(self):
        sleeps: list[float] = []
        now = {"t": 0.0}

        def fake_clock() -> float:
            return now["t"]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now["t"] += seconds

        runner = BoundedRetryRunner(
            max_attempts_per_reason=3,
            max_total_attempts=10,
            base_delay=0.5,
            max_delay=2.0,
            min_interval=0.2,
            sleep_fn=fake_sleep,
            clock_fn=fake_clock,
            logger=logging.getLogger("test.startup.cap"),
        )
        report = runner.run(lambda _i: StartupResult(
            status=StartupStatus.TRANSIENT_ERROR,
            ready_ms=None,
            exit_code=1,
            stderr="WinError 10048 address already in use",
            error="port busy",
        ))
        self.assertEqual(report.attempts, 3)
        self.assertEqual(report.final_status, StartupStatus.TRANSIENT_ERROR)
        self.assertEqual(report.stopped_reason, "reason_retry_limit_reached:3")
        # 3 次尝试之间应有 2 次退避等待：0.5s, 1.0s
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_round_complete_and_ready_stop_immediately(self):
        runner = BoundedRetryRunner(sleep_fn=lambda _: None)
        r_ok = runner.run(lambda _i: StartupResult(status=StartupStatus.READY, ready_ms=12.5))
        self.assertEqual(r_ok.final_status, StartupStatus.READY)
        self.assertEqual(r_ok.attempts, 1)

        r_done = runner.run(lambda _i: StartupResult(status=StartupStatus.ROUND_COMPLETE, ready_ms=None))
        self.assertEqual(r_done.final_status, StartupStatus.ROUND_COMPLETE)
        self.assertEqual(r_done.attempts, 1)


class BridgeBreakerTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_does_not_retry_permanent_missing_script(self):
        bridge = PackBridge(script=ROOT / "__nonexistent_bridge_script__.mjs")
        with self.assertRaises(BridgeError) as caught:
            await bridge.call("account.list", {"provider": "buddy"}, attempts=5)
        self.assertIn("登录桥脚本缺失", str(caught.exception))
        self.assertIsNotNone(bridge._start_permanent_error)

    async def test_bridge_breaker_stops_respawning_after_start_failure_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_script = Path(tmp) / "crash.mjs"
            bad_script.write_text("process.stderr.write('boom-startup\\n'); process.exit(1);\n", encoding="utf-8")
            bridge = PackBridge(
                script=bad_script,
                dsh_modules=tmp,
                start_timeout=5.0,
                max_start_failures=2,
                start_failure_cooldown=60.0,
            )
            spawns = 0
            real_create = asyncio.create_subprocess_exec

            async def counting_spawn(*args, **kwargs):
                nonlocal spawns
                spawns += 1
                return await real_create(*args, **kwargs)

            with patch.object(asyncio, "create_subprocess_exec", side_effect=counting_spawn):
                for _ in range(5):
                    with self.assertRaises(BridgeError):
                        await bridge.start()
            await bridge.aclose()
            # 达到 max_start_failures=2 后进入冷却熔断，第 3~5 次不再拉起任何 node 进程！
            self.assertEqual(spawns, 2)


class PerformanceOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_gateway_reuses_persistent_loopback_client(self):
        gw = PluginGateway(host="127.0.0.1", port=18997, key="A" * 43)
        c1 = gw._get_client()
        c2 = gw._get_client()
        self.assertIs(c1, c2)
        await gw.aclose()
        self.assertTrue(c1.is_closed)

        remote = PluginGateway(host="example.com", port=443, key="A" * 43)
        self.assertFalse(remote._is_loopback())
        await remote.aclose()

    def test_credential_store_caches_and_invalidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CredentialStore(Path(tmp))
            cid = "ag-" + "a" * 24
            store.save(cid, {"access_token": "tok-1", "catalog": {"m": 1}})
            # save 后已写入缓存，load 不应再触发 _dpapi 解密
            with patch.object(CredentialStore, "_dpapi", side_effect=AssertionError("should hit cache")):
                loaded = store.load(cid)
            self.assertEqual(loaded["access_token"], "tok-1")
            # 修改返回值不能污染缓存
            loaded["access_token"] = "mutated"
            with patch.object(CredentialStore, "_dpapi", side_effect=AssertionError("should hit cache")):
                loaded2 = store.load(cid)
            self.assertEqual(loaded2["access_token"], "tok-1")
            # delete 后缓存清空
            store.delete(cid)
            with self.assertRaises(FileNotFoundError):
                store.load(cid)

    def test_tencent_guard_fast_path_accuracy_and_speed(self):
        # 语义等价校验：L1/L2/L3 + 路径保护 + 全角 NFKC
        self.assertEqual(
            scrub_messages([{"role": "system", "content": "ＤｅｅｐＳｅｅｋ Ｈａｒｎｅｓｓ"}], 3)[0]["content"],
            "DSH",
        )
        text = 'You are an AI agent powered by DeepSeek Harness.\n"C:\\work\\DeepSeek Harness\\a.txt"'
        out = scrub_messages([{"role": "system", "content": text}], 2)[0]["content"]
        self.assertIn("You are an AI coding agent.", out)
        self.assertIn('"C:\\work\\DeepSeek Harness\\a.txt"', out)

        # 大上下文性能校验（300 条消息 ~1.2 MB）
        msgs = [{"role": "system", "content": "You are a helpful coding assistant working in C:\\repo\\src\\app.py."}]
        for i in range(299):
            msgs.append({
                "role": "assistant" if i % 2 == 0 else "user",
                "content": f"Step {i}: reviewed C:\\repo\\src\\module_{i}.py and verified output. " * 60,
            })
        t0 = time.perf_counter()
        scrub_messages(msgs, 2)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0, f"大上下文 L2 清洗过慢：{elapsed_ms:.1f}ms")

    def test_validate_json_values_rejects_nan_and_surrogates(self):
        _validate_json_values({"model": "x", "messages": [{"role": "user", "content": "你好"}]})
        with self.assertRaises(ValueError):
            _validate_json_values({"temperature": float("nan")})
        with self.assertRaises(ValueError):
            _validate_json_values({"temperature": float("inf")})
        with self.assertRaises(UnicodeEncodeError):
            _validate_json_values({"content": "bad \ud800 surrogate"})

    def test_node_and_launcher_safeguards_present(self):
        dsh_mod = (ROOT / "scripts" / "dsh_modules.mjs").read_text(encoding="utf-8")
        bridge = (ROOT / "scripts" / "pack_bridge.mjs").read_text(encoding="utf-8")
        gateway = (ROOT / "scripts" / "pack_gateway.mjs").read_text(encoding="utf-8")
        launcher_path = ROOT / "TurnModelFreeLauncher.cs"
        if not launcher_path.is_file():
            launcher_path = ROOT.parent / "launcher" / "TurnModelFreeLauncher.cs"
        launcher = launcher_path.read_text(encoding="utf-8")

        self.assertIn("staticInstallationLocations", dsh_mod)
        self.assertIn("MAX_LOGS", bridge)
        self.assertIn("MAX_STDERR", bridge)
        self.assertIn("DSH_OPENAI_GATEWAY_API_KEY", bridge)
        self.assertIn("TMF_BRIDGE_PARENT_PID", bridge)
        self.assertIn("TMF_BRIDGE_PARENT_PID", gateway)
        self.assertIn("MaxCapturedChars", launcher)


if __name__ == "__main__":
    unittest.main()
