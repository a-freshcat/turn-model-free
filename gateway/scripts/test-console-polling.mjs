#!/usr/bin/env node
/**
 * 控制台轮询行为验证：跑**真的** console.mjs，只是把 DOM / fetch / 定时器换掉。
 *
 * 为什么不用静态断言：这一块最容易"看起来改了"。旧代码是一行
 * `setInterval(() => { if (connected) void load() }, 15_000)`，里面 load() 会
 * 把每个渠道的积分重查一遍 —— 6 个渠道有账号时约 14 次调用 / 15 秒，其中
 * `credits.balances` 对每个账号都是一次真实上游请求。只 grep 关键字证明不了
 * 「热数据不再走上游」，必须让代码跑一遍、数请求。
 *
 *   node scripts/test-console-polling.mjs
 *
 * 覆盖：
 *   1. 首轮：账号/模型/渠道统计 + 一次积分；之后只拉本机热数据；
 *   2. 单轮热数据只有 /ui/quota、/ui/state、/ui/protection，零 /ui/rpc；
 *   3. 积分到 5 分钟才重查，期间沿用上次读数（不是「无读数」）；
 *   4. 切成「仅手动」后不再自动查积分，点刷新才查；
 *   5. 窗口不可见时停表，回到前台补一轮；
 *   6. `#bootstrap=<token>` 静默换会话，并从地址栏抹掉令牌。
 */

import { readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(HERE, '..')
const MODULE = join(ROOT, 'web', 'console.mjs')

const failures = []
let checks = 0
function check(name, actual, expected) {
  checks += 1
  const ok = JSON.stringify(actual) === JSON.stringify(expected)
  if (!ok) failures.push(`${name}: 期望 ${JSON.stringify(expected)}，实际 ${JSON.stringify(actual)}`)
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}  (${JSON.stringify(actual)})`)
}
function ok(name, condition, detail = '') {
  checks += 1
  if (!condition) failures.push(`${name}${detail ? '：' + detail : ''}`)
  console.log(`${condition ? 'PASS' : 'FAIL'}  ${name}${detail && !condition ? `  (${detail})` : ''}`)
}

/* ---------------------------------------------------------------- DOM 假件 */

/*
 * 这个桩只做一件事：让 `innerHTML = ...` 里的账号行与行内按钮变成可以点击的
 * 对象。它**不是**浏览器，只认识本项目 roster 用到的两种形状：
 *   <div class="acct …" data-id="…"> … <button … data-act="…" …>
 * 够用来验证「点了领取按钮会发哪几个请求」，不做 CSS、布局或事件冒泡。
 */
function parseActions(html) {
  const buttons = []
  const re = /<button\b([^>]*)>/g
  let match
  while ((match = re.exec(html)) !== null) {
    const attrs = match[1]
    const action = /data-act="([^"]*)"/.exec(attrs)
    if (!action) continue
    const cls = /class="([^"]*)"/.exec(attrs)
    const disabled = /\sdisabled(\s|>|=)/.test(attrs + '>')
    const title = /title="([^"]*)"/.exec(attrs)
    buttons.push(makeElement(action[1], {
      classText: cls ? cls[1] : '',
      disabled,
      title: title ? title[1] : '',
    }))
  }
  return buttons
}

function parseRows(html) {
  const rows = []
  // 行的判据必须带 data-id：行内还有 `class="acct-avatar"`、`acct-meta` 这些
  // 前缀相同的子元素，只匹配 `class="acct` 会在第一个子元素处就把行截断。
  const re = /<div class="acct[^"]*" data-id="([^"]*)">([\s\S]*?)(?=<div class="acct[^"]*" data-id=|$)/g
  let match
  while ((match = re.exec(html)) !== null) {
    const row = makeElement(`acct-${match[1]}`)
    row.dataset.id = match[1]
    row.innerHTML = match[2]
    row.buttons = parseActions(match[2])
    row.classList.contains = name => /(^|\s)acct(\s|$)/.test('acct') && name === 'acct'
    rows.push(row)
  }
  return rows
}

function makeElement(id, extra = {}) {
  const element = {
    id,
    textContent: '',
    _html: '',
    get innerHTML() { return this._html },
    set innerHTML(value) {
      this._html = String(value)
      // 渲染后立刻建出可点的子件，测试才能「点一下按钮」。
      this.buttons = parseActions(this._html)
      this.rows = parseRows(this._html)
    },
    value: '',
    hidden: false,
    disabled: false,
    title: '',
    dataset: {},
    style: {},
    classList: {
      _on: new Set(),
      toggle(name, on) { if (on) this._on.add(name); else this._on.delete(name) },
      add(name) { this._on.add(name) },
      remove(name) { this._on.delete(name) },
      contains(name) { return this._on.has(name) },
    },
    listeners: {},
    addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler) },
    removeEventListener() {},
    querySelector(selector) {
      if (selector === '[data-act="claim"]') {
        return (this.buttons || []).find(btn => btn.dataset.act === 'claim') || null
      }
      const act = /\[data-act="([^"]+)"\]/.exec(selector)
      if (act) return (this.buttons || []).find(btn => btn.dataset.act === act[1]) || null
      return makeElement(`${id}-child`)
    },
    querySelectorAll(selector) {
      if (selector === '.acct') return this.rows || []
      if (selector === '[data-act]') return this.buttons || []
      const act = /\[data-act="([^"]+)"\]/.exec(selector)
      if (act) return (this.buttons || []).filter(btn => btn.dataset.act === act[1])
      return []
    },
    focus() {},
    click() {},
    appendChild() {},
    ...extra,
  }
  // 按钮自己记录 data-act，行内查找依赖它。
  const act = /^(test|models|refresh|delete|toggle|claim)$/.test(id) ? id : null
  if (act) element.dataset.act = act
  return element
}

