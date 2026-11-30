// 探针：在纯 Node 里加载 our-free-model 的 pack.js，直接调 account.create。
// 目的：证明网关不必用 Python 重写 12 家登录，可以复用现成实现。
//
// 用法：
//   node scripts/pack_probe.mjs            # 只加载 + 列 provider
//   node scripts/pack_probe.mjs buddy       # 对指定 provider 调 account.create
import { pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'

const DSH_HOME = process.env.DSH_PACK_HOME
  || 'C:/Users/handsomeboys/.dsh/profiles/desktop/node_modules/dsh-our-free-model'
const PACK = `${DSH_HOME}/vendor/channel-pack/pack.js`
const DSH_MODULES = process.env.DSH_NODE_MODULES || 'D:/ai_ds/resources/app/dsh/node_modules'

// pack.js 用裸包名 import @deepseek-ai/*，那些包装在 DSH app 的 node_modules 下。
// 这里把解析路径指过去，而不是复制或改写 pack.js。
const require = createRequire(pathToFileURL(`${DSH_MODULES}/`))

// —— 最小 ctx ——
// pack.js 的每个驱动都 `extends Service`，而 cordis 的 Service 构造器会调用
// `ctx.reflect.provide(...)`。所以 ctx 不能是普通对象，必须是真正的 cordis
// Context ——否则第一个 `new CodeArtsAuth(ctx)` 就会炸在 reflect 上。
const { Context } = require('@deepseek-ai/cordis')
const store = new Map()
const logs = []

const ctx = new Context()
ctx.logger = Object.assign(ctx.logger ?? {}, {
  info: (...a) => logs.push(['info', ...a]),
  warn: (...a) => logs.push(['warn', ...a]),
  error: (...a) => logs.push(['error', ...a]),
  debug: () => {},
})
ctx.credentials = {
  async get(key) { return store.get(key) },
  async set(key, value) { store.set(key, value) },
  async delete(key) { store.delete(key) },
  async list() { return [...store.keys()] },
}
// pack.js 只用这几项：注册适配器、列模型/提供商、流式取数。
// 探针只需要登录链路，这些给到「存在且不崩」即可。
ctx.llm = {
  registerAdapter() {},
  listModels() { return [] },
  listProviders() { return [] },
  resolveModelInfo() { return undefined },
  stream() { return (async function* () {})() },
}
ctx.commands = { register() {} }

// pack.js 通过 `connection.fetch.register({path, fetch})` 暴露 RPC。
// 但这个注册发生在 `ctx.inject(["connection"], cb)` 的回调里 —— 必须让 cordis
// 真正把 connection 认作一个服务，回调才会被触发。直接赋值 ctx.connection 不行：
// 那样只是普通属性，DI 看不到。
const registered = []
ctx.reflect.provide('connection', {
  fetch: {
    register(spec) { registered.push(spec) },
  },
})

const packUrl = pathToFileURL(PACK).href
let mod
try {
  mod = await import(packUrl)
} catch (error) {
  console.error('IMPORT FAILED:', error.code || error.name, '-', error.message.slice(0, 400))
  process.exit(1)
}

console.log('import OK')
console.log('  exports :', Object.keys(mod).join(', '))
console.log('  name    :', mod.name)
console.log('  inject  :', JSON.stringify(mod.inject))

if (typeof mod.apply !== 'function') {
  console.error('no apply() — nothing else to test')
  process.exit(1)
}

try {
  await mod.apply(ctx, {})
  console.log('apply   : OK')
} catch (error) {
  console.log('apply   : FAILED', error.constructor.name, '-', String(error.message).slice(0, 400))
  console.log('  logs  :', logs.slice(-5).map(r => r.join(' ').slice(0, 160)).join(' | '))
  process.exit(1)
}

// RPC 表通过 connection.fetch.register 注册；拦下来就能直接调。
console.log('  registered paths:', registered.map(r => `${r.path}[${r.methods}]`).join(', ') || '(none)')

const provider = process.argv[2]
if (!provider) {
  console.log('  (pass a provider to call account.create)')
  process.exit(0)
}

const endpoint = registered.find(r => r.path === '/api/channel-pack')
if (!endpoint) {
  console.error('channel-pack endpoint not registered')
  process.exit(1)
}

// 走真实 fetch 契约：构造 Request，让 pack.js 自己解析。
async function rpc(method, payload, timeoutMs = 60_000) {
  // pack.js 校验：type==="client-request"、method===CHANNEL_PACK_ENDPOINT("channel-pack")、
  // payload.method 是字符串、且 payload 自身有 `payload` 字段。
  const body = JSON.stringify({
    type: 'client-request',
    rpcId: `probe-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
    method: 'channel-pack',
    payload: { method, payload },
  })
  const request = new Request('http://localhost/api/channel-pack', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body,
  })
  const timer = new Promise((_, reject) => setTimeout(() => reject(new Error('timeout')), timeoutMs))
  const response = await Promise.race([endpoint.fetch(request), timer])
  const text = await response.text()
  try { return JSON.parse(text) } catch { return { raw: text, status: response.status } }
}

console.log('\n--- account.create(%s) ---', provider)
try {
  const out = await rpc('account.create', { provider })
  const value = out?.value?.ok === true ? out.value.value : out?.value ?? out
  console.log(JSON.stringify(value, null, 2).slice(0, 1200))
} catch (error) {
  console.log('FAILED:', error.constructor.name, '-', String(error.message).slice(0, 400))
}
