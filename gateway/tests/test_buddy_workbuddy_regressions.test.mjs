import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

const pack = fs.readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')
const webApi = fs.readFileSync(new URL('../web_api.py', import.meta.url), 'utf8')
const packGateway = fs.readFileSync(new URL('../scripts/pack_gateway.mjs', import.meta.url), 'utf8')

function extractFunction(source, name) {
  const start = source.indexOf(`function ${name}(`)
  assert.notEqual(start, -1, `${name} must exist`)
  const open = source.indexOf('{', start)
  let depth = 0
  for (let i = open; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1
    if (source[i] === '}') depth -= 1
    if (depth === 0) return source.slice(start, i + 1)
  }
  throw new Error(`unterminated ${name}`)
}

function extractClass(source, varName) {
  const marker = `var ${varName} = class`
  const start = source.indexOf(marker)
  assert.notEqual(start, -1, `${varName} must exist`)
  const open = source.indexOf('{', start)
  let depth = 0
  for (let i = open; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1
    if (source[i] === '}') depth -= 1
    if (depth === 0) return source.slice(start, i + 1)
  }
  throw new Error(`unterminated ${varName}`)
}

test('Buddy distinguishes persistent quota exhaustion from transient rate limits without breaking other providers', () => {
  const rateLimitStart = pack.indexOf('var RATE_LIMIT_BUSINESS_CODE =')
  const rateLimitEnd = pack.indexOf('// vendor/channel-pack/src/buddy-adapter.ts', rateLimitStart)
  assert.ok(rateLimitStart > 0 && rateLimitEnd > rateLimitStart)
  const helpers = new Function(`
    ${pack.slice(rateLimitStart, rateLimitEnd)}
    return { isRateLimited, isBuddyQuotaExhausted, parseRateLimitError };
  `)()

  const transient429 = JSON.stringify({ code: 6004, msg: 'rate limit, too many requests' })
  const explicitQuota = JSON.stringify({ message: 'quota exceeded' })
  const tencentResetQuota = JSON.stringify({
    msg: '您的 deepseek-v4.1-flash 使用量已超出，将在 2026-12-20 19:19:47 UTC+8 重置',
  })

  assert.equal(helpers.isRateLimited(transient429, 429), true)
  assert.equal(helpers.isBuddyQuotaExhausted(transient429), false)
  assert.equal(helpers.isBuddyQuotaExhausted('{"msg":"请求过于频繁，请稍后重试"}'), false)
  assert.equal(helpers.isBuddyQuotaExhausted(explicitQuota), true)
  assert.equal(helpers.isBuddyQuotaExhausted(tencentResetQuota), true)
  assert.equal(helpers.isBuddyQuotaExhausted('{"msg":"余额不足"}'), true)

  // Buddy strict path: transient 429/6004 must NOT produce a modelRateLimits entry.
  assert.equal(
    helpers.parseRateLimitError(transient429, 'deepseek-v4.1-flash', 429, { requireExplicitQuota: true }),
    null,
  )
  const parsedTencent = helpers.parseRateLimitError(
    tencentResetQuota,
    'deepseek-v4.1-flash',
    429,
    { requireExplicitQuota: true },
  )
  assert.ok(parsedTencent !== null)
  assert.equal(parsedTencent.resetTimeMs, Date.parse('2026-12-20 19:19:47 UTC+8'))

  // Generic path (CodeArts / LobsterAI / Cline / account-probe): plain 429 still parses.
  const genericParsed = helpers.parseRateLimitError(transient429, 'GLM-5.2', 429)
  assert.ok(genericParsed !== null)
  assert.equal(genericParsed.modelId, 'GLM-5.2')
  assert.ok(genericParsed.resetTimeMs > Date.now())

  // BuddyAdapter mixed-pool logic must only emit QUOTA_EXCEEDED when all tried accounts hit explicit quota.
  assert.match(pack, /let allPersistentQuota = true;/)
  assert.match(pack, /allPersistentQuota \? "QUOTA_EXCEEDED" : "RATE_LIMIT"/)
  assert.match(pack, /暂时被限流（HTTP 429 rate limit）/)
})