const elements = new Map()
const elementFor = id => {
  if (!elements.has(id)) elements.set(id, makeElement(id))
  return elements.get(id)
}

const timers = []
function fakeSetInterval(handler, delay) {
  const timer = { handler, delay, cleared: false, kind: 'interval' }
  timers.push(timer)
  return timers.length
}
function fakeSetTimeout(handler, delay) {
  const timer = { handler, delay, cleared: false, kind: 'timeout' }
  timers.push(timer)
  return timers.length
}
function fakeClear(id) {
  const timer = timers[id - 1]
  if (timer) timer.cleared = true
}

/** 跑一轮：只跑已注册且未清除的 interval，模拟时间推进 delay 毫秒。 */
async function tick(delay) {
  const due = timers.filter(timer => !timer.cleared && timer.kind === 'interval' && timer.delay === delay)
  for (const timer of due) await timer.handler()
  // 让 load() 里的 await 链跑完。
  await new Promise(resolve => setImmediate(resolve))
}

/* ---------------------------------------------------------------- 上游假件 */

const requests = []
let creditsGeneration = 0
let codeartsFixture = null
let codeartsIds = ['ca-a', 'ca-b']
// 签到相关：领取是一次写操作，要能验证「点了到底发了几次、发给了谁」。
const claims = []
let checkinState = false

function quotaPayload() {
  return {
    ok: true,
    api_base: 'http://127.0.0.1:8199/v1',
    api_key: 'test-key-value',
    accounts: [
      {
        id: 'local-a', name: 'local@example.com', status: 'active', updated_at: 1_700_000_000,
        provider: 'antigravity', driver: 'antigravity',
        models: [
          { id: 'gemini-2-flash', name: 'gemini-2-flash', remaining: 40, pool: 'gemini_shared', reset_at: 1_900_000_000 },
          { id: 'claude-sonnet', name: 'claude-sonnet', remaining: 70, pool: 'claude_gpt', reset_at: 1_900_100_000 },
        ],
      },
      {
        // 官方 API Key 账号：本机渠道，但没有配额目录可读。后端给 model_count，
        // 不给百分比。页面必须据此渲染成「无可读额度」，而不是三条「未知」进度条。
        id: 'gem-key-1', name: 'key@example.com', status: 'active', updated_at: 1_700_000_000,
        provider: 'gemini_api', driver: 'gemini', models: [], model_count: 2,
      },
    ],
  }
}

