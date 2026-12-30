/* 启动探针：模块里的任何异常都要可见，否则页面只会停在静态占位文案上。 */
window.addEventListener('error', event => {
  document.title = 'ERR: ' + (event.message || 'unknown')
  const host = document.getElementById('roster-host')
  if (host) host.innerHTML = '<div class="notice bad"><b>脚本错误</b>' + (event.message || '') + '</div>'
})
window.addEventListener('unhandledrejection', event => {
  const reason = event.reason && (event.reason.stack || event.reason.message) || String(event.reason)
  document.title = 'REJ: ' + reason.split('\n')[0]
  const host = document.getElementById('roster-host')
  if (host) host.innerHTML = '<div class="notice bad"><b>启动失败</b>' + reason.split('\n')[0] + '</div>'
})
/* turn-model-free 控制台前端
 *
 * 全部数值都来自本机网关：`/ui/quota` 给配额与重置时刻，`/ui/state` 给运行态
 * （并发、失败计数、冷却），`/ui/rpc provider.status` 给各渠道账号与模型统计，
 * `/ui/protection` 给调用保护状态。
 *
 * 一条硬规矩：**没有读数就写「未知」，不写 0、不写「正常」**。
 * 状态徽章只认 `/ui/state` 的运行态；配额条只认 `remaining` 为有限数的模型。
 */

const POOLS = [
  { id: 'argon', label: 'Argon' },
  { id: 'claude_gpt', label: 'Claude' },
  { id: 'gemini_shared', label: 'Gemini' },
]

const CHANNELS = {
  antigravity: { label: 'Antigravity', icon: 'antigravity.png', hint: '本机 OAuth 目录 · 三个配额池' },
  // 本机渠道：官方 Generative Language API Key，凭据与出站都在本进程。
  // 和插件里的 `gemini`（网页 Cookie 逆向）不是同一条链路，凭据也不通用。
  gemini_api:  { label: 'Gemini API Key', icon: 'gemini.png', note: '官方', hint: 'Google Generative Language · x-goog-api-key · 无签到、无积分包' },
  chatgpt:     { label: 'ChatGPT', icon: 'chatgpt.png', note: '订阅', hint: 'ChatGPT/Codex OAuth · 独立设备指纹与会话' },
  codearts:    { label: '华为 CodeArts', icon: 'codearts.png', hint: '华为云 · CodeArts' },
  buddy:       { label: '腾讯 WorkBuddy', icon: 'buddy.png', note: '国内', hint: '腾讯 · copilot.tencent.com（CodeBuddy 同一端点，国内版账号）' },
  workbuddy:   { label: 'WorkBuddy', icon: 'workbuddy.png', note: '国际', hint: '腾讯 · workbuddy.ai（国际版端点，独立账号与积分体系）' },
  qoder:       { label: '阿里 Qoder', icon: 'qoder.png', hint: '阿里 · qoder.com' },
  qodercn:     { label: '阿里 Qoder CN', icon: 'qodercn.png', hint: '阿里 · qoder.com.cn' },
  trae:        { label: 'TRAE 国内版', icon: null, note: 'Lite', hint: '字节 · api.trae.cn · TRAE 国内版 Lite 套餐（手机号登录，每日签到）' },
  raccoon:     { label: '商汤 Raccoon', icon: 'raccoon.png', hint: '商汤 · Raccoon' },
  zcode:       { label: '智谱 ZCode', icon: 'zcode.png', hint: '智谱 · bigmodel.cn / z.ai' },
  minimax:     { label: 'MiniMax Code', icon: null, hint: 'MiniMax · Code，设备码 + PKCE' },
}

// 已下线/已移除的渠道：插件包里仍然认得这些 id，但网关不再给入口，
// 列在这里是为了在数据里遇到它们时能过滤掉，而不是渲染出一张点不通的卡片。
// 2026-12-17: trae 重新加入；cline / lobsterai 移除；loomy 仍下线。

const RETIRED_CHANNELS = new Set(['loomy', 'cline', 'lobsterai'])

const $ = id => document.getElementById(id)
const nativeWindow = new URLSearchParams(location.search).get('desktop') === '1'
if (nativeWindow) document.body.classList.add('native-window')

/* ---------------------------------------------------------------- 主题 */
const themeBtn = $('theme-toggle')
function applyTheme(mode) {
  document.body.dataset.theme = mode
  themeBtn.textContent = mode === 'night' ? '◑ 日间' : '◐ 夜间'
}
applyTheme(localStorage.getItem('gateway:theme') || 'paper')
themeBtn.addEventListener('click', () => {
  const next = document.body.dataset.theme === 'night' ? 'paper' : 'night'
  localStorage.setItem('gateway:theme', next)
  applyTheme(next)
})

/* ---------------------------------------------------------------- 请求 */
let connected = false
let connectRequired = false
// 仅保留在当前页面内存（绝不写入 localStorage）：用于长时间挂后台后 Cookie 失效、
// WebView2 休眠清会话或本机网关重启但密钥未变时静默重签会话，避免点任何按钮被弹窗拦住。
let sessionKey = ''
let reconnecting = null

async function renewSessionIfPossible() {
  if (!sessionKey) return false
  if (!reconnecting) {
    reconnecting = (async () => {
      try {
        const response = await fetch('/ui/session', {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            Origin: location.origin,
          },
          body: JSON.stringify({ key: sessionKey }),
        })
        if (!response.ok) {
          if (response.status === 401 || response.status === 403) sessionKey = ''
          return false
        }
        return true
      } catch {
        return false
      } finally {
        reconnecting = null
      }
    })()
  }
  return reconnecting
}

async function api(path, options = {}) {
  const { body, headers, _retried = false, ...rest } = options
  const response = await fetch(path, {
    credentials: 'same-origin',
    ...rest,
    headers: {
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...(headers || {}),
    },
    ...(body === undefined ? {} : { body }),
  })
  if (response.status === 401 && path !== '/ui/session' && !_retried && sessionKey) {
    if (await renewSessionIfPossible()) {
      return api(path, { ...options, _retried: true })
    }
  }
  const text = await response.text()
  let data = null
  try { data = text ? JSON.parse(text) : null } catch { data = null }
  if (!response.ok || (data && data.ok === false)) {
    const message = data?.error?.message || data?.detail || `HTTP ${response.status}`
    const error = new Error(message)
    error.status = response.status
    if (response.status === 401 && path !== '/ui/session' && connected) {
      connected = false
      renderStatus()
      renderPollNote()
      requireConnect('网关会话已失效，请重新输入网关密钥。')
    }
    throw error
  }
  return data
}

const rpc = (method, payload = {}) => api('/ui/rpc', {
  method: 'POST',
  body: JSON.stringify({ method, payload }),
})

/* ---------------------------------------------------------------- 工具 */
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
))

const fmtPct = value => (
  typeof value === 'number' && Number.isFinite(value)
    ? (value >= 10 ? value.toFixed(1).replace(/\.0$/, '') : value.toFixed(2)) + '%'
    : '未知'
)

const shortId = id => {
  const text = String(id || '')
  return text.length <= 14 ? text : text.slice(0, 6) + '…' + text.slice(-5)
}

const barClass = remaining => {
  if (typeof remaining !== 'number' || !Number.isFinite(remaining)) return 'none'
  if (remaining <= 10) return 'low'
  if (remaining <= 35) return 'warn'
  return ''
}

function fmtClock(ts) {
  if (!Number.isFinite(ts)) return '—'
  const date = new Date(ts * 1000)
  const now = new Date()
  const sameDay = date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate()
  const hm = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
  if (sameDay) return hm
  return `${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')} ${hm}`
}

/** 把毫秒差写成「1 天 3 小时」「2 小时 11 分」「6 分 20 秒」这种能直接读的形式。 */
function fmtCountdown(ms) {
  if (!Number.isFinite(ms)) return '未知'
  if (ms <= 0) return '已到时间'
  const totalSec = Math.floor(ms / 1000)
  const day = Math.floor(totalSec / 86400)
  const hour = Math.floor((totalSec % 86400) / 3600)
  const minute = Math.floor((totalSec % 3600) / 60)
  const second = totalSec % 60
  if (day > 0) return `${day} 天 ${hour} 小时`
  if (hour > 0) return `${hour} 小时 ${minute} 分`
  if (minute > 0) return `${minute} 分 ${second} 秒`
  return `${second} 秒`
}

/** 到点提醒分三档：已到点（红）／一小时内（红）／一天内（琥珀）。 */
function countdownClass(ms) {
  if (!Number.isFinite(ms)) return 'none'
  if (ms <= 0) return 'soon'
  if (ms <= 3600_000) return 'soon'
  if (ms <= 86400_000) return 'near'
  return ''
}

function rateLimitInfo(account, now = Date.now()) {
  const raw = Array.isArray(account.rate_limit_details) ? account.rate_limit_details : []
  const details = raw.map(item => {
    const resetAtMs = Number(item?.reset_at_ms ?? item?.resetAtMs ?? Date.parse(item?.reset_at || ""))
    const model = typeof item?.model === "string" ? item.model : ""
    return { model, resetAtMs }
  }).filter(item => Number.isFinite(item.resetAtMs) && item.resetAtMs > now)
  const fallback = Number(account.cooldown_until_ms)
  const fallbackAt = Number.isFinite(fallback) && fallback > now ? fallback : 0
  if (!details.length && fallbackAt > 0) {
    for (const model of Array.isArray(account.rate_limited_models) ? account.rate_limited_models : []) {
      if (typeof model === "string" && model) details.push({ model, resetAtMs: fallbackAt })
    }
  }
  details.sort((a, b) => a.resetAtMs - b.resetAtMs || a.model.localeCompare(b.model))
  const until = details[0]?.resetAtMs || fallbackAt
  const seconds = until > now ? Math.ceil((until - now) / 1000) : 0
  const title = details.length
    ? details.map(item => {
        const local = new Date(item.resetAtMs).toLocaleString("zh-CN", { hour12: false })
        return (item.model || "模型") + " · " + local + "（剩余 " + fmtCountdown(item.resetAtMs - now) + "，来源 UTC+8）"
      }).join("；")
    : (until > now ? "最早解禁 " + new Date(until).toLocaleString("zh-CN", { hour12: false }) + "（来源 UTC+8）" : "")
  return { until, seconds, details, title }
}

/* ---------------------------------------------------------------- 数据 */
let model = { accounts: [], models: [], api_base: '', api_key: '', statuses: {}, protection: null }
let filterText = ''
let routing = {}
let modelFilterText = ''
let currentView = 'pool'
const dismissedDue = new Set()

function poolSummary(models, poolId) {
  const rows = models.filter(item => item.pool === poolId)
  const known = rows.filter(item => typeof item.remaining === 'number' && Number.isFinite(item.remaining))
  if (!known.length) return { known: 0, total: rows.length, remaining: null, resetAt: null, resetRaw: '' }
  let lowest = Infinity
  let resetAt = null
  let resetRaw = ''
  for (const item of known) {
    if (item.remaining < lowest) lowest = item.remaining
    // 只信后端算好的 epoch 秒（reset_at）。reset_time 是本地化文本，月/日顺序
    // 随区域设置变化，前端自己 parse 会得出「已到时间」这种假读数。
    const at = typeof item.reset_at === 'number' && Number.isFinite(item.reset_at)
      ? item.reset_at * 1000
      : null
    if (at !== null && (resetAt === null || at < resetAt)) {
      resetAt = at
      resetRaw = item.reset_time || ''
    }
  }
  return { known: known.length, total: rows.length, remaining: lowest, resetAt, resetRaw }
}

// CodeArts 的 balance.total 是剩余积分，packages 中的「总积分包」
// 已经包含基础包、赠送包等。耗尽时插件可能只返回 total: 0 和空数组。
function codeArtsSummary(balance) {
  const packages = Array.isArray(balance?.packages) ? balance.packages : []
  const aggregate = packages.find(p => p?.name === '总积分包')
  const items = aggregate ? [aggregate] : packages
  const remaining = items.length && items.every(p => Number.isFinite(p?.remaining))
    ? items.reduce((sum, p) => sum + p.remaining, 0)
    : Number.isFinite(balance?.total) ? balance.total : null
  if (remaining === null) return null
  const total = items.length && items.every(p => Number.isFinite(p?.total) && p.total > 0)
    ? items.reduce((sum, p) => sum + p.total, 0) : null
  const pct = total === null ? null : Math.max(0, Math.min(100, remaining / total * 100))
  return { remaining, total, pct, unit: '积分' }
}

