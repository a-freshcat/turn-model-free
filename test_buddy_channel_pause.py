"""buddy 渠道校验拒绝的隔离回归用例。

对应修复：protection.py 的 buddy-pause-scope。

修复前：channel_11128 → pause('channel_verification')
        单次命中即置**全局** paused=True，所有渠道 503，落盘后重启不恢复。

修复后：channel_11128 → 3 次/60 秒阈值 → 只置 channel_paused
        全局 paused 保持 False，其它 provider 照常放行。

本文件可直接被 pytest 收集，也可 `python test_buddy_channel_pause.py` 独立跑。
"""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _install_stubs() -> None:
    """本机运行环境可能缺 httpx/starlette/anyio/failure_policy，注入轻量桩。"""
    if "httpx" not in sys.modules:
        httpx = types.ModuleType("httpx")
        httpx.AsyncClient = object
        httpx.Client = object
        sys.modules["httpx"] = httpx

    if "starlette" not in sys.modules:
        starlette = types.ModuleType("starlette")
        responses = types.ModuleType("starlette.responses")

        class JSONResponse:
            def __init__(self, *args, **kwargs):
                self.content = args[0] if args else None
                self.status_code = kwargs.get("status_code", 200)

        responses.JSONResponse = JSONResponse
        starlette.responses = responses
        sys.modules["starlette"] = starlette
        sys.modules["starlette.responses"] = responses

    if "anyio" not in sys.modules:
        anyio = types.ModuleType("anyio")

        class Lock:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Event:
            def __init__(self):
                self._flag = False

            def set(self):
                self._flag = True

            def is_set(self):
                return self._flag

        anyio.Lock = Lock
        anyio.Event = Event
        sys.modules["anyio"] = anyio

    if "failure_policy" not in sys.modules:
        fp = types.ModuleType("failure_policy")

        def is_transient_failure(reason: str) -> bool:
            return reason in (
                "plugin_transport",
                "plugin_stream_transport",
                "upstream_transient",
                "http_5xx_transient",
            )

        fp.is_transient_failure = is_transient_failure
        sys.modules["failure_policy"] = fp


_install_stubs()

from protection import DispatchProtection, ProtectionBlocked  # noqa: E402


def run_checks() -> list[tuple[str, bool, str]]:
    """返回 (检查项, 是否通过, 说明) 列表。"""
    import asyncio

    results: list[tuple[str, bool, str]] = []

    async def scenario_threshold(tmp: Path) -> None:
        guard = DispatchProtection(tmp / "threshold.json")
        for i in range(1, 3):
            await guard.observe_failure("channel_11128")
            results.append((
                f"前 {i} 次不锁渠道",
                guard.channel_paused is False and guard.paused is False,
                f"channel_paused={guard.channel_paused} paused={guard.paused}",
            ))
        await guard.observe_failure("channel_11128")
        results.append((
            "第 3 次锁 channel_paused",
            guard.channel_paused is True,
            f"channel_paused={guard.channel_paused}",
        ))
        results.append((
            "全局 paused 始终 False",
            guard.paused is False,
            f"paused={guard.paused} reason={guard.reason!r}",
        ))

    async def scenario_isolation(tmp: Path) -> None:
        guard = DispatchProtection(tmp / "isolation.json")
        for _ in range(3):
            await guard.observe_failure("channel_11128")

        blocked = None
        try:
            await guard.before_send("buddy")
        except ProtectionBlocked as exc:
            blocked = exc.code
        results.append((
            "buddy 被拦为 channel_paused",
            blocked == "channel_paused",
            f"code={blocked}",
        ))

        allowed = []
        for provider in ("codearts", "gemini_api", "qoder", None):
            try:
                await guard.before_send(provider)
                allowed.append(provider)
            except ProtectionBlocked:
                pass
        results.append((
            "其它 provider 全部放行",
            len(allowed) == 4,
            f"放行 {allowed}",
        ))

    async def scenario_codearts_unchanged(tmp: Path) -> None:
        guard = DispatchProtection(tmp / "codearts.json")
        for _ in range(3):
            await guard.observe_failure("codearts_http_403")
        results.append((
            "codearts 原行为保持",
            guard.codearts_paused is True and guard.paused is False,
            f"codearts_paused={guard.codearts_paused} paused={guard.paused}",
        ))
        results.append((
            "buddy 计数未受 codearts 影响",
            len(guard.channel_failures) == 0,
            f"channel_failures={len(guard.channel_failures)}",
        ))

    async def scenario_resume(tmp: Path) -> None:
        guard = DispatchProtection(tmp / "resume.json")
        for _ in range(3):
            await guard.observe_failure("channel_11128")
        await guard.resume()
        results.append((
            "resume 清理 channel_paused",
            guard.channel_paused is False and len(guard.channel_failures) == 0,
            f"channel_paused={guard.channel_paused} failures={len(guard.channel_failures)}",
        ))

    async def scenario_persistence(tmp: Path) -> None:
        path = tmp / "persist.json"
        guard = DispatchProtection(path)
        for _ in range(3):
            await guard.observe_failure("channel_11128")
        reloaded = DispatchProtection(path)
        results.append((
            "channel_paused 持久化",
            reloaded.channel_paused is True,
            f"reloaded.channel_paused={reloaded.channel_paused}",
        ))
        results.append((
            "全局 paused 未被写脏",
            reloaded.paused is False,
            f"reloaded.paused={reloaded.paused}",
        ))

        legacy = tmp / "legacy.json"
        legacy.write_text(
            '{"paused": false, "codearts_paused": false, "reason": "", '
            '"occurred_at": 0, "http_status": null}',
            encoding="utf-8",
        )
        old = DispatchProtection(legacy)
        results.append((
            "旧状态文件向后兼容",
            old.channel_paused is False and old.paused is False,
            f"channel_paused={old.channel_paused}",
        ))

    async def runner() -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            await scenario_threshold(tmp)
            await scenario_isolation(tmp)
            await scenario_codearts_unchanged(tmp)
            await scenario_resume(tmp)
            await scenario_persistence(tmp)

    asyncio.run(runner())
    return results


def test_buddy_channel_rejection_pauses_only_buddy() -> None:
    results = run_checks()
    failed = [(name, note) for name, ok, note in results if not ok]
    assert not failed, "失败项: " + "; ".join(f"{n} ({d})" for n, d in failed)


if __name__ == "__main__":
    import io

    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    print("=" * 74)
    print("buddy 渠道拒绝隔离回归")
    print("=" * 74)
    rows = run_checks()
    for name, ok, note in rows:
        print(f"  {'✓' if ok else '✗'} {name:32} {note}")
    passed = sum(1 for _, ok, _ in rows if ok)
    print()
    print(f"结果：{passed}/{len(rows)} 通过")
    raise SystemExit(0 if passed == len(rows) else 1)