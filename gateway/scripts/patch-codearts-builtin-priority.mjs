#!/usr/bin/env node
/**
 * v1.5.8-dev1 修正：benefit 判定要让「内置模型」优先于硬编码回退列表。
 *
 * ══ 问题 ══════════════════════════════════════════════════════════════════
 *
 * `isCodeArtsBenefitModel()` 的判定顺序：
 *   1. benefitMemoryCache（发现阶段从 opengw 福利目录拿到的 id 列表）
 *   2. CODEARTS_BENEFIT_FALLBACK = ["glm-5.3-flash", "deepseek-v4.1-flash"]
 *
 * 当账号的福利网关关闭时（benefit-gateway-config 返回 enabled:false），
 * 福利目录为空，benefitMemoryCache 不写入，于是**永远落到硬编码回退列表**。
 *
 * 而 `deepseek-v4.1-flash` 同时在：
 *   · CODEARTS_BENEFIT_FALLBACK（福利回退）
 *   · /v1/model/builtin 内置列表（真名 deepseek-v4.1-flash-1017）
 *
 * 结果：内置模型被误判为福利模型，请求被加上 `maas_type: benefit` 头，
 * 上游按福利路由查不到 → APIG.0101 / InferHub 各类 404。
 *
 * 实测（2026-12-04）：
 *   model=deepseek-v4.1-flash-1017 + maas_type:benefit → APIG.0101 404
 *   model=deepseek-v4.1-flash-1017 无该头            → 200 正常
 *
 * ══ 修法 ══════════════════════════════════════════════════════════════════
 *
 * 记录「内置模型集合」，判定时内置优先：
 *   1. 内置集合里有 → 不是福利（内置模型不需要 maas_type）
 *   2. benefitMemoryCache 有 → 是福利（发现结果说了算）
 *   3. 都不在 → 回退硬编码列表（保持旧行为兜底）
 *
 * 同时把内置集合也持久化，重启后仍有效。
 */

import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import crypto from 'node:crypto'

const PACK = process.env.DSH_PACK_TARGET || path.join(
  process.env.USERPROFILE,
  'Documents/ChatGPT/plugin_antigravity/vendor/channel-pack/pack.js'
)

const MARK = 'codearts-builtin-priority'

// ── 1. 新增内置集合与判定函数（挂在别名代码之后）──────────────────────
const OLD_ANCHOR = `function normalizeModelId(id) {
  if (id.length > 5) {`

const NEW_ANCHOR = `// ${MARK}：内置模型集合。
// 同一个 id 可能既在 CODEARTS_BENEFIT_FALLBACK 里、又是上游内置模型
// （实测 deepseek-v4.1-flash 就是这种）。福利网关关闭时 benefitMemoryCache
// 为空，判定会落到硬编码回退列表 → 内置模型被误加 maas_type: benefit
// → 上游按福利路由查不到，返回 APIG.0101 / InferHub 404。
// 因此内置优先：内置集合里有的，一律不走福利路由。
var codeartsBuiltinModels = /* @__PURE__ */ new Set();
function codeartsBuiltinCachePath() {
  const base = modelsCachePath();
  if (base === void 0) return void 0;
  return base.replace(/\\.json$/, "") + "-builtin.json";
}
function loadCodeartsBuiltinModels() {
  if (codeartsBuiltinModels.size > 0) return codeartsBuiltinModels;
  const path2 = codeartsBuiltinCachePath();
  if (path2 === void 0) return codeartsBuiltinModels;
  try {
    if (!existsSync3(path2)) return codeartsBuiltinModels;
    const raw = JSON.parse(readFileSync3(path2, "utf-8"));
    if (!Array.isArray(raw)) return codeartsBuiltinModels;
    for (const id of raw) {
      if (typeof id === "string" && id.length > 0) codeartsBuiltinModels.add(id);
    }
  } catch {
  }
  return codeartsBuiltinModels;
}
function rememberCodeartsBuiltinModel(id) {
  if (typeof id !== "string" || id.length === 0) return;
  loadCodeartsBuiltinModels();
  if (codeartsBuiltinModels.has(id)) return;
  codeartsBuiltinModels.add(id);
  const path2 = codeartsBuiltinCachePath();
  if (path2 === void 0) return;
  const dir = path2.slice(0, path2.lastIndexOf("/"));
  try {
    mkdirSync3(dir, { recursive: true });
    const tmp = path2 + ".tmp";
    writeFileSync3(tmp, JSON.stringify([...codeartsBuiltinModels]), "utf-8");
    renameSync3(tmp, path2);
  } catch {
  }
}
function isCodeArtsBuiltinModel(model) {
  if (typeof model !== "string" || model.length === 0) return false;
  const set = loadCodeartsBuiltinModels();
  if (set.has(model)) return true;
  const lower = model.toLowerCase();
  for (const id of set) {
    if (id.toLowerCase() === lower) return true;
  }
  return false;
}

function normalizeModelId(id) {
  if (id.length > 5) {`

// ── 2. 判定顺序：内置优先 ───────────────────────────────────────────────
const OLD_BENEFIT_FN = `function isCodeArtsBenefitModel(model) {
  if (benefitMemoryCache === void 0) benefitMemoryCache = loadBenefitCache();
  if (benefitMemoryCache !== void 0 && benefitMemoryCache.includes(model)) return true;
  return CODEARTS_BENEFIT_FALLBACK.includes(model);
}`

