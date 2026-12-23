// Node 登录桥：把 dsh-our-free-model 的 channel-pack 暴露成 stdio JSON-RPC。
//
// 为什么是子进程而不是重写：
//   12 家渠道的登录是 pack.js 里约 2000 行实测可用的实现（厂商端点、PKCE、
//   DPoP、二维码页、轮询节奏都在里面）。用 Python 重写等于把这份代码抄一遍，
//   并且从此要跟着厂商改两次。这里只做**转发**：Python 侧发 JSON，桥接进程
//   调 pack.js 自己的 RPC，原样返回。
//
// 协议（行分隔 JSON，双向）：
//   请求  {"id":"1","method":"account.create","payload":{"provider":"buddy"}}
//   响应  {"id":"1","ok":true,"value":{...}}
//         {"id":"1","ok":false,"error":{"message":"..."}}
//   就绪  {"ready":true,"channels":[...],"pack":{...}}
//
// pack.js 装在用户目录下，是已安装插件的产物。本进程只读它，不改任何文件；
// 裸包名 @deepseek-ai/* 通过 pack_loader.mjs 的解析钩子指向 DSH app 自带实现。
import { createHash } from 'node:crypto'
import { fileURLToPath, pathToFileURL } from 'node:url'
import {
  existsSync, readFileSync, writeFileSync, renameSync, mkdirSync, rmSync,
} from 'node:fs'
import { createRequire } from 'node:module'
import { homedir } from 'node:os'
import net from 'node:net'
import path from 'node:path'
import readline from 'node:readline'
import { spawn } from 'node:child_process'
import { dshRequire, findDshModules } from './dsh_modules.mjs'
import { wrapFreshCredentials } from './credential_sync.mjs'
import { createPureJsAttachmentStore, patchResilientAttachments } from './attachment_fallback.mjs'

// 插件装在用户目录下。默认路径由 DSH_HOME 推出，不写死任何人的绝对路径。
const DEFAULT_PACK_HOME = path.join(
  homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-our-free-model')
const DSH_HOME = process.env.DSH_PACK_HOME || DEFAULT_PACK_HOME
const PACK = path.join(DSH_HOME, 'vendor', 'channel-pack', 'pack.js')

// 宿主 node_modules 的探测逻辑与 loader 共用同一份实现；命中后写回环境变量，
// 避免拉起备用网关子进程（pack_gateway.mjs）及其 ESM loader 再次全量扫描注册表。
const DSH_MODULES = findDshModules()
if (DSH_MODULES && !process.env.DSH_NODE_MODULES) {
  process.env.DSH_NODE_MODULES = DSH_MODULES
}
const CALL_TIMEOUT_MS = Number(process.env.PACK_BRIDGE_TIMEOUT_MS || 120000)

const CHANNELS = ['codearts', 'buddy', 'workbuddy', 'lobsterai', 'qoder', 'qodercn',
  'trae', 'cline', 'loomy', 'raccoon', 'minimax', 'zcode', 'antigravity']

// antigravity 在 pack.js 里叫 gemini；对外仍用网关的 antigravity 名字。
const PACK_PROVIDER = (provider) => provider === 'antigravity' ? 'gemini' : provider

const emit = (obj) => process.stdout.write(JSON.stringify(obj) + '\n')

const req = dshRequire()
const { Context } = req('@deepseek-ai/cordis')

// pack.js 的每个驱动 extends Service，构造器会调 ctx.reflect.provide，
// 所以 ctx 必须是真正的 cordis Context，不能是普通对象。
const MAX_LOGS = 200
const logs = []
function pushLog(level, ...args) {
  if (logs.length >= MAX_LOGS) logs.shift()
  logs.push([level, ...args])
}
const ctx = new Context()
ctx.logger = Object.assign(ctx.logger ?? {}, {
  info: (...a) => pushLog('info', ...a),
  warn: (...a) => pushLog('warn', ...a),
  error: (...a) => pushLog('error', ...a),
  debug: () => {},
})

// ── 凭据必须是真的那个库 ──
//
// 曾经这里是一个内存 `Map`：桥启动时为空，`credits.balances` 对每个账号都
// 报「凭据未配置」，对话也发不出去 —— 而账号明明存在、状态也正常。根因是
// 账号凭据（`WORKBUDDY_ACCOUNT_*` 之类）由 DSH 写在 `~/.dsh/.credentials.yaml`
// 的 `refs` 下，这个 Map 从来没有读过那个文件。
//
// 挂载宿主自己的 `dsh-credentials-local` 才是对的：读走文件，写（登录完成后
// `ctx.credentials.set`）也落回同一个文件，于是桥里登录的账号 DSH 那边立即
// 可见，反之亦然。
//
// **为什么要在独立的 Context 里挂。** `dsh-credentials-local` 是个 cordis
// Service，`ctx.plugin()` 会把 `credentials` 注册进 fiber store；而 pack.js 是
// 直接 `apply(ctx)` 调用的裸模块，它读 `ctx.credentials` 时走的不是同一套
// inject 解析，于是抛 `cannot get property "credentials" without inject`。
// 在一个隔离的 Context 里完成初始化，再把**已成形的服务对象**作为普通属性
// 交给主 ctx，两边各自成立，不需要谁迁就谁的解析规则。
const CREDENTIALS_FILE = process.env.DSH_CREDENTIALS_PATH
  || path.join(homedir(), '.dsh', '.credentials.yaml')
// Some installations retain the DSH credentials file but omit the optional
// dsh-credentials-local package.  Keep the real persistent store usable in
// that case instead of falling back to an empty in-memory Map.  The channel
// pack stores credential values as one-line YAML scalars under `refs`.
function yamlScalar(value) {
  const text = String(value ?? '').trim()
  if (text.startsWith("'") && text.endsWith("'")) {
    return text.slice(1, -1).replace(/''/g, "'")
  }
  if (text.startsWith('"') && text.endsWith('"')) {
    try { return JSON.parse(text) } catch { return text.slice(1, -1) }
  }
  return text
}
function yamlQuote(value) {
  return `'${String(value ?? '').replace(/'/g, "''")}'`
}
function readYamlRefs() {
  const raw = readFileSync(CREDENTIALS_FILE, 'utf8')
  const refs = new Map()
  let inRefs = false
  const lines = raw.split(/\r?\n/)
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index]
    if (/^refs:\s*$/.test(line)) { inRefs = true; continue }
    if (inRefs && /^\S/.test(line)) break
    if (!inRefs) continue
    const match = line.match(/^\s{2}([A-Za-z0-9_]+):\s*(.*)$/)
    if (!match) continue
    // YAML single-quoted scalars may wrap onto indented continuation lines.
    // The credentials store uses this for long JSON tokens. Fold those lines
    // back to spaces before stripping the YAML quotes so JSON.parse receives
    // the same value as dsh-credentials-local would return.
    const parts = [match[2]]
    while (index + 1 < lines.length) {
      const next = lines[index + 1]
      if (/^\s{2}[A-Za-z0-9_]+:\s*/.test(next) || /^\S/.test(next)) break
      index += 1
      if (next.trim()) parts.push(next.trim())
    }
    refs.set(match[1], yamlScalar(parts.join(' ')))
  }
  return { raw, refs }
}
function writeYamlRefs(refs, original) {
  const lines = original.split(/\r?\n/)
  const start = lines.findIndex(line => /^refs:\s*$/.test(line))
  const block = ['refs:', ...[...refs.entries()].map(([key, value]) => `  ${key}: ${yamlQuote(value)}`)]
  if (start < 0) {
    const output = `${original.replace(/\s*$/, '')}\n${block.join('\n')}\n`
    writeFileSync(CREDENTIALS_FILE, output, 'utf8')
    return
  }
  let end = start + 1
  while (end < lines.length && /^\s/.test(lines[end])) end += 1
  const output = [...lines.slice(0, start), ...block, ...lines.slice(end)].join('\n')
  const temp = `${CREDENTIALS_FILE}.tmf-${process.pid}-${Date.now()}`
  mkdirSync(path.dirname(CREDENTIALS_FILE), { recursive: true })
  writeFileSync(temp, output.endsWith('\n') ? output : `${output}\n`, 'utf8')
  renameSync(temp, CREDENTIALS_FILE)
}
function yamlCredentialsStore() {
  const store = {
    async get(key) {
      const { refs } = readYamlRefs()
      return refs.get(String(key))
    },
    async set(key, value) {
      const { raw, refs } = readYamlRefs()
      refs.set(String(key), String(value ?? ''))
      writeYamlRefs(refs, raw)
    },
    async delete(key) {
      const { raw, refs } = readYamlRefs()
      refs.delete(String(key))
      writeYamlRefs(refs, raw)
    },
    async unset(key) { return this.delete(key) },
    async list() { return [...readYamlRefs().refs.keys()] },
    async resolve(key) {
      const value = await this.get(key)
      return value === undefined ? undefined : { value, ref: String(key) }
    },
    async describe(key) {
      const value = await this.get(key)
      return { configured: value !== undefined && value !== '', writable: true, ref: String(key) }
    },
  }
  return store
}
let credentialsReady = 'unavailable'
try {
  const credentialsLocal = await import(
    pathToFileURL(req.resolve('@deepseek-ai/dsh-credentials-local')).href)
  const credentialContext = new Context()
  credentialContext.logger = ctx.logger
  credentialContext.plugin(credentialsLocal.default, { path: CREDENTIALS_FILE })
  // 服务在 plugin() 之后异步就绪；文件解析失败不会抛到这里，故以一次真实
  // describe 作为可用性判据（缺失的 ref 返回 {configured:false}，不抛）。
  let service
  for (let i = 0; i < 80; i += 1) {
    service = credentialContext.get('credentials')
    if (typeof service?.describe === 'function') break
    await new Promise(resolve => setTimeout(resolve, 25))
  }
  if (typeof service?.describe !== 'function') throw new Error('credentials service did not start')
  await service.describe('__BRIDGE_PROBE__')
  ctx.credentials = wrapFreshCredentials(service, CREDENTIALS_FILE)
  credentialsReady = CREDENTIALS_FILE
} catch (error) {
  try {
    const store = yamlCredentialsStore()
    await store.describe('__BRIDGE_PROBE__')
    ctx.credentials = store
    credentialsReady = CREDENTIALS_FILE
    pushLog('warn', `dsh-credentials-local unavailable, using persistent YAML store: ${String(error?.message ?? error)}`)
  } catch (yamlError) {
    const fallback = new Map()
    ctx.credentials = {
      async get(key) { return fallback.get(key) },
      async set(key, value) { fallback.set(key, value) },
      async delete(key) { fallback.delete(key) },
      async list() { return [...fallback.keys()] },
      async resolve(key) {
        const value = fallback.get(key)
        return value === undefined ? undefined : { value, ref: key }
      },
      async describe() { return { configured: false, writable: true } },
      async unset(key) { fallback.delete(key) },
    }
    credentialsReady = `memory-fallback: ${String(yamlError?.message ?? yamlError)}`
    pushLog('error', `credentials unavailable, falling back to memory: ${credentialsReady}`)
  }
}
ctx.llm = {
  registerAdapter() {},
  listModels() { return [] },
  listProviders() { return [] },
  resolveModelInfo() { return undefined },
  stream() { return (async function* () {})() },
}
ctx.commands = { register() {} }