/** 插件账号的积分包读数：把 `balance.packages` 折算成剩余比例与最早过期时刻。 */
function creditSummary(account) {
  if (account.provider === 'codearts') return codeArtsSummary(account.balance)
  const packages = Array.isArray(account.balance?.packages) ? account.balance.packages : []
  if (!packages.length) return null
  let total = 0
  let remaining = 0
  let counted = false
  let earliest = null
  for (const pack of packages) {
    const t = Number(pack.total)
    const r = Number(pack.remaining)
    if (Number.isFinite(t) && t > 0 && Number.isFinite(r)) {
      total += t
      remaining += r
      counted = true
    }
    const expiry = pack.expiredTime || pack.cycleEndTime || ''
    if (expiry) {
      const at = new Date(expiry).getTime()
      if (Number.isFinite(at) && (earliest === null || at < earliest)) earliest = at
    }
  }
  const pct = counted && total > 0 ? Math.max(0, Math.min(100, (remaining / total) * 100)) : null
  return { pct, remaining, total, unit: packages.find(item => item.unit)?.unit || '积分', earliest, count: packages.length }
}

/** 整个号池在每个池子上的最早重置时刻。 */
function poolResetAt(poolId) {
  let earliest = null
  let owner = ''
  for (const account of model.accounts) {
    // 只有本机 Antigravity 账号有这套三池配额；插件账号没有 models 数组
    // （它是 null，不是空数组），不能当成本机池的一部分去算重置时间。
    if (account.driver !== 'antigravity' || !Array.isArray(account.models)) continue
    const summary = poolSummary(account.models, poolId)
    if (summary.resetAt === null) continue
    if (earliest === null || summary.resetAt < earliest) {
      earliest = summary.resetAt
      owner = account.name || account.id
    }
  }
  return { at: earliest, owner }
}

function stateOf(account) {
  const status = account.status || "active"
  if (status === "reauth" || account.tokenDead) return { cls: "err", text: "需重登" }
  if (status === "active") return { cls: "ok", text: "正常" }
  if (status === "disabled") return { cls: "stop", text: "已暂停" }
  if (status === "cooldown") {
    const limit = rateLimitInfo(account)
    const sec = limit.seconds || Number(account.cooldown_remaining_seconds) || 0
    if (sec <= 0) return { cls: "cool", text: "即将就绪", title: limit.title }
    const text = sec >= 120 ? "冷却 " + Math.ceil(sec / 60) + " 分" : "冷却 " + Math.ceil(sec) + "s"
    return { cls: "cool", text, title: limit.title }
  }
  return { cls: "stop", text: status || "未知" }
}

