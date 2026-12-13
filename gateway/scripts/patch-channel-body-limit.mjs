// 把 channel-pack 内层 OpenAI 网关的请求体上限从 16 MiB 提到 32 MiB，
// 让两层网关（DSH 入口 8199 的 RequestLimitsMiddleware + 插件网关 18326 的
// pack.js）用同一个 GATEWAY_MAX_REQUEST_BYTES，默认都是 32 MiB。
//
// 为什么要打这个补丁：
//
//   pack.js 里 `BODY_LIMIT` 被写死成 `16 * 1024 * 1024`，而 Python 侧
//   `request_limits.py` 默认 32 MiB。长会话（大量历史 + 图片）时，外层放行、
//   内层先到 16 MiB 就 `request2.destroy()` 直接销毁 socket 且不回包，外层只
//   看到「连接被 reset」，于是 `plugin_gateway.chat()` 误判成「网关没起来」，
//   最终表现成 DSH 的 `503 ReadError`。
//
// 补丁做两件事：
//   1) BODY_LIMIT 改为读 GATEWAY_MAX_REQUEST_BYTES，默认 32 MiB（与
//      RequestLimitsMiddleware 完全一致，clamp 1 KiB~128 MiB）。
//   2) 超限不再销毁 socket，而是排空剩余字节后回 413，让调用方能读到
//      `request_too_large`，而不是一个断链的 ReadError。
//
// 设计约定（与 patch-codearts-refresh.mjs 一致）：
//   * 锚点按原文精确匹配，出现次数不等于 1 就整体失败退出，绝不半打；
//   * 幂等：已经打过（含 `configuredBodyBytes`）就跳过，不重复套注释；
//   * 写入前先备份原件（`.bak-bodylimit-<时间戳>`），并做 `node --check` 语法自检；
//   * 支持 --dry-run / --check / --print。
//
// 用法：
//   node scripts/patch-channel-body-limit.mjs           应用到解析到的 pack.js
//   node scripts/patch-channel-body-limit.mjs --dry-run 只报告，不写
//   node scripts/patch-channel-body-limit.mjs --check   只校验是否已打（未打则非 0）
//   node scripts/patch-channel-body-limit.mjs --print   打印解析到的路径
//
// 源文件位置与桥一致：优先 `DSH_PACK_FILE`，其次 `DSH_PACK_PATCHED`，
// 再次 `<DSH_PACK_HOME>/vendor/channel-pack/pack.js`，最后回落到已安装插件目录。
import { existsSync, readFileSync, writeFileSync, copyFileSync, unlinkSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { homedir } from 'node:os'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')  // gateway/
const DEFAULT_PACK_HOME = path.join(
  homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-our-free-model')

function resolvePack() {
  if (process.env.DSH_PACK_FILE) return path.resolve(process.env.DSH_PACK_FILE)
  if (process.env.DSH_PACK_PATCHED) return path.resolve(process.env.DSH_PACK_PATCHED)
  const home = process.env.DSH_PACK_HOME || (existsSync(path.join(ROOT, 'vendor', 'channel-pack', 'pack.js'))
    ? ROOT
    : DEFAULT_PACK_HOME)
  return path.join(home, 'vendor', 'channel-pack', 'pack.js')
}

const PACK = resolvePack()
const DRY = process.argv.includes('--dry-run')
const CHECK = process.argv.includes('--check')
const PRINT = process.argv.includes('--print')

// 补丁独有痕迹：命中即视为「已打过」。
const MARK = 'configuredBodyBytes'

function anchors(EOL) {
  const j = (...lines) => lines.join(EOL)
  const find1 = j(
    '// vendor/channel-pack/src/openai-gateway/server.ts',
    'var BODY_LIMIT = 16 * 1024 * 1024;',
  )
  const repl1 = j(
    '// vendor/channel-pack/src/openai-gateway/server.ts',
    '// 与 RequestLimitsMiddleware 对齐：内外两层网关共用同一环境变量，默认 32 MiB。',
    '// 由 gateway/scripts/patch-channel-body-limit.mjs 应用；幂等，可用 .bak 回滚。',
    'const configuredBodyBytes = Number.parseInt(process.env.GATEWAY_MAX_REQUEST_BYTES, 10);',
    'var BODY_LIMIT = Number.isSafeInteger(configuredBodyBytes)',
    '  ? Math.max(1024, Math.min(configuredBodyBytes, 128 * 1024 * 1024))',
    '  : 32 * 1024 * 1024;',
  )
  const find2 = j(
    '    request2.on("data", (chunk) => {',
    '      const data = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);',
    '      size += data.length;',
    '      if (size > BODY_LIMIT) {',
    '        reject(new OpenAiGatewayError("request body is too large", 413, "invalid_request_error", "request_too_large"));',
    '        request2.destroy();',
    '        return;',
    '      }',
    '      chunks.push(data);',
    '    });',
  )
  const repl2 = j(
    '    request2.on("data", (chunk) => {',
    '      if (size > BODY_LIMIT) return;',
    '      const data = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);',
    '      size += data.length;',
    '      if (size > BODY_LIMIT) {',
    '        // 排空剩余字节，让调用方能读到 413 响应（不再 destroy socket）。',
    '        chunks.length = 0;',
    '        reject(new OpenAiGatewayError("request body is too large", 413, "invalid_request_error", "request_too_large"));',
    '        return;',
    '      }',
    '      chunks.push(data);',
    '    });',
  )
  const find3 = j(
    '    request2.on("error", reject);',
    '    request2.on("end", () => {',
    '      signal.removeEventListener("abort", abort);',
    '      try {',
  )
  const repl3 = j(
    '    request2.on("error", reject);',
    '    request2.on("end", () => {',
    '      signal.removeEventListener("abort", abort);',
    '      if (size > BODY_LIMIT) return;',
    '      try {',
  )
  return [
    { name: 'BODY_LIMIT 读环境变量、默认 32MiB', find: find1, replace: repl1 },
    { name: '超限不销毁 socket、排空后回 413', find: find2, replace: repl2 },
    { name: '超限后不再解析半截 body', find: find3, replace: repl3 },
  ]
}

function detectEol(text) {
  const crlf = (text.match(/\r\n/g) || []).length
  const lf = (text.match(/\n/g) || []).length
  // 纯 CRLF（每个 \n 都属于 \r\n）或混用但以 CRLF 为主 → CRLF；否则 LF。
  return crlf > 0 && crlf === lf ? '\r\n' : (crlf > lf / 2 ? '\r\n' : '\n')
}

function main() {
  if (PRINT) {
    console.log(JSON.stringify({ pack: PACK, exists: existsSync(PACK) }, null, 2))
    return
  }
  if (!existsSync(PACK)) {
    console.error(`找不到 pack.js：${PACK}`)
    console.error('设置 DSH_PACK_FILE 或 DSH_PACK_HOME 指向已安装的插件。')
    process.exit(2)
  }

  const original = readFileSync(PACK, 'utf8')
  if (original.includes(MARK)) {
    if (CHECK) {
      console.log(JSON.stringify({ ok: true, patched: true, pack: PACK }))
      return
    }
    console.log('[patch] 已打过，跳过')
    return
  }

  const EOL = detectEol(original)
  let source = original
  const applied = []
  for (const { name, find, replace } of anchors(EOL)) {
    const hits = source.split(find).length - 1
    if (hits !== 1) {
      console.error(`[patch] 「${name}」原文出现 ${hits} 次（期望 1 次），放弃。`)
      console.error('上游 pack.js 已变化，请重新核对锚点后再打。')
      process.exit(3)
    }
    source = source.replace(find, replace)
    applied.push(name)
  }

  if (source === original) {
    console.log('[patch] 无需改动')
    return
  }
  if (DRY) {
    console.log('[patch] dry-run，未写入')
    for (const line of applied) console.log('  ' + line)
    return
  }

  // 语法自检：宁可这里失败，也不要把坏文件留给运行时。
  const tmp = `${PACK}.bodylimit-check.mjs`
  writeFileSync(tmp, source, 'utf8')
  try {
    execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' })
  } catch (error) {
    console.error('[patch] 语法检查失败，未写入:', String(error?.stderr ?? error))
    process.exit(4)
  } finally {
    try { unlinkSync(tmp) } catch {}
  }

  const backup = `${PACK}.bak-bodylimit-${new Date().toISOString().replace(/[:.]/g, '-')}`
  copyFileSync(PACK, backup)
  writeFileSync(PACK, source, 'utf8')
  console.log('[patch] 已写入', PACK)
  console.log('[patch] 备份', backup)
  for (const line of applied) console.log('  ' + line)
}

main()