// ── 附件服务：图片入站的唯一通道 ──
//
// pack.js 的 OpenAI 网关解析 `image_url` 时先取 `ctx.get("attachments")`：拿不到
// 就明确回 400「当前 profile 未装载附件服务（@deepseek-ai/dsh-attachment-local）」。
// DSH 桌面端的 8326 网关挂着这个服务，桥自己拉起的 18326 网关没有 —— 同一份
// pack.js，桌面端能收图，桥这边一律 400。
//
// `ctx.get()` 读的是 cordis 的 isolate store（`_getImpl`），属性赋值
// （`ctx.attachments = x`，credentials 那种用法）它看不见。所以必须用真正的
// `ctx.plugin()` 注册到**主 ctx** 的 store —— pack.js 的 `mountOpenAiGateway(ctx)`
// 闭包捕获的就是这个 ctx。
const ATTACHMENTS_HOME = process.env.DSH_HOME || path.join(homedir(), '.dsh')
let attachmentsReady = 'unavailable'
try {
  const attachmentLocal = await import(
    pathToFileURL(req.resolve('@deepseek-ai/dsh-attachment-local')).href)
  ctx.plugin(attachmentLocal.default, { dshHome: ATTACHMENTS_HOME })
  let attachments
  for (let i = 0; i < 200; i += 1) {
    attachments = ctx.get('attachments')
    if (typeof attachments?.saveImage === 'function') break
    await new Promise(resolve => setTimeout(resolve, 25))
  }
  if (typeof attachments?.saveImage !== 'function') throw new Error('attachments service did not start')
  patchResilientAttachments(attachments, {
    dshHome: ATTACHMENTS_HOME,
    warn: (msg) => pushLog('warn', msg),
  })
  attachmentsReady = path.join(ATTACHMENTS_HOME, 'attachments', 'v1')
} catch (error) {
  attachmentsReady = `unavailable: ${String(error?.message ?? error)}`
  pushLog('warn', `attachments unavailable, using pure-JS fallback: ${attachmentsReady}`)
  try {
    if (typeof ctx.get('attachments')?.saveImage !== 'function') {
      ctx.reflect.provide('attachments', createPureJsAttachmentStore(ATTACHMENTS_HOME))
    }
  } catch {
    // 保留现有状态，不影响账号管理。
  }
}