/* ---------------------------------------------------------------- 渲染：KPI */
function renderKpi() {
  const accounts = model.accounts
  const online = accounts.filter(item => item.enabled !== false && item.status === 'active').length
  const inFlight = accounts.reduce((sum, item) => sum + (item.in_flight ?? 0), 0)
  const maxConc = accounts.reduce((sum, item) => sum + (item.max_concurrency ?? 1), 0)
  const fail = accounts.reduce((sum, item) => sum + (item.fail_count ?? 0), 0)

  $('kpi-online').innerHTML = `${online}<small>/${accounts.length}</small>`

  // 与模型页及 /v1/models 使用同一份去重目录。
  const models = Array.isArray(model.models) ? model.models.length : null
  $('kpi-models').textContent = models === null ? '—' : models

  $('kpi-conc').innerHTML = `${inFlight}<small>/${maxConc}</small>`
  $('kpi-fail').textContent = fail

  // KPI 上的「最近重置」取所有池子里最近的那个时刻
  let nearest = null
  for (const pool of POOLS) {
    const { at } = poolResetAt(pool.id)
    if (at !== null && (nearest === null || at < nearest)) nearest = at
  }
  $('kpi-reset').textContent = nearest === null
    ? '未知'
    : (nearest > Date.now() ? fmtCountdown(nearest - Date.now()) : '已到时间')

  $('rail-accts').textContent = accounts.length
  $('rail-models').textContent = models === null ? '—' : models
  const activeChannels = Object.values(model.statuses).length
  const liveChannels = Object.entries(model.statuses)
    .filter(([id, item]) => !RETIRED_CHANNELS.has(id) && item.accounts?.total > 0).length
  $('rail-channels').textContent = liveChannels || '—'
  $('foot-conc').textContent = maxConc
  $('foot-guard').textContent = model.protection?.paused
    ? '已暂停'
    : `${model.protection?.max_dispatch_per_minute ?? '—'} 次/分`
  $('foot-listen').textContent = (model.api_base || '').replace(/^https?:\/\//, '').replace(/\/v1$/, '') || '127.0.0.1:8199'
}

/* ---------------------------------------------------------------- 渲染：名册 */
/* ---------------------------------------------------------------- 渲染：号池 */

/**
 * 「领取」按钮。
 *
 * 三件事要说清，否则按钮点下去用户不知道发生了什么：
 *   1. 已签到的号仍然可以点 —— 领取是幂等的，重复点只会回「今天已领取」。
 *      把按钮置灰反而让人以为功能坏了（用户会怀疑是不是没做）。
 *   2. 正在领取时要显示在途，防止连点触发第二次写请求。
 *   3. 状态未知时按钮仍然显示，但 title 说明「点一下会现查」。
 */
function claimButton(account) {
  if (account.provider === "raccoon") {
    return '<button class="mini claim" data-act="raccoon-open" title="打开当前 Raccoon 账号的官方领取页完成滑块验证">'
      + '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
      + '<path d="M6 10l4-4M7 4h5v5"></path><path d="M11 9v3H4V5h3"></path></svg></button>'
  }
  const checkin = account.checkin
  const checkedIn = Boolean(checkin?.checkedIn)
  const busy = claiming === account.provider || claiming === 'all'
  const title = busy
    ? '正在领取…'
    : checkedIn
      ? '今日已领取，重复点击只会再确认一次'
      : (checkin && checkin.known === false
          ? '该渠道没有签到状态接口，点一下直接尝试领取'
          : '领取今日签到积分')
  return `<button class="mini claim${checkedIn ? ' done' : ''}" data-act="claim"
    title="${esc(title)}" ${busy ? 'disabled' : ''}>
    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
      <path d="M2.5 8.5l3.2 3.2 7.3-7.3"></path>
    </svg>
    ${busy ? '<span class="claim-spin"></span>' : ''}
  </button>`
}

function renderRoster() {
  const host = $('roster-host')
  const needle = filterText.trim().toLowerCase()
  const visible = needle
    ? model.accounts.filter(item => (item.name || '').toLowerCase().includes(needle))
    : model.accounts

  if (!model.accounts.length) {
    host.innerHTML = `<div class="notice"><b>号池里还没有账号</b>点右上角「＋ 添加账号」登录 Antigravity，或导入已有兼容上游配置。</div>`
    return
  }
  if (!visible.length) {
    host.innerHTML = `<div class="notice">没有匹配「${esc(filterText)}」的账号。</div>`
    return
  }

  const rows = visible.map(account => {
    const rule = routing[account.provider]
    const priority = rule?.mode === 'balanced' ? '均衡轮流'
      : rule?.accountId === account.id ? '优先使用' : ''
    const meta = CHANNELS[account.provider] || { label: account.provider || '未知渠道', icon: null }
    const state = stateOf(account)
    const enabled = account.enabled !== false
    const isLocal = account.driver === 'antigravity'
    const isChatGPT = account.driver === 'chatgpt'
    // 官方 API Key：本机直连、没有配额目录。单独一个分支，因为它既不是
    // 「三个 OAuth 池」也不是「插件积分包」——两者的进度条都对它没有意义。
    const isApiKey = account.driver === 'gemini'

    let pools
    if (isChatGPT) {
      const count = Number.isFinite(account.modelCount) ? account.modelCount : (account.models || []).length
      const pkgs = Array.isArray(account.balance?.packages) ? account.balance.packages : []
      const lines = []
      if (pkgs.length) {
        for (const pkg of pkgs) {
          const rem = typeof pkg.remaining === 'number' && Number.isFinite(pkg.remaining) ? pkg.remaining : null
          const cls = barClass(rem)
          const width = rem === null ? 0 : Math.max(0, Math.min(100, rem))
          const label = pkg.label || pkg.name || '额度'
          const resetSec = Number(pkg.resetAt || pkg.resetTime || 0)
          const resetHint = resetSec > 0
            ? `${label}：剩余 ${fmtPct(rem)} · 重置 ${fmtClock(resetSec)}（${fmtCountdown(resetSec * 1000 - Date.now())}）`
            : `${label}：剩余 ${fmtPct(rem)}`
          lines.push(`<div class="pool" title="${esc(resetHint)}">
            <span class="pool-name">${esc(label)}</span>
            <div class="${rem === null ? 'track none' : 'track'}"><div class="fill ${cls}" style="width:${width}%"></div></div>
            <span class="pool-pct${rem === null ? ' none' : (cls === 'low' ? ' low' : '')}">${fmtPct(rem)}</span>
          </div>`)
          if (resetSec > 0) {
            const leftMs = resetSec * 1000 - Date.now()
            lines.push(`<div class="pool note-line">
              <span class="pool-name">重置</span>
              <span class="note-text muted">${esc(fmtClock(resetSec))}（${esc(fmtCountdown(leftMs))}）</span>
            </div>`)
          }
        }
        if (account.balanceAt) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">读数</span>
            <span class="note-text muted">${esc(clockText(account.balanceAt))}</span>
          </div>`)
        }
      } else {
        lines.push(`<div class="pool">
          <span class="pool-name">额度</span>
          <div class="track none"><div class="fill" style="width:0%"></div></div>
          <span class="pool-pct none">无读数</span>
        </div>`)
        if (account.balanceError) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">原因</span>
            <span class="note-text bad" title="${esc(account.balanceError)}">${esc(account.balanceError)}</span>
          </div>`)
        }
      }
      lines.push(`<div class="pool note-line">
        <span class="pool-name">模型</span>
        <span class="note-text">${count} 个可选</span>
      </div>`)
      lines.push(`<div class="pool note-line">
        <span class="pool-name">设备</span>
        <span class="note-text muted" title="每个 ChatGPT 账号使用独立的 Codex installation id、Cookie jar 与连接池">独立 Codex 会话</span>
      </div>`)
      pools = lines.join('')
    } else if (isApiKey) {
      const count = Number.isFinite(account.modelCount) ? account.modelCount : (account.models || []).length
      pools = [
        `<div class="pool note-line">
          <span class="pool-name">模型</span>
          <span class="note-text">${count} 个可选</span>
        </div>`,
        `<div class="pool note-line">
          <span class="pool-name">配额</span>
          <span class="note-text muted" title="官方按 RPM/TPM 滑动窗口限流，没有可读的剩余额度或重置时刻">按上游限流 · 无可读额度</span>
        </div>`,
        `<div class="pool note-line">
          <span class="pool-name">凭据</span>
          <span class="note-text muted" title="API Key 是长期有效凭据；被撤销时上游回 API_KEY_INVALID，无需也无法自动续期">长期有效 · 不续期</span>
        </div>`,
      ].join('')
    } else if (isLocal) {
      // 本机 Antigravity：三个独立配额池，条长 = 池内最低剩余
      pools = POOLS.map(pool => {
        const summary = poolSummary(account.models || [], pool.id)
        const cls = barClass(summary.remaining)
        const width = summary.remaining === null ? 0 : Math.max(0, Math.min(100, summary.remaining))
        const trackCls = summary.remaining === null ? 'track none' : 'track'
        const pctCls = 'pool-pct' + (summary.remaining === null ? ' none' : (cls === 'low' ? ' low' : ''))
        const countdown = summary.resetAt === null ? '' : fmtCountdown(summary.resetAt - Date.now())
        const title = summary.resetAt === null
          ? `${pool.label}：池内没有读数，无法判断重置时间`
          : `${pool.label}：最早重置 ${fmtClock(summary.resetAt / 1000)}（${countdown}）`
        return `<div class="pool" title="${esc(title)}">
          <span class="pool-name">${esc(pool.label)}</span>
          <div class="${trackCls}"><div class="fill ${cls}" style="width:${width}%"></div></div>
          <span class="${pctCls}">${summary.remaining === null ? '未知' : fmtPct(summary.remaining)}</span>
        </div>`
      }).join('')
    } else {
      // 插件渠道：显示积分包剩余与到期；没有读数就写「无读数」，不冒充 0
      const credit = creditSummary(account)
      const lines = []
      if (credit) {
        const cls = barClass(credit.pct)
        const width = credit.pct === null ? 0 : credit.pct
        const fmt = account.provider === 'codearts' ? n => Number(n.toFixed(2)) : Math.round
        const amount = credit.total === null ? `${fmt(credit.remaining)} ${credit.unit}`
          : `${fmt(credit.remaining)} / ${fmt(credit.total)} ${credit.unit}`
        const hint = credit.count ? `${amount} · ${credit.count} 个套餐` : amount
        lines.push(`<div class="pool" title="${esc(hint)}">
          <span class="pool-name">积分</span>
          <div class="${credit.pct === null ? 'track none' : 'track'}"><div class="fill ${cls}" style="width:${width}%"></div></div>
          <span class="pool-pct${credit.pct !== null && cls === 'low' ? ' low' : ''}">${credit.pct === null ? '未知' : fmtPct(credit.pct)}</span>
        </div>`)
        lines.push(`<div class="pool note-line">
          <span class="pool-name">剩余</span>
          <span class="note-text" title="${esc(amount)}">${esc(amount)}</span>
        </div>`)
        if (credit.earliest) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">到期</span>
            <span class="note-text muted">${esc(fmtClock(credit.earliest / 1000))}</span>
          </div>`)
        }
        // 积分是真实上游读数，必须说清它是几点的：5 分钟内可能是沿用上一轮的值。
        if (account.balanceAt) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">${account.balanceStale ? '上次读数' : '读数'}</span>
            <span class="note-text muted">${esc(clockText(account.balanceAt))}</span>
          </div>`)
        }
        if (account.balanceStale) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">更新失败</span>
            <span class="note-text bad" title="${esc(account.balanceError)}">${esc(account.balanceError)}</span>
          </div>`)
        }
        // 签到态单独一行：它是「今天能不能领」的判据，不是余额的一部分。
        // 四种情况必须分开写 —— 已签 / 未签 / 不可领 / 该渠道没有状态端点（未知）。
        //
        // 「不可领」（`blocked`）与「未签」不能合并：未签是点一下就能解决，
        // 不可领是上游根本没给这个账号下发活动，再点多少次都是「当前没有可领取
        // 的活动」。把它渲染成「未签」等于骗用户去点一个必然失败的按钮。
        if (account.canClaim) {
          const checkin = account.checkin
          const text = !checkin || (checkin.known === false)
            ? '状态未知'
            : (checkin.blocked
              ? '当前不可领'
              : (checkin.pendingVerification
                ? '上游已确认 · 到账待核实'
              : (checkin.checkedIn
                ? (checkin.credit > 0 ? `今日已签 +${checkin.credit}` : '今日已签')
                : '今日未签')))
          const tone = !checkin || checkin.known === false ? 'muted'
            : (checkin.blocked || checkin.checkedIn || checkin.pendingVerification ? 'muted' : 'pending')
          const hint = checkin?.note ? ` title="${esc(checkin.note)}"` : ''
          lines.push(`<div class="pool note-line">
            <span class="pool-name">签到</span>
            <span class="note-text ${tone}"${hint}>${esc(text)}</span>
          </div>`)
          if ((checkin?.blocked || checkin?.pendingVerification) && checkin.note) {
            lines.push(`<div class="pool note-line">
              <span class="pool-name">原因</span>
              <span class="note-text muted" title="${esc(checkin.note)}">${esc(checkin.note)}</span>
            </div>`)
          }
        }
      } else {
        lines.push(`<div class="pool">
          <span class="pool-name">积分</span>
          <div class="track none"><div class="fill" style="width:0%"></div></div>
          <span class="pool-pct none">无读数</span>
        </div>`)
        if (account.balanceError) {
          lines.push(`<div class="pool note-line">
            <span class="pool-name">原因</span>
            <span class="note-text bad" title="${esc(account.balanceError)}">${esc(account.balanceError)}</span>
          </div>`)
        }
      }
      pools = lines.join('')
    }

    const inFlight = account.in_flight ?? 0
    const maxConc = account.max_concurrency ?? 1
    const failCount = account.fail_count ?? 0
    const failNote = failCount > 0 ? `<em>失败 ${failCount}</em>` : ''
    // 本机账号的模型数从配额行数得出；插件账号用渠道级计数；密钥账号用后端
    // 给的 model_count。都没有就写 —（不冒充 0）
    const modelCount = isApiKey
      ? (Number.isFinite(account.modelCount) ? account.modelCount : (account.models || []).length)
      : isLocal
        ? (account.models || []).length
        : (Number.isFinite(account.modelCount) ? account.modelCount : null)
    const modelsTitle = modelCount === null ? '模型数未知' : `模型 ${modelCount} 个`
    const modelsAttr = modelCount === null ? '—' : String(modelCount)
    const icon = meta.icon
      ? `<img src="/assets/brand/${meta.icon}" alt="${esc(meta.label)}">`
      : `<span class="initial">${esc((meta.label || '?').slice(0, 1))}</span>`
    const note = meta.note ? ` <span class="tag">${esc(meta.note)}</span>` : ''
    const channelTag = `<span class="tag channel" title="${esc(meta.hint || '')}">${esc(meta.label)}</span>${note}`
    const driverTag = isLocal ? 'OAuth'
      : isApiKey ? 'API Key'
      : (account.driver === 'channel-pack' ? '插件' : (account.driver || 'token'))

    return `<div class="acct${enabled ? '' : ' off'}" data-id="${esc(account.id)}">
      <div class="acct-id">
        <div class="acct-avatar">${icon}</div>
        <div class="acct-meta">
          <div class="acct-name" title="${esc(account.name || account.id)}">${esc(account.name || account.id)}</div>
          <div class="acct-tags">
            ${channelTag}
            ${priority ? `<span class="tag routing">${priority}</span>` : ''}
            <span class="tag"><span class="mono">${esc(shortId(account.id))}</span></span>
            <span class="tag">${esc(driverTag)}</span>
          </div>
        </div>
      </div>

      <div class="pools">${pools}</div>

      <div class="state-cell">
        <span class="state ${state.cls}"${state.title ? ` title="${esc(state.title)}"` : ""}><i></i>${esc(state.text)}</span>
        <span class="conc"><b>${inFlight}</b><span>/${maxConc}</span>${failNote}</span>
      </div>

      <div class="row-actions">
        ${account.canClaim ? claimButton(account) : ''}
        <button class="mini" data-act="test" title="探活测速">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
            <path d="M2 8h3l2-4 2 8 2-4h3"></path>
          </svg>
        </button>
        <button class="mini" data-act="models" title="${esc(modelsTitle)}">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
            <path d="M2.5 4h11M2.5 8h11M2.5 12h7"></path>
          </svg>
        </button>
        <button class="mini" data-act="refresh" title="${isLocal ? '刷新配额' : isApiKey ? '重新读取模型目录（顺带验一次密钥）' : '刷新令牌'}">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
            <path d="M13 8a5 5 0 1 1-1.6-3.7M13 2.5V5h-2.5"></path>
          </svg>
        </button>
        <button class="mini danger" data-act="delete" title="移除账号">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
            <path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.7 8.5h5.6l.7-8.5"></path>
          </svg>
        </button>
        <button class="switch" data-act="toggle" aria-checked="${enabled}" title="${enabled ? '参与调度' : '已停用调度'}"></button>
      </div>
    </div>`
  }).join('')

  host.innerHTML = `<div class="roster">
    <div class="roster-head">
      <div>账号</div>
      <div>配额池（条长 = 剩余）</div>
      <div>状态 · 并发</div>
      <div style="text-align:right">操作</div>
    </div>
    ${rows}
  </div>`

  host.querySelectorAll('.acct').forEach(row => {
    const id = row.dataset.id
    row.querySelectorAll('[data-act]').forEach(btn => {
      btn.addEventListener('click', () => handleAction(id, btn.dataset.act, row))
    })
  })
}

/* ---------------------------------------------------------------- 渲染：重置提醒 */
function renderResetStrip() {
  const grid = $('reset-grid')
  const now = Date.now()
  let dueSoon = null

  grid.innerHTML = POOLS.map(pool => {
    const { at, owner } = poolResetAt(pool.id)
    if (at === null) {
      return `<div class="reset-cell">
        <div class="reset-cell-top"><b>${esc(pool.label)}</b> 池</div>
        <div class="reset-count none">无读数</div>
        <div class="reset-cell-sub">池内模型未返回重置时间</div>
      </div>`
    }
    const ms = at - now
    const cls = countdownClass(ms)
    if (ms <= 3600_000 && dueSoon === null) dueSoon = { pool: pool.label, at, ms }

    const sub = ms <= 86400_000
      ? `${owner ? esc(owner) + ' · ' : ''}<code>${esc(fmtClock(at / 1000))}</code>`
      : `${owner ? esc(owner) + ' · ' : ''}<code>${esc(fmtClock(at / 1000))}</code>`

    return `<div class="reset-cell">
      <div class="reset-cell-top"><b>${esc(pool.label)}</b> 池</div>
      <div class="reset-count ${cls}">${esc(fmtCountdown(ms))}</div>
      <div class="reset-cell-sub">${sub}</div>
    </div>`
  }).join('')

  const stamps = model.accounts
    .map(item => item.updated_at)
    .filter(value => typeof value === 'number' && Number.isFinite(value))
  $('reset-note').textContent = stamps.length
    ? `配额查询于 ${new Date(Math.max(...stamps) * 1000).toLocaleTimeString('zh-CN', { hour12: false })}`
    : ''

  const banner = $('due-banner')
  const key = dueSoon ? `${dueSoon.pool}:${Math.floor(dueSoon.at / 60000)}` : ''
  if (dueSoon && !dismissedDue.has(key)) {
    banner.hidden = false
    $('due-text').textContent = dueSoon.ms <= 0
      ? `${dueSoon.pool} 池已到重置时间，配额应已刷新`
      : `${dueSoon.pool} 池将在 ${fmtCountdown(dueSoon.ms)} 后重置`
  } else {
    banner.hidden = true
  }
}

/* ---------------------------------------------------------------- 渲染：右侧 */
function renderSide() {
  const water = $('water-card')
  if (!model.accounts.length) {
    water.innerHTML = `<div class="water-row"><span class="water-name">无账号</span><div></div><span class="water-pct">—</span></div>`
  } else {
    water.innerHTML = POOLS.map(pool => {
      let lowest = null
      let missing = 0
      for (const account of model.accounts) {
        const summary = poolSummary(account.models || [], pool.id)
        if (summary.remaining === null) { missing += 1; continue }
        if (lowest === null || summary.remaining < lowest) lowest = summary.remaining
      }
      const cls = barClass(lowest)
      const width = lowest === null ? 0 : Math.max(0, Math.min(100, lowest))
      const track = lowest === null ? 'track none' : 'track'
      const note = missing ? ` title="${missing} 个账号该池无读数"` : ''
      return `<div class="water-row"${note}>
        <span class="water-name">${esc(pool.label)}</span>
        <div class="${track}"><div class="fill ${cls}" style="width:${width}%"></div></div>
        <span class="water-pct${lowest !== null && cls === 'low' ? ' low' : ''}">${lowest === null ? '未知' : fmtPct(lowest)}</span>
      </div>`
    }).join('')
  }

  $('reset-card').innerHTML = POOLS.map(pool => {
    const { at } = poolResetAt(pool.id)
    if (at === null) return `<div class="guard-row"><span>${esc(pool.label)}</span><b>未知</b></div>`
    return `<div class="guard-row"><span>${esc(pool.label)}</span><b>${esc(fmtCountdown(at - Date.now()))}</b></div>`
  }).join('')

  const guard = model.protection
  $('guard-card').innerHTML = guard
    ? `<div class="guard-row"><span>状态</span><b class="${guard.paused ? 'warn' : ''}">${guard.paused ? '已暂停' : '正常'}</b></div>
       <div class="guard-row"><span>在途请求</span><b>${guard.active_requests ?? 0} / ${guard.max_active_requests ?? '—'}</b></div>
       <div class="guard-row"><span>调度上限</span><b>${guard.max_dispatch_per_minute ?? '—'} 次/分</b></div>`
    : `<div class="guard-row"><span>状态</span><b>不可用</b></div>`

  $('api-base').textContent = model.api_base || '—'
  $('api-key').textContent = model.api_key
    ? model.api_key.slice(0, 3) + '••••' + model.api_key.slice(-4)
    : '—'
}

/* ---------------------------------------------------------------- 渲染：桌面启动 */
function renderLauncher() {
  const portEl = $('launch-port')
  const kindEl = $('launch-kind')
  if (!portEl || !kindEl) return
  const base = (model.api_base || '').replace(/\/v1$/, '')
  portEl.textContent = base ? base.replace(/^https?:\/\//, '') : '未知'
  // pywebview 只在独立窗口里注入 window.pywebview；系统浏览器里没有它。
  // 这里只说「现在这扇窗户是什么」，不猜用户当初双击的是 exe 还是 cmd ——
  // 两者打开的都是同一个窗口，猜错反而误导。
  kindEl.textContent = window.pywebview
    ? '独立窗口（桌面端）'
    : '系统浏览器（网页端）'
}

/* ---------------------------------------------------------------- 渲染：渠道 */
function renderChannels() {
  const host = $('channels-host')
  const entries = Object.entries(CHANNELS).map(([id, meta]) => {
    const status = model.statuses[id] || null
    return { id, meta, status }
  })

  // 有账号的排前面，其余按名称
  entries.sort((a, b) => {
    const ca = a.status?.accounts?.total ?? 0
    const cb = b.status?.accounts?.total ?? 0
    if (ca !== cb) return cb - ca
    return a.meta.label.localeCompare(b.meta.label, 'zh-CN')
  })

  const rows = entries.map(({ id, meta, status }) => {
    const accounts = status?.accounts || { total: 0, enabled: 0 }
    const models = status?.models || { total: 0, disabled: 0 }
    const icon = meta.icon
      ? `<img src="/assets/brand/${meta.icon}" alt="">`
      : `<span class="initial">${esc(meta.label.slice(0, 1))}</span>`
    const state = accounts.total === 0
      ? '<span class="state stop"><i></i>未接入</span>'
      : accounts.enabled === accounts.total
        ? '<span class="state ok"><i></i>正常</span>'
        : `<span class="state cool"><i></i>${accounts.enabled}/${accounts.total} 可用</span>`
    const note = meta.note ? ` <em>${esc(meta.note)}</em>` : ''
    return `<div class="acct">
      <div class="acct-id">
        <div class="acct-avatar">${icon}</div>
        <div class="acct-meta">
          <div class="acct-name">${esc(meta.label)}${note}</div>
          <div class="acct-tags">
            <span class="tag"><span class="mono">${esc(id)}</span></span>
          </div>
        </div>
      </div>
      <div class="pools">
        <div class="pool" style="grid-template-columns:60px minmax(0,1fr) 60px">
          <span class="pool-name">账号</span>
          <div class="track"><div class="fill" style="width:${accounts.total ? (accounts.enabled / accounts.total) * 100 : 0}%"></div></div>
          <span class="pool-pct">${accounts.enabled}/${accounts.total}</span>
        </div>
        <div class="pool" style="grid-template-columns:60px minmax(0,1fr) 60px">
          <span class="pool-name">模型</span>
          <div class="track"><div class="fill" style="width:${models.total ? 100 : 0}%"></div></div>
          <span class="pool-pct">${models.total}</span>
        </div>
      </div>
      <div class="state-cell">${state}</div>
      <div class="row-actions">
        <button class="mini" data-channel="${esc(id)}" title="添加账号">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
            <path d="M8 3v10M3 8h10"></path>
          </svg>
        </button>
      </div>
    </div>`
  }).join('')

  host.innerHTML = `<div class="roster">
    <div class="roster-head">
      <div>渠道</div>
      <div>账号 / 模型</div>
      <div>状态</div>
      <div style="text-align:right">操作</div>
    </div>
    ${rows}
  </div>`

  host.querySelectorAll('[data-channel]').forEach(btn => {
    btn.addEventListener('click', () => startLogin(btn.dataset.channel))
  })
}

/* ---------------------------------------------------------------- 渲染：模型目录 */
function renderModels() {
  const host = $('models-host')
  const needle = modelFilterText.trim().toLowerCase()
  const all = model.models.slice().sort((a, b) => a.localeCompare(b))
  const visible = needle ? all.filter(name => name.toLowerCase().includes(needle)) : all

  $('models-note').textContent = `${all.length} 个模型 · 统一走 /v1/chat/completions`

  if (!visible.length) {
    host.innerHTML = `<div class="notice">${all.length ? `没有匹配「${esc(modelFilterText)}」的模型。` : '本机号池当前没有可用模型。'}</div>`
    return
  }

  // 按渠道前缀分组，一眼看出哪些来自哪个渠道
  const groups = new Map()
  for (const name of visible) {
    const slash = name.indexOf('/')
    const provider = slash > 0 ? name.slice(0, slash) : '(本机)'
    if (!groups.has(provider)) groups.set(provider, [])
    groups.get(provider).push(name)
  }

  host.innerHTML = [...groups.entries()].map(([provider, names]) => {
    const meta = CHANNELS[provider] || { label: provider, icon: null }
    const icon = meta.icon
      ? `<img src="/assets/brand/${meta.icon}" alt="">`
      : `<span class="initial">${esc(meta.label.slice(0, 1))}</span>`
    const items = names.map(name => {
      // 该模型被哪些账号支持、其中几个健康
      const owners = model.accounts.filter(account =>
        (account.models || []).some(item => item.id === name || item.name === name))
      const healthy = owners.filter(account => account.status === 'active').length
      const chip = owners.length
        ? `<span class="pool-pct${healthy ? '' : ' low'}">${healthy}/${owners.length}</span>`
        : `<span class="pool-pct none">—</span>`
      return `<div class="pool" style="grid-template-columns:minmax(0,1fr) 44px; gap:12px; padding:4px 0">
        <span class="mono" style="font-size:10.5px; color:var(--ink-2); overflow:hidden; text-overflow:ellipsis">${esc(name)}</span>
        ${chip}
      </div>`
    }).join('')

    return `<div class="reset-strip" style="margin-top:0; margin-bottom:12px">
      <div class="reset-strip-head">
        <span class="acct-avatar" style="width:20px;height:20px;flex:0 0 20px;border-radius:5px">${icon}</span>
        ${esc(meta.label)}
        <span>${names.length} 个模型</span>
      </div>
      <div style="padding:8px 16px">${items}</div>
    </div>`
  }).join('')
}

/* ---------------------------------------------------------------- 渲染：调用保护 */
function renderGuard() {
  const host = $('guard-host')
  const guard = model.protection
  const resumeBtn = $('guard-resume')
  if (!guard) {
    host.innerHTML = `<div class="notice">调用保护状态不可用。</div>`
    resumeBtn.hidden = true
    return
  }
  resumeBtn.hidden = !guard.paused

  const rows = [
    ['状态', guard.paused ? '已暂停' : '正常', guard.paused],
    ['原因', guard.reason || '—', false],
    ['说明', guard.message || '—', false],
    ['在途请求', `${guard.active_requests ?? 0} / ${guard.max_active_requests ?? '—'}`, false],
    ['调度上限', `${guard.max_dispatch_per_minute ?? '—'} 次/分`, false],
    ['近期上游拒绝', String(guard.recent_failure_count ?? 0), false],
    ['近期网络故障', String(guard.recent_network_failure_count ?? 0), false],
    ['上次异常', guard.occurred_at ? new Date(guard.occurred_at * 1000).toLocaleString('zh-CN', { hour12: false }) : '—', false],
  ]

  host.innerHTML = `<div class="card">
    ${rows.map(([label, value, warn]) => `<div class="guard-row" style="padding:9px 14px; font-size:11.5px">
      <span>${esc(label)}</span><b class="${warn ? 'warn' : ''}" style="max-width:60%; text-align:right">${esc(value)}</b>
    </div>`).join('')}
  </div>
  <div class="notice" style="margin-top:12px; text-align:left">${esc(guard.help || '')}</div>`
}

/* ---------------------------------------------------------------- 渲染：接入设置 */
function renderSettings() {
  const host = $('settings-host')
  const base = model.api_base || 'http://127.0.0.1:8199/v1'
  const key = model.api_key || '<网关密钥>'
  // PowerShell 的续行符是反引号，不能直接写进模板字符串（会提前结束字面量），
  // 这里用 \x60 转义拼出来，复制出去仍是可直接粘贴的命令。
  const cont = '\x60'
  const script = [
    `$env:GATEWAY_API_KEY = "${key}"`,
    `curl.exe --noproxy "*" --fail-with-body -N ${base}/chat/completions ${cont}`,
    `  -H "Authorization: Bearer $env:GATEWAY_API_KEY" ${cont}`,
    `  -H "Content-Type: application/json" ${cont}`,
    `  --data-binary "@gateway/examples/stream.json"`,
  ].join('\n')

  host.innerHTML = `<div class="card">
    <div class="guard-row" style="padding:10px 14px; font-size:11.5px"><span>Base URL</span><b>${esc(base)}</b></div>
    <div class="guard-row" style="padding:10px 14px; font-size:11.5px"><span>API Key</span><b>${esc(key.slice(0, 3))}••••</b></div>
    <div class="guard-row" style="padding:10px 14px; font-size:11.5px"><span>模型</span><b>见「模型目录」或 GET /v1/models</b></div>
  </div>
  <div class="notice" style="margin-top:12px; text-align:left">
    <b>curl 自测</b>
    <code style="display:block; margin-top:8px; padding:10px; white-space:pre-wrap; line-height:1.7">${esc(script)}</code>
  </div>`
}

/* ---------------------------------------------------------------- 渲染总入口 */
function renderStatus() {
  const dot = document.querySelector('#tb-status .dot')
  const label = document.querySelector('#tb-status span')
  if (!connected) {
    dot.className = 'dot err'
    label.textContent = '未连接'
    return
  }
  const accounts = model.accounts
  const cooling = accounts.filter(item => item.status === 'cooldown').length
  const paused = accounts.filter(item => item.status === 'disabled').length
  const reauth = accounts.filter(item => item.status === 'reauth').length
  const guardPaused = model.protection?.paused
  dot.className = 'dot' + (guardPaused ? ' paused' : (cooling || reauth) ? ' paused' : '')
  const bits = [`${accounts.length} 个账号`]
  if (cooling) bits.push(`${cooling} 冷却`)
  if (paused) bits.push(`${paused} 暂停`)
  if (reauth) bits.push(`${reauth} 待重登`)
  if (guardPaused) bits.push('保护已暂停')
  label.textContent = `运行中 · ${(model.api_base || '').replace(/\/v1$/, '').replace(/^https?:\/\//, '') || '127.0.0.1:8199'} · ${bits.join(' · ')}`
}

function renderActiveView(view = currentView) {
  if (view === 'pool') {
    renderKpi()
    renderRoster()
    renderResetStrip()
  } else if (view === 'channels') {
    renderChannels()
  } else if (view === 'models') {
    renderModels()
  } else if (view === 'logs' || view === 'guard') {
    renderGuard()
  } else if (view === 'settings') {
    renderSettings()
  } else if (view === 'launcher') {
    renderLauncher()
  }
}

function renderAll() {
  // 仅重绘常驻外框 + 当前可见视图，避免每 15 秒销毁重建所有隐藏页签的 DOM。
  renderSide()
  renderStatus()
  renderHeadNote()
  renderActiveView(currentView)
}

/**
 * 标题下面那行说明。以前它永远停在 HTML 里的「读取中…」——数都读回来了，
 * 页面还在说自己在读，用户会以为卡住了。
 */
function renderHeadNote() {
  const note = $('main-note')
  if (!note) return
  if (!connected) { note.textContent = '未连接本机网关'; return }
  const online = model.accounts.filter(item => item.enabled !== false && item.status === 'active').length
  const cooling = model.accounts.filter(item => item.status === 'cooldown').length
  const bits = [`${model.accounts.length} 个账号 · ${online} 在线`]
  if (cooling) bits.push(`${cooling} 冷却`)
  if (lastColdAt) bits.push(`账号读数 ${clockText(lastColdAt)}`)
  note.textContent = bits.join(' · ')
}

/* ---------------------------------------------------------------- 视图切换 */
function switchView(view) {
  currentView = view
  document.querySelectorAll('.rail-item').forEach(item => {
    item.classList.toggle('on', item.dataset.view === view)
  })
  document.querySelectorAll('.view').forEach(section => {
    section.hidden = section.id !== `view-${view}`
  })
  renderActiveView(view)
}

document.querySelectorAll('.rail-item').forEach(item => {
  item.addEventListener('click', () => switchView(item.dataset.view || 'pool'))
})

/* ---------------------------------------------------------------- 动作 */
async function handleAction(id, act, row) {
  const account = model.accounts.find(item => item.id === id)
  if (!account) return

  if (act === 'test') {
    const btn = row.querySelector('[data-act="test"]')
    btn.disabled = true
    try {
      const reply = await rpc('account.test', { accountId: id })
      const value = reply.value || {}
      if (value.ok) {
        window.alert(`探活成功：${value.ms ?? '—'} ms`)
      } else {
        // 失败原因在后端有多个字段：插件原文放 `message`，桥接异常放 `error`，
        // 网关认不出类型时还会把上游原文塞进 `raw`。只读 `error` 会让一条
        // 「令牌已过期，请重新登录」的明确结论显示成「未知原因」——正是这种
        // 情况最需要看原因。
        const reason = value.message || value.error || value.raw || '插件没有返回原因'
        const lines = [`探活失败：${reason}`]
        // 上游原文与 `message` 不同时补一行，否则排查时只有转述没有证据。
        if (value.raw && value.raw !== reason) lines.push(`\n上游原文：${value.raw}`)
        if (value.accountId) lines.push(`\n账号：${value.accountId}`)
        if (value.modelId) lines.push(`\n探活模型：${value.modelId}`)
        if (account.driver !== 'antigravity') {
          lines.push('\n这个按钮只探活当前账号，不会替它测试同渠道其他账号。')
          if (/所有账号.*凭证.*失效|所有账号.*凭据.*失效/.test(reason)) {
            lines.push('\n插件原文的「所有账号」是单号探活内部的错误文案，不代表同渠道其它账号也失效。')
          }
        }
        window.alert(lines.join(''))
      }
    } catch (error) {
      window.alert(`探活请求失败：${error.message}`)
    } finally {
      btn.disabled = false
    }
    return
  }

  if (act === "raccoon-open") {
    const btn = row.querySelector('[data-act="raccoon-open"]')
    if (btn) btn.disabled = true
    try {
      await rpc('raccoon.openClaim', { provider: 'raccoon', accountId: id })
      window.alert("已按账号 " + (account.name || id) + " 打开 Raccoon 官方领取页。完成滑块和领取后回到本页点刷新。")
    } catch (error) {
      window.alert("打开 Raccoon 账号页失败：" + error.message)
    } finally {
      if (btn) btn.disabled = false
    }
    return
  }

  if (act === 'claim') {
    const btn = row.querySelector('[data-act="claim"]')
    if (btn) btn.disabled = true
    claiming = account.provider
    try {
      const reply = await rpc('credits.claimAll', { provider: account.provider })
      const text = claimText(reply.value || {})
      await load({ cold: true, credits: 'force' })
      window.alert(`${account.name || id}：${text}`)
    } catch (error) {
      window.alert(`领取失败：${error.message}`)
    } finally {
      claiming = ''
      renderRoster()
    }
    return
  }

  if (act === 'toggle') {
    const next = account.enabled === false
    try {
      await rpc('account.update', { accountId: id, patch: { enabled: next } })
      await load({ cold: true, credits: 'skip' })
    } catch (error) {
      window.alert(`切换失败：${error.message}`)
    }
    return
  }

  if (act === 'refresh') {
    const btn = row.querySelector('[data-act="refresh"]')
    btn.disabled = true
    try {
      if (account.provider === "raccoon") {
        await load({ cold: true, credits: "force" })
      } else if (account.driver === "antigravity") {
        const reply = await api('/ui/quota/refresh', {
          method: 'POST',
          body: JSON.stringify({ method: 'quota.refresh', payload: { accountId: id } }),
        })
        await load({ cold: true, credits: 'skip' })
        const errors = reply?.errors || []
        if (errors.length) window.alert(`部分账号刷新失败：\n${errors.join('\n')}`)
      } else if (account.driver === 'gemini') {
        // API Key 没有令牌可续，但刷新有真实内容：重拉官方模型目录，并顺带
        // 用一次 /v1beta/models 验证密钥还有效。失败时后端会把账号停用。
        await rpc('account.refresh', { accountId: id })
        await load({ cold: true, credits: 'skip' })
        const count = (model.accounts.find(item => item.id === id)?.models || []).length
        window.alert(`${account.name || id}\n已重新读取官方模型目录，可对话模型 ${count} 个。`)
      } else if (account.driver === 'chatgpt') {
        await rpc('account.refresh', { accountId: id })
        await load({ cold: true, credits: 'force' })
        const updated = model.accounts.find(item => item.id === id)
        const count = Number.isFinite(updated?.modelCount) ? updated.modelCount : (updated?.models || []).length
        window.alert(`${account.name || id}\n已重新读取 ChatGPT 模型目录与额度，当前可选模型 ${count} 个。`)
      } else {
        // 插件账号的令牌续期是插件自己的事，交给 account.refresh。
        // 用户点了「刷新」就是要看这个账号的当前读数，所以这一行的积分强制重查。
        await rpc('account.refresh', { accountId: id })
        await load({ cold: true, credits: 'force' })
      }
    } catch (error) {
      const detail = String(error?.message || error || '').replace(/^刷新失败[：:]\s*/, '')
      if (/STS5\.180[56]|the refresh token has been used|ExpiredRefreshToken|无 refresh_token/i.test(detail)) {
        // 华为 CodeArts 等渠道的 refresh_token 是一次性轮换令牌；一旦服务端报
        // STS5.1806（已被消费）且本地仍是旧令牌，这枚令牌就彻底作废、不可能再刷成功。
        // 继续留在启用态会让插件 getAvailableAccount 每次先选到它并拦住同渠道其它好号。
        await rpc('account.update', { accountId: id, patch: { enabled: false } }).catch(() => null)
        await load({ cold: true, credits: 'force' }).catch(() => null)
        window.alert(
          `该账号（${account.name || id}）的一次性续期令牌（refresh_token）已在服务端作废，无法继续自动续期，只能重新登录。\n\n`
          + `服务端返回：${detail}\n\n`
          + '已自动将该账号停用调度，避免它排在首位拦住同渠道其它正常账号；可点右上角「＋ 添加账号」重新登录，或直接移除该条目。',
        )
      } else {
        window.alert(`刷新失败：${detail}`)
      }
    } finally {
      btn.disabled = false
    }
    return
  }

  if (act === 'models') {
    if (account.driver !== 'antigravity') {
      // 插件账号及本机 ChatGPT / Gemini API 账号不在 /ui/quota 的逐模型目录里，
      // 统一从 model.list 读取该渠道当前完整可选模型清单。
      const reply = await rpc('model.list', { provider: account.provider }).catch(() => null)
      const names = (reply?.value?.models || []).map(item => item.id).sort()
      if (!reply || reply.error) {
        window.alert(`${account.name || id}\n未能读取该渠道的模型清单：${reply?.error?.message || '网关未响应'}`)
        return
      }
      window.alert(`${account.name || id}\n共 ${names.length} 个模型\n\n` + (names.join('\n') || '（返回空清单）'))
      return
    }
    const names = (account.models || []).map(item => item.name || item.id).sort()
    window.alert(`${account.name || id}\n共 ${names.length} 个模型\n\n` + names.join('\n'))
    return
  }

  if (act === 'delete') {
    if (!window.confirm(`确认从号池移除 ${account.name || id}？`)) return
    try {
      await rpc('account.delete', { accountId: id })
      await load({ cold: true, credits: 'skip' })
    } catch (error) {
      window.alert(`移除失败：${error.message}`)
    }
  }
}

async function startLogin(provider) {
  const meta = CHANNELS[provider] || { label: provider }
  const notice = $('login-error')
  notice.hidden = true
  notice.textContent = ''
  try {
    if (provider === 'antigravity') {
      const reply = await rpc('account.create', { provider })
      const url = reply.value?.loginUrl
      if (!url) throw new Error('未返回授权地址')
      window.open(url, '_blank', 'noopener')
      window.alert('已在浏览器打开 Google 授权页。完成授权后回到本页点「刷新」。')
      return
    }
    if (provider === 'chatgpt') {
      const reply = await rpc('account.create', { provider })
      const url = reply.value?.loginUrl
      const pendingId = reply.value?.accountId
      if (!url) throw new Error('未返回授权地址')
      window.open(url, '_blank', 'noopener')
      window.alert('已在浏览器打开 ChatGPT 授权页。完成授权后账号会自动加入号池（也可回到本页点「刷新」）。')
      if (pendingId) {
        let polls = 0
        const pollTimer = setInterval(async () => {
          polls += 1
          if (polls > 150) { clearInterval(pollTimer); return }
          try {
            const state = await rpc('login.poll', { provider: 'chatgpt', accountId: pendingId })
            const v = state?.value
            if (!v?.done) return
            clearInterval(pollTimer)
            if (v.success) {
              notice.hidden = true
              await load({ cold: true, credits: 'skip' })
            } else if (v.error) {
              notice.textContent = `ChatGPT 添加失败：${v.error}`
              notice.hidden = false
              notice.scrollIntoView({ block: 'nearest' })
            }
          } catch {
            clearInterval(pollTimer)
          }
        }, 2000)
      }
      return
    }
    if (provider === 'gemini_api') {
      // 官方 API Key 没有可跳转的登录页：Google 不会为一把 Key 发起浏览器授权。
      // 这里打开的是本机的导入窗口（字段已按 API Key 裁剪），而不是把用户送到
      // 一个假的「登录」页去困惑。
      const reply = await rpc('account.importWindow', { provider })
      const url = reply.value?.loginUrl
      if (!url) throw new Error('未返回导入窗口地址')
      window.open(url, '_blank', 'noopener')
      window.alert('已打开导入窗口。把 Google AI Studio 生成的 API Key 填进去（形如 AIza…），'
        + '模型名直接写官方的 gemini-2.5-flash 这类 id，保存后回到本页点「刷新」。')
      return
    }
    const reply = await rpc('account.create', { provider })
    const url = reply.value?.loginUrl
    if (!url) throw new Error('未返回登录地址')
    window.open(url, '_blank', 'noopener')
    window.alert(`已打开 ${meta.label} 登录页。完成登录后回到本页点「刷新」。`)
  } catch {
    notice.textContent = `${meta.label} 登录未能启动，请重试。`
    notice.hidden = false
    notice.scrollIntoView({ block: 'nearest' })
  }
}

/* ---------------------------------------------------------------- 载入 */
/*
 * 冷热分离。这不是性能微调，是配额问题：`load()` 以前每 15 秒把所有渠道的
 * 账号与**积分**重查一遍，6 个渠道有账号时约 14 次调用 / 15 秒 ≈ 56 次/分，
 * 其中 `credits.balances` 对每个账号都是一次真实上游请求。既烧配额，也是
 * 上游 429 的放大器（Raccoon 尤其明显）。
 *
 * 现在的口径：
 *   热数据（本机、便宜）：在线状态、并发、冷却、保护状态 —— 15 秒一轮；
 *   冷数据（账号清单、模型目录、渠道统计）：5 分钟或手动刷新；
 *   积分（真实上游请求）：5 分钟一次，或在「积分」按钮里切成手动；
 *   窗口不可见时整体暂停，回到前台再补一轮。
 *
 * 一条硬规矩保持不变：拿不到读数就沿用**上次读数并标出时刻**，不写 0。
 */
const HOT_MS = 15_000
const COLD_MS = 5 * 60_000
const CREDITS_MS = 5 * 60_000
const TICK_MS = 10_000

let creditsMode = localStorage.getItem('gateway:credits-mode') === 'manual' ? 'manual' : 'auto'
let lastColdAt = 0
let lastCreditsAt = 0
let lastHotAt = 0
let loading = null
let forcingCredits = false
let hotTimer = null
let coldTimer = null
// 插件渠道的账号行（含积分与模型计数）。只在冷刷新时重建；热刷新只覆盖运行态，
// 否则每次心跳都要重查一遍积分。
let externalRows = []

// 签到（领取）状态：accountId → { checkedIn, credit, at }。
// 归插件：各家 `checked_in` 字段形状不同，pack.js 已按渠道解析过。
// 与积分分开存，因为它是**写操作的结果**，不能被积分缓存覆盖掉。
const checkinById = new Map()
let lastCheckinAt = 0
let claiming = ''   // '' | provider | 'all'，防止连点重复领取

const clockText = ts => (ts
  ? new Date(ts).toLocaleTimeString('zh-CN', { hour12: false })
  : '')

function creditsDue(now) {
  // 首次加载总要查一次：否则切到「仅手动」后重开页面，积分永远是「无读数」，
  // 而用户并没有要求「不显示」，只是不想被定时打上游。
  if (lastCreditsAt === 0) return true
  return creditsMode === 'auto' && now - lastCreditsAt >= CREDITS_MS
}

async function readProviderCredits(provider, accounts, previous, force) {
  const codearts = provider === 'codearts'
  const rows = new Map()
  async function query(bypassCache) {
    const payload = bypassCache ? { provider, force: true } : { provider }
    let results
    try {
      const reply = await rpc('credits.balances', payload)
      results = reply?.value?.accounts
    } catch (error) {
      if (!codearts) return
      const status = error?.status
      const reason = !status ? '积分查询连接中断'
        : status >= 400 ? `积分查询失败（HTTP ${status}）` : '积分查询失败'
      results = accounts.map(account => ({ accountId: account.id, error: reason }))
    }
    const at = Date.now()
    for (const row of Array.isArray(results) ? results : []) {
      if (!row?.accountId) continue
      // 补查时保留已成功的读数；失败后再失败则以最新的原因为准。
      if (codearts && codeArtsSummary(rows.get(row.accountId)?.balance) && !codeArtsSummary(row.balance)) continue
      rows.set(row.accountId, { ...row, at })
    }
  }
  await query(codearts && force)
  if (codearts && creditsMode === 'auto' && !document.hidden) {
    // 渠道缓存可能早于账号入池。仅在没有历史读数且本次缺行或网络瞬断时
    // 补查一次。余额接口按渠道查询，有账号已限流时不能再整批请求。
    const limited = [...rows.values()].some(row => /\b429\b|限流/.test(row.error || ''))
    const needsRetry = accounts.some(account => {
      if (!account?.id || account.pending || account.enabled === false) return false
      const current = rows.get(account.id)
      const cached = previous.get(account.id)
      if (codeArtsSummary(current?.balance) || (cached?.provider === provider && codeArtsSummary(cached.balance))) return false
      return !current?.error || /fetch failed|ECONNRESET|ETIMEDOUT|timeout|超时|连接中断|HTTP 50[234]\b/i.test(current.error)
    })
    if (!limited && needsRetry) await query(true)
  }
  return [provider, rows]
}

/** 把实时运行态叠到已有账号行上；不改动积分等冷数据。 */
function withRuntime(rows, stateById) {
  const now = Date.now()
  return rows.map(row => {
    const runtime = stateById.get(row.id) || {}
    const enabled = runtime.status ? runtime.status !== "disabled" : row.enabled !== false
    const until = Number(row.cooldown_until_ms)
    const liveCooldown = enabled && Number.isFinite(until) && until > now
    const status = !enabled ? "disabled" : (liveCooldown ? "cooldown" : (runtime.status || row.status || "active"))
    return {
      ...row,
      status,
      enabled,
      in_flight: runtime.in_flight ?? row.in_flight ?? 0,
      max_concurrency: runtime.max_concurrency ?? row.max_concurrency ?? 1,
      fail_count: runtime.fail_count ?? row.fail_count ?? 0,
      cooldown_remaining_seconds: liveCooldown
        ? Math.max(0, Math.ceil((until - now) / 1000))
        : (runtime.cooldown_remaining_seconds ?? row.cooldown_remaining_seconds ?? 0),
      cooldown_until_ms: row.cooldown_until_ms ?? runtime.cooldown_until_ms ?? 0,
      rate_limit_details: row.rate_limit_details ?? runtime.rate_limit_details ?? [],
    }
  })
}

/**
 * @param {{cold?: boolean, credits?: 'auto'|'force'|'skip'}} options
 *   cold=false 只拉热数据（本机接口，不碰上游）；
 *   credits='force' 立刻重查插件积分，'skip' 沿用上次读数。
 */
async function load(options = {}) {
  const { cold = true, credits = 'auto' } = options
  // 轻量心跳不能吞掉手动刷新。等当前读取结束，连点仍共用一次强制查询。
  if (loading) {
    if (credits === 'force' && !forcingCredits) return loading.then(() => load(options))
    return loading
  }
  forcingCredits = credits === 'force'
  loading = loadInner({ cold, credits }).finally(() => { loading = null })
  return loading
}

async function loadInner({ cold, credits }) {
  try {
    const [quotaReply, stateReply, guardReply] = await Promise.all([
      api('/ui/quota'),
      api('/ui/state').catch(() => null),
      api('/ui/protection').catch(() => null),
    ])

    const updateResult = stateReply?.desktop_update_result
    if (nativeWindow && !updateStatus.textContent) {
      const messages = {
        success: `已升级至 v${updateResult?.version}`,
        rolled_back: '上次升级失败，已恢复原版本',
        failed: '上次升级未完成',
        repair_required: '上次升级未能恢复，请查看本机升级备份',
      }
      const version = stateReply?.current_version
      if (version && (!updateResult || (updateResult.status === 'success' && updateResult.version !== version))) {
        updateStatus.textContent = `当前版本 v${version}`
      } else {
        updateStatus.textContent = messages[updateResult?.status] || ''
      }
    }

    const stateById = new Map()
    if (stateReply && Array.isArray(stateReply.accounts)) {
      for (const row of stateReply.accounts) stateById.set(row.id, row)
    }

    const local = (quotaReply.accounts || []).map(item => {
      const runtime = stateById.get(item.id) || {}
      // provider/driver 由后端给出，不再写死成 antigravity：号池现在同时有
      // OAuth 目录账号和官方 API Key 账号，写死会让密钥账号在页面上显示成
      // 「Antigravity · 三个配额池」，然后三个池全是「未知」。
      return {
        id: item.id,
        name: item.name,
        provider: item.provider || 'antigravity',
        driver: item.driver || 'antigravity',
        models: item.models || [],
        modelCount: Number.isFinite(item.model_count) ? item.model_count : null,
        updated_at: item.updated_at,
        error: item.error || '',
        // 状态以运行态为准；运行态缺失时退回配额接口报告的状态
        status: runtime.status || item.status || 'active',
        enabled: runtime.status ? runtime.status !== 'disabled' : item.status !== 'disabled',
        in_flight: runtime.in_flight ?? 0,
        max_concurrency: runtime.max_concurrency ?? 1,
        fail_count: runtime.fail_count ?? 0,
        cooldown_remaining_seconds: runtime.cooldown_remaining_seconds ?? 0,
      }
    })

    if (cold) {
      const statusReply = await rpc('provider.status').catch(() => null)
      if (statusReply?.value) routing = statusReply.value.routing || {}
      model.statuses = statusReply?.value?.statuses || {}

      // 插件渠道的账号不在 /ui/quota 里（那是本机 OAuth 目录）。它们由插件持有：
      // 账号、令牌、积分都在那边。以前只画 antigravity，号池里有 10 个账号却只
      // 显示 2 个——这正是「号池怎么只看到两个」的原因。
      const statuses = model.statuses
      // 读取所有不在 /ui/quota 的账号渠道。插件账号和本机 ChatGPT / Gemini API
      // 账号都通过 account.list 暴露。只按 `plugin` 过滤会把刚保存的 ChatGPT
      // OAuth 账号排除，导致回调已经成功但控制台仍然看不到新账号。
      //
      const accountProviders = Object.keys(statuses).filter(id => {
        if (RETIRED_CHANNELS.has(id) || (statuses[id]?.accounts?.total ?? 0) <= 0) return false
        const hasPluginFlag = typeof statuses[id]?.capabilities?.plugin === 'boolean'
        if (hasPluginFlag) {
          return statuses[id].capabilities.plugin
            || (id !== 'antigravity' && statuses[id].capabilities.balances === true)
        }
        return id !== 'antigravity' && id !== 'gemini_api'
      })
      const pluginProviders = accountProviders
      const checkinProviders = accountProviders.filter(
        id => statuses[id]?.capabilities?.plugin !== false
          && statuses[id]?.capabilities?.creditStatus !== false,
      )
      const pluginLists = await Promise.all(accountProviders.map(provider =>
        rpc('account.list', { provider }).catch(() => null)))

      // 积分对每个账号是一次上游请求，所以和账号列表分开取、按模式与到期判断。
      const wantCredits = credits === 'force' || (credits !== 'skip' && creditsDue(Date.now()))
      // 签到状态是冷数据里最便宜的一项（每渠道一次、无逐账号上游），但它是**写操作
      // 的判据**：不知道今天签没签，就不能给「领取」按钮。所以只在真正需要时查
      // （冷刷新或刚领取完），不跟着热心跳跑。
      const wantCheckin = credits === 'force' || credits !== 'skip'
      const previousCredits = new Map(externalRows.map(row => [row.id, row]))
      const [creditLists, checkinLists] = await Promise.all([
        wantCredits
          ? Promise.all(accountProviders.flatMap((provider, index) => {
              if (statuses[provider]?.capabilities?.balances === false) return []
              const accounts = pluginLists[index]?.value?.accounts || []
              return [readProviderCredits(provider, accounts, previousCredits, credits === 'force')]
            }))
          : Promise.resolve([]),
        wantCheckin
          ? Promise.all(checkinProviders.map(provider =>
              rpc('credits.status', { provider }).catch(() => null)))
          : Promise.resolve([]),
      ])
      if (wantCredits) lastCreditsAt = Date.now()
      if (wantCheckin) {
        lastCheckinAt = Date.now()
        checkinLists.forEach(reply => {
          for (const row of reply?.value?.accounts || []) {
            if (!row?.accountId) continue
            // `status` 是 pack.js 解析好的形状：可能为 null（该渠道没这个端点），
            // null 与「今天没签」是两件事，不能合并。
            //
            // `actionRequired` + `note` 是 Qoder 系特有的补充（见
            // `web_api.qoder_checkin_status`）：上游没给这个账号下发领取活动时，
            // 报的是「不可领」而不是「未签」——后者会让用户以为点一下就能领。
            const status = row.status || null
            checkinById.set(row.accountId, {
              known: status !== null,
              checkedIn: status ? status.todayCheckedIn === true : false,
              credit: status ? Number(status.todayCredit || 0) : 0,
              pendingVerification: status ? status.pendingVerification === true : false,
              requiresBrowser: status ? status.requiresBrowser === true : false,
              blocked: status ? status.actionRequired === true : false,
              note: status && typeof status.note === 'string' ? status.note : '',
              at: lastCheckinAt,
            })
          }
        })
      }
      const creditsByProvider = new Map(creditLists)

      const seen = new Set(local.map(item => item.id))
      const external = []
      pluginLists.forEach((reply, index) => {
        const provider = pluginProviders[index]
        // 渠道级模型计数来自 provider.status；账号行自己没有这个数字。
        // 拿不到就保持 null（显示「—」），绝不能默认成 0——0 会被读成
        // 「这个账号一个模型都没有」，而事实是我们没查。
        const channelModels = statuses[provider]?.models?.total
        // 「这个渠道能不能领」以网关回的能力表为准，不看前端静态表：
        // 静态表描述的是插件 13 家全实现时的状态，与本机实际实现不一致时会
        // 渲染出点下去必然失败的按钮。
        const caps = statuses[provider]?.capabilities || {}
        for (const row of reply?.value?.accounts || []) {
          if (!row?.id || seen.has(row.id)) continue
          seen.add(row.id)
          const runtime = stateById.get(row.id) || {}
          const previous = previousCredits.get(row.id)
          const cached = previous?.provider === provider ? previous : null
          const queried = creditsByProvider.has(provider)
          const credit = creditsByProvider.get(provider)?.get(row.id)
          let balance = queried ? credit?.balance : cached?.balance
          let balanceError = (queried ? credit?.error : cached?.balanceError) || ''
          let balanceAt = queried ? credit?.at : cached?.balanceAt
          let balanceStale = !queried && cached?.balanceStale
          const expiresAt = Number(row.expiresAt || 0)
          const refreshable = row.refreshable !== false
          // APIG.0602 / security token has expired 仅表示 2 小时短期访问令牌到期；
          // 只要账号可续期（refreshable=true），不能直接判死为「需重登」，只有
          // refresh_token 本身在服务端作废（STS5.1805/1806 等）或不可续期时才标 reauth。
          const terminalAuthError = /STS5\.180[56]|the refresh token has been used|refresh token has been used|ExpiredRefreshToken|invalid_grant|无 refresh_token/i.test(balanceError)
          const shortTokenExpired = /APIG\.0602|security token has expired|credential expired/i.test(balanceError)
          const tokenDead = terminalAuthError
            || (!refreshable && (shortTokenExpired || (expiresAt > 0 && expiresAt <= Date.now())))
          if (provider === 'codearts' && queried && !codeArtsSummary(balance)) {
            balanceError ||= '未返回该账号的积分，请点刷新重查'
            if (codeArtsSummary(cached?.balance) && !tokenDead && !/非积分计费|Token 计费|无积分余额/.test(balanceError)) {
              balance = cached.balance
              balanceAt = cached.balanceAt
              balanceStale = true
            }
          }
          // 插件行直接来自 channel-pack 的实时 account.list。它包含
          // modelRateLimits 的账号级冷却，优先于 /ui/state 中可能滞后的运行态。
          const rawStatus = row.status === 'cooldown'
            ? 'cooldown'
            : (runtime.status || row.status || 'active')
          external.push({
            id: row.id,
            name: (row.nickname || '未命名账号').replace(/\s*·\s*冷却.*$/, ''),
            provider: row.provider || provider,
            driver: row.driver || 'channel-pack',
            models: null,
            modelCount: Number.isFinite(channelModels) ? channelModels : null,
            // 插件行自带 status；凭据已死且不可续期时明确标为 reauth（需重登）
            status: rawStatus === 'active' && tokenDead ? 'reauth' : rawStatus,
            tokenDead,
            enabled: runtime.status
              ? runtime.status !== 'disabled'
              : row.enabled !== false,
            in_flight: runtime.in_flight ?? row.in_flight ?? 0,
            max_concurrency: runtime.max_concurrency ?? row.max_concurrency ?? 1,
            fail_count: runtime.fail_count ?? row.fail_count ?? 0,
            cooldown_remaining_seconds: row.status === 'cooldown'
              ? (row.cooldown_remaining_seconds ?? 0)
              : (runtime.cooldown_remaining_seconds ?? row.cooldown_remaining_seconds ?? 0),
            rate_limited_models: row.rate_limited_models || [],
            cooldown_until_ms: row.cooldown_until_ms ?? 0,
            rate_limit_details: row.rate_limit_details || [],
            // 这一轮没查积分时沿用上次读数，并带上它的时刻（页面会标出来）。
            balance: balance ?? null,
            balanceError,
            balanceAt: balanceAt ?? 0,
            balanceStale,
            // 领取能力与今日签到态。同一个渠道的所有账号共享能力。
            canClaim: caps.claim === true,
            checkin: checkinById.get(row.id) || null,
          })
        }
      })
      externalRows = external
      lastColdAt = Date.now()
    }

    model = {
      accounts: mergeAccounts(local, externalRows, stateById),
      models: stateReply?.models || model.models || [],
      api_base: quotaReply.api_base || stateReply?.api_base || model.api_base || '',
      api_key: quotaReply.api_key || stateReply?.api_key || model.api_key || '',
      statuses: model.statuses,
      protection: guardReply && guardReply.ok !== false ? guardReply : null,
    }
    if (model.api_key) sessionKey = model.api_key
    connected = true
    connectRequired = false
    connectScrim.hidden = true
    lastHotAt = Date.now()
    renderAll()
    renderPollNote()
  } catch (error) {
    connected = false
    renderStatus()
    renderPollNote()
    if (currentView === 'logs' || currentView === 'guard') renderGuard()
    const host = $('roster-host')
    if (error.status === 401) {
      host.innerHTML = `<div class="notice bad"><b>未连接本机网关</b>当前窗口没有有效会话，输入网关密钥后即可读取真实号池。</div>`
      requireConnect()
    } else {
      host.innerHTML = `<div class="notice bad"><b>读取号池失败</b>${esc(error.message)}</div>`
    }
  }
}

/**
 * 本机行每次重建，插件行沿用冷刷新缓存 —— 但插件账号如果在本机号池里也有
 * 同 id 的记录（导入过的），以本机行优先，避免同一个账号出现两次。
 */
function mergeAccounts(local, external, stateById) {
  const seen = new Set(local.map(item => item.id))
  const extra = withRuntime(external, stateById).filter(row => !seen.has(row.id))
  return [...local, ...extra]
}

/** 右下角那行小字：说清数据是几点的、下一轮什么时候来、为什么停了。 */
function renderPollNote() {
  const note = $('poll-note')
  if (!note) return
  const bits = []
  if (lastColdAt) bits.push(`数据 ${clockText(lastColdAt)}`)
  if (!connected) {
    note.dataset.paused = '1'
    note.textContent = bits.length ? `${bits.join(' · ')} · 已断开` : '已断开'
    return
  }
  if (document.hidden) {
    note.dataset.paused = '1'
    note.textContent = `${bits.join(' · ')} · 窗口不在前台，已暂停刷新`
    return
  }
  delete note.dataset.paused
  const credits = lastCreditsAt ? `积分 ${clockText(lastCreditsAt)}` : '积分未查'
  const mode = creditsMode === 'auto' ? '自动' : '仅手动'
  const hot = lastHotAt ? `热数据 ${clockText(lastHotAt)}` : ''
  note.textContent = [...bits, credits, hot, `积分${mode}`, `${Math.round(HOT_MS / 1000)} 秒/轮`]
    .filter(Boolean)
    .join(' · ')
}

/* ---------------------------------------------------------------- 连接 */
const connectScrim = $('connect-scrim')
const connectError = $('connect-error')

/*
 * 桌面端（launch_desktop.py）用 `#bootstrap=<一次性令牌>` 打开本页：令牌由
 * 启动器生成、只在启动时有效，换完会话就作废。旧界面（app.mjs）认这个 hash，
 * 重写控制台时漏了它 —— 于是双击 exe 开出来的窗口照样弹「粘贴网关密钥」，
 * 用户以为快捷方式坏了。
 *
 * 这里把它补回来：有 bootstrap 就静默换会话，并立刻把 hash 抹掉（刷新/截图
 * 都不该把它带出去）。换失败才退回手动输入框，并把原因写在框里。
 */
const bootstrapToken = new URLSearchParams(location.hash.slice(1)).get('bootstrap') || ''
if (bootstrapToken) history.replaceState(null, '', location.pathname + location.search)

$('origin-hint').textContent = location.origin

async function exchangeBootstrap() {
  if (!bootstrapToken) return false
  try {
    await api('/ui/session', {
      method: 'POST',
      headers: { Origin: location.origin },
      body: JSON.stringify({ bootstrap: bootstrapToken }),
    })
    connectRequired = false
    connectScrim.hidden = true
    await load({ cold: true, credits: 'auto' })
    startTimers()
    return true
  } catch (error) {
    requireConnect(`启动令牌未能换取会话（${error.message}），请粘贴网关密钥。`)
    return false
  }
}

$('copy-key-path').addEventListener('click', async event => {
  event.preventDefault()
  const btn = event.currentTarget
  try {
    await navigator.clipboard.writeText('gateway\\.gateway-api-key')
    btn.textContent = '已复制'
  } catch {
    btn.textContent = '请手动复制'
  }
  setTimeout(() => { btn.textContent = '复制路径' }, 1400)
})

function requireConnect(message = '') {
  if (message || !connectRequired) connectError.textContent = message
  connectRequired = true
  connectScrim.hidden = false
  setTimeout(() => $('connect-key').focus(), 0)
}

$('connect-form').addEventListener('submit', async event => {
  event.preventDefault()
  const button = $('connect-submit')
  button.disabled = true
  connectError.textContent = ''
  try {
    const submittedKey = $('connect-key').value
    await api('/ui/session', {
      method: 'POST',
      headers: { Origin: location.origin },
      body: JSON.stringify({ key: submittedKey }),
    })
    if (submittedKey) sessionKey = submittedKey
    $('connect-key').value = ''
    connectRequired = false
    connectScrim.hidden = true
    await load({ cold: true, credits: 'auto' })
    startTimers()
  } catch (error) {
    connectError.textContent = error.message
  } finally {
    button.disabled = false
  }
})

/* ---------------------------------------------------------------- 顶部与侧栏动作 */
// 手动刷新是用户明确要「现在就查」，所以冷热与积分都强制走一遍。
$('reload').addEventListener('click', () => load({ cold: true, credits: 'force' }))

/**
 * 把 `credits.claimAll` 的回执翻成人话。
 *
 * 插件的 summary 分得很细（claimed / alreadyClaimed / inactive / failed），
 * 这四个数说的是完全不同的四件事：
 *   claimed      今天新领到；
 *   already       今天已经领过（幂等，不是错误）；
 *   inactive      这家今天没有活动可领（也不是错误，可能压根没开签到）；
 *   failed        真失败，要带原因。
 * 以前把它们合并成一句「操作失败」，用户无法判断该不该重试。
 */
function claimText(value) {
  const summary = value?.summary || value || {}
  const claimed = Number(summary.claimed ?? 0)
  const already = Number(summary.alreadyClaimed ?? 0)
  const inactive = Number(summary.inactive ?? 0)
  const failed = Number(summary.failed ?? 0)
  const credit = Number(summary.totalCredit ?? 0)
  const problems = (value?.results || [])
    .filter(row => row?.outcome?.kind === 'failed')
    .map(row => `${row.nickname || row.accountId}：${row.outcome.message || '未知原因'}`)

  const bits = []
  if (claimed > 0) bits.push(`新领 ${claimed} 个${credit > 0 ? `，共 ${credit} 积分` : ''}`)
  if (already > 0) bits.push(`${already} 个今天已领过`)
  if (inactive > 0) bits.push(`${inactive} 个今天没有可领活动`)
  if (failed > 0) bits.push(`${failed} 个失败`)
  if (!bits.length) bits.push('没有可领取的账号')
  return bits.join('；') + (problems.length ? `\n${problems.join('\n')}` : '')
}

$('claim-all').addEventListener('click', async event => {
  const btn = event.currentTarget
  // 一次性写操作，逐渠道发：某个渠道挂了不该拦住其它渠道。
  const providers = Object.keys(model.statuses || {}).filter(id => {
    const status = model.statuses[id]
    // 只按后端能力表筛：声明 claim:true 的渠道才有签到实现。以前这里还写了
    // `id !== 'antigravity'` 兜底，现在能力表已经是准的，硬编码反而会漏掉
    // 以后新增的、确实支持领取的本机渠道。
    return !RETIRED_CHANNELS.has(id)
      && (status?.accounts?.total ?? 0) > 0
      && status?.capabilities?.claim === true
  })
  if (!providers.length) {
    window.alert('当前已接入的渠道里没有支持领取积分的。\n（WorkBuddy 国际版的后端没有签到接口；Raccoon 每日积分需网页端手动领取并过阿里云滑块验证。）')
    return
  }
  claiming = 'all'
  btn.disabled = true
  renderRoster()
  const lines = []
  for (const provider of providers) {
    const label = CHANNELS[provider]?.label || provider
    try {
      const reply = await rpc('credits.claimAll', { provider })
      lines.push(`${label}：${claimText(reply.value || {})}`)
    } catch (error) {
      lines.push(`${label}：失败 — ${error.message}`)
    }
  }
  claiming = ''
  btn.disabled = false
  try {
    // 领完必查一次积分与签到态：用户点这个按钮就是想看到数字变了。
    await load({ cold: true, credits: 'force' })
  } finally {
    renderRoster()
  }
  window.alert(lines.join('\n\n'))
})

$('add-account').addEventListener('click', () => {
  switchView('channels')
})

$('probe-all').addEventListener('click', async event => {
  const btn = event.currentTarget
  btn.disabled = true
  const results = []
  for (const account of model.accounts) {
    try {
      const reply = await rpc('account.test', { accountId: account.id })
      const value = reply.value || {}
      results.push(`${account.name || account.id}: ${value.ok ? `正常 ${value.ms ?? '—'} ms` : `失败 ${value.message || value.error || value.raw || '插件没有返回原因'}`}`)
    } catch (error) {
      results.push(`${account.name || account.id}: 失败 ${error.message}`)
    }
  }
  btn.disabled = false
  window.alert(results.length ? results.join('\n') : '号池里没有账号')
})

function showRoutingMode() {
  const mode = $('routing-mode').value
  $('routing-choice').hidden = mode !== 'preferred'
  $('routing-save').disabled = mode === 'preferred' && !$('routing-account').value
  $('routing-help').textContent = {
    original: '沿用该渠道原有的账号选择规则。',
    balanced: '每次对话请求轮换一个可用账号。不同请求的额度消耗可能不同。',
    preferred: $('routing-account').value
      ? '优先账号不可用时自动选择其他可用账号，恢复后重新优先使用。'
      : '请先启用该渠道的账号，再设置优先使用。',
  }[mode]
}

function showRoutingProvider() {
  const provider = $('routing-provider').value
  const rule = routing[provider]
  const choices = model.accounts.filter(a => a.provider === provider && a.enabled !== false && a.status !== 'reauth')
  const select = $('routing-account')
  select.replaceChildren(...choices.map(a => new Option(
    (a.name || a.id) + ' · ' + shortId(a.id), a.id,
  )))
  if (choices.some(a => a.id === rule?.accountId)) select.value = rule.accountId
  $('routing-mode').value = rule?.mode || 'original'
  showRoutingMode()
  if (rule?.mode === 'preferred' && select.value !== rule.accountId) {
    $('routing-help').textContent = '原优先账号已不可用。请选择其他账号并保存，或切换策略。'
  }
}

$('routing-open').addEventListener('click', () => {
  const providers = [...new Set(model.accounts.map(a => a.provider))]
  if (!providers.length) return window.alert('请先添加账号。')
  const select = $('routing-provider')
  select.replaceChildren(...providers.map(id => new Option(CHANNELS[id]?.label || id, id)))
  showRoutingProvider()
  $('routing-dialog').showModal()
})
$('routing-provider').addEventListener('change', showRoutingProvider)
$('routing-mode').addEventListener('change', showRoutingMode)
$('routing-account').addEventListener('change', showRoutingMode)
$('routing-cancel').addEventListener('click', () => $('routing-dialog').close())
$('routing-form').addEventListener('submit', async event => {
  event.preventDefault()
  const provider = $('routing-provider').value
  const mode = $('routing-mode').value
  const accountId = mode === 'preferred' ? $('routing-account').value : undefined
  const form = event.currentTarget
  for (const el of form.elements) el.disabled = true
  try {
    const reply = await rpc('account.routing', { provider, mode, accountId })
    routing[provider] = reply.value
    $('routing-dialog').close()
    renderRoster()
  } catch (error) {
    $('routing-help').textContent = error.message
  } finally {
    for (const el of form.elements) el.disabled = false
  }
})

$('filter').addEventListener('input', event => {
  filterText = event.target.value
  renderRoster()
})

$('model-filter').addEventListener('input', event => {
  modelFilterText = event.target.value
  renderModels()
})

$('due-refresh').addEventListener('click', async () => {
  try {
    await api('/ui/quota/refresh', {
      method: 'POST',
      body: JSON.stringify({ method: 'quota.refresh', payload: { accountId: '' } }),
    })
    await load({ cold: false })
    $('due-banner').hidden = true
  } catch (error) {
    window.alert(`刷新失败：${error.message}`)
  }
})

$('due-dismiss').addEventListener('click', () => {
  let nearest = null
  for (const pool of POOLS) {
    const { at } = poolResetAt(pool.id)
    if (at !== null && at - Date.now() <= 3600_000 && (nearest === null || at < nearest.at)) {
      nearest = { pool: pool.label, at }
    }
  }
  if (nearest) dismissedDue.add(`${nearest.pool}:${Math.floor(nearest.at / 60000)}`)
  $('due-banner').hidden = true
})

$('guard-resume').addEventListener('click', async () => {
  if (!window.confirm('确认已检查异常原因，恢复模型调度？恢复不会解除上游限制。')) return
  try {
    await api('/ui/protection', {
      method: 'POST',
      body: JSON.stringify({ method: 'protection.resume', payload: { acknowledge: true } }),
    })
    await load({ cold: false })
  } catch (error) {
    window.alert(`恢复失败：${error.message}`)
  }
})

document.querySelectorAll('[data-copy]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const kind = btn.dataset.copy
    const raw = kind === 'api-key' ? (model.api_key || '') : ($(kind).textContent || '')
    try {
      await navigator.clipboard.writeText(raw)
      const old = btn.textContent
      btn.textContent = '已复制'
      setTimeout(() => { btn.textContent = old }, 1200)
    } catch {
      window.alert('复制失败，请手动选中复制')
    }
  })
})