function rpcPayload(method, payload) {
  if (codeartsFixture) {
    if (method === 'provider.status') {
      return { ok: true, value: { statuses: {
        codearts: { accounts: { total: codeartsIds.length }, capabilities: { plugin: true, balances: true } },
      } } }
    }
    if (method === 'account.list') {
      return { ok: true, value: { accounts: codeartsIds.map(id => ({
        id, nickname: id, provider: 'codearts', enabled: true, status: 'active',
      })) } }
    }
    if (method === 'credits.balances') return codeartsFixture()
  }
  if (method === 'provider.status') {
    // `plugin` 是后端新增的分流标志。前端不再靠 `id !== 'antigravity'` 判断
    // 「这个渠道的账号在插件里」——加一个本机渠道（gemini_api）之后那条判断
    // 就会让它被当成插件渠道去查积分。夹具必须带上这个字段，否则测的不是
    // 真实契约。
    return { ok: true, value: { statuses: {
      antigravity: { accounts: { total: 1, enabled: 1 }, models: { total: 2, disabled: 0 },
                     capabilities: { claim: false, checkin: false, creditStatus: false,
                                     balances: true, refresh: true, plugin: false, login: 'oauth' } },
      gemini_api:  { accounts: { total: 1, enabled: 1 }, models: { total: 2, disabled: 0 },
                     capabilities: { claim: false, checkin: false, creditStatus: false,
                                     balances: false, refresh: true, plugin: false, login: 'key' } },
      buddy: { accounts: { total: 1, enabled: 1 }, models: { total: 3, disabled: 0 },
               capabilities: { claim: true, checkin: false, creditStatus: true,
                               balances: true, refresh: true, plugin: true, login: 'vendor' } },
    } } }
  }
  if (method === 'account.test') {
    // 复现插件真实的失败形状：原因在 `message`（不是 `error`），
    // 另带 `raw` 上游原文。前端只读 `error` 时就会显示「未知原因」。
    return { ok: true, value: {
      accountId: payload?.accountId || 'buddy-1',
      nickname: '埃尔温',
      modelId: 'GLM-5.2',
      ok: false,
      message: '无法确认：codearts: 所有账号的凭证均已失效（上游：'
        + '{"error_msg":"Bad request: the security token has expired",'
        + '"error_code":"APIG.0602"} ），请在 Channel Pack 重新登录 CodeArts',
      raw: '{"error_msg":"Bad request: the security token has expired","error_code":"APIG.0602"}',
    } }
  }
  if (method === 'account.refresh') {
    return {
      ok: false,
      error: {
        message: '刷新失败：CodeArts token request failed: 400 '
          + '{"error_code":"STS5.1806","error_msg":"invalid refresh token: \'the refresh token has been used\'"}',
      },
    }
  }
  if (method === 'credits.status') {
    // 签到态：第一次读是「今日未签」，领取之后变「今日已签」。
    return { ok: true, value: { accounts: [{
      accountId: 'buddy-1',
      nickname: '埃尔温',
      status: { todayCheckedIn: checkinState, todayCredit: checkinState ? 200 : 0 },
    }] } }
  }
  if (method === 'credits.claimAll') {
    claims.push(payload?.provider || '')
    checkinState = true
    return { ok: true, value: {
      results: [{ accountId: 'buddy-1', nickname: '埃尔温',
                  outcome: { kind: 'claimed', message: '领取成功' } }],
      summary: { claimed: 1, totalCredit: 200, alreadyClaimed: 0, inactive: 0, failed: 0 },
    } }
  }
  if (method === 'account.list') {
    return { ok: true, value: { accounts: [
      { id: 'buddy-1', nickname: '埃尔温', provider: 'buddy', status: 'active', enabled: true },
    ] } }
  }
  if (method === 'credits.balances') {
    creditsGeneration += 1
    return { ok: true, value: { accounts: [{
      accountId: 'buddy-1', balance: { total: 1, packages: [
        { name: '积分包', total: 1000, remaining: 1000 - creditsGeneration, unit: 'credits' },
      ] },
    }] } }
  }
  return { ok: true, value: {} }
}

let sessionExpired = false
let rejectSessionKey = false

function fakeFetch(url, options = {}) {
  const method = options.method || 'GET'
  const body = options.body ? JSON.parse(options.body) : null
  requests.push({ url, method, rpc: body?.method || '', body })
  if (url.startsWith('/ui/session')) {
    if (rejectSessionKey && body?.key) {
      return Promise.resolve({
        ok: false,
        status: 401,
        text: () => Promise.resolve(JSON.stringify({ ok: false, error: { message: '网关密钥无效' } })),
      })
    }
    sessionExpired = false
    return Promise.resolve({
      ok: true,
      status: 200,
      text: () => Promise.resolve(JSON.stringify({ ok: true })),
    })
  }
  if (sessionExpired) {
    return Promise.resolve({
      ok: false,
      status: 401,
      text: () => Promise.resolve(JSON.stringify({ ok: false, error: { message: '请先连接本机网关' } })),
    })
  }
  let payload
  if (url.startsWith('/ui/quota')) payload = quotaPayload()
  else if (url.startsWith('/ui/state')) {
    payload = { ok: true, accounts: [{ id: 'local-a', status: 'active', in_flight: 0, max_concurrency: 2 }], models: ['gemini-2-flash'] }
  } else if (url.startsWith('/ui/protection')) {
    payload = { ok: true, paused: false, active_requests: 0, max_active_requests: 2, max_dispatch_per_minute: 20 }
  } else if (url === '/ui/update-check') payload = {
    current_version: '1.5.5', latest_version: '1.5.6', update_available: true, can_install: true,
  }
  else if (url.startsWith('/ui/rpc')) payload = rpcPayload(body?.method, body?.payload)
  else payload = { ok: true }
  return Promise.resolve({
    ok: true,
    status: 200,
    text: () => Promise.resolve(JSON.stringify(payload)),
  })
}

/* ---------------------------------------------------------------- 环境 */

