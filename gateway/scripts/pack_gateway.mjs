// 独立进程：只装载 channel-pack 并让它启动自己的 OpenAI 兼容网关。
//
// 为什么要单独一个进程（而不是在桥里再 `apply()` 一次）：
//   pack.js 的 `apply()` 会往 cordis Context 注册服务，同一个进程注册两遍会
//   互相覆盖——凭据、账号池、RPC 端点都会指向后注册的那份。桥需要保持自己那份
//   干净，所以网关放到独立进程里，两者只通过 127.0.0.1 上的 HTTP 通信。
//
// 为什么端口由环境变量给：
//   pack.js 自己读 `DSH_OPENAI_GATEWAY_PORT`。桥传 18326，绝不传 8326——8326
//   属于 DSH 桌面端，被抢走后 DSH 会 bind 失败并静默降级。
//
// 本脚本没有 RPC 语义，只有一个职责：把网关拉起来并保持进程存活。退出由父进程
// （桥）负责——桥退出后这里 stdin 关闭，直接结束。
import { pathToFileURL } from 'node:url'
import { existsSync, readFileSync, writeFileSync, renameSync, mkdirSync } from 'node:fs'
import { homedir } from 'node:os'
import path from 'node:path'
import { dshRequire, findDshModules } from './dsh_modules.mjs'
import { wrapFreshCredentials } from './credential_sync.mjs'
import { createPureJsAttachmentStore, patchResilientAttachments } from './attachment_fallback.mjs'

const DEFAULT_PACK_HOME = path.join(
  homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-our-free-model')
const DSH_HOME = process.env.DSH_PACK_HOME || DEFAULT_PACK_HOME
const PACK = process.env.DSH_PACK_PATCHED || path.join(DSH_HOME, 'vendor', 'channel-pack', 'pack.js')
const PORT = process.env.DSH_OPENAI_GATEWAY_PORT || '18326'

function fail(message) {
  process.stderr.write(`pack_gateway: ${message}\n`)
  process.exit(1)
}

function yamlScalar(value) {
  const text = String(value ?? '').trim()
  if (text.startsWith("'") && text.endsWith("'")) return text.slice(1, -1).replace(/''/g, "'")
  if (text.startsWith('"') && text.endsWith('"')) {
    try { return JSON.parse(text) } catch { return text.slice(1, -1) }
  }
  return text
}
function yamlQuote(value) { return `'${String(value ?? '').replace(/'/g, "''")}'` }
function yamlCredentialStore(file) {
  const read = () => {
    const raw = readFileSync(file, 'utf8')
    const refs = new Map(); const lines = raw.split(/\r?\n/)
    let inRefs = false
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i]
      if (/^refs:\s*$/.test(line)) { inRefs = true; continue }
      if (inRefs && /^\S/.test(line)) break
      if (!inRefs) continue
      const match = line.match(/^\s{2}([A-Za-z0-9_]+):\s*(.*)$/)
      if (!match) continue
      const parts = [match[2]]
      while (i + 1 < lines.length) {
        const next = lines[i + 1]
        if (/^\s{2}[A-Za-z0-9_]+:\s*/.test(next) || /^\S/.test(next)) break
        i += 1
        if (next.trim()) parts.push(next.trim())
      }
      refs.set(match[1], yamlScalar(parts.join(' ')))
    }
    return { raw, refs }
  }
  const write = (refs, original) => {
    const lines = original.split(/\r?\n/)
    const start = lines.findIndex(line => /^refs:\s*$/.test(line))
    const block = ['refs:', ...[...refs.entries()].map(([key, value]) => `  ${key}: ${yamlQuote(value)}`)]
    if (start < 0) {
      writeFileSync(file, `${original.replace(/\s*$/, '')}\n${block.join('\n')}\n`, 'utf8')
      return
    }
    let end = start + 1
    while (end < lines.length && /^\s/.test(lines[end])) end += 1
    const temp = `${file}.tmf-${process.pid}-${Date.now()}`
    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(temp, [...lines.slice(0, start), ...block, ...lines.slice(end)].join('\n'), 'utf8')
    renameSync(temp, file)
  }
  return {
    async get(key) { return read().refs.get(String(key)) },
    async set(key, value) { const { raw, refs } = read(); refs.set(String(key), String(value ?? '')); write(refs, raw) },
    async delete(key) { const { raw, refs } = read(); refs.delete(String(key)); write(refs, raw) },
    async unset(key) { return this.delete(key) },
    async list() { return [...read().refs.keys()] },
    async resolve(key) { const value = await this.get(key); return value === undefined ? undefined : { value, ref: String(key) } },
    async describe(key) { const value = await this.get(key); return { configured: value !== undefined && value !== '', writable: true, ref: String(key) } },
  }
}

