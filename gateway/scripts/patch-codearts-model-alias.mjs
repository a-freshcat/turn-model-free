#!/usr/bin/env node
/**
 * v1.5.8-dev1：修复 codearts 模型名后缀被剥掉后无法还原（别名映射）。
 *
 * ══ 问题 ══════════════════════════════════════════════════════════════════
 *
 * pack.js:31301 的 `normalizeModelId()` 会把上游 model_id 结尾的
 * 「-MMDD」版本日期后缀剥掉，用于给客户端一个稳定别名：
 *
 *     deepseek-v4.1-flash-1017  →  deepseek-v4.1-flash
 *     deepseek-v4-pro-0813      →  deepseek-v4-pro
 *
 * 但它**只做了展示侧转换，没有反向映射**。`/v1/models` 对外输出剥过的名字，
 * 聊天时把 options.model 原样发给上游，而上游只认带后缀的完整 ID：
 *
 *     请求 model=deepseek-v4.1-flash        → 502「您当前无权调用该模型」
 *     请求 model=deepseek-v4.1-flash-1017   → 200 正常
 *
 * 任何按 /v1/models 发请求的客户端（不止 DSH，别的应用也一样）都会踩这个坑。
 * 这也是「别的应用调用 API 时 codearts 尾号没加 1017」的直接原因。
 *
 * ══ 修法（方案②：双向映射）══════════════════════════════════════════════
 *
 * 1. 新增模块级 Map：别名 → 上游真实 ID
 * 2. 发现阶段（parseModelInfo）一旦发生剥离，就登记这条映射
 * 3. 请求阶段（codearts stream）用别名查表还原成真实 ID
 * 4. 映射持久化到模型缓存旁边，进程重启后仍有效
 * 5. 找不到映射时原样透传（旧行为，不会更糟）
 *
 * 收益：
 *   · /v1/models 保持简洁别名（客户端配置不会因上游换版本而失效）
 *   · 实际请求发真名（能真正调通）
 *   · 上游换版本时只需重新发现，别名不变，客户端无感
 *
 * 用法：
 *     node patch-codearts-model-alias.mjs --check
 *     node patch-codearts-model-alias.mjs
 *     node patch-codearts-model-alias.mjs --revert
 */

import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import crypto from 'node:crypto'

const PACK = process.env.DSH_PACK_TARGET || path.join(
  process.env.USERPROFILE,
  'Documents/ChatGPT/plugin_antigravity/vendor/channel-pack/pack.js'
)

const MARK = 'codearts-model-alias'

// ── 1. 新增映射表与读写函数（插在 normalizeModelId 之前）───────────────
const OLD_NORMALIZE = `function normalizeModelId(id) {
  if (id.length > 5) {
    const suffix = id.slice(-5);
    if (suffix.startsWith("-") && /^\\d{4}$/.test(suffix.slice(1))) {
      return id.slice(0, -5);
    }
  }
  return id;
}`

const NEW_NORMALIZE = `// ${MARK}：别名 → 上游真实 model_id 的双向映射。
//
// normalizeModelId() 会把 "deepseek-v4.1-flash-1017" 剥成
// "deepseek-v4.1-flash" 作为对外别名。但上游只认带后缀的完整 ID，
// 只剥不还就会让所有按 /v1/models 发请求的客户端拿到「无权调用该模型」。
//
// 这里在发现阶段登记别名→真名，请求阶段再还原。Map 随进程存活，
// 同时落盘到模型缓存旁，重启后仍有效。
var codeartsModelAliases = /* @__PURE__ */ new Map();
function codeartsAliasCachePath() {
  const base = modelsCachePath();
  if (base === void 0) return void 0;
  return base.replace(/\\.json$/, "") + "-aliases.json";
}
function loadCodeartsModelAliases() {
  if (codeartsModelAliases.size > 0) return codeartsModelAliases;
  const path2 = codeartsAliasCachePath();
  if (path2 === void 0) return codeartsModelAliases;
  try {
    if (!existsSync3(path2)) return codeartsModelAliases;
    const raw = JSON.parse(readFileSync3(path2, "utf-8"));
    if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return codeartsModelAliases;
    for (const [alias, upstream] of Object.entries(raw)) {
      if (typeof alias === "string" && alias.length > 0 && typeof upstream === "string" && upstream.length > 0 && alias !== upstream) {
        codeartsModelAliases.set(alias, upstream);
      }
    }
  } catch {
  }
  return codeartsModelAliases;
}
function rememberCodeartsModelAlias(alias, upstream) {
  if (typeof alias !== "string" || typeof upstream !== "string") return;
  if (alias.length === 0 || upstream.length === 0 || alias === upstream) return;
  loadCodeartsModelAliases();
  if (codeartsModelAliases.get(alias) === upstream) return;
  codeartsModelAliases.set(alias, upstream);
  const path2 = codeartsAliasCachePath();
  if (path2 === void 0) return;
  const dir = path2.slice(0, path2.lastIndexOf("/"));
  try {
    mkdirSync3(dir, { recursive: true });
    const obj = {};
    for (const [k, v] of codeartsModelAliases) obj[k] = v;
    const tmp = path2 + ".tmp";
    writeFileSync3(tmp, JSON.stringify(obj), "utf-8");
    renameSync3(tmp, path2);
  } catch {
  }
}
/**
 * 把对外别名还原成上游真实 model_id。
 * 查不到映射时原样返回（保持旧行为，不会更糟）。
 */
function resolveCodeartsUpstreamModel(model) {
  if (typeof model !== "string" || model.length === 0) return model;
  const aliases = loadCodeartsModelAliases();
  const exact = aliases.get(model);
  if (exact !== void 0) return exact;
  // 大小写不敏感兜底：模型 ID 在上游区分大小写，但客户端可能写成小写
  const lower = model.toLowerCase();
  for (const [alias, upstream] of aliases) {
    if (alias.toLowerCase() === lower) return upstream;
  }
  return model;
}

function normalizeModelId(id) {
  if (id.length > 5) {
    const suffix = id.slice(-5);
    if (suffix.startsWith("-") && /^\\d{4}$/.test(suffix.slice(1))) {
      return id.slice(0, -5);
    }
  }
  return id;
}`

