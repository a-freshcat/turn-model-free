"""codearts 模型名双向映射与内置优先判定：锚点唯一性、幂等性、行为正确性。

背景（用户报障）：别的应用读 `/v1/models` 拿到 `codearts/deepseek-v4.1-flash`
（尾号被剥），按这个名字发请求就失败。两个独立缺陷叠加：

  1. `normalizeModelId()` 剥掉 `-1017` 这类版本日期后缀，只为展示，
     **没有反向映射** —— 请求阶段把剥过的名字原样发上游，上游只认完整 ID。
  2. `isCodeArtsBenefitModel()` 在福利网关关闭时落到硬编码回退列表，
     而 `deepseek-v4.1-flash` 同时是内置模型，被误判为福利模型加了
     `maas_type: benefit` 头，上游按福利路由查不到（APIG.0101）。

本测试用**形状正确的最小夹具**跑两个真实补丁脚本，而不是把逻辑抽成纯函数：
补丁改的是三百万字节的 `pack.js`，最容易坏的是锚点漂移和重复打补丁。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "gateway" / "scripts"
ALIAS_SCRIPT = SCRIPTS / "patch-codearts-model-alias.mjs"
BUILTIN_SCRIPT = SCRIPTS / "patch-codearts-builtin-priority.mjs"

NODE = shutil.which("node")
if NODE is None:
    raise unittest.SkipTest("需要 node 才能跑 pack.js 补丁测试")

# 夹具：含被改动的四处上下文，缩进与 pack.js 一致。
# `async *stream` 必须包在类里 —— 语法自检用 `node --check`，类外写生成器方法非法。
FIXTURE = '''function modelsCachePath() {
  const dir = cacheDir();
  return dir === void 0 ? void 0 : `${dir}/${CODEARTS_MODELS_CACHE_FILENAME}`;
}
function normalizeModelId(id) {
  if (id.length > 5) {
    const suffix = id.slice(-5);
    if (suffix.startsWith("-") && /^\\d{4}$/.test(suffix.slice(1))) {
      return id.slice(0, -5);
    }
  }
  return id;
}
function parseModelInfo(m, seen) {
  const rawId = m["model_id"];
  if (typeof rawId !== "string" || rawId.length === 0) return void 0;
  const id = normalizeModelId(rawId);
  if (id.includes("-VL-") || id.endsWith("-VL")) return void 0;
  const rawName = m["model_name"];
  const name2 = typeof rawName === "string" && rawName.length > 0 ? normalizeModelId(rawName) : id;
  if (seen.has(id)) return void 0;
  seen.add(id);
  return { id, name: name2 };
}
function isCodeArtsBenefitModel(model) {
  if (benefitMemoryCache === void 0) benefitMemoryCache = loadBenefitCache();
  if (benefitMemoryCache !== void 0 && benefitMemoryCache.includes(model)) return true;
  return CODEARTS_BENEFIT_FALLBACK.includes(model);
}
async function fetchCodeArtsRemoteModels(credential, fetcher = fetch) {
  const snapText = await fetchSignedGet(fetcher, SNAP_MODEL_BUILTIN_URL, ak, sk, st, {
    "Content-Type": "application/json",
    "Agent-Type": "PromptCenter",
    "X-Language": "zh-cn"
  });
  if (snapText !== void 0) {
    const arr = extractJsonArray(snapText, ["builtinModels"]);
    if (arr !== void 0) {
      for (const item of arr) {
        if (typeof item === "object" && item !== null) {
          const mi = parseModelInfo(item, seen);
          if (mi) models.push(mi);
        }
      }
    }
  }
}
export class CodeArtsAdapter {
  async *stream(options) {
    let body = JSON.stringify({
      model: options.model,
      messages,
      stream: true,
      prompt_cache_key: this.sessionId
    });
    const isBenefitModel = isCodeArtsBenefitModel(options.model);
  }
}
'''


def run_script(script: Path, target: Path, mode: str = "") -> subprocess.CompletedProcess:
    args = [NODE, str(script)]
    if mode:
        args.append(mode)
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "DSH_PACK_TARGET": str(target),
                               "PYTHONIOENCODING": "utf-8"},
                          cwd=str(script.parent))


class AliasPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.pack = Path(self.temp.name) / "pack.js"
        self.pack.write_text(FIXTURE, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_apply_is_idempotent_and_anchor_safe(self):
        """首次应用成功；第二次识别已在位不重复套。"""
        first = run_script(ALIAS_SCRIPT, self.pack)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        text1 = self.pack.read_text(encoding="utf-8")
        self.assertIn("resolveCodeartsUpstreamModel", text1)
        self.assertIn("rememberCodeartsModelAlias", text1)

        second = run_script(ALIAS_SCRIPT, self.pack)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        text2 = self.pack.read_text(encoding="utf-8")
        self.assertEqual(text1, text2, "重复应用不应改变文件")

    def test_missing_anchor_fails_loudly(self):
        """锚点缺失时必须失败退出，绝不半打。"""
        self.pack.write_text("function unrelated() {}\n", encoding="utf-8")
        result = run_script(ALIAS_SCRIPT, self.pack)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pack.read_text(encoding="utf-8"),
                         "function unrelated() {}\n", "失败时不得改动文件")

    def test_request_uses_upstream_model(self):
        """请求体必须发还原后的真名，而不是 options.model 的别名。"""
        run_script(ALIAS_SCRIPT, self.pack)
        text = self.pack.read_text(encoding="utf-8")
        self.assertIn("const upstreamModel = resolveCodeartsUpstreamModel(options.model)", text)
        self.assertIn("model: upstreamModel,", text)
        self.assertNotIn("model: options.model,", text)


class BuiltinPriorityPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.pack = Path(self.temp.name) / "pack.js"
        self.pack.write_text(FIXTURE, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_apply_is_idempotent(self):
        first = run_script(BUILTIN_SCRIPT, self.pack)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        text1 = self.pack.read_text(encoding="utf-8")
        self.assertIn("isCodeArtsBuiltinModel", text1)

        second = run_script(BUILTIN_SCRIPT, self.pack)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(text1, self.pack.read_text(encoding="utf-8"))

    def test_builtin_wins_over_fallback_list(self):
        """判定顺序：内置模型先返回 false，不被硬编码福利回退列表误伤。"""
        run_script(BUILTIN_SCRIPT, self.pack)
        text = self.pack.read_text(encoding="utf-8")
        idx_guard = text.index("if (isCodeArtsBuiltinModel(model)) return false;")
        idx_fallback = text.index("return CODEARTS_BENEFIT_FALLBACK.includes(model);")
        self.assertLess(idx_guard, idx_fallback,
                        "内置判定必须在回退列表之前")

    def test_builtin_registered_from_discovery(self):
        """发现阶段的 builtinModels 循环必须登记内置模型（别名与真名都记）。"""
        run_script(BUILTIN_SCRIPT, self.pack)
        text = self.pack.read_text(encoding="utf-8")
        self.assertIn("rememberCodeartsBuiltinModel(mi.id)", text)
        self.assertIn('rememberCodeartsBuiltinModel(rawBuiltinId)', text)


if __name__ == "__main__":
    unittest.main()