async function main() {
  if (!process.env.DSH_NODE_MODULES) {
    const modules = findDshModules()
    if (modules) process.env.DSH_NODE_MODULES = modules
  }
  // 裸包名 @deepseek-ai/* 需要落到 DSH app 自带实现上，与桥走同一条解析路径。
  // 这里必须用 `dshRequire()` 而不是 `createRequire(import.meta.url)`：
  // 后者只会在本脚本所在目录向上找 node_modules，而 DSH 的实现在 app 目录里，
  // 直接跑会 `Cannot find module '@deepseek-ai/cordis'`。
  const req = dshRequire()
  const load = async (name) => import(pathToFileURL(req.resolve(name)).href)

  const { Context } = await load('@deepseek-ai/cordis')

  const ctx = new Context()
  ctx.logger = Object.assign(ctx.logger ?? {}, {
    info: () => {},
    warn: (...a) => process.stderr.write(`[warn] ${a.join(' ')}\n`),
    error: (...a) => process.stderr.write(`[error] ${a.join(' ')}\n`),
    debug: () => {},
  })

  // `ctx.llm` 必须是**真正**的 LlmRuntime。
  //
  // 桥里那个是空壳（`registerAdapter(){}`），因为桥只做登录/查询转发、从不发
  // 对话。但网关要发对话，空壳会让 pack.js 的 `registerAdapterIdempotent` 直接
  // 抛 `Cannot read properties of undefined (reading 'registerAdapter')`——
  // 适配器一个都没注册上，端口绑了也没用。
  //
  // `LlmRuntime` 是 cordis Service（不是普通类），必须用 `ctx.plugin()` 装载：
  // 直接 `new` 会缺 `reflect`，构造期就抛错。
  try {
    const llmMod = await load('@deepseek-ai/dsh-llm')
    ctx.plugin(llmMod.default ?? llmMod.LlmRuntime)
  } catch (error) {
    fail(`LLM 运行时不可用，无法启动备用网关：${error?.message ?? error}`)
  }
  let llm
  for (let i = 0; i < 120; i += 1) {
    llm = ctx.get('llm')
    if (typeof llm?.registerAdapter === 'function') break
    await new Promise((resolve) => setTimeout(resolve, 25))
  }
  if (typeof llm?.registerAdapter !== 'function') {
    fail('LLM 运行时未就绪（缺少 registerAdapter），无法启动备用网关')
  }
  ctx.commands = { register() {} }

  // 凭据：与桥一致，挂宿主真实的本地凭据库，否则网关读不到任何账号。
  const credentialsFile = process.env.DSH_CREDENTIALS_PATH || path.join(homedir(), '.dsh', '.credentials.yaml')
  try {
    const credentialsLocal = await load('@deepseek-ai/dsh-credentials-local')
    const credentialContext = new Context()
    credentialContext.logger = ctx.logger
    credentialContext.plugin(credentialsLocal.default, {
      path: credentialsFile,
    })
    let service
    for (let i = 0; i < 80; i += 1) {
      service = credentialContext.get('credentials')
      if (typeof service?.describe === 'function') break
      await new Promise((resolve) => setTimeout(resolve, 25))
    }
    if (typeof service?.describe !== 'function') throw new Error('凭据服务未就绪')
    ctx.credentials = wrapFreshCredentials(service, credentialsFile)
  } catch (error) {
    try {
      ctx.credentials = yamlCredentialStore(credentialsFile)
      await ctx.credentials.describe('__BRIDGE_PROBE__')
    } catch (yamlError) {
      fail(`凭据服务不可用：${yamlError?.message ?? error?.message ?? error}`)
    }
  }

  // 附件服务：不收图就不影响对话，但缺了会让带图请求一律 400。
  // 包装原生 dsh-attachment-local：正常优先走原生 sharp 归一化，一旦 sharp 缺失或
  // 运行途中 DSH 更新移除了原目录，自动降级为纯 JS 图片存储，避免 400 Cannot find module 'sharp'。
  const dshHome = process.env.DSH_HOME || path.join(homedir(), '.dsh')
  try {
    const attachmentLocal = await load('@deepseek-ai/dsh-attachment-local')
    ctx.plugin(attachmentLocal.default, { dshHome })
    let attachments
    for (let i = 0; i < 120; i += 1) {
      attachments = ctx.get('attachments')
      if (typeof attachments?.saveImage === 'function') break
      await new Promise((resolve) => setTimeout(resolve, 25))
    }
    if (typeof attachments?.saveImage === 'function') {
      patchResilientAttachments(attachments, {
        dshHome,
        warn: (msg) => ctx.logger.warn(msg),
      })
    } else {
      ctx.reflect.provide('attachments', createPureJsAttachmentStore(dshHome))
    }
  } catch (error) {
    ctx.logger.warn(`attachments fallback enabled: ${String(error?.message ?? error)}`)
    try {
      if (typeof ctx.get('attachments')?.saveImage !== 'function') {
        ctx.reflect.provide('attachments', createPureJsAttachmentStore(dshHome))
      }
    } catch {
      // 兜底注册失败不影响纯文本对话。
    }
  }

  if (!existsSync(PACK)) fail(`找不到 pack.js：${PACK}`)
  // 后台定时续期与自动签到仅由 pack_bridge.mjs 单一进程负责，避免双进程同时轮换
  // refresh_token 或以启动时的旧内存快照回写 state.json 覆盖用户的开关变更。
  if (process.env.DSH_CHANNEL_PACK_DISABLE_BACKGROUND_TASKS === undefined) {
    process.env.DSH_CHANNEL_PACK_DISABLE_BACKGROUND_TASKS = '1'
  }
  const mod = await import(pathToFileURL(PACK).href)
  await mod.apply(ctx, {})
  process.stderr.write(`pack_gateway: 已请求在 127.0.0.1:${PORT} 启动网关\n`)

  // 保持存活，同时挂一个低频父进程存活看门狗：若桥进程被强杀来不及调用
  // killGatewayChild()，这里也能在数秒内自行退出，不留常驻孤儿占用端口与内存。
  const parentPid = Number(process.env.TMF_BRIDGE_PARENT_PID || 0)
  if (Number.isInteger(parentPid) && parentPid > 0) {
    setInterval(() => {
      try {
        process.kill(parentPid, 0)
      } catch (error) {
        if (error && error.code === 'ESRCH') process.exit(0)
      }
    }, 15_000)
  } else {
    setInterval(() => {}, 1 << 30)
  }
  if (process.stdin.isTTY === false) {
    // 有 stdin 管道时也只是忽略，不作为退出信号。
    try {
      process.stdin.resume()
    } catch {
      // 没有可用的 stdin 就纯靠定时器存活。
    }
  }
  process.on('SIGTERM', () => process.exit(0))
  process.on('SIGINT', () => process.exit(0))
  process.on('disconnect', () => process.exit(0))
}

main().catch((error) => fail(String(error?.stack ?? error)))