const NEW_BENEFIT_FN = `function isCodeArtsBenefitModel(model) {
  // ${MARK}：内置模型优先 —— 内置模型不需要 maas_type: benefit。
  // 不做这一步的话，福利网关关闭时 deepseek-v4.1-flash 会被硬编码回退
  // 列表误判成福利模型，请求被加头后上游按福利路由查不到（APIG.0101）。
  if (isCodeArtsBuiltinModel(model)) return false;
  if (benefitMemoryCache === void 0) benefitMemoryCache = loadBenefitCache();
  if (benefitMemoryCache !== void 0 && benefitMemoryCache.includes(model)) return true;
  return CODEARTS_BENEFIT_FALLBACK.includes(model);
}`

// ── 3. 发现阶段登记内置模型 ─────────────────────────────────────────────
const OLD_BUILTIN_LOOP = `    const arr = extractJsonArray(snapText, ["builtinModels"]);
    if (arr !== void 0) {
      for (const item of arr) {
        if (typeof item === "object" && item !== null) {
          const mi = parseModelInfo(item, seen);
          if (mi) models.push(mi);
        }
      }
    }`

const NEW_BUILTIN_LOOP = `    const arr = extractJsonArray(snapText, ["builtinModels"]);
    if (arr !== void 0) {
      for (const item of arr) {
        if (typeof item === "object" && item !== null) {
          const mi = parseModelInfo(item, seen);
          if (mi) {
            // ${MARK}：登记内置模型（别名与真名都记，判定时任一命中即可）
            rememberCodeartsBuiltinModel(mi.id);
            const rawBuiltinId = typeof item["model_id"] === "string" ? item["model_id"] : "";
            if (rawBuiltinId.length > 0) rememberCodeartsBuiltinModel(rawBuiltinId);
            models.push(mi);
          }
        }
      }
    }`

const PATCHES = [
  ['内置集合与判定', OLD_ANCHOR, NEW_ANCHOR],
  ['判定顺序内置优先', OLD_BENEFIT_FN, NEW_BENEFIT_FN],
  ['发现阶段登记内置', OLD_BUILTIN_LOOP, NEW_BUILTIN_LOOP],
]

function sha(p) {
  return crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex').slice(0, 16)
}

function nl(t) {
  return t.replace(/\r?\n/g, '\r\n')
}

function main() {
  const mode = process.argv[2] ?? '--apply'

  if (!fs.existsSync(PACK)) {
    console.error(`✗ 找不到 ${PACK}`)
    process.exit(2)
  }

  let text = fs.readFileSync(PACK, 'utf8')
  const done = (s) => text.includes(nl(s)) || text.includes(s)

  if (mode === '--check') {
    console.log(`pack.js: ${PACK}`)
    console.log(`  sha256[:16] = ${sha(PACK)}`)
    for (const [label, oldStr, newStr] of PATCHES) {
      const ok = done(newStr)
      const anchor = done(oldStr)
      console.log(`  ${ok ? '✓' : '✗'} ${label}${ok ? '' : (anchor ? '（锚点可匹配）' : '（锚点缺失）')}`)
    }
    const all = PATCHES.every(([, , newStr]) => done(newStr))
    console.log(`\n结论：${all ? '已修复' : '尚未修复'}`)
    process.exit(all ? 0 : 1)
  }

  if (mode === '--revert') {
    const backups = fs.readdirSync(path.dirname(PACK))
      .filter((f) => f.startsWith('pack.js.cbuiltin-') && f.endsWith('.bak'))
      .sort()
    if (backups.length === 0) {
      console.error('✗ 没有备份')
      process.exit(1)
    }
    fs.copyFileSync(path.join(path.dirname(PACK), backups[backups.length - 1]), PACK)
    console.log(`✓ 已回滚（${backups[backups.length - 1]}）`)
    process.exit(0)
  }

  const changed = []
  for (const [label, oldStr, newStr] of PATCHES) {
    if (done(newStr)) {
      console.log(`  = ${label}  已在位`)
      continue
    }
    const useCrlf = text.includes(nl(oldStr))
    const target = useCrlf ? nl(oldStr) : oldStr
    const replacement = useCrlf ? nl(newStr) : newStr
    const count = text.split(target).length - 1
    if (count !== 1) {
      console.error(`✗ ${label} 锚点命中 ${count} 处（需恰好 1），中止`)
      process.exit(1)
    }
    text = text.replace(target, replacement)
    changed.push(label)
    console.log(`  + ${label}  已应用`)
  }

  if (changed.length === 0) {
    console.log('\n无需改动。')
    process.exit(0)
  }

  {
    // 语法自检：写临时文件后用 node --check，避免依赖 --experimental-vm-modules
    const tmpCheck = PACK + `.syntaxcheck.mjs`
    try {
      fs.writeFileSync(tmpCheck, text, `utf8`)
      const check = spawnSync(process.execPath, [`--check`, tmpCheck], { encoding: `utf8` })
      if (check.status !== 0) {
        console.error(`✗ 语法检查失败，未写入：` + (check.stderr || ``).split(`\n`).slice(0, 3).join(` `))
        process.exit(1)
      }
    } finally {
      try { fs.unlinkSync(tmpCheck) } catch {}
    }
  }

  const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
  fs.copyFileSync(PACK, `${PACK}.cbuiltin-${stamp}.bak`)
  fs.writeFileSync(PACK, text, 'utf8')
  console.log(`\n✓ 已写入 ${PACK}`)
  console.log(`  备份: pack.js.cbuiltin-${stamp}.bak`)
}

main()