$('open-docs').addEventListener('click', () => {
  window.open('/docs', '_blank', 'noopener')
})

const updateButton = $('check-update')
const updateStatus = $('update-status')
const applyUpdate = $('update-apply')
let pendingVersion = null
let autoUpdateChecked = false

function setUpdateStatus(text, releaseUrl = '') {
  updateStatus.textContent = text
  if (typeof releaseUrl === 'string' && releaseUrl.startsWith('https://github.com/')) {
    const sep = document.createTextNode(' · ')
    const link = document.createElement('a')
    link.href = releaseUrl
    link.target = '_blank'
    link.rel = 'noopener noreferrer'
    link.textContent = '前往下载'
    updateStatus.append(sep, link)
  }
}

async function runUpdateCheck({ silent = false } = {}) {
  if (!silent) {
    updateButton.disabled = true
    updateStatus.textContent = '正在检查…'
    applyUpdate.hidden = true
    pendingVersion = null
  }
  try {
    const result = await api('/ui/update-check', { method: 'POST' })
    if (result.update_available === false) {
      if (!silent) updateStatus.textContent = `已是最新版（v${result.current_version}）`
      return
    }
    if (silent && result.update_available !== true) return
    const headline = result.update_available
      ? `发现新版 v${result.latest_version}（当前 v${result.current_version}）`
      : `当前版本未知，最新发布为 v${result.latest_version}`
    if (nativeWindow && result.can_install) {
      pendingVersion = result.latest_version
      applyUpdate.hidden = false
      setUpdateStatus(headline)
    } else if (!nativeWindow && result.update_available) {
      setUpdateStatus(`${headline} · 请在桌面端升级`, result.release_url)
    } else if (nativeWindow && result.update_available) {
      setUpdateStatus(headline, result.release_url)
    } else {
      setUpdateStatus(headline, result.release_url)
    }
  } catch (error) {
    if (!silent) {
      updateStatus.textContent = error.status === 401
        ? '请先连接本机网关'
        : (error.message || '检查更新失败，请重试')
    }
  } finally {
    if (!silent) updateButton.disabled = false
  }
}