// ── 绝不让桥抢走 DSH 的 openai-gateway 端口 ──
//
// pack.js 的 `apply()` 会顺带启动它自己的 OpenAI 兼容网关，默认监听
// 127.0.0.1:8326 —— 那正是 DSH 里这个网关的端口。桥是个只做登录/查询转发的
// 短命子进程，两个进程抢同一个端口的结果是：谁先起来谁占着，另一个 bind 失败
// 后**静默**降级。实测的现象是 DSH 的 8326 被桥占据，`/v1/models` 回空、
// 对话回 502 `upstream stream ended before finish`——看起来像插件坏了，
// 其实是端口被一个本该无足轻重的辅助进程占了。
//
// 桥不需要那个网关：它只用 `channel-pack` 这一组 RPC，模型清单由网关进程
// 自己去问 8326。所以这里显式关掉。调用方若确实想让桥带网关，给
// `DSH_OPENAI_GATEWAY_ENABLED=1` 即可，但那不是默认。
if (process.env.DSH_OPENAI_GATEWAY_ENABLED === undefined) {
  process.env.DSH_OPENAI_GATEWAY_ENABLED = '0'
}

const registered = []
ctx.reflect.provide('connection', { fetch: { register(spec) { registered.push(spec) } } })

let endpoint = null
let seq = 0

// 默认**只加载插件目录里的原件**。
//
// 曾经的错误做法：把打过补丁的 pack.js 复制到 `gateway/.pack/` 再加载。pack.js
// 会按**自身所在目录**读取同级资源（如 `qoder-auth-wasm.wasm`），副本目录里没有
// 这些文件，于是 Qoder 等渠道直接报 ENOENT。补丁只能在与原件同一目录、且同级
// 资源可见的前提下生效；在那之前保持原件不动。
//
// `DSH_PACK_PATCHED` 仅供隔离实验显式指定，默认绝不启用。
function patchedPackPath() {
  const explicit = process.env.DSH_PACK_PATCHED
  if (explicit && existsSync(explicit)) return explicit
  return null
}

// ── 备用网关（`gateway.ensure`）──
//
// 与 8326 的归属关系见上方注释：8326 永远是 DSH 的，桥只用 18326。
const FALLBACK_GATEWAY_PORT = Number(process.env.DSH_FALLBACK_GATEWAY_PORT || 18326)
let gatewayStarting = null
let gatewayStarted = false
let gatewayChild = null

/** 端口是否已有人在监听。用一次真实 TCP 连接判断，比自己记状态可靠。 */
function isPortOpen(port) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port })
    const done = (ok) => {
      socket.removeAllListeners()
      socket.destroy()
      resolve(ok)
    }
    socket.setTimeout(800)
    socket.once('connect', () => done(true))
    socket.once('timeout', () => done(false))
    socket.once('error', () => done(false))
  })
}

/** 插件网关的调用密钥：与 Python 侧保持同一解析顺序（环境变量 -> DSH_CHANNEL_PACK_STATE_DIR/DSH_HOME -> ~/.dsh）。 */
function readGatewayKey() {
  const fromEnv = process.env.DSH_OPENAI_GATEWAY_API_KEY?.trim()
  if (fromEnv) return fromEnv
  const home = process.env.DSH_CHANNEL_PACK_STATE_DIR?.trim()
    || process.env.DSH_HOME?.trim()
    || path.join(homedir(), '.dsh')
  try {
    const file = path.join(home, 'openai-gateway', 'api-key')
    const value = readFileSync(file, 'utf8').trim()
    return value || undefined
  } catch {
    return undefined
  }
}

/**
 * 在指定端口拉起 pack.js 自带的 OpenAI 网关。
 *
 * 做法是**另起一个进程**，而不是在当前进程里再 `apply()` 一次：pack.js 的
 * `apply()` 会注册 cordis 服务，同一个进程注册两遍会互相覆盖，反而是新的
 * 故障源。子进程只需带上端口环境变量，其余沿用同一套 pack 与 loader。
 */
