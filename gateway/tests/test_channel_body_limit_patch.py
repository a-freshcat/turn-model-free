"""内层插件网关请求体上限补丁：锚点唯一性、幂等性、语法自检。

`pack.js` 是三百万字节的单文件产物，`BODY_LIMIT` 写死成 16 MiB，而本网关
（`RequestLimitsMiddleware`）默认 32 MiB。两层不一致时，长会话请求会在内层
被 `request2.destroy()` 断链，外层只看到 ReadError（表现为 DSH 的 503）。

补丁脚本 `gateway/scripts/patch-channel-body-limit.mjs` 负责把内层上限改成
读 `GATEWAY_MAX_REQUEST_BYTES`（默认 32 MiB），并让超限正常回 413。

这组测试用**形状正确的最小夹具**跑真实脚本，锁住两件最容易坏的事：锚点漂移
和重复打补丁。
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "gateway" / "scripts" / "patch-channel-body-limit.mjs"

# 夹具：三个锚点各自的最小上下文。脚本按原文精确匹配，缩进/换行必须一致。
FIXTURE = '''// vendor/channel-pack/src/openai-gateway/server.ts
var BODY_LIMIT = 16 * 1024 * 1024;
var defaultLogger = {
  info: (message2) => console.info(message2)
};
function readJson(request2, signal) {
  return new Promise((resolve2, reject) => {
    const chunks = [];
    let size = 0;
    const abort = () => reject(new OpenAiGatewayError("request was aborted", 499, "aborted", "aborted"));
    signal.addEventListener("abort", abort, { once: true });
    request2.on("data", (chunk) => {
      const data = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      size += data.length;
      if (size > BODY_LIMIT) {
        reject(new OpenAiGatewayError("request body is too large", 413, "invalid_request_error", "request_too_large"));
        request2.destroy();
        return;
      }
      chunks.push(data);
    });
    request2.on("error", reject);
    request2.on("end", () => {
      signal.removeEventListener("abort", abort);
      try {
        const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("body must be an object");
        resolve2(value);
      } catch {
        reject(new OpenAiGatewayError("request body must be valid JSON"));
      }
    });
  });
}
function authorized(request2, key) {
  return false;
}
'''


def node_available():
    return shutil.which("node") is not None


@unittest.skipUnless(node_available(), "需要 node 才能跑补丁脚本")
class ChannelBodyLimitPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.pack = Path(self.temp.name) / "pack.js"
        # newline="\n" 必须显式给：Windows 文本模式会把 \n 写成 \r\n，
        # 而原版 pack.js 是 LF，锚点就会匹配不上（夹具问题，不是补丁问题）。
        self.pack.write_text(FIXTURE, encoding="utf-8", newline="\n")

    def tearDown(self):
        self.temp.cleanup()

    def run_patch(self, *args):
        env = {**os.environ, "DSH_PACK_FILE": str(self.pack)}
        return subprocess.run(
            ["node", str(SCRIPT), *args],
            capture_output=True, text=True, env=env, encoding="utf-8",
            timeout=120,
        )

    def test_patches_body_limit_and_keeps_syntax_valid(self):
        done = self.run_patch()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        text = self.pack.read_text(encoding="utf-8")

        # 1) BODY_LIMIT 改为读环境变量、默认 32 MiB
        self.assertIn("GATEWAY_MAX_REQUEST_BYTES", text)
        self.assertIn("configuredBodyBytes", text)
        self.assertIn("32 * 1024 * 1024;", text)
        self.assertNotIn("var BODY_LIMIT = 16 * 1024 * 1024;", text)

        # 2) 超限不再销毁 socket，而是排空后回 413
        self.assertNotIn("request2.destroy();", text)
        self.assertIn("chunks.length = 0;", text)
        self.assertIn("request body is too large", text)
        # 排空 + 结束前早退两处
        self.assertEqual(text.count("if (size > BODY_LIMIT) return;"), 2)

        # 语法必须仍然合法（脚本自己也做过一次 --check，这里独立再验）。
        checked = subprocess.run(["node", "--check", str(self.pack)],
                                 capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_second_run_is_idempotent(self):
        self.assertEqual(self.run_patch().returncode, 0)
        after_first = self.pack.read_text(encoding="utf-8")
        again = self.run_patch()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("已打过", again.stdout)
        self.assertEqual(self.pack.read_text(encoding="utf-8"), after_first,
                         "重复执行不该再改文件")

    def test_crlf_source_is_patched(self):
        """原版 pack.js 是 CRLF；补丁必须按源的换行符匹配，而不是只认 LF。"""
        self.pack.write_bytes(FIXTURE.replace("\n", "\r\n").encode("utf-8"))
        done = self.run_patch()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        data = self.pack.read_bytes()
        self.assertIn(b"configuredBodyBytes", data)
        # 仍是 CRLF（没有把缩进混成 LF/CRLF 混杂）。
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))

    def test_missing_anchor_fails_without_writing(self):
        """锚点漂移必须整体失败，不能留下半打的文件。"""
        self.pack.write_text(FIXTURE.replace(
            "request2.destroy();", "request2.end();"), encoding="utf-8", newline="\n")
        before = self.pack.read_text(encoding="utf-8")
        done = self.run_patch()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("放弃", done.stderr)
        self.assertEqual(self.pack.read_text(encoding="utf-8"), before)

    def test_dry_run_does_not_touch_the_file(self):
        before = self.pack.read_text(encoding="utf-8")
        done = self.run_patch("--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pack.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