test('Dual FileStore/AccountPool instances sync toggles across processes without overwriting each other', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tmf-dual-pool-'))
  try {
    const storePath = path.join(dir, 'channel-pack', 'state.json')
    const sanitizeSectionStart = pack.indexOf('function sanitizeGatewayEnabled(')
    const sanitizeSectionEnd = pack.indexOf('var SettingsStore = class', sanitizeSectionStart)
    const fileStoreSrc = extractClass(pack, 'FileStore')
    const accountPoolSrc = extractClass(pack, 'AccountPool')

    const fakeLockStore = { kind: 'memory', load: () => ({ exists: true, locks: {} }), save: async () => {} }
    const { FileStore, AccountPool } = new Function(
      'existsSync',
      'mkdirSync',
      'readFileSync',
      'renameSync',
      'statSyncChannelPack',
      'unlinkSyncChannelPack',
      'writeFileSync',
      'join',
      'EMPTY_MODEL_SET',
      'createChannelPackStore',
      'createPermanentLockStore',
      `
      ${pack.slice(sanitizeSectionStart, sanitizeSectionEnd)}
      ${fileStoreSrc}
      ${accountPoolSrc}
      return { FileStore, AccountPool };
      `
    )(
      fs.existsSync,
      fs.mkdirSync,
      fs.readFileSync,
      fs.renameSync,
      fs.statSync,
      fs.unlinkSync,
      fs.writeFileSync,
      path.join,
      new Set(),
      (ctx) => ctx._storeFactory(),
      () => fakeLockStore,
    )

    const initial = {
      accounts: [
        {
          id: 'buddy-3ab776a7',
          provider: 'buddy',
          nickname: '153****9148',
          enabled: false,
          credentialRef: 'BUDDY_ACCOUNT_34B58D07',
          createdAt: 1700000000000,
          refreshable: true,
        },
        {
          id: 'codearts-1',
          provider: 'codearts',
          nickname: 'codearts-1',
          enabled: true,
          credentialRef: 'CODEARTS_ACCOUNT_11111111',
          createdAt: 1700000000000,
          refreshable: true,
        },
      ],
      disabledModels: {
        workbuddy: { 'deepseek-v4.1-flash': true, 'qwen4-max': true },
      },
      loomyPermanentLocked: false,
      gatewayEnabled: true,
      providerOrder: [],
    }
    fs.mkdirSync(path.dirname(storePath), { recursive: true })
    fs.writeFileSync(storePath, JSON.stringify(initial, null, 2), 'utf8')

    const makeCtx = () => ({
      logger: { info() {}, warn() {}, error() {} },
      _storeFactory: () => new FileStore(dir, storePath),
    })

    const bridgePool = new AccountPool(makeCtx())
    const gatewayPool = new AccountPool(makeCtx())

    // Both processes load initial state (simulating startup).
    assert.equal(bridgePool.listAccountsByProvider('buddy')[0].enabled, false)
    assert.equal(gatewayPool.listAccountsByProvider('buddy')[0].enabled, false)
    assert.equal(gatewayPool.disabledModelsFor('workbuddy').has('deepseek-v4.1-flash'), true)

    // Bridge process enables buddy account and opens workbuddy models.
    await bridgePool.updateAccount('buddy-3ab776a7', { enabled: true })
    await bridgePool.clearDisabledModels('workbuddy')

    // Gateway process must immediately observe both changes from disk without restart.
    assert.equal(gatewayPool.disabledModelsFor('workbuddy').size, 0)
    assert.equal(gatewayPool.listAccountsByProvider('buddy')[0].enabled, true)

    // Gateway writes a modelRateLimit on another account — must NOT clobber bridge's edits!
    const futureMs = Date.now() + 3600_000
    await gatewayPool.updateModelRateLimit('codearts-1', 'GLM-5.2', futureMs)

    const disk = JSON.parse(fs.readFileSync(storePath, 'utf8'))
    const buddyDisk = disk.accounts.find((a) => a.id === 'buddy-3ab776a7')
    const codeartsDisk = disk.accounts.find((a) => a.id === 'codearts-1')
    assert.equal(buddyDisk.enabled, true)
    assert.equal(disk.disabledModels.workbuddy, undefined)
    assert.equal(codeartsDisk.modelRateLimits['GLM-5.2'], futureMs)

    // Fresh unloaded AccountPool calling setModelDisabled must load existing accounts/models first.
    const freshPool = new AccountPool(makeCtx())
    await freshPool.setModelDisabled('buddy', 'glm-5.1', true)
    const afterSet = JSON.parse(fs.readFileSync(storePath, 'utf8'))
    assert.equal(afterSet.accounts.length, 2, 'setModelDisabled must not wipe existing accounts')
    assert.equal(afterSet.disabledModels.buddy['glm-5.1'], true)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('pack_gateway disables duplicate background refresh/checkin timers and web_api delegates plugin switches', () => {
  assert.match(packGateway, /DSH_CHANNEL_PACK_DISABLE_BACKGROUND_TASKS\s*=\s*['"]1['"]/)
  assert.ok(
    packGateway.indexOf('DSH_CHANNEL_PACK_DISABLE_BACKGROUND_TASKS') < packGateway.indexOf('await mod.apply(ctx, {})')
  )
  assert.match(webApi, /"provider\.setEnabled", "model\.setDisabled", "model\.setDisabledMany", "model\.setAllDisabled"/)
  assert.match(webApi, /self\.plugin\._catalog_at = float\("-inf"\)/)
})