const hash = process.env.POLL_TEST_HASH || ''
const desktop = process.env.POLL_TEST_DESKTOP === '1'
const location = { origin: 'http://127.0.0.1:8199', pathname: '/', search: desktop ? '?desktop=1' : '', hash }
const bodyClasses = new Set()
const htmlSource = readFileSync(join(ROOT, 'web', 'console.html'), 'utf8')
const railItems = [...htmlSource.matchAll(/<button\b[^>]*class="rail-item[^"]*"[^>]*data-view="([^"]+)"/g)]
  .map(([, view]) => {
    const el = makeElement(`rail-${view}`)
    el.dataset.view = view
    return el
  })
const viewSections = [...htmlSource.matchAll(/<section\b[^>]*class="view"[^>]*id="([^"]+)"/g)]
  .map(([, id]) => {
    const el = elementFor(id)
    el.hidden = id !== 'view-pool'
    return el
  })
const documentStub = {
  title: '',
  hidden: false,
  body: { dataset: {}, classList: bodyClasses },
  getElementById: elementFor,
  querySelector: elementFor,
  querySelectorAll(selector) {
    if (selector === '.rail-item') return railItems
    if (selector === '.view') return viewSections
    return []
  },
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler) },
  listeners: {},
}

// 弹窗内容要能断言：探活失败时那句「未知原因」曾经把真实结论吞掉。
const alerts = []
globalThis.window = {
  addEventListener() {},
  alert(message) { alerts.push(String(message)) },
  confirm: () => true,
  open() {},
  pywebview: undefined,
}
globalThis.document = documentStub
globalThis.location = location
globalThis.history = { replaceState(_state, _title, url) { if (url) { location.hash = ''; location.pathname = url } } }
// Node 自带只读的 navigator（是 getter），要先用 defineProperty 换成可控的假件。
Object.defineProperty(globalThis, 'navigator', {
  value: { clipboard: { writeText: async () => {} } },
  configurable: true,
  writable: true,
})
globalThis.localStorage = {
  store: new Map(),
  getItem(key) { return this.store.has(key) ? this.store.get(key) : null },
  setItem(key, value) { this.store.set(key, String(value)) },
  removeItem(key) { this.store.delete(key) },
}
globalThis.fetch = fakeFetch
globalThis.setInterval = fakeSetInterval
globalThis.setTimeout = fakeSetTimeout
globalThis.clearInterval = fakeClear
globalThis.clearTimeout = fakeClear

const reset = () => { requests.length = 0 }

/* ---------------------------------------------------------------- 跑 */

const source = readFileSync(MODULE, 'utf8')
ok('控制台不再有「每 15 秒全量重拉」那一行',
   !/setInterval\(\(\)\s*=>\s*\{\s*if \(connected\) void load\(\) \}, 15_000\)/.test(source))

// 用 data: URL 加载，确保 import() 走的是同一份源码但不受 ES 缓存影响。
await import(`${pathToFileURL(MODULE).href}?t=${Date.now()}`)
await new Promise(resolve => setImmediate(resolve))

if (hash) {
  const session = requests.filter(item => item.url.startsWith('/ui/session'))
  check('#bootstrap 用一次会话换取', session.length, 1)
  check('换完会话后地址栏不留令牌', location.hash, '')
} else {
  check('无令牌时不发 /ui/session', requests.filter(item => item.url.startsWith('/ui/session')).length, 0)
}

check('首轮会读账号清单（account.list 各渠道一次）',
  requests.filter(item => item.rpc === 'account.list').length, 1)
check('首轮查一次积分', requests.filter(item => item.rpc === 'credits.balances').length, 1)
check('顶部模型数来自实际目录而非渠道汇总', Number(elementFor('kpi-models').textContent), 1)
check('侧栏模型数与顶部一致', Number(elementFor('rail-models').textContent), 1)

reset()
await tick(15_000)
const hotUrls = requests.map(item => item.url.split('?')[0])
check('一轮热数据只有三个本机接口', hotUrls.sort(),
  ['/ui/protection', '/ui/quota', '/ui/state'].sort())
check('热数据不碰 /ui/rpc（也就不会打上游积分）',
  requests.filter(item => item.rpc).length, 0)

reset()
await tick(15_000)
check('再一轮热数据同样零上游调用', requests.filter(item => item.rpc).length, 0)

// 冷数据到点：这里直接跑 15 秒那支定时器不行（它按时间判断），
// 所以推到 5 分钟：热定时器每轮都跑，靠 lastColdAt 自己判断。
reset()
const originalNow = Date.now
let fakeNow = originalNow()
Date.now = () => fakeNow
fakeNow += 5 * 60_000 + 1
await tick(15_000)
Date.now = originalNow
check('5 分钟后重查账号清单',
  requests.filter(item => item.rpc === 'account.list').length, 1)
check('5 分钟后重查一次积分',
  requests.filter(item => item.rpc === 'credits.balances').length, 1)