updateButton.addEventListener('click', () => runUpdateCheck({ silent: false }))

applyUpdate.addEventListener('click', async () => {
  if (!pendingVersion || !window.confirm(`升级到 v${pendingVersion} 并重启桌面端？`)) return
  applyUpdate.disabled = true
  updateButton.disabled = true
  updateStatus.textContent = '正在下载并校验更新…'
  try {
    await api('/ui/update-apply', {
      method: 'POST',
      body: JSON.stringify({ version: pendingVersion }),
    })
    updateStatus.textContent = '正在安装，桌面端即将重启…'
  } catch (error) {
    updateStatus.textContent = error.message
    applyUpdate.disabled = false
    updateButton.disabled = false
  }
})

/* ---------------------------------------------------------------- 启动 */
// 桌面端带一次性令牌打开时先换会话：省掉一次必然 401 的读盘，
// 也避免页面上先闪一下「未连接」再变正常。
if (!(await exchangeBootstrap())) {
  await load({ cold: true, credits: 'auto' })
}
// 启动后静默检查一次是否有新版本：不阻塞首屏，离线静默跳过，发现新版自动提示。
if (connected && !autoUpdateChecked) {
  autoUpdateChecked = true
  setTimeout(() => {
    if (connected && !document.hidden && !updateButton.disabled) {
      void runUpdateCheck({ silent: true })
    }
  }, 2500)
}