async function startGatewayOn(port) {
  if (gatewayStarted) return
  const script = fileURLToPath(new URL('./pack_gateway.mjs', import.meta.url))
  // Windows ESM treats a raw `C:\\...` argument as a protocol name. Pass the
  // child entry point as file:// just like the loader, otherwise gateway.ensure
  // fails after the bridge itself has already loaded successfully.
  const scriptUrl = pathToFileURL(script).href
  const child = spawn(process.execPath, ['--import', loaderUrl(), scriptUrl], {
    env: {
      ...process.env,
      DSH_PACK_HOME: DSH_HOME,
      ...(DSH_MODULES ? { DSH_NODE_MODULES: DSH_MODULES } : {}),
      TMF_BRIDGE_PARENT_PID: String(process.pid),
      // 不传 DSH_PACK_PATCHED：备用网关必须和桥使用同一份**原件**，
      // 否则 pack.js 的同级资源（wasm 等）又会对不上。
      DSH_OPENAI_GATEWAY_ENABLED: '1',
      DSH_OPENAI_GATEWAY_PORT: String(port),
    },
    // stdin 给 'ignore'：这个子进程不需要任何输入，只等一个退出信号。
    // 它**不能**把 stdin 关闭当成退出条件（曾因此刚启动就退出）。
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  gatewayChild = child
  const MAX_STDERR = 8192
  let stderr = ''
  child.stderr.on('data', (chunk) => {
    stderr += String(chunk)
    if (stderr.length > MAX_STDERR) stderr = stderr.slice(-MAX_STDERR)
  })
  child.stdout.on('data', () => {})
  child.on('exit', () => {
    // 子进程自己退了（崩溃/端口被占）：允许下一次 ensure 重新拉起。
    gatewayStarted = false
    gatewayStarting = null
    if (gatewayChild === child) gatewayChild = null
  })
  gatewayStarted = true
  // 等端口真的可连，而不是等一个固定的 sleep。首次启动要装载凭据/附件服务，
  // 实测 3~8 秒，所以给到 30 秒。
  for (let i = 0; i < 300; i += 1) {
    if (await isPortOpen(port)) return
    if (!gatewayStarted) {
      throw new Error(`备用网关进程提前退出${stderr ? `：${stderr.slice(0, 300)}` : ''}`)
    }
    await new Promise((resolve) => setTimeout(resolve, 100))
  }
  throw new Error(`备用网关未能在端口 ${port} 上就绪${stderr ? `：${stderr.slice(0, 300)}` : ''}`)
}

/** 桥退出时把网关子进程一并带走，别留孤儿占着端口。 */
function killGatewayChild() {
  if (gatewayChild === null) return
  try {
    gatewayChild.kill()
  } catch {
    // 已经退出就忽略。
  }
  gatewayChild = null
  gatewayStarted = false
  gatewayStarting = null
}

function loaderUrl() {
  return pathToFileURL(fileURLToPath(new URL('./pack_register.mjs', import.meta.url))).href
}

async function load() {
  if (credentialsReady === 'unavailable' || credentialsReady.startsWith('memory-fallback:')) {
    throw new Error('Persistent credential store is unavailable; bridge startup stopped to protect existing accounts')
  }
  const patched = patchedPackPath()
  const target = patched || PACK
  const mod = await import(pathToFileURL(target).href)
  await mod.apply(ctx, {})
  endpoint = registered.find(r => r.path === '/api/channel-pack')
  if (!endpoint) throw new Error('channel-pack endpoint not registered')
  return { name: mod.name, inject: mod.inject, patched: Boolean(patched) }
}


// pack.js 的校验约定：type、rpcId、method==="channel-pack"、payload.method、payload.payload。
async function rpc(method, payload) {
  const body = JSON.stringify({
    type: 'client-request',
    rpcId: `bridge-${++seq}`,
    method: 'channel-pack',
    payload: { method, payload },
  })
  const response = await endpoint.fetch(new Request('http://localhost/api/channel-pack', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body,
  }))
  const parsed = JSON.parse(await response.text())
  const result = parsed?.result
  if (result?.ok === true) return result.value
  const message = result?.error?.message ?? 'channel-pack 调用失败'
  throw new Error(String(message))
}

function withTimeout(promise, ms, label) {
  let timer
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${label} 超时（${ms}ms）`)), ms)
    timer.unref?.()
  })
  return Promise.race([promise, guard]).finally(() => clearTimeout(timer))
}

// ── Qoder 签到状态的只读查询 ──
//
// 端点与身份头取自 pack.js 的 `QODER` / `QODER_CN` 产品常量：
//   openApiBase    —— `/sash/` 端点所在域（国际版 openapi.qoder.sh、CN openapi.qoder.com.cn）
//   sashClientType —— 官方桌面客户端身份（`'10'`）。**不能省**：实测不带它时
//                     活动列表返回空数组，带上才下发活动；用 CLI 身份 `'5'` 同样返回空。
// 这两个值改错会得到「HTTP 200 + 空列表」，看起来像「没活动」而不是像报错。
const QODER_PRODUCTS = {
  qoder: { openApiBase: 'https://openapi.qoder.sh', sashClientType: '10' },
  qodercn: { openApiBase: 'https://openapi.qoder.com.cn', sashClientType: '10' },
}
const QODER_REFRESH_PATH = '/api/v1/deviceToken/refresh'
const QODER_CAMPAIGNS_PATH = '/sash/api/v1/me/campaigns'
const QODER_TIMEOUT_MS = 15000

function qoderHeaders(token, product) {
  return {
    Accept: 'application/json',
    Authorization: `Bearer ${token}`,
    'Cosy-ClientType': product.sashClientType,
    'User-Agent': 'Qoder',
  }
}

/**
 * 用 refresh_token 换一个只用于本次查询的访问令牌。
 *
 * 不写回凭据库：`account.refresh` 才是续期的唯一写入口，它同时回写账号池的
 * `expiresAt`。两条路径都写同一份凭据会让 refresh_token 轮换互相作废。
 */
async function qoderQueryToken(credential, product) {
  const refreshToken = credential?.refresh_token
  if (typeof refreshToken !== 'string' || refreshToken === '') return undefined
  try {
    const response = await fetch(`${product.openApiBase}${QODER_REFRESH_PATH}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json', Accept: 'application/json', 'User-Agent': 'Qoder',
      },
      body: JSON.stringify({ refresh_token: refreshToken, machine_id: credential.machine_id }),
      signal: AbortSignal.timeout(QODER_TIMEOUT_MS),
    })
    if (!response.ok) return undefined
    const body = await response.json()
    const token = body?.device_token ?? body?.token ?? body?.access_token
    return typeof token === 'string' && token !== '' ? token : undefined
  } catch {
    return undefined
  }
}

/**
 * 算一个账号今天的签到状态，形状对齐 pack.js 的 `CheckinStatus`。
 *
 * 三种结果必须分开，不能都报成「没签」：
 *   - 有 `CLAIM_BENEFIT` + `CLAIMABLE` → 今天可领（`todayCheckedIn: false`）；
 *   - 有 `CLAIM_BENEFIT` + `CLAIMED`   → 今天已领（`todayCheckedIn: true`）；
 *   - 一条 `CLAIM_BENEFIT` 都没有       → 上游没给这个账号下发领取活动。
 *     最常见的原因是**资格不符**（2026-11-19 起 Qoder CN 只对付费/试用/会员卡
 *     开放每日 100 Credits，体验版拿不到）。这条用 `actionRequired` + 说明文字
 *     表达，让界面能显示「不可领」的**原因**而不是一句含糊的「未知」。
 */
async function qoderCheckinStatus(token, product) {
  let body
  try {
    const response = await fetch(`${product.openApiBase}${QODER_CAMPAIGNS_PATH}`, {
      method: 'GET', headers: qoderHeaders(token, product),
      signal: AbortSignal.timeout(QODER_TIMEOUT_MS),
    })
    if (!response.ok) return null
    body = await response.json()
  } catch {
    return null
  }
  const campaigns = Array.isArray(body?.campaigns) ? body.campaigns : []
  const benefits = campaigns.filter(c => c?.actionType === 'CLAIM_BENEFIT')
  const claimable = benefits.filter(c => c?.claimStatus === 'CLAIMABLE')
  const claimed = benefits.filter(c => c?.claimStatus === 'CLAIMED')
  if (claimable.length === 0 && claimed.length === 0) {
    return {
      active: false,
      todayCheckedIn: false,
      streakDays: 0,
      dailyCredit: 0,
      todayCredit: 0,
      isStreakDay: false,
      totalCredits: 0,
      checkinDates: [],
      activityName: '',
      themeName: 'Qoder',
      endTime: '',
      // 界面据此显示「不可领」而不是「未签」：这两件事的自救方式完全不同。
      actionRequired: true,
      note: '上游未向该账号下发领取活动。Qoder CN 自 2026-11-19 起每日 100 Credits '
        + '仅对付费订阅 / 试用期 / 会员卡开放，体验版（免费）账号领取不到。',
    }
  }
  return {
    active: true,
    todayCheckedIn: claimable.length === 0,
    streakDays: 0,
    dailyCredit: 0,
    todayCredit: 0,
    isStreakDay: false,
    totalCredits: 0,
    checkinDates: [],
    activityName: 'Qoder 每日领取',
    themeName: 'Qoder',
    endTime: claimable.length > 0 ? (claimable[0]?.endTime ?? '') : '',
    actionRequired: false,
    note: claimable.length > 0 ? '' : '今天已领取',
  }
}