// 再推 1 分钟：积分不该再查，但要沿用上次读数（页面不能变成「无读数」）。
reset()
fakeNow = originalNow() + 6 * 60_000
Date.now = () => fakeNow
await tick(15_000)
Date.now = originalNow
check('两次冷刷新之间不重复查积分',
  requests.filter(item => item.rpc === 'credits.balances').length, 0)

/* 手动模式开关：点一下 → 不自动查；点刷新 → 强制查一次。 */
const creditsBtn = elementFor('credits-mode')
ok('页面上有积分刷新开关', creditsBtn.listeners.click?.length === 1)
await creditsBtn.listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
check('切到仅手动后按钮文案变了', creditsBtn.textContent.includes('仅手动'), true)

reset()
fakeNow = originalNow() + 20 * 60_000
Date.now = () => fakeNow
await tick(15_000)
Date.now = originalNow
check('仅手动模式下定时器不查积分',
  requests.filter(item => item.rpc === 'credits.balances').length, 0)

reset()
const reload = elementFor('reload')
await reload.listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
check('手动「刷新」会强制查一次积分',
  requests.filter(item => item.rpc === 'credits.balances').length, 1)

/* 窗口不可见：停表 + 回来后补一轮。 */
documentStub.hidden = true
documentStub.listeners.visibilitychange?.forEach(handler => handler())
const liveIntervals = timers.filter(timer => !timer.cleared && timer.kind === 'interval')
check('窗口不可见时定时器全部停掉', liveIntervals.length, 0)
const pollNote = elementFor('poll-note')
ok('暂停原因写在页面上', /暂停刷新/.test(pollNote.textContent), pollNote.textContent)

reset()
documentStub.hidden = false
documentStub.listeners.visibilitychange?.forEach(handler => handler())
await new Promise(resolve => setImmediate(resolve))
ok('回到前台补一轮', requests.length > 0, JSON.stringify(requests))
check('回来后定时器重新开始',
  timers.filter(timer => !timer.cleared && timer.kind === 'interval').length >= 1, true)

/* 签到 / 领取：这一块是「点了到底发没发请求」，必须真点。 */
const roster = elementFor('roster-host')
const buddyRow = (roster.rows || []).find(row => row.dataset.id === 'buddy-1')
ok('插件账号行渲染出来了', Boolean(buddyRow), JSON.stringify((roster.rows || []).map(r => r.dataset.id)))
ok('支持领取的渠道有领取按钮',
  Boolean(buddyRow?.querySelector('[data-act="claim"]')))
ok('本机 antigravity 行没有领取按钮（它没有签到接口）',
  !(roster.rows || []).find(row => row.dataset.id === 'local-a')?.querySelector('[data-act="claim"]'))

/* 官方 API Key 行：既不是三个 OAuth 池，也不是插件积分包。 */
const keyRow = (roster.rows || []).find(row => row.dataset.id === 'gem-key-1')
ok('API Key 账号在号池里出现', Boolean(keyRow), JSON.stringify((roster.rows || []).map(r => r.dataset.id)))
ok('API Key 行没有领取按钮', !keyRow?.querySelector('[data-act="claim"]'))
ok('API Key 行写「无可读额度」而不是三池「未知」',
  /无可读额度/.test(keyRow?.innerHTML || '') && !/未知/.test(keyRow?.innerHTML || ''),
  keyRow?.innerHTML || '')
ok('API Key 行的驱动标签写明 API Key', /API Key/.test(keyRow?.innerHTML || ''), keyRow?.innerHTML || '')
ok('未签到时那行写明「今日未签」', /今日未签/.test(roster.innerHTML), '')
ok('页面顶部有一键领取', elementFor('claim-all').listeners.click?.length === 1)

// 真点一次行内领取。
reset()
const claimBtn = buddyRow.querySelector('[data-act="claim"]')
await claimBtn.listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
check('点领取发出一次 credits.claimAll', claims.length, 1)
check('领取打在该账号所属渠道', claims[0], 'buddy')
check('领取走的是写接口而不是积分查询',
  requests.filter(item => item.rpc === 'credits.claimAll').length, 1)
// 领完必须刷新读数：用户点这个就是想看到数字变了。
ok('领完强制重查积分', requests.some(item => item.rpc === 'credits.balances'))

// 一键领取：只发给声明了 claim 的渠道，别把不支持的那几个也打一遍。
reset()
claims.length = 0
checkinState = false
await elementFor('claim-all').listeners.click[0]({ currentTarget: elementFor('claim-all') })
await new Promise(resolve => setImmediate(resolve))
check('一键领取只打支持签到的渠道', claims, ['buddy'])

