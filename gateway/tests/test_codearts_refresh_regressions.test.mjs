import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { wrapFreshCredentials } from '../scripts/credential_sync.mjs'

test('wrapFreshCredentials syncs on external atomic rename and skips redundant reads when unchanged', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'tmf-cred-sync-'))
  try {
    const file = path.join(dir, '.credentials.yaml')
    writeFileSync(file, "version: 1\nrefs:\n  CODEARTS_ACCOUNT_A: '{\"access_key_id\":\"ak1\",\"refresh_token\":\"rt1\"}'\n", 'utf8')

    let diskText = readFileSync(file, 'utf8')
    let refreshCount = 0
    let enqueueCount = 0
    const values = new Map([['CODEARTS_ACCOUNT_A', '{"access_key_id":"ak1","refresh_token":"rt1"}']])

    const fakeService = {
      operations: Promise.resolve(),
      enqueue(op) {
        enqueueCount += 1
        const next = this.operations.then(op)
        this.operations = next.then(() => undefined, () => undefined)
        return next
      },
      async refresh() {
        refreshCount += 1
        diskText = readFileSync(file, 'utf8')
        const match = diskText.match(/CODEARTS_ACCOUNT_A:\s*'([^']+)'/)
        if (match) values.set('CODEARTS_ACCOUNT_A', match[1])
      },
      async resolve(ref) {
        const value = values.get(ref)
        return value === undefined ? undefined : { value, source: 'file' }
      },
      async describe(ref) {
        return { configured: values.has(ref), source: 'file', writable: true }
      },
      async set(ref, value) {
        values.set(ref, value)
        writeFileSync(file, `version: 1\nrefs:\n  ${ref}: '${value}'\n`, 'utf8')
      },
      async unset(ref) {
        values.delete(ref)
      },
    }

    const wrapped = wrapFreshCredentials(fakeService, file)

    // 1. 文件未变时 resolve 不触发磁盘重载
    const first = await wrapped.resolve('CODEARTS_ACCOUNT_A')
    assert.equal(JSON.parse(first.value).refresh_token, 'rt1')
    assert.equal(refreshCount, 0)

    // 2. 模拟另一进程（如 DSH 或 pack_bridge）通过原子 rename 轮换了 refresh_token
    const tmp = `${file}.atomic`
    writeFileSync(tmp, "version: 1\nrefs:\n  CODEARTS_ACCOUNT_A: '{\"access_key_id\":\"ak2\",\"refresh_token\":\"rt2\"}'\n", 'utf8')
    renameSync(tmp, file)

    // 并发 resolve 应合并成单次重载，并立刻拿到最新轮换后的 rt2
    const [r1, r2] = await Promise.all([
      wrapped.resolve('CODEARTS_ACCOUNT_A'),
      wrapped.resolve('CODEARTS_ACCOUNT_A'),
    ])
    assert.equal(JSON.parse(r1.value).refresh_token, 'rt2')
    assert.equal(JSON.parse(r2.value).access_key_id, 'ak2')
    assert.equal(refreshCount, 1)
    assert.equal(enqueueCount, 1)

    // 3. 再次读取（文件未再变化）不再重复刷盘
    await wrapped.describe('CODEARTS_ACCOUNT_A')
    assert.equal(refreshCount, 1)

    // 4. 显式 syncFromDisk(true) 必须强制触发一次重载（用于 STS5.1806 兜底恢复）
    await wrapped.syncFromDisk(true)
    assert.equal(refreshCount, 2)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('console.mjs does not misclassify refreshable APIG.0602 as tokenDead/reauth', () => {
  const consoleSrc = readFileSync(new URL('../web/console.mjs', import.meta.url), 'utf8')
  const match = consoleSrc.match(/const terminalAuthError\s*=\s*(\/[^;]+\/i)\.test\(balanceError\)\s*const shortTokenExpired\s*=\s*(\/[^;]+\/i)\.test\(balanceError\)/)
  assert.ok(match, 'console.mjs should separate terminalAuthError from shortTokenExpired')
  const terminalRe = eval(match[1])
  const shortRe = eval(match[2])

  const evalTokenDead = (balanceError, refreshable, expiresAt) => {
    const terminalAuthError = terminalRe.test(balanceError)
    const shortTokenExpired = shortRe.test(balanceError)
    return terminalAuthError || (!refreshable && (shortTokenExpired || (expiresAt > 0 && expiresAt <= Date.now())))
  }

  // 2 小时短期 security_token 到期（APIG.0602），只要账号可续期，绝不能误标需重登
  assert.equal(
    evalTokenDead('账户信息查询失败：HTTP 401：APIG.0602 The security token has expired', true, Date.now() - 60_000),
    false,
  )
  // 不可续期账号遇到 APIG.0602 时应标需重登
  assert.equal(
    evalTokenDead('账户信息查询失败：HTTP 401：APIG.0602 The security token has expired', false, Date.now() - 60_000),
    true,
  )
  // 真正的 refresh_token 失效（STS5.1806 / ExpiredRefreshToken）无论 refreshable 如何都应标需重登
  assert.equal(
    evalTokenDead('CodeArts token request failed: 400 {"error_code":"STS5.1806","error_msg":"the refresh token has been used"}', true, Date.now() + 3600_000),
    true,
  )
})

