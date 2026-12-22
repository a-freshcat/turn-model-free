// Dependency-light bridge used when the optional DSH Cordis runtime is absent.
// It keeps the JSON-RPC contract explicit and lets the gateway report a useful
// login URL instead of failing during process bootstrap.
import readline from 'node:readline'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const channels = ['codearts', 'buddy', 'workbuddy', 'qoder', 'qodercn', 'trae',
  'raccoon', 'zcode', 'minimax', 'antigravity', 'gemini_api', 'chatgpt']
const hosts = {
  codearts: 'https://auth.huaweicloud.com/login', buddy: 'https://copilot.tencent.com/login',
  workbuddy: 'https://workbuddy.ai/login', lobsterai: 'https://ai.youdao.com/login',
  qoder: 'https://qoder.com/login', qodercn: 'https://qoder.cn/login',
  trae: 'https://trae.cn/login', cline: 'https://cline.bot/login',
  loomy: 'http://127.0.0.1:18326/login', raccoon: 'http://127.0.0.1:18326/raccoon/login',
  minimax: 'https://account.minimax.cn/login', zcode: 'https://z.ai/login',
  antigravity: 'https://accounts.google.com/o/oauth2/auth',
  gemini_api: 'http://127.0.0.1:8199/connect', chatgpt: 'http://127.0.0.1:8199/connect',
}
const pending = new Map()
// The bundled bridge is used on machines where the optional Cordis runtime is
// unavailable.  It still must expose the user's real channel-pack pool.  The
// old fallback returned an empty list for account.list, which made every
// Huawei/Tencent/DeepSeek-backed account disappear from 1.7.0-alpha even
// though state.json and .credentials.yaml were intact.
const DSH_HOME = process.env.DSH_HOME?.trim() || path.join(os.homedir(), '.dsh')
const STATE_HOME = process.env.DSH_CHANNEL_PACK_STATE_DIR?.trim() || DSH_HOME
const STATE_FILE = path.basename(STATE_HOME).toLowerCase() === 'channel-pack'
  ? path.join(STATE_HOME, 'state.json')
  : path.join(STATE_HOME, 'channel-pack', 'state.json')
const CREDENTIALS_FILE = process.env.DSH_CREDENTIALS_PATH?.trim()
  || path.join(DSH_HOME, '.credentials.yaml')
const readState = () => {
  try {
    const value = JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'))
    return value && Array.isArray(value.accounts) ? value : { accounts: [] }
  } catch {
    return { accounts: [] }
  }
}
const writeState = value => {
  const dir = path.dirname(STATE_FILE)
  fs.mkdirSync(dir, { recursive: true })
  const temp = `${STATE_FILE}.tmf-${process.pid}-${Date.now()}`
  fs.writeFileSync(temp, `${JSON.stringify(value, null, 2)}\n`, 'utf8')
  fs.renameSync(temp, STATE_FILE)
}
const accountsFor = provider => readState().accounts.filter(row =>
  row && typeof row === 'object' && (!provider || row.provider === provider))
const credentialExists = ref => {
  if (typeof ref !== 'string' || !ref) return false
  try { return fs.readFileSync(CREDENTIALS_FILE, 'utf8').includes(ref) } catch { return false }
}
const updateAccount = (accountId, patch) => {
  const state = readState()
  const account = state.accounts.find(row => row?.id === accountId)
  if (!account) throw new Error('账号不存在')
  if (patch && typeof patch === 'object') {
    if (typeof patch.enabled === 'boolean') account.enabled = patch.enabled
    if (Array.isArray(patch.disabledModels)) account.disabledModels = patch.disabledModels
  }
  writeState(state)
  return account
}
const emit = value => process.stdout.write(JSON.stringify(value) + '\n')
emit({ ready: true, channels, pack: { fallback: true, reason: 'missing-cordis-dependency' } })
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
input.on('line', line => {
  let request
  try { request = JSON.parse(line) } catch { return }
  const { id, method, payload = {} } = request
  try {
    if (method === 'account.create') {
      const provider = payload.provider
      if (!hosts[provider]) throw new Error('未知渠道')
      const accountId = `fallback-${provider}-${Date.now()}-${Math.random().toString(16).slice(2)}`
      pending.set(accountId, provider)
      emit({ id, ok: true, value: { accountId, loginUrl: hosts[provider] } })
    } else if (method === 'login.poll') {
      emit({ id, ok: true, value: { done: false } })
    } else if (method === 'provider.status') {
      emit({ id, ok: true, value: { statuses: {} } })
    } else if (method === 'account.list') {
      emit({ id, ok: true, value: { accounts: accountsFor(payload.provider) } })
    } else if (method === 'credential.presence') {
      const byId = new Map(accountsFor(payload.provider).map(row => [row.id, row]))
      const present = {}
      for (const accountId of Array.isArray(payload.accountIds) ? payload.accountIds : []) {
        present[accountId] = credentialExists(byId.get(accountId)?.credentialRef)
      }
      emit({ id, ok: true, value: { present } })
    } else if (method === 'account.update') {
      emit({ id, ok: true, value: updateAccount(payload.accountId, payload.patch) })
    } else if (method === 'account.delete') {
      const state = readState()
      const before = state.accounts.length
      state.accounts = state.accounts.filter(row => row?.id !== payload.accountId)
      if (state.accounts.length !== before) writeState(state)
      emit({ id, ok: true, value: { ok: true } })
    } else if (method === 'provider.setEnabled') {
      const state = readState()
      const enabled = payload.enabled !== false
      for (const row of state.accounts) {
        if (row?.provider === payload.provider) row.enabled = enabled
      }
      writeState(state)
      emit({ id, ok: true, value: { ok: true } })
    } else if (method.startsWith('credits.')) {
      emit({ id, ok: true, value: { accounts: [] } })
    } else {
      emit({ id, ok: false, error: { message: `fallback bridge does not implement ${method}` } })
    }
  } catch (error) {
    emit({ id, ok: false, error: { message: String(error?.message || error) } })
  }
})