/* 不支持签到的渠道不渲染按钮 —— 这是「点了必然失败」的那类按钮。 */
reset()
const statusesStub = rpcPayload('provider.status').value.statuses
check('workbuddy/raccoon 的能力是 false（后端明确没有签到接口）',
  [statusesStub.buddy.capabilities.claim, statusesStub.antigravity.capabilities.claim],
  [true, false])
check('本机 API Key 渠道的能力表里 balances=false、plugin=false',
  [statusesStub.gemini_api.capabilities.balances, statusesStub.gemini_api.capabilities.plugin],
  [false, false])

/* 前端不能写死「哪些渠道的账号在插件里」：加一个本机渠道（gemini_api）之后，
   那条 `id !== 'antigravity'` 会把本机账号当插件渠道去查积分，得到一个空
   列表加一堆「未响应」。判据必须来自后端能力表，并且对旧后端有回退。 */
const sourceText = readFileSync(MODULE, 'utf8')
ok('分流判据用 capabilities.plugin，不用写死的渠道名',
  /capabilities\?\.plugin\s*===\s*'boolean'/.test(sourceText), '')
ok('旧后端（无 plugin 字段）有回退，不会把插件账号整片藏掉',
  /id !== 'antigravity' && id !== 'gemini_api'/.test(sourceText), '')

// 探活失败：必须显示插件的真实结论，不能退化成「未知原因」。
// 插件把原因放在 `message`（不是 `error`），只读 `error` 就会丢掉
// 「令牌已过期，请重新登录」这种最该看到的结论。
alerts.length = 0
const testBtn = buddyRow.querySelector('[data-act="test"]')
await testBtn.listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
ok('探活失败显示真实原因而不是「未知原因」',
  /security token has expired/.test(alerts.join(' ')), alerts.join(' | '))
ok('探活失败不再出现「未知原因」占位',
  !/未知原因/.test(alerts.join(' ')), alerts.join(' | '))
ok('探活失败带上账号与探活模型便于排查',
  /账号：buddy-1/.test(alerts.join(' ')) && /探活模型：GLM-5.2/.test(alerts.join(' ')), alerts.join(' | '))
ok('单号探活明确说明不是整个渠道失效',
  /只探活当前账号/.test(alerts.join(' ')) && /不代表同渠道其它账号也失效/.test(alerts.join(' ')), alerts.join(' | '))

alerts.length = 0
const probeAllBtn = elementFor('probe-all')
await probeAllBtn.listeners.click[0]({ currentTarget: probeAllBtn })
ok('探活全部也显示插件 message 而不是空失败',
  /security token has expired/.test(alerts.join(' ')) && !/失败\s*(?:\n|$)/.test(alerts.join(' ')), alerts.join(' | '))

// 令牌刷新撞上 STS5.1806（refresh_token 已被消费）：必须自动停用该死账号并说明需重新登录，
// 且不能再拼出「刷新失败：刷新失败：」的双重前缀。
reset()
alerts.length = 0
const refreshBtn = buddyRow.querySelector('[data-act="refresh"]')
await refreshBtn.listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
ok('STS5.1806 刷新失败会自动调用 account.update 停用该死账号',
  requests.some(item => item.rpc === 'account.update'), JSON.stringify(requests))
ok('STS5.1806 弹窗说明一次性续期令牌已作废需重新登录',
  /一次性续期令牌/.test(alerts.join(' ')) && /重新登录/.test(alerts.join(' ')), alerts.join(' | '))
ok('刷新报错不再出现「刷新失败：刷新失败：」双重前缀',
  !/刷新失败[：:]\s*刷新失败/.test(alerts.join(' ')), alerts.join(' | '))

ok('启动和轮询不会自动检查更新', !requests.some(item => item.url === '/ui/update-check'))
await elementFor('check-update').listeners.click[0]()
ok('手动检查显示正确版本', /v1\.5\.6.*v1\.5\.5/.test(elementFor('update-status').textContent))
ok('只有桌面窗口显示原地升级入口', elementFor('update-apply').hidden === !desktop)
if (desktop) {
  ok('桌面窗口隐藏重复标题区', bodyClasses.has('native-window'))
  await elementFor('update-apply').listeners.click[0]()
  ok('升级按钮调用本机接口并提示重启', requests.some(
    item => item.url === '/ui/update-apply' && item.method === 'POST')
    && /即将重启/.test(elementFor('update-status').textContent))
}

// CodeArts 同时返回总包和构成它的子包。两账号中一个缺行，另一个仍应正常更新。
const caRow = id => roster.rows.find(row => row.dataset.id === id)?.innerHTML || ''
const caReply = (...accounts) => ({ ok: true, value: { accounts } })
function caBalance(accountId, remaining) {
  return { accountId, balance: { total: remaining, packages: [
    { name: '总积分包', total: 50, remaining, unit: 'credit' },
    { name: '赠送积分包', total: 50, remaining, unit: 'credit' },
  ] } }
}
reset()
let caReads = 0
codeartsFixture = () => ++caReads === 1
  ? caReply(caBalance('ca-a', 22.75))
  : caReply(caBalance('ca-b', 50))
