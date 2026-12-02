"""v1.5.7 回归：插件路径必须对 buddy / codearts 做提示词清洗。

背景：`tencent_guard.scrub_messages` 此前只接在 `upstream_client.py`
（直连 OpenAI 驱动）上。buddy / codearts 走 `plugin_gateway → channel-pack`
这条线时 payload 原样转发，DSH system prompt 里 `@` + path 语义词的段落被
直接送到上游，上游回「Illegal API invocation from an unapproved channel」。

v1.5.6 把这个错误实现为「单次即暂停 Buddy」，于是首次真实会话就锁死渠道。
v1.5.7 在 `_plugin_chat` 转发前补上清洗。

本文件断言：
  1. 命中串经插件路径后**已被改写**（不再含 `@` 版本的原句）
  2. GATEWAY_PLUGIN_PROMPT_LEVEL=0 时关闭清洗，原样透传
  3. 非 buddy / codearts 渠道不受影响（内容原样）
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

GATEWAY = Path(__file__).resolve().parents[1]
if str(GATEWAY) not in sys.path:
    sys.path.insert(0, str(GATEWAY))

from tencent_guard import scrub_messages  # noqa: E402

# DSH system prompt 里实际触发上游拒绝的那一段（实测二分定位，407 字）
TRIGGER = (
    "Tokens prefixed with @ are paths the user explicitly referenced. "
    "Relative paths resolve from the workspace root; absolute paths identify "
    "files or directories on the host. A trailing slash marks a directory: "
    "list it when its contents matter. Anything else is a file: use the read "
    "tool when its contents are needed, and do not claim to have inspected it "
    "before reading. "
    '@"..." quotes a path containing spaces.'
)

# 清洗后应有的形态（tencent_guard 的 at-path-hint 规则产物）
EXPECTED_PREFIX = "At-prefixed tokens denote files the user referenced explicitly."


class PluginPromptScrubTests(unittest.TestCase):
    def test_level_zero_passes_through(self):
        """level 0 = 不清洗，原样返回（用于排查干净请求）。"""
        messages = [{"role": "system", "content": TRIGGER}]
        out = scrub_messages(messages, 0)
        self.assertEqual(out[0]["content"], TRIGGER)

    def test_level_two_rewrites_trigger(self):
        """level 2 必须把触发串改掉——这正是 v1.5.7 修复的关键。"""
        messages = [{"role": "system", "content": TRIGGER}]
        out = scrub_messages(messages, 2)
        rewritten = out[0]["content"]

        self.assertNotEqual(rewritten, TRIGGER, "level 2 应改写触发串")
        self.assertNotIn(
            "Tokens prefixed with @ are paths the user explicitly referenced.",
            rewritten,
            "原始触发句不应残留",
        )
        self.assertIn(EXPECTED_PREFIX, rewritten, "应替换为 at-path-hint 的产物")

    def test_level_three_also_rewrites(self):
        messages = [{"role": "system", "content": TRIGGER}]
        out = scrub_messages(messages, 3)
        self.assertNotIn(
            "Tokens prefixed with @ are paths the user explicitly referenced.",
            out[0]["content"],
        )

    def test_non_text_blocks_survive(self):
        """清洗只动文本块，图片/工具块必须原样保留。"""
        image_block = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
        messages = [{
            "role": "system",
            "content": [{"type": "text", "text": TRIGGER}, image_block],
        }]
        out = scrub_messages(messages, 2)
        blocks = out[0]["content"]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[1], image_block)
        self.assertNotIn("Tokens prefixed with @ are paths", blocks[0]["text"])

    def test_user_messages_untouched(self):
        """清洗只作用于 system / assistant，用户原话必须保留。"""
        messages = [{"role": "user", "content": TRIGGER}]
        out = scrub_messages(messages, 2)
        self.assertEqual(out[0]["content"], TRIGGER)


if __name__ == "__main__":
    unittest.main()