const RACCOON_CLAIM_URL = 'https://xiaohuanxiong.com/work'
const RACCOON_BROWSER_TIMEOUT_MS = 12000
// 国内小浣熊与阿里云智能验证码 2.0（region: "cn"）走直连，避免被本机海外/机场代理
// 拖入高风险机房 IP 池，导致真人手动滑块完成后仍被判 1000201 / 1000202。
const RACCOON_PROXY_BYPASS = '*.xiaohuanxiong.com;xiaohuanxiong.com;*.alicdn.com;*.aliyuncs.com;*.aliyun.com'
const RACCOON_COOKIE_TTL_SECONDS = 30 * 24 * 3600

function raccoonBrowserPath() {
  const configured = process.env.RACCOON_BROWSER_PATH
  if (configured && existsSync(configured)) return configured
  const candidates = process.platform === 'win32'
    ? [
        'C:/Program Files/Google/Chrome/Application/chrome.exe',
        'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
        'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
        'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
      ]
    : ['google-chrome', 'chromium', 'chromium-browser', 'microsoft-edge']
  return candidates.find(candidate => process.platform !== 'win32' || existsSync(candidate))
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

function raccoonProfileDir(accountId) {
  const safeId = String(accountId).replace(/[^A-Za-z0-9._-]/g, '_')
  const dir = path.join(ATTACHMENTS_HOME, 'raccoon-profiles', safeId)
  mkdirSync(dir, { recursive: true })
  return dir
}

function raccoonCookieFingerprint(cookies) {
  const hash = createHash('sha256')
  for (const [name, value] of cookies) {
    hash.update(`${name}=${value}\0`)
  }
  return hash.digest('hex')
}

function readRaccoonCookieMarker(profile) {
  try {
    const raw = JSON.parse(readFileSync(path.join(profile, '.tmf-cookie-sync.json'), 'utf8'))
    return typeof raw?.hash === 'string' ? raw.hash : ''
  } catch {
    return ''
  }
}

function writeRaccoonCookieMarker(profile, hash) {
  try {
    writeFileSync(
      path.join(profile, '.tmf-cookie-sync.json'),
      JSON.stringify({ hash, updatedAt: Date.now() }),
      'utf8',
    )
  } catch {
    // 标记写失败不影响已持久化的浏览器 Cookie，下次最多重新同步一次。
  }
}

async function waitForChildExit(child, timeoutMs = 6000) {
  if (child.exitCode !== null || child.killed) return true
  return await new Promise((resolve) => {
    const done = (ok) => {
      clearTimeout(timer)
      child.off('exit', onExit)
      resolve(ok)
    }
    const onExit = () => done(true)
    const timer = setTimeout(() => done(false), timeoutMs)
    child.once('exit', onExit)
  })
}

async function raccoonDevtoolsPort(profile, child) {
  const marker = path.join(profile, 'DevToolsActivePort')
  for (let attempt = 0; attempt < 120; attempt += 1) {
    try {
      const port = Number(readFileSync(marker, 'utf8').split(/\r?\n/, 1)[0])
      if (Number.isInteger(port) && port > 0 && port < 65536) return port
    } catch {
      // Chrome writes DevToolsActivePort after the process starts.
    }
    if (child && child.exitCode !== null) {
      return null
    }
    await sleep(100)
  }
  throw new Error('Raccoon 浏览器调试端口未就绪')
}

async function raccoonDevtoolsTarget(port) {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/json/list`, {
        signal: AbortSignal.timeout(1000),
      })
      if (response.ok) {
        const targets = await response.json()
        const page = targets.find(item => item?.type === 'page' && item.webSocketDebuggerUrl)
        if (page) return page
      }
    } catch {
      // The DevTools HTTP endpoint can lag behind the marker file by a moment.
    }
    await sleep(100)
  }
  throw new Error('Raccoon 浏览器页面未就绪')
}

async function raccoonCdp(url) {
  if (typeof globalThis.WebSocket !== 'function') {
    throw new Error('当前 Node 运行时没有 WebSocket，无法打开 Raccoon 账号页')
  }
  const socket = new globalThis.WebSocket(url)
  const pending = new Map()
  let sequence = 0
  let opened = false
  const failPending = (error) => {
    for (const { reject } of pending.values()) reject(error)
    pending.clear()
  }
  socket.addEventListener('message', event => {
    try {
      const message = JSON.parse(String(event.data))
      const entry = pending.get(message.id)
      if (!entry) return
      pending.delete(message.id)
      if (message.error) entry.reject(new Error(String(message.error.message || 'DevTools 调用失败')))
      else entry.resolve(message.result || {})
    } catch {
      // Ignore DevTools events that are not responses to a request.
    }
  })
  socket.addEventListener('error', () => failPending(new Error('Raccoon 浏览器连接失败')))
  socket.addEventListener('close', () => failPending(new Error('Raccoon 浏览器连接已关闭')))
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Raccoon 浏览器连接超时')), RACCOON_BROWSER_TIMEOUT_MS)
    socket.addEventListener('open', () => {
      clearTimeout(timer)
      opened = true
      resolve()
    }, { once: true })
    socket.addEventListener('error', () => {
      clearTimeout(timer)
      reject(new Error('Raccoon 浏览器连接失败'))
    }, { once: true })
  })
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    if (!opened) { reject(new Error('Raccoon 浏览器连接未打开')); return }
    const id = ++sequence
    const timer = setTimeout(() => {
      pending.delete(id)
      reject(new Error(`DevTools ${method} 超时`))
    }, RACCOON_BROWSER_TIMEOUT_MS)
    pending.set(id, {
      resolve: value => { clearTimeout(timer); resolve(value) },
      reject: error => { clearTimeout(timer); reject(error) },
    })
    socket.send(JSON.stringify({ id, method, params }))
  })
  return { call, close: () => socket.close() }
}

/**
 * 仅在首次打开该账号或令牌刷新变化时，用无界面 headless Chrome 把持久化 Cookie
 * 写入该账号专属 Profile 并立即退出；随后用完全普通的无调试参数 Chrome 打开页面，
 * 既做到点击即进对应账号免重登，又不让可见浏览器带着 --remote-debugging-port 撞风控。
 */
async function syncRaccoonProfileCookies(browser, profile, cookies, fingerprint) {
  const markerFile = path.join(profile, 'DevToolsActivePort')
  try { rmSync(markerFile, { force: true }) } catch { /* ignore */ }
  const child = spawn(browser, [
    '--headless=new',
    '--remote-debugging-port=0',
    `--user-data-dir=${profile}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-gpu',
    '--lang=zh-CN',
    `--proxy-bypass-list=${RACCOON_PROXY_BYPASS}`,
    'about:blank',
  ], { stdio: 'ignore', windowsHide: true })
  try {
    const port = await raccoonDevtoolsPort(profile, child)
    // 若该账号专属 Chrome 窗口已处于打开状态，headless 会把启动转交后立即退出（port=null），
    // 直接跳过 Cookie 同步，由下一步打开/切到已有窗口即可。
    if (port === null) return false
    const target = await raccoonDevtoolsTarget(port)
    const cdp = await raccoonCdp(target.webSocketDebuggerUrl)
    try {
      await cdp.call('Network.enable')
      const expires = Math.floor(Date.now() / 1000) + RACCOON_COOKIE_TTL_SECONDS
      for (const [name, value] of cookies) {
        if (value === '') continue
        const result = await cdp.call('Network.setCookie', {
          url: 'https://xiaohuanxiong.com/',
          name,
          value,
          domain: '.xiaohuanxiong.com',
          path: '/',
          secure: true,
          expires,
        })
        if (result.success === false) throw new Error(`Raccoon 账号会话写入失败（${name}）`)
      }
      // 通知浏览器优雅退出以把 SQLite Cookies 刷盘并释放 Profile 锁。
      await cdp.call('Browser.close').catch(() => {})
    } finally {
      cdp.close()
    }
    const exited = await waitForChildExit(child, 6000)
    if (!exited) {
      try { child.kill() } catch { /* ignore */ }
      await waitForChildExit(child, 2000)
    }
    try { rmSync(markerFile, { force: true }) } catch { /* ignore */ }
    await sleep(150)
    writeRaccoonCookieMarker(profile, fingerprint)
    return true
  } catch (error) {
    try { child.kill() } catch { /* ignore */ }
    throw error
  }
}

