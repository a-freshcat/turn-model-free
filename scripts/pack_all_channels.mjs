// 一次把 13 家的 account.create 都走一遍，打印真实 loginUrl。
// 这是「复用插件而不重写」的可行性证明。
import { pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'

const DSH_HOME = process.env.DSH_PACK_HOME
  || 'C:/Users/handsomeboys/.dsh/profiles/desktop/node_modules/dsh-our-free-model'
const PACK = `${DSH_HOME}/vendor/channel-pack/pack.js`
const DSH_MODULES = process.env.DSH_NODE_MODULES || 'D:/ai_ds/resources/app/dsh/node_modules'
const require = createRequire(pathToFileURL(`${DSH_MODULES}/`))
const { Context } = require('@deepseek-ai/cordis')

const store = new Map()
const ctx = new Context()
ctx.logger = Object.assign(ctx.logger ?? {}, { info() {}, warn() {}, error() {}, debug() {} })
ctx.credentials = {
  async get(k) { return store.get(k) },
  async set(k, v) { store.set(k, v) },
  async delete(k) { store.delete(k) },
  async list() { return [...store.keys()] },
  async resolve(k) { const v = store.get(k); return v === undefined ? undefined : v },
}
ctx.llm = {
  registerAdapter() {}, listModels() { return [] }, listProviders() { return [] },
  resolveModelInfo() { return undefined }, stream() { return (async function* () {})() },
}
ctx.commands = { register() {} }
const registered = []
ctx.reflect.provide('connection', { fetch: { register(spec) { registered.push(spec) } } })

const mod = await import(pathToFileURL(PACK).href)
await mod.apply(ctx, {})

const endpoint = registered.find(r => r.path === '/api/channel-pack')
if (!endpoint) { console.error('endpoint not registered'); process.exit(1) }

let seq = 0
async function rpc(method, payload) {
  const body = JSON.stringify({ type: 'client-request', rpcId: `p${++seq}`,
    method: 'channel-pack', payload: { method, payload } })
  const response = await endpoint.fetch(new Request('http://localhost/api/channel-pack', {
    method: 'POST', headers: { 'content-type': 'application/json' }, body }))
  return JSON.parse(await response.text())
}

// 有些渠道的 account.create 会阻塞（等本地回调、等远端配置），逐个给超时，
// 不让一家拖住整轮。
function withTimeout(promise, ms, label) {
  return Promise.race([
    promise,
    new Promise((_, reject) => setTimeout(() => reject(new Error(`timeout ${ms}ms`)), ms).unref?.()),
  ])
}

const PER_CALL_MS = Number(process.env.PER_CALL_MS || 15000)

const CHANNELS = ['codearts', 'buddy', 'workbuddy', 'lobsterai', 'qoder', 'qodercn',
  'trae', 'cline', 'raccoon', 'minimax', 'gemini']

const rows = []
for (const provider of CHANNELS) {
  let line
  try {
    const out = await withTimeout(rpc('account.create', { provider }), PER_CALL_MS, provider)
    const result = out?.result
    if (result?.ok === true) {
      const url = result.value?.loginUrl ?? ''
      let host = '(empty)'
      try { host = new URL(url).host } catch {}
      // 完整 URL 里带 state/ticket 等一次性凭据，只打印 host + 前 60 字符判断形态
      line = { provider, ok: true, host, head: url.slice(0, 70) }
    } else {
      line = { provider, ok: false, error: (result?.error?.message ?? JSON.stringify(result)).slice(0, 100) }
    }
  } catch (error) {
    line = { provider, ok: false, error: `${error.constructor.name}: ${String(error.message).slice(0, 90)}` }
  }
  rows.push(line)
  const tag = line.ok ? 'OK ' : 'ERR'
  console.log(`${tag} ${line.provider.padEnd(12)} ${line.ok ? line.host : line.error}`)
  if (line.ok) console.log(`    ${line.head}`)
}

console.log('\nsummary: %d ok / %d total', rows.filter(r => r.ok).length, rows.length)