test('pack_bridge, pack_gateway, and pack.js wire disk sync, APIG.0602 auto-refresh, and per-account CodeArts refresh', () => {
  const bridgeSrc = readFileSync(new URL('../scripts/pack_bridge.mjs', import.meta.url), 'utf8')
  const gatewaySrc = readFileSync(new URL('../scripts/pack_gateway.mjs', import.meta.url), 'utf8')
  const packSrc = readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')

  assert.match(bridgeSrc, /wrapFreshCredentials\(service,\s*CREDENTIALS_FILE\)/)
  assert.match(gatewaySrc, /wrapFreshCredentials\(service,\s*credentialsFile\)/)
  assert.match(bridgeSrc, /async 'credits\.balances'\(payload\)/)
  assert.match(bridgeSrc, /rpc\('account\.refresh',\s*\{\s*accountId:\s*row\.accountId,\s*force:\s*true,[\s\S]*?failedAccessKeyId/)
  assert.match(bridgeSrc, /if \(prevAk && currentAk && currentAk !== prevAk\)/)

  // pack.js CodeArtsAdapter 必须把 currentAccountId 传给 refresh()，避免 2 号账号 401 错刷 1 号账号
  assert.match(packSrc, /this\.options\.refresh\(currentAccountId \|\| void 0,\s*\{\s*force:\s*true,\s*failedCredential:\s*credential\s*\}\)/)
  assert.match(packSrc, /refresh:\s*async \(accountId,\s*opts\) => \{/)
  assert.match(packSrc, /pool\.listAccountsByProvider\("codearts"\)\.find\(\(account\) => account\.id === accountId\)/)
  assert.match(packSrc, /syncFromDisk\?\.\(true\)/)
  assert.match(packSrc, /codearts\.refreshAccountCredential\(entry\.credentialRef, pool, entry\.id, \{\s*force: req\.force === true,[\s\S]*?failedAccessKeyId/)
  assert.match(packSrc, /async function withCodeArtsCrossProcessLock\(refName, fn/)
  assert.match(packSrc, /recoverRotatedCredentialFromDisk\(refName, failedCredential/)

  // 关键防竞态断言：refreshAll 必须把 refreshAccountWithReconcile（含 save 落盘）整体包在
  // queueFor + withCodeArtsCrossProcessLock 内，绝不能在 save() 之前就释放锁。
  const refreshAllStart = packSrc.indexOf('  async refreshAll(pool) {')
  const refreshAllBlock = packSrc.slice(refreshAllStart, refreshAllStart + 2600)
  assert.ok(refreshAllStart > 0)
  assert.match(refreshAllBlock, /this\.queueFor\(entry\.credentialRef\)\.run\(\(\) => withCodeArtsCrossProcessLock\(entry\.credentialRef/)
  assert.match(refreshAllBlock, /refresh: \(c\) => this\.refreshCredential\(c\),/)
  assert.doesNotMatch(refreshAllBlock, /refreshCredentialUnderLock/)
})

test('CodeArts refreshAll + concurrent account.refresh(force, failedAccessKeyId) never double-consumes a single-use refresh_token', async () => {
  // 真实复现 02:06:29 事故：refreshAll 正在换票且 save() 有异步落盘延迟时，
  // credits.balances 并发触发 account.refresh(force=true, failedAccessKeyId=oldAk)。
  // 修复后两者必须串行且第二次跳过换票，华为 STS 仅收到 1 次换票请求，绝不触发 STS5.1806。
  const packSrc = readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')
  const lockStart = packSrc.indexOf('function codeartsRefreshLockDir()')
  const lockEnd = packSrc.indexOf('var CodeArtsAuth = class extends Service')
  assert.ok(lockStart > 0 && lockEnd > lockStart)

  const tempDir = mkdtempSync(path.join(tmpdir(), 'tmf-ca-lock-'))
  const prevStateDir = process.env.DSH_CHANNEL_PACK_STATE_DIR
  process.env.DSH_CHANNEL_PACK_STATE_DIR = tempDir
  try {
    const fsMod = await import('node:fs')
    const osMod = await import('node:os')
    const pathMod = await import('node:path')
    const buildLock = new Function(
      'mkdirSync', 'readFileSync', 'writeFileSync', 'statSyncChannelPack', 'unlinkSyncChannelPack', 'homedir', 'join',
      `${packSrc.slice(lockStart, lockEnd)}\nreturn { withCodeArtsCrossProcessLock, codeartsRefreshLockDir };`,
    )
    const { withCodeArtsCrossProcessLock } = buildLock(
      fsMod.mkdirSync, fsMod.readFileSync, fsMod.writeFileSync, fsMod.statSync, fsMod.unlinkSync, osMod.homedir, pathMod.join,
    )

    // 模拟单次消费 refresh_token 的华为 STS + 带 40ms 异步落盘延迟的凭据库
    const usedTokens = new Set()
    let stored = {
      access_key_id: 'AK_OLD',
      refresh_token: 'RT_1',
      expires_at: new Date(Date.now() - 60_000).toISOString(),
    }
    let stsCalls = 0
    const exchangeSingleUse = async (cred) => {
      stsCalls += 1
      await new Promise((r) => setTimeout(r, 25))
      if (usedTokens.has(cred.refresh_token)) {
        throw new Error('STS5.1806: the refresh token has been used')
      }
      usedTokens.add(cred.refresh_token)
      return {
        access_key_id: `AK_NEW_${stsCalls}`,
        refresh_token: `RT_${stsCalls + 1}`,
        expires_at: new Date(Date.now() + 2 * 3600_000).toISOString(),
      }
    }
    const saveSlow = async (next) => {
      await new Promise((r) => setTimeout(r, 40))
      stored = next
    }

    // 模拟两个跨进程/并发调用同时刷新同一 ref：
    // 1) refreshAll 在锁内完成 exchange + saveSlow；
    // 2) account.refresh(force=true, failedAccessKeyId='AK_OLD') 并发进入。
    const runRefreshAll = () => withCodeArtsCrossProcessLock('CODEARTS_ACCOUNT_TEST', async () => {
      const cur = stored
      const next = await exchangeSingleUse(cur)
      await saveSlow(next)
      return next
    })
    const runAccountRefresh = () => withCodeArtsCrossProcessLock('CODEARTS_ACCOUNT_TEST', async () => {
      const cur = stored
      const rotatedByOther = cur.access_key_id !== 'AK_OLD'
      if (rotatedByOther && Date.parse(cur.expires_at) - Date.now() > 3600_000) {
        return cur
      }
      const next = await exchangeSingleUse(cur)
      await saveSlow(next)
      return next
    })

    const [r1, r2] = await Promise.all([runRefreshAll(), runAccountRefresh()])
    assert.equal(stsCalls, 1, '并发刷新同一账号时华为 STS 只应被调用一次')
    assert.equal(r1.access_key_id, 'AK_NEW_1')
    assert.equal(r2.access_key_id, 'AK_NEW_1')
    assert.equal(stored.refresh_token, 'RT_2')
  } finally {
    if (prevStateDir === undefined) delete process.env.DSH_CHANNEL_PACK_STATE_DIR
    else process.env.DSH_CHANNEL_PACK_STATE_DIR = prevStateDir
    rmSync(tempDir, { recursive: true, force: true })
  }
})

test('openRaccoonClaim uses persistent per-account profile, proxy bypass, office_identity cookie, and non-CDP visible browser', () => {
  const bridgeSrc = readFileSync(new URL('../scripts/pack_bridge.mjs', import.meta.url), 'utf8')
  assert.doesNotMatch(bridgeSrc, /mkdtempSync\([^)]*tmf-raccoon-/)
  assert.match(bridgeSrc, /raccoon-profiles/)
  assert.match(bridgeSrc, /RACCOON_PROXY_BYPASS = ['"][^'"]*xiaohuanxiong\.com[^'"]*alicdn\.com[^'"]*aliyuncs\.com/)
  assert.match(bridgeSrc, /\['office_identity', officeIdentity\]/)
  assert.match(bridgeSrc, /expires,\s*\}\)/)
  const visibleBlock = bridgeSrc.slice(bridgeSrc.indexOf('const visible = spawn(browser,'))
  assert.ok(visibleBlock.includes('--proxy-bypass-list='))
  assert.ok(!visibleBlock.slice(0, 400).includes('--remote-debugging-port'))
})

test('resilient attachments fall back seamlessly when native sharp is missing, and bridge_client launches pack_gateway via Electron', async () => {
  const {
    parseImageHeader,
    isSharpUnavailableError,
    patchResilientAttachments,
  } = await import('../scripts/attachment_fallback.mjs')

  // Minimal 1x1 PNG (67 bytes)
  const png1x1 = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
    'base64',
  )
  assert.deepEqual(parseImageHeader(png1x1), { mediaType: 'image/png', width: 1, height: 1 })

  // Minimal GIF89a (3x4)
  const gif = Buffer.from([0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 0x03, 0x00, 0x04, 0x00])
  assert.deepEqual(parseImageHeader(gif), { mediaType: 'image/gif', width: 3, height: 4 })

  // Minimal JPEG with SOF0 (width=16, height=9)
  const jpg = Buffer.from([0xff, 0xd8, 0xff, 0xc0, 0x00, 0x0b, 0x08, 0x00, 0x09, 0x00, 0x10, 0x01, 0x01, 0x11, 0x00, 0xff, 0xd9])
  assert.deepEqual(parseImageHeader(jpg), { mediaType: 'image/jpeg', width: 16, height: 9 })

  const sharpErr = new Error("Cannot find module 'sharp'\nRequire stack:\n- D:\\ai_ds\\resources\\app\\dsh\\node_modules\\@deepseek-ai\\dsh-attachment-local\\lib\\index.js")
  sharpErr.code = 'MODULE_NOT_FOUND'
  assert.equal(isSharpUnavailableError(sharpErr), true)
  assert.equal(isSharpUnavailableError(new Error('Image is empty.')), false)

  const tempHome = mkdtempSync(path.join(tmpdir(), 'tmf-att-'))
  try {
    const warnings = []
    const brokenNative = {
      async saveImage() { throw sharpErr },
      async readImage() { throw sharpErr },
      async readImageRequest() { throw sharpErr },
    }
    const store = patchResilientAttachments(brokenNative, {
      dshHome: tempHome,
      warn: (msg) => warnings.push(msg),
    })

    const ref = await store.saveImage({ data: png1x1, mediaType: 'image/png', name: 'shot.png' })
    assert.match(ref.attachmentId, /^sha256:[a-f0-9]{64}$/)
    assert.equal(ref.mediaType, 'image/png')
    assert.equal(ref.width, 1)
    assert.equal(ref.height, 1)
    assert.equal(ref.bytes, png1x1.length)
    assert.equal(warnings.length, 1)

    const loaded = await store.readImage(ref)
    assert.equal(Buffer.compare(Buffer.from(loaded.data), png1x1), 0)

    const reqImg = await store.readImageRequest(ref, { maxPixels: 640000 })
    assert.equal(reqImg.mediaType, 'image/png')
    assert.equal(Buffer.compare(Buffer.from(reqImg.data), png1x1), 0)

    // Non-sharp validation errors from native must still surface (never silently swallowed)
    const strictNative = {
      async saveImage() { throw new Error('Image is empty.') },
      async readImage() { throw new Error('not called') },
    }
    const strictStore = patchResilientAttachments(strictNative, { dshHome: tempHome })
    await assert.rejects(() => strictStore.saveImage({ data: new Uint8Array(0), mediaType: 'image/png' }), /Image is empty/)
  } finally {
    rmSync(tempHome, { recursive: true, force: true })
  }

  // Contract checks: pack_gateway, pack_bridge, and bridge_client wiring
  const gwSrc = readFileSync(new URL('../scripts/pack_gateway.mjs', import.meta.url), 'utf8')
  const bridgeSrc = readFileSync(new URL('../scripts/pack_bridge.mjs', import.meta.url), 'utf8')
  const pyBridgeSrc = readFileSync(new URL('../bridge_client.py', import.meta.url), 'utf8')
  assert.match(gwSrc, /patchResilientAttachments\(attachments/)
  assert.match(bridgeSrc, /patchResilientAttachments\(attachments/)
  assert.match(pyBridgeSrc, /async def _resolve_runtime_executable/)
  const gwBlock = pyBridgeSrc.slice(pyBridgeSrc.indexOf('async def _ensure_gateway_locked'))
  assert.match(gwBlock, /executable = await self\._resolve_runtime_executable\(env\)/)
})