function loadDueData() {
  const now = Date.now()
  // 跳过积分的冷刷新不能推迟已经到期的积分查询。
  const due = creditsMode === 'auto' && creditsDue(now)
  return load({ cold: due || now - lastColdAt >= COLD_MS, credits: due ? 'auto' : 'skip' })
}

/**
 * 定时器只在窗口前台跑。`document.hidden` 时把定时器停掉、把状态写清楚：
 * 一个最小化了一夜的窗口不该继续每分钟去问上游要积分。
 */
function startTimers() {
  stopTimers()
  if (document.hidden) { renderPollNote(); return }
  // 重置倒计时每 10 秒走一格（不重新发请求）；不在号池页时跳过整块 #roster-host 重绘
  hotTimer = setInterval(() => {
    renderSide()
    if (currentView === 'pool') {
      renderResetStrip()
      renderKpi()
      renderRoster()
    }
  }, TICK_MS)
  coldTimer = setInterval(() => {
    if (!connected && connectRequired) return
    void loadDueData()
  }, HOT_MS)
}

function stopTimers() {
  if (hotTimer !== null) { clearInterval(hotTimer); hotTimer = null }
  if (coldTimer !== null) { clearInterval(coldTimer); coldTimer = null }
}

startTimers()

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopTimers()
    renderPollNote()
    return
  }
  // 回到前台补一轮：这段时间里上游可能已经被别人打满了。
  void loadDueData()
  startTimers()
})

/* 积分刷新开关：自动（5 分钟）／手动。手动模式下只在用户点的时候查上游。 */
const creditsBtn = $('credits-mode')
function paintCreditsMode() {
  creditsBtn.textContent = creditsMode === 'auto' ? '积分 自动 5 分' : '积分 仅手动'
  creditsBtn.title = creditsMode === 'auto'
    ? '积分对每个账号都是一次真实上游请求，自动模式 5 分钟查一次。点一下改成只手动查。'
    : '积分只在你点的时候查：点「刷新」或本按钮立刻查一次。点一下恢复自动。'
}
paintCreditsMode()
creditsBtn.addEventListener('click', async () => {
  creditsMode = creditsMode === 'auto' ? 'manual' : 'auto'
  localStorage.setItem('gateway:credits-mode', creditsMode)
  paintCreditsMode()
  if (creditsMode === 'auto') await load({ cold: true, credits: 'force' })
  else renderPollNote()
})