// 恢复自动轮询，模拟进入页面时先拿到未包含第二个账号的缓存。
await creditsBtn.listeners.click[0]()
check('CodeArts 首次缺行只补查一次', caReads, 2)
ok('补查不丢其它账号的有效读数和小数', caRow('ca-a').includes('22.75 / 50'))
ok('CodeArts 总包与子包不重复相加', caRow('ca-b').includes('50 / 50') && !caRow('ca-b').includes('100 / 100'))
const firstTime = caRow('ca-b').match(/\d{2}:\d{2}:\d{2}/)?.[0]
reset()
Date.now = () => fakeNow + 60_000
codeartsFixture = () => caReply(caBalance('ca-a', 15))
await reload.listeners.click[0]()
check('手动刷新绕过 CodeArts 余额缓存', requests.find(item => item.rpc === 'credits.balances')?.body.payload.force, true)
ok('单号漏行保留原余额和读数时间，并明确标旧', Boolean(firstTime)
  && caRow('ca-b').includes(firstTime) && caRow('ca-b').includes('50 / 50')
  && caRow('ca-b').includes('上次') && !caRow('ca-b').includes('无读数'))
ok('正常账号不沿用旧值', caRow('ca-a').includes('15 / 50') && !caRow('ca-a').includes('上次'))
codeartsFixture = () => caReply(caBalance('ca-a', 10), { accountId: 'ca-b', balance: null, error: 'fetch failed' })
await reload.listeners.click[0]()
ok('单号网络故障显示旧读数与原因', caRow('ca-b').includes('50 / 50') && caRow('ca-b').includes('fetch failed'))
codeartsFixture = () => ({ ok: false, error: { message: '插件查询失败' } })
await reload.listeners.click[0]()
ok('整次积分 RPC 失败也不清空已有读数', caRow('ca-a').includes('10 / 50') && caRow('ca-b').includes('50 / 50'))
codeartsFixture = () => caReply(caBalance('ca-a', 8), { accountId: 'ca-b', balance: { total: 0, packages: [] } })
await reload.listeners.click[0]()
ok('明确返回零积分时清掉旧值，不虚构上限', caRow('ca-b').includes('>0 积分<')
  && !/上次|无读数|50 \/ 50|0 \/ 0|fetch failed/.test(caRow('ca-b')))
codeartsFixture = () => caReply(caBalance('ca-a', 7), { accountId: 'ca-b', balance: null, error: 'STS5.1806' })
await reload.listeners.click[0]()
ok('明确授权失效显示需重登，不用历史读数遮盖', caRow('ca-b').includes('需重登') && !caRow('ca-b').includes('上次'))
ok('积分重查不触发账号续期或写操作', requests.every(item => !['account.update', 'account.refresh', 'account.delete'].includes(item.rpc)))
reset()
codeartsFixture = () => caReply(caBalance('ca-a', 6), caBalance('ca-b', 3))
// 15 秒心跳尚在返回时连点两次刷新，应合并成一次强制查询。
await Promise.all([tick(15_000), reload.listeners.click[0](), reload.listeners.click[0]()])
check('心跳期间点击刷新不被吞掉，连点不重复查询', requests.filter(item => item.rpc === 'credits.balances').length, 1)
ok('积分恢复后解除错误提示', caRow('ca-b').includes('3 / 50') && !/需重登|STS5|上次读数/.test(caRow('ca-b')))
reset()
documentStub.hidden = true
documentStub.listeners.visibilitychange.forEach(handler => handler())
Date.now = () => fakeNow + 7 * 60_000
documentStub.hidden = false
documentStub.listeners.visibilitychange.forEach(handler => handler())
await new Promise(resolve => setImmediate(resolve))
check('自动模式下久置回前台补查到期积分', requests.filter(item => item.rpc === 'credits.balances').length, 1)
reset()
await creditsBtn.listeners.click[0]()
codeartsFixture = () => caReply(caBalance('ca-a', 1), { accountId: 'ca-b', balance: null, error: '非积分计费账户，无积分余额' })
await reload.listeners.click[0]()
ok('转为非积分计费时不再沿用旧值', caRow('ca-b').includes('非积分计费') && !caRow('ca-b').includes('3 / 50'))
codeartsFixture = () => caReply(caBalance('ca-a', 1))
await reload.listeners.click[0]()
ok('没有可用历史时明确显示缺行原因', caRow('ca-b').includes('未返回该账号的积分'))
check('手动模式下不自动补查遗漏的账号', requests.filter(item => item.rpc === 'credits.balances').length, 2)
codeartsIds = ['ca-a']
await reload.listeners.click[0]()
check('离开列表的账号不残留在页面', caRow('ca-b'), '')
codeartsIds = ['ca-a', 'ca-b']
caReads = 0
codeartsFixture = () => {
  if (++caReads === 1) throw new TypeError('Failed to fetch')
  return caReply(caBalance('ca-a', 4), caBalance('ca-b', 20))
}
await creditsBtn.listeners.click[0]()
check('自动模式下重新入池的账号首次请求中断后补查一次', caReads, 2)
ok('重新入池后显示补查拿到的真实数值', caRow('ca-b').includes('20 / 50'))
codeartsFixture = () => caReply(caBalance('ca-a', 4), { accountId: 'ca-b', balance: null, error: 'STS5.1806' })
await reload.listeners.click[0]()
caReads = 0
codeartsFixture = () => {
  caReads++
  return caReply(caBalance('ca-a', 4), { accountId: 'ca-b', balance: null, error: 'HTTP 429' })
}
await reload.listeners.click[0]()
check('上游明确限流时不再补查', caReads, 1)
caReads = 0
codeartsFixture = () => ++caReads === 1
  ? caReply(caBalance('ca-a', 4), { accountId: 'ca-b', balance: null, error: 'fetch failed' })
  : caReply({ accountId: 'ca-b', balance: null, error: 'STS5.1806' })
