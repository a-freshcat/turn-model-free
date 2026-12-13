"""启动器必须在起服务前把内层请求体上限对齐到 32 MiB。

内层 `pack.js`（插件网关 18326）写死 16 MiB，外层网关默认 32 MiB。这个不一致
是 `503 ReadError` 的根因：内层超限直接 destroy socket，外层只看到连接被 reset。

修复靠两件事：
  1) `gateway/scripts/patch-channel-body-limit.mjs` 给用户已装的 `pack.js` 打补丁；
  2) 两个启动器（网页版 / 桌面版）在启动时调用它一次（幂等、失败不阻断）。

这组测试锁住第 2 点：调用发生在 `serve()` / 起线程之前，且是同一个幂等函数。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # gateway/


def _source(name):
    return (ROOT / name).read_text(encoding="utf-8")


class StartupWiringTests(unittest.TestCase):
    def test_patch_function_exists_and_is_idempotent_by_contract(self):
        source = _source("launch_web.py")
        self.assertIn("def ensure_channel_body_limit_patch(", source)
        # 幂等由脚本本身保证：脚本内部有「已打过」早退；这里确认启动器调用的是
        # 那个脚本，而不是自己重写一份逻辑。
        self.assertIn("patch-channel-body-limit.mjs", source)
        # 可显式跳过（给高级用户/排障留出口）。
        self.assertIn("GATEWAY_SKIP_PACK_PATCH", source)

    def test_web_launcher_calls_patch_before_serving(self):
        source = _source("launch_web.py")
        call = source.index("ensure_channel_body_limit_patch()")
        serve = source.index("asyncio.run(serve(")
        self.assertLess(call, serve, "补丁必须在起服务之前应用")

    def test_desktop_launcher_imports_and_calls_patch(self):
        source = _source("launch_desktop.py")
        # 从 launch_web 复用同一实现，不另写一份。
        self.assertIn("ensure_channel_body_limit_patch", source)
        tree = ast.parse(source)
        imported = any(
            isinstance(node, ast.ImportFrom) and node.module == "launch_web"
            and any(alias.name == "ensure_channel_body_limit_patch" for alias in node.names)
            for node in ast.walk(tree)
        )
        self.assertTrue(imported, "桌面启动器应从 launch_web 导入该函数")
        # main() 里必须真的调了一次。
        main_fn = next(n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef) and n.name == "main")
        called = any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "ensure_channel_body_limit_patch"
            for n in ast.walk(main_fn)
        )
        self.assertTrue(called, "桌面启动器 main() 必须调用该函数")

    def test_patch_failure_is_non_fatal(self):
        """找不到 node / pack.js 时补丁必须安静跳过，不能阻断启动。"""
        source = _source("launch_web.py")
        fn = source[source.index("def ensure_channel_body_limit_patch("):]
        fn = fn[:fn.index("\n\ndef ")]
        # 没有 node 直接 return（不 raise）。
        self.assertIn("if not node:", fn)
        # 子进程异常被吞掉。
        self.assertIn("except (OSError, subprocess.SubprocessError):", fn)
        self.assertNotIn("raise", fn.replace("raise OSError", ""))


if __name__ == "__main__":
    unittest.main()