// ── 2. 发现阶段登记映射 ─────────────────────────────────────────────────
const OLD_PARSE = `function parseModelInfo(m, seen) {
  const rawId = m["model_id"];
  if (typeof rawId !== "string" || rawId.length === 0) return void 0;
  const id = normalizeModelId(rawId);
  if (id.includes("-VL-") || id.endsWith("-VL")) return void 0;`

const NEW_PARSE = `function parseModelInfo(m, seen) {
  const rawId = m["model_id"];
  if (typeof rawId !== "string" || rawId.length === 0) return void 0;
  const id = normalizeModelId(rawId);
  // ${MARK}：剥掉后缀时登记别名→真名，供请求阶段还原
  if (id !== rawId) rememberCodeartsModelAlias(id, rawId);
  if (id.includes("-VL-") || id.endsWith("-VL")) return void 0;`

// ── 3. 请求阶段还原 ─────────────────────────────────────────────────────
const OLD_BODY = `    let body = JSON.stringify({
      model: options.model,
      messages,
      stream: true,`

const NEW_BODY = `    // ${MARK}：把对外别名还原成上游真实 model_id。
    // /v1/models 暴露的是剥掉版本后缀的别名（如 deepseek-v4.1-flash），
    // 而上游只认 deepseek-v4.1-flash-1017。查不到映射时原样透传。
    const upstreamModel = resolveCodeartsUpstreamModel(options.model);
    let body = JSON.stringify({
      model: upstreamModel,
      messages,
      stream: true,`

// ── 4. benefit 判定也要用真名 ────────────────────────────────────────────
const OLD_BENEFIT = `    const isBenefitModel = isCodeArtsBenefitModel(options.model);`

const NEW_BENEFIT = `    // ${MARK}：福利判定同样按上游真名查，否则剥过名的福利模型会漏掉
    // maas_type: benefit 头，上游回 InferHub.002002009.404。
    const isBenefitModel = isCodeArtsBenefitModel(upstreamModel) ||
      isCodeArtsBenefitModel(options.model);`

const PATCHES = [
  ['映射表与读写函数', OLD_NORMALIZE, NEW_NORMALIZE],
  ['发现阶段登记', OLD_PARSE, NEW_PARSE],
  ['请求阶段还原', OLD_BODY, NEW_BODY],
  ['福利判定用真名', OLD_BENEFIT, NEW_BENEFIT],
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

  const applied = PATCHES.filter(([, , newStr]) => text.includes(newStr.slice(0, 60)))
  const pending = PATCHES.filter(([, oldStr]) => text.includes(nl(oldStr)) || text.includes(oldStr))

  if (mode === '--check') {
    console.log(`pack.js: ${PACK}`)
    console.log(`  sha256[:16] = ${sha(PACK)}`)
    for (const [label, oldStr, newStr] of PATCHES) {
      const done = text.includes(nl(newStr)) || text.includes(newStr)
      const anchor = text.includes(nl(oldStr)) || text.includes(oldStr)
      console.log(`  ${done ? '✓' : '✗'} ${label}${done ? '' : (anchor ? '（锚点可匹配）' : '（锚点缺失）')}`)
    }
    const ok = PATCHES.every(([, , newStr]) => text.includes(nl(newStr)) || text.includes(newStr))
    console.log(`\n结论：${ok ? '已修复' : '尚未修复'}`)
    process.exit(ok ? 0 : 1)
  }

  if (mode === '--revert') {
    const backups = fs.readdirSync(path.dirname(PACK))
      .filter((f) => f.startsWith('pack.js.calias-') && f.endsWith('.bak'))
      .sort()
    if (backups.length === 0) {
      console.error('✗ 没有备份')
      process.exit(1)
    }
    fs.copyFileSync(path.join(path.dirname(PACK), backups[backups.length - 1]), PACK)
    console.log(`✓ 已回滚（${backups[backups.length - 1]}）`)
    process.exit(0)
  }

  // ── 应用 ──
  const changed = []
  for (const [label, oldStr, newStr] of PATCHES) {
    if (text.includes(nl(newStr))) {
      console.log(`  = ${label}  已在位`)
      continue
    }
    const target = text.includes(nl(oldStr)) ? nl(oldStr) : oldStr
    const replacement = text.includes(nl(oldStr)) ? nl(newStr) : newStr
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
  fs.copyFileSync(PACK, `${PACK}.calias-${stamp}.bak`)
  fs.writeFileSync(PACK, text, 'utf8')
  console.log(`\n✓ 已写入 ${PACK}`)
  console.log(`  备份: pack.js.calias-${stamp}.bak`)
  console.log('\n下一步：重启网关，用 deepseek-v4.1-flash（别名）验证能否调通')
}

main()