async function openRaccoonClaim(payload) {
  if (credentialsReady === 'unavailable' || credentialsReady.startsWith('memory-fallback:')) {
    throw new Error('账号凭据存储不可用，无法打开指定 Raccoon 账号')
  }
  const accountId = payload?.accountId
  if (typeof accountId !== 'string' || accountId === '') throw new Error('缺少 Raccoon 账号')
  const listed = await rpc('account.list', { provider: 'raccoon' })
  const account = (listed?.accounts ?? []).find(row => row?.id === accountId)
  if (!account || typeof account.credentialRef !== 'string' || account.credentialRef === '') {
    throw new Error('Raccoon 账号不存在或没有凭据')
  }
  const resolved = await ctx.credentials.resolve(account.credentialRef)
  let credential
  try { credential = JSON.parse(resolved?.value ?? '') } catch { throw new Error('Raccoon 账号凭据格式无效') }
  const accessToken = credential?.access_token ?? credential?.accessToken
  if (typeof accessToken !== 'string' || accessToken === '') throw new Error('Raccoon 账号没有可用令牌')
  const browser = raccoonBrowserPath()
  if (!browser) throw new Error('找不到 Chrome 或 Edge，请设置 RACCOON_BROWSER_PATH')

  const profile = raccoonProfileDir(accountId)
  const officeIdentity = (typeof credential?.office_identity === 'string' && credential.office_identity.trim())
    ? credential.office_identity.trim()
    : 'personal'
  const cookies = [
    ['xhx_token', accessToken],
    ['raccoon_token', accessToken],
    ['raccoon_refresh_token', credential?.refresh_token ?? credential?.refreshToken ?? ''],
    ['user_id', String(credential?.user_id ?? credential?.userId ?? '')],
    ['user_name', String(credential?.nickname ?? account.nickname ?? '')],
    ['office_identity', officeIdentity],
  ]
  const fingerprint = raccoonCookieFingerprint(cookies)
  const cookiesDb = path.join(profile, 'Default', 'Network', 'Cookies')
  const legacyCookiesDb = path.join(profile, 'Default', 'Cookies')
  const hasPersistedCookies = existsSync(cookiesDb) || existsSync(legacyCookiesDb)
  if (!hasPersistedCookies || readRaccoonCookieMarker(profile) !== fingerprint) {
    await syncRaccoonProfileCookies(browser, profile, cookies, fingerprint)
  }

  // 以完全普通的无调试参数模式打开该账号专属持久 Profile，避免阿里云滑块 2.0 误判自动化环境。
  const visible = spawn(browser, [
    `--user-data-dir=${profile}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--window-size=1400,950',
    '--lang=zh-CN',
    `--proxy-bypass-list=${RACCOON_PROXY_BYPASS}`,
    RACCOON_CLAIM_URL,
  ], { stdio: 'ignore', detached: true, windowsHide: false })
  visible.unref?.()
  return {
    ok: true,
    accountId,
    nickname: account.nickname || credential?.nickname || '',
    url: RACCOON_CLAIM_URL,
    profile,
  }
}

const handlers = {
  async ping() {
    return { channels: CHANNELS, bridge: 'pack', pack: PACK }
  },
  // 哪些账号真的有凭据。
  //
  // `account.create` 会先往账号表里写一条「昵称等于 id」的占位记录，登录完成后
  // 才补上凭据。如果登录窗口在中途丢了（浏览器被关、进程重启、用户走开），
  // 那条记录会永久留着，形状与「正在登录」完全一致——网关只看昵称分不出来，
  // 于是页面上会多出一个点不动的「等待授权」账号。
  //
  // 判据取**凭据是否存在**：占位记录没有凭据，真账号有。这比「本次会话记不
  // 记得这个 id」可靠得多，后者会在进程重启后把旧占位当成新的。
  async 'credential.presence'(payload) {
    // An unavailable persistent store is unknown, not proof of missing tokens.
    if (credentialsReady === 'unavailable' || credentialsReady.startsWith('memory-fallback:')) {
      throw new Error('Persistent credential store is unavailable; account cleanup is suspended')
    }
    const ids = Array.isArray(payload?.accountIds) ? payload.accountIds : []
    const provider = payload?.provider
    const listed = await rpc('account.list', { provider: PACK_PROVIDER(provider ?? '') })
    const byId = new Map((listed?.accounts ?? []).map(row => [row.id, row]))
    const present = {}
    for (const id of ids) {
      const ref = byId.get(id)?.credentialRef
      if (typeof ref !== 'string' || ref === '') { present[id] = false; continue }
      const described = await ctx.credentials.describe(ref)
      present[id] = described?.configured === true
    }
    return { present }
  },
  // Qoder 系的签到状态。
  //
  // ## 为什么不能转发 `credits.status`
  //
  // pack.js 的 `collectCreditsStatus` 对 Qoder 走的是**默认实现**
  // `fetchCheckinStatus`，而那个函数打的是 `CHECKIN_ACTIVITY_STATUS_PATH`
  // （`/v2/billing/meter/checkin-activity-status`）——那是 Buddy 系的端点。
  //
  // Qoder 上这个路径是 404，`fetchCheckinStatus` 于是返回 null，网关侧收到
  // 一排 `status: null`，控制台永远显示「未知」。而 Qoder 的签到判据**本来
  // 就不是签到状态端点**：`claimQoderDailyCheckin` 看的是 `/sash/api/v1/me/campaigns`
  // 里有没有 `actionType === 'CLAIM_BENEFIT'` 且 `claimStatus === 'CLAIMABLE'`
  // 的活动。三者必须一致，所以这里按 claim 的判据重算，而不是猜。
  //
  // ## 为什么还要刷新 token
  //
  // 凭据里的 `access_token` 是短期令牌（实测 30 天），过期后所有 `/sash/` 端点
  // 都回 401 `TOKEN_EXPIRE`。`account.refresh` 会续期并写回，但它是个写动作、
  // 一次只刷一个账号。状态查询是只读的冷数据，每轮都要跑，所以这里用凭据里的
  // `refresh_token` 现换一个**只用于本次查询**的短期令牌，**不写回存储** ——
  // 写回会与 `account.refresh` 的 refresh_token 轮换抢同一份凭据。
  async 'qoder.checkinStatus'(payload) {
    const provider = payload?.provider
    const product = QODER_PRODUCTS[provider]
    if (product === undefined) throw new Error(`不是 Qoder 渠道：${provider}`)
    const listed = await rpc('account.list', { provider })
    const accounts = (listed?.accounts ?? []).filter(
      row => typeof row.id === 'string' && typeof row.credentialRef === 'string')
    const results = new Array(accounts.length)
    const concurrency = Math.min(4, Math.max(1, accounts.length))
    let cursor = 0
    const worker = async () => {
      while (cursor < accounts.length) {
        const idx = cursor++
        const entry = accounts[idx]
        try {
          const resolved = await ctx.credentials.resolve(entry.credentialRef)
          if (resolved?.value === undefined) {
            results[idx] = { accountId: entry.id, nickname: entry.nickname, status: null }
            continue
          }
          const credential = JSON.parse(resolved.value)
          const token = await qoderQueryToken(credential, product)
          if (token === undefined) {
            results[idx] = { accountId: entry.id, nickname: entry.nickname, status: null }
            continue
          }
          results[idx] = {
            accountId: entry.id,
            nickname: entry.nickname,
            status: await qoderCheckinStatus(token, product),
          }
        } catch (error) {
          pushLog('warn', `[channel-pack] qoder.checkinStatus ${entry.id} 失败: ${String(error)}`)
          results[idx] = { accountId: entry.id, nickname: entry.nickname, status: null }
        }
      }
    }
    await Promise.all(Array.from({ length: concurrency }, worker))
    return { accounts: results }
  },
  async 'account.create'(payload) {
    if (credentialsReady === 'unavailable' || credentialsReady.startsWith('memory-fallback:')) {
      throw new Error('Persistent credential store is unavailable; repair it before adding accounts')
    }
    const provider = payload?.provider
    if (typeof provider !== 'string' || !CHANNELS.includes(provider)) {
      throw new Error('未知渠道')
    }
    const value = await rpc('account.create', {
      ...payload,
      provider: PACK_PROVIDER(provider),
    })
    return value
  },
  async 'login.poll'(payload) {
    if (credentialsReady === 'unavailable' || credentialsReady.startsWith('memory-fallback:')) {
      throw new Error('Persistent credential store is unavailable; login cannot be saved safely')
    }
    const value = await rpc('login.poll', {
      accountId: payload?.accountId,
      provider: PACK_PROVIDER(payload?.provider ?? ''),
    })
    return value
  },
  async 'account.list'(payload) {
    const value = await rpc('account.list', { provider: PACK_PROVIDER(payload?.provider ?? '') })
    return value
  },
  async 'raccoon.openClaim'(payload) {
    return await openRaccoonClaim(payload)
  },
  async 'account.delete'(payload) {
    return await rpc('account.delete', { accountId: payload?.accountId })
  },
  async 'account.update'(payload) {
    return await rpc('account.update', {
      accountId: payload?.accountId,
      patch: payload?.patch,
    })
  },
  /**
   * 把插件自己的 OpenAI 兼容网关拉到**备用端口**上。
   *
   * 为什么需要它：对话转发目标是插件网关（默认 8326，由 DSH 桌面端持有）。
   * DSH 没开时那个端口是空的，网关于是只能回 `ConnectError` —— 而账号、令牌、
   * 积分全都正常，用户看到的是「转发失败」，会误以为号池坏了。
   *
   * 为什么必须是备用端口：8326 归 DSH，桥抢过来会让 DSH 自己 bind 失败并静默
   * 降级（见上方 `DSH_OPENAI_GATEWAY_ENABLED` 那段）。所以这里用 18326，只
   * 在 8326 确实没人监听时才拉起，且**绝不**去碰 8326。
   *
   * 实现上不能指望 pack.js 提供这个 RPC —— 它没有（`gateway.ensure` 会回
   * unknown method，Python 侧原先就是被这条空路径骗了）。桥必须自己起：
   * `apply()` 会启动网关，端口由 `DSH_OPENAI_GATEWAY_PORT` 决定。
   */
  async 'gateway.ensure'(payload) {
    const requested = Number(payload?.port ?? FALLBACK_GATEWAY_PORT)
    const port = Number.isInteger(requested) && requested > 1024 && requested < 65536
      ? requested
      : FALLBACK_GATEWAY_PORT
    // 目标端口已在监听：说明网关已经就绪（可能是别处起的），直接用。
    if (await isPortOpen(port)) {
      return { running: true, address: { host: '127.0.0.1', port }, apiKey: readGatewayKey(), spawned: false }
    }
    // 同一进程只起一次；重复调用复用同一个 Promise。
    if (gatewayStarting === null) {
      gatewayStarting = startGatewayOn(port).catch((error) => {
        gatewayStarting = null
        throw error
      })
    }
    await gatewayStarting
    const running = await isPortOpen(port)
    return {
      running,
      address: { host: '127.0.0.1', port },
      apiKey: readGatewayKey(),
      spawned: true,
    }
  },
  async 'credits.balances'(payload) {
    const provider = PACK_PROVIDER(payload?.provider ?? '')
    const readCodeArtsAk = async (credentialRef) => {
      if (typeof credentialRef !== 'string' || !credentialRef) return ''
      try {
        const resolved = await ctx.credentials.resolve(credentialRef)
        const parsed = resolved?.value ? JSON.parse(resolved.value) : null
        return typeof parsed?.access_key_id === 'string' ? parsed.access_key_id : ''
      } catch {
        return ''
      }
    }
    const preAkById = new Map()
    if (provider === 'codearts') {
      const preListed = await rpc('account.list', { provider: 'codearts' }).catch(() => null)
      for (const account of preListed?.accounts ?? []) {
        if (account?.id && account?.credentialRef) {
          preAkById.set(account.id, {
            credentialRef: account.credentialRef,
            accessKeyId: await readCodeArtsAk(account.credentialRef),
          })
        }
      }
    }
    const value = await rpc('credits.balances', payload)
    if (provider !== 'codearts' || !Array.isArray(value?.accounts)) return value
    const expired = value.accounts.filter((row) =>
      typeof row?.accountId === 'string'
      && typeof row?.error === 'string'
      && /APIG\.0602|security token has expired/i.test(row.error),
    )
    if (expired.length === 0) return value
    // CodeArts 的 security_token 仅 2 小时有效；查积分遇到 APIG.0602 时先同步磁盘：
    // 若启动首轮 refreshAll 或另一进程已在途中换好了新令牌，则直接重查积分，不再强刷，
    // 避免与一次性 refresh_token 轮换撞出假阳性 STS5.1806。
    await ctx.credentials?.syncFromDisk?.(true)
    const listed = await rpc('account.list', { provider: 'codearts' }).catch(() => null)
    const byId = new Map((listed?.accounts ?? []).map((row) => [row.id, row]))
    const refreshErrors = new Map()
    let refreshedAny = false
    for (const row of expired) {
      const account = byId.get(row.accountId)
      if (account && account.refreshable === false) continue
      const snapshot = preAkById.get(row.accountId)
      const credRef = account?.credentialRef || snapshot?.credentialRef || ''
      const prevAk = snapshot?.accessKeyId || ''
      const currentAk = await readCodeArtsAk(credRef)
      if (prevAk && currentAk && currentAk !== prevAk) {
        refreshedAny = true
        continue
      }
      try {
        await rpc('account.refresh', {
          accountId: row.accountId,
          force: true,
          ...(prevAk ? { failedAccessKeyId: prevAk } : {}),
        })
        refreshedAny = true
      } catch (error) {
        const message = String(error?.message ?? error)
        await ctx.credentials?.syncFromDisk?.(true)
        const latestAk = await readCodeArtsAk(credRef)
        if (prevAk && latestAk && latestAk !== prevAk) {
          refreshedAny = true
          continue
        }
        pushLog('warn', `[channel-pack] codearts credits.balances 自动续期 ${row.accountId} 失败: ${message}`)
        refreshErrors.set(row.accountId, message)
      }
    }
    if (!refreshedAny && refreshErrors.size === 0) return value
    const retried = refreshedAny
      ? await rpc('credits.balances', payload).catch(() => value)
      : value
    if (refreshErrors.size === 0 || !Array.isArray(retried?.accounts)) return retried
    return {
      ...retried,
      accounts: retried.accounts.map((row) => {
        const err = refreshErrors.get(row?.accountId)
        if (!err || row?.balance) return row
        return { ...row, error: err }
      }),
    }
  },
  // 其余方法一律原样转发，避免桥接层成为能力瓶颈。
  async forward(method, payload) {
    return await rpc(method, payload)
  },
}

async function handle(message) {
  const id = message?.id
  const method = message?.method
  try {
    if (typeof method !== 'string') throw new Error('缺少 method')
    const known = Object.prototype.hasOwnProperty.call(handlers, method)
    const result = known
      ? await withTimeout(handlers[method](message.payload ?? {}), CALL_TIMEOUT_MS, method)
      : await withTimeout(handlers.forward(method, message.payload ?? {}), CALL_TIMEOUT_MS, method)
    emit({ id, ok: true, value: result })
  } catch (error) {
    emit({ id, ok: false, error: { message: String(error?.message ?? error) } })
  }
}

async function main() {
  try {
    const info = await load()
    emit({ ready: true, channels: CHANNELS, pack: info.name, path: PACK,
           patched: info.patched,
           credentials: credentialsReady, attachments: attachmentsReady })
  } catch (error) {
    emit({ ready: false, error: String(error?.message ?? error) })
    process.exit(1)
  }
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
  let inFlight = 0
  let closing = null
  let queue = Promise.resolve()
  const drainIfDone = () => {
    if (closing !== null && inFlight === 0) {
      queue.then(() => { killGatewayChild(); process.exit(0) })
    }
  }
  // 桥被强杀/父进程消失时也要带走网关子进程，否则孤儿会占着 18326，
  // 下一次 ensure 会误判「已在运行」而连到一个即将死掉的监听。
  process.on('exit', killGatewayChild)
  process.on('SIGTERM', () => { killGatewayChild(); process.exit(0) })
  process.on('SIGINT', () => { killGatewayChild(); process.exit(0) })
  process.on('SIGHUP', () => { killGatewayChild(); process.exit(0) })
  rl.on('line', (line) => {
    const text = line.trim()
    if (!text) return
    let message
    try { message = JSON.parse(text) } catch {
      emit({ id: null, ok: false, error: { message: '请求不是合法 JSON' } })
      return
    }
    inFlight += 1
    // 串行执行：pack.js 的 pool 与 pending 表不是并发安全的。
    queue = queue.then(() => handle(message)).catch((error) => {
      emit({ id: message?.id ?? null, ok: false, error: { message: String(error?.message ?? error) } })
    }).finally(() => { inFlight -= 1; drainIfDone() })
  })
  // stdin 关闭只是「不会再有请求」，不等于「可以立刻退出」：
  // 直接 exit 会把还在跑的 account.create 砍断，Python 侧永远等不到回复。
  rl.on('close', () => { closing = true; drainIfDone() })
}

await main()