await reload.listeners.click[0]()
check('网络失败只补查一次，重查后不再循环', caReads, 2)
ok('补查返回明确授权错误时不保留初次网络异常', caRow('ca-b').includes('需重登')
  && caRow('ca-b').includes('STS5.1806') && !caRow('ca-b').includes('fetch failed'))
Date.now = originalNow
codeartsFixture = null

/* 长时间挂后台后会话过期（Cookie 丢失或本机重启但密钥未变）：
   1. 回到前台时单飞静默换取新会话并无感重试，绝不弹「连接本机网关」；
   2. 直接点任意功能按钮遇 401 时自动续签并完成点击动作；
   3. 真正换过网关密钥导致续签失败时，才弹出输入网关密钥遮罩。 */
reset()
sessionExpired = true
elementFor('connect-scrim').hidden = true
documentStub.hidden = false
documentStub.listeners.visibilitychange?.forEach(handler => handler())
await new Promise(resolve => setImmediate(resolve))
await new Promise(resolve => setImmediate(resolve))
check('挂后台切回遇 401 只静默发一次 /ui/session',
  requests.filter(item => item.url === '/ui/session').length, 1)
check('静默续签后不弹出网关密钥遮罩', elementFor('connect-scrim').hidden, true)
ok('静默续签后热数据重试成功',
  requests.filter(item => item.url === '/ui/quota').length >= 2)

reset()
alerts.length = 0
sessionExpired = true
await elementFor('check-update').listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
check('点按钮遇 401 会静默续签一次并重试成功',
  requests.filter(item => item.url === '/ui/session').length, 1)
check('点按钮静默续签后保持未弹遮罩', elementFor('connect-scrim').hidden, true)
ok('点按钮静默续签后直接显示结果', /v1\.5\.6/.test(elementFor('update-status').textContent))

reset()
sessionExpired = true
rejectSessionKey = true
await elementFor('check-update').listeners.click[0]()
await new Promise(resolve => setImmediate(resolve))
check('网关密钥真失效时弹出重新输入网关遮罩', elementFor('connect-scrim').hidden, false)
sessionExpired = false
rejectSessionKey = false

/* 调用保护页签（console.html 中 data-view="logs" / #view-logs）点击后必须渲染真实保护状态，
   绝不能因为视图名与 renderActiveView 分支不一致而永远停在静态占位「正在读取保护状态…」。 */
const guardRail = railItems.find(item => item.dataset.view === 'logs')
ok('console.html 中存在调用保护导航项（data-view="logs"）与对应视图容器',
  Boolean(guardRail) && viewSections.some(sec => sec.id === 'view-logs'))
elementFor('guard-host').innerHTML = '<div class="notice">正在读取保护状态…</div>'
guardRail?.listeners.click?.forEach(handler => handler())
ok('切到调用保护页签后渲染出真实保护状态，不再停在加载占位',
  !elementFor('guard-host').innerHTML.includes('正在读取保护状态')
  && elementFor('guard-host').innerHTML.includes('20 次/分')
  && elementFor('guard-host').innerHTML.includes('正常'))
check('正常状态下「检查后恢复」按钮保持隐藏', elementFor('guard-resume').hidden, true)

console.log('')
if (failures.length) {
  console.error(`失败 ${failures.length} 项（共 ${checks} 项）：`)
  for (const line of failures) console.error('  - ' + line)
  process.exit(1)
}
console.log(`全部通过（${checks} 项）`)
